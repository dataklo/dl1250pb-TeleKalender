import fcntl
import os
import re
import sqlite3
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

def normalize(value, country):
    import phonenumbers

    if not re.fullmatch(r"[+0-9 ()./-]+", value) or not re.fullmatch(r"\+[1-9][0-9]{0,2}", country):
        raise ValueError("Ungültige Telefonnummer.")
    number = re.sub(r"[ ()./-]", "", value)
    if number.startswith("00"):
        number = "+" + number[2:]
    if number.startswith("0"):
        number = country + number[1:]
    if not re.fullmatch(r"\+[1-9][0-9]{5,14}", number):
        raise ValueError("Bitte eine nationale Nummer mit 0 oder eine internationale Nummer eingeben.")
    try:
        parsed = phonenumbers.parse(number)
    except phonenumbers.NumberParseException:
        raise ValueError("Ungültige Landesvorwahl.") from None
    if not phonenumbers.is_possible_number(parsed):
        raise ValueError("Unplausible Telefonnummer.")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


@contextmanager
def db(path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def migration_statements(script):
    statement = ""
    parts = script.split(";")
    for part in parts[:-1]:
        statement += part + ";"
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""
    statement += parts[-1]
    if statement.strip():
        yield statement


def migrate(path, directory=None):
    directory = directory or Path(__file__).with_name("migrations")
    migrations = sorted(directory.glob("*.sql"))
    versions = [int(file.stem) for file in migrations]
    if not versions or versions != list(range(1, len(versions) + 1)):
        raise ValueError("Ungültige Migrationsfolge.")
    with db(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > versions[-1]:
            raise ValueError("Datenbankschema ist neuer als die Anwendung.")
        for file, target in zip(migrations, versions):
            if target > version:
                # executescript would commit before running the migration and release the lock.
                for statement in migration_statements(file.read_text()):
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {target}")


def backup(source, destination):
    with db(source) as live, db(destination) as copy:
        live.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Datenbankprüfung fehlgeschlagen.")


@contextmanager
def lock(state, name, *, shared=False, blocking=True):
    fd = os.open(state / (name + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666)
    with os.fdopen(fd, "r+b") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("Sperrdatei ist keine reguläre Datei.")
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(handle, flags | (0 if blocking else fcntl.LOCK_NB))
        yield


class Maintenance(Exception):
    pass


MANUAL_MAINTENANCE = "maintenance-manual"
UPDATE_MAINTENANCE = "maintenance-update"
ERROR_MAINTENANCE = "maintenance-error"


@contextmanager
def admission(settings, name, *, allow_manual=False):
    with ExitStack() as held:
        try:
            held.enter_context(lock(settings.state, name, shared=True, blocking=False))
            with lock(settings.state, "gate", shared=True, blocking=False):
                markers = ("maintenance", "recovery.json")
                if not allow_manual:
                    markers += (MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, ERROR_MAINTENANCE)
                if any((settings.state / item).exists() for item in markers):
                    raise Maintenance
        except BlockingIOError as error:
            raise Maintenance from error
        yield


def active(path, number):
    with db(path) as connection:
        row = connection.execute(
            "SELECT call FROM numbers WHERE number=? AND active=1", (number,)
        ).fetchone()
    return row["call"] if row else None


def permitted(path, call, action, when, duration=0):
    with db(path) as con:
        if con.execute("PRAGMA user_version").fetchone()[0] < 9:
            return True
        policy = con.execute("""SELECT * FROM profiles JOIN groups_policy ON group_name=name
                                WHERE call=?""", (call,)).fetchone()
        if not policy:
            return True
        if (not policy["enabled"] or not policy["allow_" + action]
                or policy["valid_from"] is not None and when < policy["valid_from"]
                or policy["valid_until"] is not None and when >= policy["valid_until"]):
            return False
        if action == "booking":
            if policy["max_minutes"] and duration > policy["max_minutes"] * 60:
                return False
            if policy["max_open"]:
                count = con.execute("SELECT count(*) FROM reservations WHERE call=? AND ends>? AND cancelled=0",
                                    (call, when)).fetchone()[0]
                return count < policy["max_open"]
        return True
