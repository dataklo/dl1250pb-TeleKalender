"""SQLite transfer and lock holder for the local root installer."""

import fcntl
import grp
import os
import pwd
import re
import select
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def hold_locks(state, owner_pid):
    descriptors = []
    try:
        while True:
            try:
                os.kill(owner_pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            if not select.select([sys.stdin], [], [], 1)[0]:
                continue
            name = sys.stdin.readline().strip()
            if not name:
                return
            if name not in ("update", "gate", "calls", "admin"):
                return
            try:
                descriptor = os.open(
                    state / (name + ".lock"),
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o660,
                )
                try:
                    info = os.fstat(descriptor)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Ungültige Sperrdatei.")
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except (OSError, ValueError):
                    os.close(descriptor)
                    raise
            except (OSError, ValueError):
                print("busy", flush=True)
            else:
                descriptors.append(descriptor)
                print("ready", flush=True)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def database_access(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Ungültige Datenbankdatei.")
        os.fchown(fd, pwd.getpwnam("sondercall-update").pw_uid, grp.getgrnam("sondercall").gr_gid)
        os.fchmod(fd, 0o660)
    finally:
        os.close(fd)


def copy_database(source, destination):
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(destination, timeout=10)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("SQLite-Sicherung konnte nicht geprüft werden.")


def transfer(mode, path):
    with tempfile.TemporaryDirectory(prefix="sondercall-database-") as directory:
        temporary = Path(directory) / "state.sqlite3"
        if mode == "backup":
            copy_database(path, temporary)
            with temporary.open("rb") as stream:
                shutil.copyfileobj(stream, sys.stdout.buffer)
        else:
            with temporary.open("wb") as stream:
                shutil.copyfileobj(sys.stdin.buffer, stream)
            copy_database(temporary, path)


def replace_release_link(path, target):
    with tempfile.TemporaryDirectory(prefix=".sondercall-link-", dir=path.parent) as directory:
        stage = Path(directory) / "link"
        stage.symlink_to(target)
        os.replace(stage, path)


def record_install(path, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Ungültiger Installationsstand.")
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        connection.execute(
            """INSERT INTO jobs(action,phase,target,detail,finished)
               VALUES('install','Manuell installiert',?,'Der Dienst wurde auf Port 80 geprüft.',CURRENT_TIMESTAMP)""",
            (commit,),
        )


mode, value, *rest = sys.argv[1:]
path = Path(value)
if mode == "locks":
    hold_locks(path, int(rest[0]))
elif mode == "access":
    database_access(path)
elif mode in ("backup", "restore"):
    transfer(mode, path)
elif mode == "link":
    replace_release_link(path, rest[0])
elif mode == "record-install":
    record_install(path, rest[0])
else:
    raise SystemExit("Unbekannte Installer-Aktion.")
