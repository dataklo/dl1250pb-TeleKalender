import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import zlib
from contextlib import ExitStack
from datetime import datetime, timezone
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

from .config_export import export_config
from .notifications import email_address, SUBJECTS
from .operator_settings import CONNECTION_FIELDS, OPERATION_FIELDS, PASSWORD_FIELDS, parse_preferences
from .settings import callsign
from .sip_configuration import REQUEST, REVISION, _write_json, read_request, validate as validate_sip
from .storage import ERROR_MAINTENANCE, MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, Maintenance, db, lock, normalize

MAX_IMPORT_BYTES = 1024 * 1024 - 32 * 1024
MAX_EXPANDED_BYTES = 5 * 1024 * 1024
REQUIRED = {"export.json", "einstellungen.json", "rufnummern.json"}
ALLOWED = REQUIRED | {"verwaltung.json", "config.toml", "configuration.sqlite3", "sip-request.json", "system-config.tar.gz"}
NUMBER_FIELDS = {"number", "call", "active", "note", "modified", "email"}
INTEGER_SETTINGS = {"smtp_port", "seconds", "attempts", "drain_seconds"}
PENDING_SIP = "pending_config_import_sip"
LOG = logging.getLogger(__name__)


class ConfigImportError(ValueError):
    pass


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigImportError("Die Sicherung enthält doppelte Eingabefelder.")
        result[key] = value
    return result


def archive_json(archive, name):
    return json.loads(archive.read(name).decode("utf-8"), object_pairs_hook=unique_fields)


def import_preferences(value):
    fields = CONNECTION_FIELDS + OPERATION_FIELDS
    if not isinstance(value, dict) or not set(fields) <= value.keys():
        raise ConfigImportError("In der Sicherung fehlen Einstellungen.")
    for field in fields:
        expected = int if field in INTEGER_SETTINGS else str
        if type(value[field]) is not expected:
            raise ConfigImportError("Eine gespeicherte Einstellung hat ein ungültiges Format.")
        if isinstance(value[field], str):
            value[field].encode("utf-8")
    form = {field: str(value[field]) for field in fields}
    for field, clear in PASSWORD_FIELDS.items():
        if not form[field]:
            form[clear] = "1"
    return {**parse_preferences("connections", form), **parse_preferences("operation", form)}


def import_numbers(value, country):
    if not isinstance(value, list):
        raise ConfigImportError("Die Liste der Rufnummern ist ungültig.")
    result, known = [], set()
    for row in value:
        if not isinstance(row, dict) or row.keys() != NUMBER_FIELDS:
            raise ConfigImportError("Eine Rufnummernzuordnung ist unvollständig.")
        number, call, active, note, modified, email = (row[key] for key in (
            "number", "call", "active", "note", "modified", "email",
        ))
        if (not all(isinstance(item, str) for item in (number, call, note, modified, email))
                or type(active) is not int or active not in (0, 1) or len(note) > 500
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", modified)):
            raise ConfigImportError("Eine Rufnummernzuordnung ist ungültig.")
        datetime.fromisoformat(modified)
        note.encode("utf-8")
        number = normalize(number, country)
        if number in known:
            raise ConfigImportError("Eine Rufnummer ist in der Sicherung mehrfach vorhanden.")
        known.add(number)
        result.append((number, callsign(call), active, note, modified, email_address(email)))
    return result


def validated_admin(data):
    if not isinstance(data, dict) or set(data) != {"groups_policy","profiles","mail_text","retention"}:
        raise ValueError
    for name in ("groups_policy","profiles","mail_text"):
        if not isinstance(data[name],list) or not all(isinstance(row,list) for row in data[name]):
            raise ValueError
    groups = set()
    for name, book, cancel in data["groups_policy"]:
        if (not isinstance(name,str) or not 1 <= len(name) <= 48 or name in groups
                or book not in (0,1) or cancel not in (0,1)):
            raise ValueError
        groups.add(name)
    if ["Standard",1,1] not in data["groups_policy"]:
        raise ValueError
    for call, group, start, end, minutes, count, enabled in data["profiles"]:
        if (not isinstance(call,str) or callsign(call) != call or group not in groups
                or enabled not in (0,1) or type(minutes)!=int or not 0 <= minutes <= 525600
                or type(count)!=int or not 0 <= count <= 10000):
            raise ValueError
        for stamp in (start,end):
            if stamp is not None and (type(stamp)!=int or not -62135424000 <= stamp <= 253402214400):
                raise ValueError
    for kind, body in data["mail_text"]:
        if kind not in SUBJECTS or not isinstance(body,str) or len(body)>3000:
            raise ValueError
    if type(data["retention"])!=int or not 1 <= data["retention"] <= 365:
        raise ValueError
    return data


def read_archive(stream):
    try:
        data = stream.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            raise ConfigImportError("Die ZIP-Datei ist zu groß.")
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            names = {entry.filename for entry in entries}
            if (not REQUIRED <= names <= ALLOWED or len(names) != len(entries)
                    or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES
                    or any(entry.flag_bits & 1 or entry.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                           or stat.S_ISLNK(entry.external_attr >> 16) for entry in entries)):
                raise ConfigImportError("Die ZIP-Datei hat einen ungültigen Aufbau.")
            info = archive_json(archive, "export.json")
            if (not isinstance(info, dict) or info.get("format") != "sondercall-config"
                    or type(info.get("version")) is not int or info["version"] != 1):
                raise ConfigImportError("Die Version der Konfigurationssicherung wird nicht unterstützt.")
            preferences = import_preferences(archive_json(archive, "einstellungen.json"))
            numbers = import_numbers(archive_json(archive, "rufnummern.json"), preferences["country"])
            sip = None
            if "sip-request.json" in names:
                request = archive_json(archive, "sip-request.json")
                if (not isinstance(request, dict) or set(request) != {"revision", "config"}
                        or not isinstance(request["config"], dict)
                        or not isinstance(request["revision"], str) or not REVISION.fullmatch(request["revision"])):
                    raise ConfigImportError("Die SIP-Konfiguration in der Sicherung ist ungültig.")
                sip = validate_sip(request["config"])
            admin = validated_admin(archive_json(archive,"verwaltung.json")) if "verwaltung.json" in names else None
            return preferences, numbers, sip, admin
    except ConfigImportError:
        raise
    except (BadZipFile, OSError, ValueError, TypeError, RecursionError, RuntimeError, zlib.error):
        raise ConfigImportError("Die ZIP-Datei oder eine darin enthaltene Einstellung ist ungültig.") from None


def backup_before_import(settings):
    folder = settings.state / "config-import-backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ConfigImportError("Das Sicherungsverzeichnis für den Import ist nicht geschützt.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"vor-import-{stamp}-{secrets.token_hex(8)}.zip"
        temporary = "." + name
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as destination, export_config(settings) as snapshot:
                shutil.copyfileobj(snapshot, destination)
                destination.flush()
                os.fsync(destination.fileno())
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            os.fsync(directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
        return folder / name
    finally:
        os.close(directory)


def publish_pending_sip(settings):
    with lock(settings.state, "sip-request", blocking=False), db(settings.db) as connection:
        row = connection.execute("SELECT value FROM operator_settings WHERE name=?", (PENDING_SIP,)).fetchone()
        if row is None:
            return
        try:
            pending = json.loads(row["value"])
            previous = pending["previous"]
            revision = pending["revision"]
            config = pending["config"]
            if (not isinstance(revision, str) or not REVISION.fullmatch(revision) or not isinstance(config, dict)
                    or (previous is not None and (not isinstance(previous, str) or not REVISION.fullmatch(previous)))):
                raise ValueError
            config = validate_sip(config)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ConfigImportError("Die vorgemerkte SIP-Konfiguration konnte nicht gelesen werden.") from None

        request = read_request(settings.state)
        current = request["revision"] if request else None
        request_path = settings.state / REQUEST
        if current == previous and (request or not os.path.lexists(request_path)):
            _write_json(request_path, {"revision": revision, "config": config})
        elif current != revision:
            # A newer request takes precedence when a delayed import is being finished.
            LOG.info("Eine neuere SIP-Konfiguration ersetzt die vorgemerkte Importanfrage.")
        connection.execute("DELETE FROM operator_settings WHERE name=?", (PENDING_SIP,))


def apply_configuration(settings, preferences, numbers, sip, admin):
    publish_pending_sip(settings)
    request_path = settings.state / REQUEST
    previous_sip = read_request(settings.state) if sip is not None else None
    if sip is not None and previous_sip is None and (request_path.exists() or request_path.is_symlink()):
        raise ConfigImportError("Die vorhandene SIP-Konfiguration konnte nicht sicher gelesen werden.")
    snapshot = backup_before_import(settings)
    pending = sip is not None and (previous_sip is None or previous_sip["config"] != sip)
    with db(settings.db) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany(
            "INSERT INTO operator_settings(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
            [(key, json.dumps(value, ensure_ascii=False)) for key, value in preferences.items()],
        )
        if admin:
            for table,marks in (("groups_policy","?,?,?"),("profiles","?,?,?,?,?,?,?"),("mail_text","?,?")):
                connection.execute(f"DELETE FROM {table}")
                connection.executemany(f"INSERT INTO {table} VALUES({marks})",admin[table])
            connection.execute("UPDATE security SET retention=?", (admin["retention"],))
        connection.execute("DELETE FROM numbers")
        connection.executemany("INSERT INTO numbers(number,call,active,note,modified,email) VALUES(?,?,?,?,?,?)", numbers)
        if pending:
            request = {"previous": previous_sip["revision"] if previous_sip else None,
                       "revision": secrets.token_hex(16), "config": sip}
            connection.execute("INSERT INTO operator_settings(name,value) VALUES(?,?)", (PENDING_SIP, json.dumps(request)))
    if pending:
        try:
            publish_pending_sip(settings)
        except (OSError, sqlite3.Error):
            # The mail timer retries publication if this process stops after the database commit.
            LOG.warning("Die SIP-Konfiguration des Imports bleibt zur Übernahme vorgemerkt.")
    return snapshot


def import_config(settings, stream):
    preferences, numbers, sip, admin = read_archive(stream)
    try:
        with ExitStack() as stack:
            for name in ("gate", "calls", "admin"):
                try:
                    stack.enter_context(lock(settings.state, name, blocking=False))
                except BlockingIOError as error:
                    raise Maintenance from error
            markers = (MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, ERROR_MAINTENANCE, "maintenance", "recovery.json")
            if any(os.path.lexists(settings.state / marker) for marker in markers):
                raise Maintenance
            return apply_configuration(settings, preferences, numbers, sip, admin)
    except (OSError, sqlite3.Error) as error:
        raise ConfigImportError("Die Konfiguration konnte nicht importiert werden. Prüfe die lokale Sicherung und den Status.") from error
