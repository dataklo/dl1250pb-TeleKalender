import argparse
import getpass
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from werkzeug.security import generate_password_hash

from .config_export import SYSTEM_PATHS, export_config
from .settings import Settings
from .storage import Maintenance, admission, backup, db, lock, migrate
from .web import create_app


@contextmanager
def private_output(destination):
    fd, filename = tempfile.mkstemp(dir=destination.parent, prefix=".sondercall-backup-")
    os.close(fd)
    temporary = Path(filename)
    try:
        yield temporary
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(temporary, destination)
        directory_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("action", choices=["migrate", "password", "backup", "restore-offline", "mail-status", "verify", "export-config"])
    cli.add_argument("--database", type=Path)
    cli.add_argument("--destination", type=Path)
    args = cli.parse_args()
    if args.action == "verify":
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(state=Path(folder), secret="verification-only-" * 3)
            migrate(settings.db)
            app = create_app(settings)
            if app.test_client().get("/health").status_code != 200:
                raise SystemExit("Anwendungsprüfung fehlgeschlagen.")
        return
    if args.action == "restore-offline":
        if not args.database or not args.database.is_file() or not args.destination or not args.destination.is_file():
            cli.error("Vorhandene Sicherung (--database) und vorhandene Ziel-DB (--destination) angeben.")
        if args.database.samefile(args.destination):
            cli.error("Quell- und Zieldatei müssen verschieden sein.")
        with db(args.database) as source:
            if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                cli.error("Sicherung ist inkonsistent.")
            if not source.execute("SELECT name FROM sqlite_master WHERE name='numbers'").fetchone():
                cli.error("Sicherung enthält keine Zuordnungen.")
        backup(args.database, args.destination)
        return
    if args.action == "migrate" and args.database:
        migrate(args.database)
        return
    if args.action == "export-config":
        if os.geteuid() != 0 or not args.destination:
            cli.error("Als root ein neues Exportziel mit --destination angeben.")
        settings = Settings.load(effective=False)
        try:
            with admission(settings, "admin", allow_manual=True), lock(settings.state, "gate", shared=True, blocking=False):
                snapshot = export_config(settings, system_paths=SYSTEM_PATHS)
            with private_output(args.destination) as target:
                with target.open("wb") as stream:
                    shutil.copyfileobj(snapshot, stream)
        except FileExistsError:
            cli.error("Die Zieldatei existiert bereits.")
        except (Maintenance, OSError, ValueError):
            cli.error("Konfiguration konnte nicht gelesen oder die Zieldatei nicht erstellt werden.")
        return
    settings = Settings.load()
    if args.action == "migrate":
        migrate(settings.db)
    elif args.action == "backup":
        if not args.destination:
            cli.error("Neues Sicherungsziel mit --destination angeben.")
        try:
            with admission(settings, "admin"), private_output(args.destination) as target:
                backup(settings.db, target)
        except FileExistsError:
            cli.error("Die Zieldatei existiert bereits.")
    elif args.action == "mail-status":
        with db(settings.db) as connection:
            for row in connection.execute("SELECT kind, state, count(*) FROM notifications GROUP BY kind, state"):
                print(*row)
    elif args.action == "password":
        password = getpass.getpass("Neues Betreiberpasswort (mindestens 12 Zeichen): ")
        if len(password) < 12 or password != getpass.getpass("Passwort wiederholen: "):
            cli.error("Passwort zu kurz oder Wiederholung stimmt nicht.")
        with admission(settings, "admin"), db(settings.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,?) ON CONFLICT(id) DO UPDATE SET password=excluded.password",
                               (generate_password_hash(password),))
            connection.execute("DELETE FROM attempts")


if __name__ == "__main__":
    main()
