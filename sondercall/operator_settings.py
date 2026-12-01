import ipaddress
import json
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .notifications import email_address
from .settings import callsign
from .storage import db

CONNECTION_FIELDS = (
    "calendar", "username", "password", "calendar_web", "calendar_public",
    "smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_from",
)
OPERATION_FIELDS = (
    "special", "zone", "country", "contact", "calendar_mail",
    "seconds", "attempts", "drain_seconds", "branch",
)
PASSWORD_FIELDS = {"password": "clear_calendar_password", "smtp_password": "clear_smtp_password"}

LABELS = {
    "calendar": "CalDAV-Adresse", "calendar_web": "Kalender-Link",
    "calendar_public": "Nextcloud-Freigabelink",
    "smtp_host": "SMTP-Server", "smtp_port": "SMTP-Port",
    "seconds": "Wartezeit", "attempts": "Versuche", "drain_seconds": "Update-Wartezeit",
}


def _url(value, label, schemes):
    if not value:
        return value
    try:
        parsed = urlsplit(value)
        valid = (not any(char.isspace() for char in value)
                 and parsed.scheme in schemes and parsed.hostname and parsed.username is None
                 and parsed.password is None and (parsed.port is None or parsed.port > 0))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{label} ist ungültig.")
    return value


def _integer(value, label, maximum=2_147_483_647):
    if not re.fullmatch(r"[0-9]{1,10}", value) or not 1 <= int(value) <= maximum:
        raise ValueError(f"{label} ist ungültig.")
    return int(value)


def _hostname(value):
    if not value:
        return value
    try:
        ipaddress.ip_address(value)
    except ValueError:
        labels = value.rstrip(".").split(".")
        if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                   for label in labels):
            raise ValueError("SMTP-Server ist ungültig.") from None
    return value


def _branch(value):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,127}", value)
            or ".." in value or value.endswith(".")
            or any(not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/"))):
        raise ValueError("Git-Branch ist ungültig.")
    return value


def parse_preferences(section, form):
    if section == "connections":
        fields = CONNECTION_FIELDS
    elif section == "operation":
        fields = OPERATION_FIELDS
    else:
        raise ValueError("Einstellungsbereich ist ungültig.")
    result = {}
    for field in fields:
        if field not in form and not (field in PASSWORD_FIELDS and form.get(PASSWORD_FIELDS[field])):
            continue
        value = form.get(field, "")
        if field in PASSWORD_FIELDS:
            if form.get(PASSWORD_FIELDS[field]):
                value = ""
            elif not value:
                continue
        else:
            value = value.strip()
        if len(value) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Ein Eingabefeld enthält ungültige Zeichen oder ist zu lang.")
        result[field] = validate_field(field, value)
    return result


def validate_field(field, value):
    if field == "calendar":
        value = _url(value, LABELS[field], {"https"})
        if value:
            parsed = urlsplit(value)
            if parsed.query or parsed.fragment:
                raise ValueError("CalDAV-Adresse darf keine Abfrage und kein Fragment enthalten.")
            if not parsed.path.strip("/"):
                raise ValueError("CalDAV-Adresse muss den Pfad zum Kalender enthalten.")
        return value
    if field == "calendar_web":
        return _url(value, LABELS[field], {"https", "http"})
    if field == "calendar_public":
        return _url(value, LABELS[field], {"https"})
    if field == "smtp_host":
        return _hostname(value)
    if field == "smtp_port":
        return _integer(value, LABELS[field], 65535)
    if field in ("seconds", "attempts", "drain_seconds"):
        return _integer(value, LABELS[field])
    if field in ("smtp_from", "contact", "calendar_mail"):
        return email_address(value)
    if field == "special":
        return callsign(value)
    if field == "zone":
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Zeitzone ist ungültig. Beispiel Europe/Berlin.") from None
    if field == "country" and not re.fullmatch(r"\+[1-9][0-9]{0,2}", value):
        raise ValueError("Landesvorwahl ist ungültig. Beispiel +49.")
    if field == "branch":
        return _branch(value)
    return value


def load_preferences(path):
    if not path.is_file():
        return {}
    fields = set(CONNECTION_FIELDS + OPERATION_FIELDS)
    with db(path) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_settings'"
        ).fetchone():
            return {}
        return {row["name"]: json.loads(row["value"])
                for row in connection.execute("SELECT name, value FROM operator_settings")
                if row["name"] in fields}


def store_preferences(path, values):
    with db(path) as connection:
        connection.executemany(
            "INSERT INTO operator_settings VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
            [(key, json.dumps(value, ensure_ascii=False)) for key, value in values.items()],
        )
