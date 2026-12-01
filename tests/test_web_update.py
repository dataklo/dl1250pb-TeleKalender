import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from werkzeug.security import generate_password_hash

from sondercall.agi import conversation
from sondercall.settings import Settings
from sondercall.storage import ERROR_MAINTENANCE, MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, Maintenance, admission, backup, db, lock, migrate
from sondercall.updater import UpdateError, Worker, atomic_json
from sondercall.web import create_app

ROOT = Path(__file__).resolve().parents[1]
NUMBER = "+12025550110"
PASSWORD = "test-password-local-only"


def git(folder, *arguments):
    return subprocess.check_output(["git", *arguments], cwd=folder, stderr=subprocess.PIPE, text=True).strip()


def token(response):
    return re.search(rb'name="csrf" value="([^"]+)"', response.data)[1].decode()


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(state=Path(self.temp.name), secret="test" * 16,
                                 repository="https://github.com/example/fixture.git")
        migrate(self.settings.db)
        with db(self.settings.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash(PASSWORD),))
        self.app = create_app(self.settings)
        self.client = self.app.test_client()

    def login(self):
        response = self.client.post("/login", data={"csrf": token(self.client.get("/login")), "password": PASSWORD})
        self.assertEqual(response.status_code, 302)
        self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", response.headers["Set-Cookie"])
        return token(self.client.get("/"))

    def test_auth_csrf_logout_expiry_and_password_reset(self):
        self.assertEqual(self.client.get("/").status_code, 302)
        for path in ("/numbers", "/update", "/logout"):
            self.assertEqual(self.client.post(path).status_code, 401)
        self.assertEqual(self.client.post("/login").status_code, 403)
        csrf = self.login()
        for path in ("/numbers", "/update", "/logout"):
            for supplied in ({}, {"csrf": "wrong"}):
                self.assertEqual(self.client.post(path, data=supplied).status_code, 403)
        self.assertEqual(self.client.post("/logout", data={"csrf": csrf}).status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 302)
        self.login()
        with patch("time.time", return_value=time.time() + timedelta(minutes=31).total_seconds()):
            self.assertEqual(self.client.get("/").status_code, 302)
        self.login()
        with db(self.settings.db) as connection:
            connection.execute("INSERT INTO numbers(number,call,active,note) VALUES(?, 'DL1ABC',1,'')", (NUMBER,))
            connection.execute("UPDATE admin SET password=?", (generate_password_hash("new-password-only-local"),))
        self.assertEqual(self.client.get("/").status_code, 302)
        response = self.client.post("/login", data={"csrf": token(self.client.get("/login")),
                                                      "password": "new-password-only-local"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(b"DL1ABC", self.client.get("/").data)

    def test_rate_limit(self):
        csrf = token(self.client.get("/login"))
        for _ in range(8):
            self.assertEqual(self.client.post("/login", data={"csrf": csrf, "password": "wrong"}).status_code, 401)
        self.assertEqual(self.client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code, 429)

    def test_operator_can_see_new_calls_live(self):
        for path in ("/calls", "/calls/live"):
            self.assertEqual(self.client.get(path).status_code, 302)
        csrf = self.login()
        page = self.client.get("/calls")
        self.assertIn(b'data-live-url="/calls/live"', page.data)
        self.assertIn(b"Bisher sind keine Anrufe erfasst", page.data)
        with db(self.settings.db) as connection:
            connection.execute("INSERT INTO numbers(number,call,active,note) VALUES(?, 'DL1ABC',1,'')", (NUMBER,))
        phone = Mock(hung_up=False)
        phone.digits.return_value = "0"
        conversation(phone, self.settings, NUMBER)
        fragment = self.client.get("/calls/live")
        self.assertEqual(fragment.headers["X-Sondercall-Fragment"], "calls")
        self.assertEqual(fragment.headers["Cache-Control"], "no-store")
        for item in (NUMBER.encode(), b"DL1ABC", b"Freigegeben"):
            self.assertIn(item, fragment.data)
        self.assertNotIn(NUMBER.encode(), self.client.get("/status/live").data)
        self.client.post("/logout", data={"csrf": csrf})
        self.assertNotIn(NUMBER.encode(), self.client.get("/calls/live").data)

    def test_crud_filter_validation_and_persistence(self):
        csrf = self.login()

        def post(operation, **data):
            return self.client.post("/numbers", data={"csrf": csrf, "operation": operation, **data},
                                    follow_redirects=True)

        fields = {"number": NUMBER, "call": "dl1abc/p", "active": "1",
                  "note": "<script>alert(1)</script>", "email": "om@example.test"}
        response = post("save", **fields)
        self.assertIn(b"DL1ABC/P", response.data)
        self.assertIn(b"&lt;script&gt;", response.data)
        self.assertNotIn(b"<script>alert", response.data)
        self.assertIn(b"om@example.test", response.data)
        self.assertIn("bereits zugeordnet", post("save", **fields).get_data(as_text=True))
        self.assertIn("Ungültiges Rufzeichen", post("save", **dict(fields, call="<bad>")).get_data(as_text=True))
        self.assertIn("Ungültige E-Mail", post("save", **dict(fields, email="bad")).get_data(as_text=True))
        second = "+12025550111"
        self.assertIn(b"DL2BBB", post("save", old=NUMBER, **dict(fields, number=second, call="dl2bbb")).data)
        self.assertIn(b"DL2BBB", self.client.get("/?q=dl2&status=1").data)
        self.assertNotIn(b"DL2BBB", self.client.get("/?q=nomatch").data)
        post("toggle", old=second)
        self.assertNotIn(b"DL2BBB", self.client.get("/?status=1").data)
        self.assertIn(b"DL2BBB", self.client.get("/?status=0").data)
        post("toggle", old=second)
        self.assertIn(b"DL2BBB", self.client.get("/?status=1").data)
        self.assertEqual(post("delete", old=second).status_code, 400)
        restarted = create_app(self.settings)
        with restarted.test_client() as client:
            client.post("/login", data={"csrf": token(client.get("/login")), "password": PASSWORD})
            self.assertIn(b"DL2BBB", client.get("/").data)
        post("delete", old=second, confirmed="1")
        self.assertNotIn(b"DL2BBB", self.client.get("/").data)

    def test_maintenance_read_and_deduplicated_jobs(self):
        csrf = self.login()
        with lock(self.settings.state, "gate"):
            self.assertEqual(self.client.get("/").status_code, 200)
            self.assertEqual(self.client.post("/numbers", data={"csrf": csrf}).status_code, 503)
            self.assertEqual(self.client.post("/update", data={"csrf": csrf, "action": "install"}).status_code, 503)
        for _ in range(2):
            answer = self.client.post("/update", data={"csrf": csrf, "action": "install",
                "repository": "https://unknown.test/code", "branch": "other", "cmd": "touch /tmp/unsafe"})
            self.assertEqual(answer.status_code, 303)
        with db(self.settings.db) as connection:
            self.assertEqual([row["action"] for row in connection.execute("SELECT * FROM jobs")], ["install"])
        self.assertEqual(self.settings.repository, "https://github.com/example/fixture.git")

    def test_manual_maintenance_blocks_writes_and_allows_login_to_resume(self):
        self.assertEqual(self.client.post("/maintenance").status_code, 401)
        csrf = self.login()
        self.assertEqual(self.client.post("/maintenance", data={"action": "enable"}).status_code, 403)
        enable = {"csrf": csrf, "action": "enable"}
        marker = self.settings.state / MANUAL_MAINTENANCE
        with admission(self.settings, "calls"):
            response = self.client.post("/maintenance", data=enable, follow_redirects=True)
            self.assertIn("Es läuft noch ein Anruf", response.get_data(as_text=True))
            self.assertFalse(marker.exists())
        self.assertEqual(self.client.post("/maintenance", data=enable).status_code, 303)
        self.assertTrue(marker.exists())
        self.assertIn(b"Wartungsmodus aktiv", self.client.get("/status").data)
        for endpoint in ("/numbers", "/settings", "/status", "/update"):
            self.assertEqual(self.client.post(endpoint, data={"csrf": csrf, "action": "install"}).status_code, 503)
        for name in ("calls", "admin"):
            with self.assertRaises(Maintenance), admission(self.settings, name):
                pass
        self.client.post("/logout", data={"csrf": csrf})
        csrf = self.login()
        self.assertEqual(self.client.post("/maintenance", data={"csrf": csrf, "action": "disable"}).status_code, 303)
        self.assertFalse(marker.exists())
        with admission(self.settings, "calls"):
            pass

    def test_system_update_guidance_and_completed_manual_installation(self):
        self.login()
        target = "a" * 40
        with db(self.settings.db) as connection:
            connection.execute(
                "INSERT INTO jobs(action,phase,target,detail,finished) VALUES('install',?,?,?,CURRENT_TIMESTAMP)",
                ("Update fehlgeschlagen", target, "Systemdateien geändert. Manuelle Installation erforderlich."),
            )
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Systemupdate im Container installieren", page)
        self.assertIn("bash deploy/install.sh", page)
        subprocess.run([sys.executable, "-I", str(ROOT / "deploy/upgrade-state.py"),
                        "record-install", str(self.settings.db), target], check=True)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("Manuell installiert", page)
        self.assertNotIn("Update fehlgeschlagen", page)

    def test_live_update_submission_and_activity_fragments(self):
        for path in ("/updates/live", "/status/live"):
            self.assertEqual(self.client.get(path).status_code, 302)
        csrf = self.login()
        headers = {"X-Sondercall-Live": "1"}
        response = self.client.post("/update", data={"csrf": csrf, "action": "install"}, headers=headers)
        self.assertEqual(response.status_code, 204)
        response = self.client.get("/updates/live")
        self.assertEqual(response.headers["X-Sondercall-Fragment"], "update")
        self.assertIn(b' data-update-busy="yes"', response.data)
        self.assertIn(b"Warteschlange", response.data)
        with db(self.settings.db) as connection:
            connection.execute("UPDATE jobs SET phase='Erfolgreich',finished=CURRENT_TIMESTAMP")
        self.assertIn(b'data-update-busy="no"', self.client.get("/updates/live").data)
        ledger = self.client.get("/status/live")
        self.assertEqual(ledger.headers["X-Sondercall-Fragment"], "activity")
        self.assertIn("Software-Update · Warteschlange", ledger.get_data(as_text=True))
        self.assertIn("Software-Update · Erfolgreich", ledger.get_data(as_text=True))
        self.assertIn(b"Nextcloud-Freigabelink", self.client.get("/status").data)


class LocalWorker(Worker):
    def install_dependencies(self, release):
        if (release / "fail-dependencies").exists():
            raise UpdateError("Abhängigkeitsinstallation fehlgeschlagen.")
        bin_dir = release / ".venv/bin"
        bin_dir.mkdir(parents=True)
        python = bin_dir / "python"
        python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
        python.chmod(0o750)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name)
        self.repo = path / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "user.name", "Fixture")
        git(self.repo, "config", "user.email", "fixture@example.test")
        for folder in ("sondercall", "deploy"):
            shutil.copytree(ROOT / folder, self.repo / folder, ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_release.py").write_text(
            "import unittest\nclass TestRelease(unittest.TestCase):\n"
            "    def test_import(self):\n        from sondercall.web import create_app\n"
            "        self.assertTrue(callable(create_app))\n")
        (self.repo / "VERSION").write_text("1.0.0\n")
        self.previous = self.commit()
        self.s = Settings(state=path / "state", root=path / "opt", backups=path / "backups",
                          secret="update fixture only-" * 3, repository=str(self.repo), drain_seconds=1)
        for folder in (self.s.state, self.s.root / "releases", self.s.backups):
            folder.mkdir(parents=True)
        release = self.s.root / "releases" / self.previous
        shutil.copytree(self.repo, release, ignore=shutil.ignore_patterns(".git"))
        (release / "COMMIT").write_text(self.previous)
        (self.s.root / "current").symlink_to(release)
        (self.s.state / "local.toml").write_text("local-only = true")
        migrate(self.s.db)
        with db(self.s.db) as connection:
            connection.execute("INSERT INTO numbers(number,call,active,note,email) VALUES(?, 'DL1ABC',0,'local','user@example.test')", (NUMBER,))
            connection.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash(PASSWORD),))
        self.restarts = []
        self.false_health = False
        self.no_restart = False
        self.running = self.previous
        self.worker = LocalWorker(self.s, restart=self.restart, health=self.health,
                                  validate_remote=lambda _: None)

    def commit(self):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "Fixture release", "--allow-empty")
        return git(self.repo, "rev-parse", "HEAD")

    def release(self, version="1.1.0"):
        (self.repo / "VERSION").write_text(version + "\n")
        return self.commit()

    def restart(self):
        resolved = (self.s.root / "current").resolve().name
        self.restarts.append(resolved)
        if self.no_restart and resolved != self.previous:
            raise UpdateError("Dienststart fehlgeschlagen.")
        self.running = self.previous if self.false_health else resolved

    def health(self, settings, expected):
        self.assertEqual(settings.db, self.s.db)
        with db(settings.db) as connection:
            connection.execute("SELECT * FROM numbers").fetchall()
        if self.running != expected:
            raise UpdateError("Commit stimmt nicht.")
        # Import the installed application in a separate Python process for its reported commit.
        active = (self.s.root / "current").resolve()
        command = (
            "import sys; from pathlib import Path; from sondercall.settings import Settings; "
            "from sondercall.web import create_app; "
            "app=create_app(Settings(state=Path(sys.argv[1]),secret='x'*48)); "
            "print(app.test_client().get('/health').json['commit'])"
        )
        reported = subprocess.check_output([sys.executable, "-c", command, str(settings.state)],
                                           text=True, cwd=active).strip()
        self.assertEqual(reported, expected)

    def enqueue(self, action="install"):
        with db(self.s.db) as connection:
            connection.execute("INSERT INTO jobs(action) VALUES(?)", (action,))

    def phase(self):
        with db(self.s.db) as connection:
            return connection.execute("SELECT phase FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0]

    def unchanged(self):
        with db(self.s.db) as connection:
            row = connection.execute("SELECT call, active, note, email FROM numbers").fetchone()
            self.assertEqual(tuple(row), ("DL1ABC", 0, "local", "user@example.test"))
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT count(*) FROM admin").fetchone()[0], 1)
        self.assertEqual((self.s.state / "local.toml").read_text(), "local-only = true")

    def test_current_check_and_actual_install_after_http_response(self):
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Bereits aktuell")
        self.assertEqual(self.restarts, [])
        self.assertFalse(list(self.s.state.glob("operation-*.mail")))
        target = self.release()
        self.enqueue("check")
        self.worker.process()
        self.assertEqual(self.phase(), "Update verfügbar")
        self.assertEqual(self.restarts, [])
        app = create_app(self.s)
        with app.test_client() as client:
            client.post("/login", data={"csrf": token(client.get("/login")), "password": PASSWORD})
            csrf = token(client.get("/"))
            request = {"csrf": csrf, "action": "install", "repository": "/wrong", "branch": "wrong"}
            for _ in range(2):
                self.assertEqual(client.post("/update", data=request).status_code, 303)
        self.assertEqual(self.worker.current().name, self.previous)
        del app
        # Worker action occurs only after request completion.
        fresh_worker = LocalWorker(self.s, restart=self.restart, health=self.health,
                                   validate_remote=lambda _: None)
        fresh_worker.process()
        self.assertEqual(self.phase(), "Erfolgreich")
        self.assertEqual(fresh_worker.current().name, target)
        self.assertEqual(self.restarts, [target])
        self.assertFalse((self.s.state / UPDATE_MAINTENANCE).exists())
        self.assertFalse((self.s.state / ERROR_MAINTENANCE).exists())
        self.assertEqual(len(list(self.s.state.glob("operation-*-update_success-*.mail"))), 1)
        self.unchanged()

    def test_system_update_is_deferred_without_latching_maintenance(self):
        installer = self.repo / "deploy/install.sh"
        installer.write_text(installer.read_text() + "\n# fixture system change\n")
        target = self.commit()
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Systemupdate erkannt")
        self.assertEqual(self.worker.current().name, self.previous)
        self.assertFalse((self.worker.releases / target).exists())
        self.assertFalse((self.s.state / UPDATE_MAINTENANCE).exists())
        self.assertFalse((self.s.state / ERROR_MAINTENANCE).exists())
        with admission(self.s, "calls"):
            pass
        self.assertEqual(len(list(self.s.state.glob("operation-*-update_deferred-*.mail"))), 1)

    def test_cleanup_failure_keeps_successful_release_active(self):
        target = self.release()
        self.enqueue()
        with patch.object(self.worker, "prune", side_effect=OSError), self.assertLogs("sondercall.updater"):
            self.worker.process()
        self.assertEqual(self.phase(), "Erfolgreich")
        self.assertEqual(self.worker.current().name, target)
        self.assertFalse((self.s.state / ERROR_MAINTENANCE).exists())
        self.assertFalse((self.s.state / UPDATE_MAINTENANCE).exists())

    def test_waits_for_live_call_and_drains_before_switch(self):
        target = self.release()
        self.enqueue()
        self.s.drain_seconds = 5
        draining = threading.Event()
        drain = self.worker.drain

        def signal_drain(stack):
            self.assertTrue((self.s.state / UPDATE_MAINTENANCE).exists())
            draining.set()
            drain(stack)

        thread = threading.Thread(target=self.worker.process)
        with patch.object(self.worker, "drain", side_effect=signal_drain):
            try:
                with admission(self.s, "calls"):
                    thread.start()
                    self.assertTrue(draining.wait(15), "Update hat laufende Anrufe nicht abgewartet.")
                    self.assertEqual(self.phase(), "Warten auf laufende Anrufe")
                    self.assertEqual(self.worker.current().name, self.previous)
                    with self.assertRaises(Maintenance), admission(self.s, "calls"):
                        pass
            finally:
                if thread.ident is not None:
                    thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.worker.current().name, target)
        with admission(self.s, "calls"):
            pass

    def test_drain_timeout_preserves_error_maintenance(self):
        self.release()
        self.enqueue()
        with admission(self.s, "calls"):
            self.worker.process()
        self.assertEqual(self.phase(), "Update fehlgeschlagen")
        self.assertEqual(self.worker.current().name, self.previous)
        self.assertTrue((self.s.state / ERROR_MAINTENANCE).exists())
        self.assertFalse((self.s.state / UPDATE_MAINTENANCE).exists())
        with self.assertRaises(Maintenance), admission(self.s, "calls"):
            pass

    def test_manual_maintenance_pauses_queued_updates(self):
        self.enqueue("check")
        marker = self.s.state / MANUAL_MAINTENANCE
        marker.touch()
        self.assertFalse(self.worker.process())
        self.assertEqual(self.phase(), "Warteschlange")
        marker.unlink()
        self.assertTrue(self.worker.process())
        self.assertEqual(self.phase(), "Bereits aktuell")

    def test_remote_dependency_and_test_failures(self):
        original = self.s.repository
        self.s.repository += "/missing"
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Update fehlgeschlagen")
        (self.s.state / ERROR_MAINTENANCE).unlink()
        self.s.repository = original
        (self.repo / "fail-dependencies").touch()
        self.commit()
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Update fehlgeschlagen")
        (self.s.state / ERROR_MAINTENANCE).unlink()
        (self.repo / "fail-dependencies").unlink()
        (self.repo / "tests/test_release.py").write_text("raise RuntimeError('broken release')\n")
        self.commit()
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Update fehlgeschlagen")
        self.assertEqual(self.worker.current().name, self.previous)
        self.assertEqual(self.restarts, [])
        self.unchanged()

    def test_failed_migration_wrong_commit_and_failed_start_roll_back(self):
        migrations = self.repo / "sondercall/migrations"
        next_version = max(int(path.stem) for path in migrations.glob("*.sql")) + 1
        migration = migrations / f"{next_version:03}.sql"
        migration.write_text("UPDATE numbers SET active=9;\n")
        self.commit()
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Vorherige Version wiederhergestellt")
        (self.s.state / ERROR_MAINTENANCE).unlink()
        migration.write_text("UPDATE numbers SET note='migrated';\n")
        target = self.commit()
        self.false_health = True
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Vorherige Version wiederhergestellt")
        (self.s.state / ERROR_MAINTENANCE).unlink()
        self.assertEqual(self.restarts[-2:], [target, self.previous])
        self.false_health = False
        self.no_restart = True
        self.enqueue()
        self.worker.process()
        self.assertEqual(self.phase(), "Vorherige Version wiederhergestellt")
        self.assertEqual(self.worker.current().name, self.previous)
        self.assertFalse(self.worker.journal.exists())
        self.unchanged()
        app = create_app(self.s)
        with app.test_client() as client:
            client.post("/login", data={"csrf": token(client.get("/login")), "password": PASSWORD})
            page = client.get("/").get_data(as_text=True)
            self.assertIn("Vorherige Version wiederhergestellt", page)
            self.assertNotIn("Erfolgreich", page)

    def test_recovery_after_worker_dies_and_failed_fallback_stays_closed(self):
        self.enqueue()
        with db(self.s.db) as connection:
            job = connection.execute("SELECT id FROM jobs").fetchone()[0]
        backup(self.s.db, self.s.backups / f"job-{job}.sqlite3")
        atomic_json(self.worker.journal, {"job": job, "previous": self.previous})
        with db(self.s.db) as connection:
            connection.execute("UPDATE numbers SET note='partial migration'")
        def offline(*_):
            raise UpdateError("Dienst meldet sich nicht.")
        self.worker.health = offline
        self.worker.process()
        self.assertEqual(self.phase(), "Rückfall fehlgeschlagen")
        self.assertTrue(self.worker.journal.exists())
        for name in ("calls", "admin"):
            with self.assertRaises(Maintenance):
                with admission(self.s, name):
                    pass
        self.worker.health = self.health
        self.worker.process()
        self.assertEqual(self.phase(), "Vorherige Version wiederhergestellt")
        self.assertFalse(self.worker.journal.exists())
        self.unchanged()
