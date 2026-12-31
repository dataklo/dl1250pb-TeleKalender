import contextlib
import filecmp
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

from .operations import record, report
from .settings import Settings
from .storage import ERROR_MAINTENANCE, MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, backup, db, lock

SHA = re.compile(r"[0-9a-f]{40}")
REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,127}")
LOG = logging.getLogger(__name__)


class UpdateError(Exception):
    pass


class ManualUpdateRequired(UpdateError):
    pass


class NoHealthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, message, headers, new_url):
        return None


def run(args, *, cwd=None, timeout=120, output=None, failure="Ein externer Prüfschritt ist fehlgeschlagen."):
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL="/dev/null")
    try:
        with subprocess.Popen(args, cwd=cwd, env=environment, start_new_session=True,
                              stdout=output or subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise
            if process.returncode:
                raise UpdateError(failure)
    except (OSError, subprocess.SubprocessError):
        raise UpdateError(failure) from None
    return stdout


def remote_settings(settings):
    if not REMOTE.fullmatch(settings.repository) or not BRANCH.fullmatch(settings.branch):
        raise UpdateError("Eine feste GitHub-Adresse und einen gültigen Branch konfigurieren.")
    run(["git", "check-ref-format", "refs/heads/" + settings.branch])


def boot_restart():
    run(["sudo", "-n", "/usr/bin/systemctl", "restart", "sondercall-web.service"], timeout=45)


def boot_health(settings, expected):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoHealthRedirect())
    for _ in range(20):
        try:
            with opener.open(settings.health_url, timeout=2) as response:
                payload = response.read(4097)
                if response.status == 200 and len(payload) <= 4096:
                    data = json.loads(payload)
                    if isinstance(data, dict) and data.get("commit") == expected:
                        return
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    raise UpdateError("Dienst antwortet nicht mit dem erwarteten Commit.")


def atomic_json(path, content):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(content, stream)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    sync_dir(path.parent)


def sync_dir(path):
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def tree_equal(left, right):
    if not left.is_dir() or not right.is_dir():
        return False
    paths = lambda root: sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())
    items = paths(left)
    return items == paths(right) and all(filecmp.cmp(left / item, right / item, shallow=False) for item in items)


class Worker:
    def __init__(self, settings, *, restart=boot_restart, health=boot_health,
                 validate_remote=remote_settings):
        self.s = settings
        self.restart = restart
        self.health = health
        self.validate_remote = validate_remote
        self.journal = settings.state / "recovery.json"
        self.releases = settings.root / "releases"

    def status(self, job, phase, *, target=None, detail="", done=False):
        with db(self.s.db) as connection:
            connection.execute(
                """UPDATE jobs SET phase=?, detail=?, target=coalesce(?,target),
                   finished=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=?""",
                (phase, detail, target, done, job),
            )

    def current(self):
        release = (self.s.root / "current").resolve(strict=True)
        if release.parent != self.releases.resolve() or not SHA.fullmatch(release.name):
            raise UpdateError("Ungültiges aktives Release-Verzeichnis.")
        if (release / "COMMIT").read_text().strip() != release.name:
            raise UpdateError("Commit-Metadaten des aktiven Releases stimmen nicht.")
        return release

    def switch(self, commit):
        if not SHA.fullmatch(commit) or not (self.releases / commit).is_dir():
            raise UpdateError("Release fehlt.")
        temporary = self.s.root / ".current-next"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to("releases/" + commit)
        temporary.replace(self.s.root / "current")
        sync_dir(self.s.root)

    def fetch(self, folder):
        self.validate_remote(self.s)
        run(["git", "init", "-q", str(folder)])
        ref = "refs/heads/" + self.s.branch
        run(["git", "-c", "core.hooksPath=/dev/null", "-c", "fetch.fsckObjects=true",
             "fetch", "--no-tags", "--depth=50", "--", self.s.repository, ref], cwd=folder,
            failure="GitHub-Quelle oder Branch konnte nicht gelesen werden.")
        commit = run(["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"], cwd=folder).decode().strip()
        if not SHA.fullmatch(commit):
            raise UpdateError("Ungültige Commit-ID.")
        return commit

    def prepare(self, repo, commit, previous):
        release = self.releases / commit
        if release.exists():
            shutil.rmtree(release)
        release.mkdir(mode=0o750)
        try:
            with tempfile.TemporaryFile() as archive:
                run(["git", "archive", "--format=tar", commit], cwd=repo, output=archive)
                archive.seek(0)
                with tarfile.open(fileobj=archive) as tar:
                    for item in tar.getmembers():
                        if not (item.isfile() or item.isdir()):
                            raise UpdateError("Release enthält nicht unterstützte Dateitypen.")
                    tar.extractall(release, filter="data")
            protected = ("sondercall/updater.py", "sondercall/sip_status.py", "sondercall/sip_configuration.py")
            if (not tree_equal(release / "deploy", previous / "deploy")
                    or any(not (release / path).is_file() or not (previous / path).is_file()
                           or not filecmp.cmp(release / path, previous / path, shallow=False)
                           for path in protected)):
                raise ManualUpdateRequired("Systemdateien geändert. Manuelle Installation erforderlich.")
            record(self.s.state, "update_start")
            (release / "COMMIT").write_text(commit + "\n")
            self.install_dependencies(release)
            self.verify_release(release)
        except BaseException:
            shutil.rmtree(release, ignore_errors=True)
            raise
        return release

    def install_dependencies(self, release):
        run([sys.executable, "-m", "venv", ".venv"], cwd=release)
        run(["bash", "deploy/install-python-packages.sh", str(release / ".venv/bin/python"), "requirements.txt"],
            cwd=release, timeout=900, failure="Abhängigkeitsinstallation fehlgeschlagen.")

    def verify_release(self, release):
        python = str(release / ".venv/bin/python")
        suite = ("import sys,unittest; suite=unittest.defaultTestLoader.discover('tests'); "
                 "sys.exit(not (suite.countTestCases() and unittest.TextTestRunner().run(suite).wasSuccessful()))")
        run([python, "-c", suite], cwd=release, timeout=240, failure="Release-Tests fehlgeschlagen.")
        run([python, "-m", "sondercall.manage", "verify"], cwd=release)

    def drain(self, stack):
        deadline = time.monotonic() + self.s.drain_seconds
        for name in ("calls", "admin"):
            while True:
                try:
                    stack.enter_context(lock(self.s.state, name, blocking=False))
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise UpdateError("Wartezeit für aktive Anrufe oder Änderungen abgelaufen.") from None
                    time.sleep(0.25)

    def rollback(self, record):
        job, before = record["job"], record["previous"]
        if type(job) is not int or not SHA.fullmatch(before):
            raise UpdateError("Ungültiges Wiederherstellungsprotokoll.")
        snapshot = self.s.backups / f"job-{job}.sqlite3"
        if not snapshot.is_file():
            raise UpdateError("Datenbanksicherung fehlt.")
        backup(snapshot, self.s.db)
        self.switch(before)
        self.restart()
        self.health(self.s, before)
        self.status(job, "Vorherige Version wiederhergestellt", done=True,
                    detail="Die Aktivierung ist fehlgeschlagen. Der vorige Dienst wurde geprüft.")
        self.journal.unlink()
        sync_dir(self.journal.parent)

    def migrate(self, release):
        run([str(release / ".venv/bin/python"), "-m", "sondercall.manage",
             "migrate", "--database", str(self.s.db)], cwd=release,
            failure="Migration auf Produktionsdaten fehlgeschlagen.")

    def activate(self, job, release, previous):
        self.status(job, "Warten auf laufende Anrufe")
        with contextlib.ExitStack() as stack:
            stack.enter_context(lock(self.s.state, "gate"))
            self.drain(stack)
            self.status(job, "Installieren")
            snapshot = self.s.backups / f"job-{job}.sqlite3"
            backup(self.s.db, snapshot)
            with snapshot.open("rb") as stream:
                os.fsync(stream.fileno())
            sync_dir(snapshot.parent)
            record = {"job": job, "previous": previous.name}
            atomic_json(self.journal, record)
            try:
                self.migrate(release)
                self.switch(release.name)
                self.status(job, "Neustart")
                self.restart()
                self.status(job, "Prüfen")
                self.health(self.s, release.name)
            except Exception:
                self.rollback(record)
                return False
            self.status(job, "Erfolgreich", done=True)
            self.journal.unlink()
            sync_dir(self.journal.parent)
            try:
                self.prune({previous.name, release.name})
            except OSError:
                LOG.warning("Alte Releases oder Sicherungen konnten nicht vollständig bereinigt werden.")
            return True

    def prune(self, keep):
        for path in self.releases.iterdir():
            if path.is_dir() and not path.is_symlink() and SHA.fullmatch(path.name) and path.name not in keep:
                shutil.rmtree(path, ignore_errors=True)
        copies = sorted(self.s.backups.glob("job-*.sqlite3"), key=lambda path: path.stat().st_mtime, reverse=True)
        for path in copies[5:]:
            path.unlink(missing_ok=True)

    def process(self):
        with lock(self.s.state, "update", blocking=False):
            interrupted = (self.s.state / UPDATE_MAINTENANCE).exists()
            fault = self.s.state / ERROR_MAINTENANCE
            if self.journal.exists():
                recovery = json.loads(self.journal.read_text())
                try:
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(lock(self.s.state, "gate"))
                        self.drain(stack)
                        self.rollback(recovery)
                except Exception:
                    self.status(recovery["job"], "Rückfall fehlgeschlagen", done=True,
                                detail="Buchungen und Änderungen sind gesperrt. Slot im Betriebsprotokoll prüfen.")
                if interrupted or not fault.exists():
                    report(self.s.state, "update_error")
                return True
            if interrupted:
                report(self.s.state, "update_error")
                self.status_interrupted()
                return True
            if fault.exists() or (self.s.state / MANUAL_MAINTENANCE).exists():
                return False
            with db(self.s.db) as connection:
                job = connection.execute("SELECT * FROM jobs WHERE finished IS NULL").fetchone()
            if not job:
                return False
            job_id = job["id"]
            installing = job["action"] == "install"
            try:
                previous = self.current()
                self.status(job_id, "Vorbereiten")
                with tempfile.TemporaryDirectory(prefix="sondercall-git-") as folder:
                    repo = Path(folder)
                    commit = self.fetch(repo)
                    self.status(job_id, "Vorbereiten", target=commit)
                    if commit == previous.name:
                        self.status(job_id, "Bereits aktuell", done=True)
                    elif job["action"] == "check":
                        version = run(["git","show",commit+":VERSION"],cwd=repo).decode().strip()[:40]
                        notes = run(["git","log","--format=%H %s","-50",commit],cwd=repo).decode(errors="replace")
                        changes = []
                        for line in notes.splitlines():
                            if line.startswith(previous.name):
                                break
                            changes.append(line[41:201])
                        self.status(job_id, "Update verfügbar", done=True,
                                    detail=f"Version {version} · " + " · ".join(changes[:10]))
                    else:
                        release = self.prepare(repo, commit, previous)
                        successful = self.activate(job_id, release, previous)
                        report(self.s.state, "update_success" if successful else "update_error")
            except ManualUpdateRequired as error:
                self.status(job_id, "Systemupdate erkannt", done=True, detail=str(error))
                report(self.s.state, "update_deferred")
            except Exception as error:
                if installing:
                    report(self.s.state, "update_error")
                if self.journal.exists():
                    self.status(job_id, "Rückfall fehlgeschlagen", done=True,
                                detail="Buchungen und Änderungen bleiben gesperrt.")
                else:
                    detail = str(error) if isinstance(error, UpdateError) else "Interner Fehler bei der Update-Verarbeitung."
                    self.status(job_id, "Update fehlgeschlagen", done=True, detail=detail)
            return True

    def status_interrupted(self):
        with db(self.s.db) as connection:
            job = connection.execute("SELECT id FROM jobs WHERE finished IS NULL AND action='install'").fetchone()
        if job:
            self.status(job["id"], "Update fehlgeschlagen", done=True, detail="Das Update wurde unterbrochen.")


def main():
    settings = Settings.load(effective=False)
    worker = Worker(settings)
    while True:
        try:
            worker.s = settings.effective()
            worker.process()
        except BlockingIOError:
            pass
        time.sleep(30 if worker.journal.exists() else 2)


if __name__ == "__main__":
    main()
