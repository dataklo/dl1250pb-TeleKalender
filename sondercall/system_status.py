import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from .booking import UTC, CalendarError, CalDAVStore, calendar_http_reason, calendar_reason
from .calendar_diagnostics import REASONS
from .notifications import smtp_session
from .storage import db

UNIT_LABELS = {
    "nginx.service": "Webzugang auf Port 80",
    "sondercall-web.service": "Webverwaltung",
    "sondercall-asterisk.service": "Asterisk",
    "sondercall-update.service": "Update-Dienst",
    "sondercall-mail.timer": "Mail-Zeitgeber",
}

UNIT_STATES = {
    "active": "Aktiv", "inactive": "Inaktiv", "failed": "Fehlgeschlagen",
    "activating": "Startet", "deactivating": "Stoppt", "reloading": "Lädt neu",
}

DAV = "{DAV:}"
CALDAV = "{urn:ietf:params:xml:ns:caldav}"
CALENDAR_PROPERTIES = """<d:propfind xmlns:d="DAV:">
<d:prop><d:resourcetype/><d:current-user-privilege-set/></d:prop>
</d:propfind>"""


def services():
    found = {}
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", "show", "--property=Id,LoadState,ActiveState", "--", *UNIT_LABELS],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [(label, "Unbekannt") for label in UNIT_LABELS.values()]
    for block in result.stdout.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("LoadState") == "not-found":
            found[fields.get("Id")] = "Nicht installiert"
        else:
            found[fields.get("Id")] = UNIT_STATES.get(fields.get("ActiveState"), "Unbekannt")
    return [(label, found.get(unit, "Unbekannt")) for unit, label in UNIT_LABELS.items()]


def mail_counts(settings):
    now = int(time.time())
    with db(settings.db) as connection:
        counts = connection.execute(
            """SELECT count(CASE WHEN state='pending' AND due<=? THEN 1 END),
                      count(CASE WHEN state='pending' AND due>? THEN 1 END),
                      count(CASE WHEN state='sent' THEN 1 END),
                      count(CASE WHEN state='discarded' THEN 1 END)
                 FROM notifications""",
            (now, now),
        ).fetchone()
    return zip(("Fällig", "Geplant", "Versandt", "Verworfen"), counts)


def configured(settings):
    return {"calendar": bool(settings.calendar and settings.username and settings.password),
            "smtp": bool(settings.smtp_host and settings.smtp_from)}


def check_calendar(settings):
    if not configured(settings)["calendar"]:
        return REASONS["config"]
    try:
        store = CalDAVStore(settings, timeout=4)
        response = store.client.request(store.url, "PROPFIND", CALENDAR_PROPERTIES, {"Depth": "0"})
        if response.status != 207 or response.tree is None or response.tree.tag != DAV + "multistatus":
            raise CalendarError(calendar_http_reason(response.status))
        entries = response.tree.findall(DAV + "response")
        if len(entries) != 1:
            raise CalendarError
        properties = [
            propstat.find(DAV + "prop") for propstat in entries[0].findall(DAV + "propstat")
            if propstat.findtext(DAV + "status", "").split()[1:2] == ["200"]
        ]
        if not any(prop is not None and prop.find(
            f"{DAV}resourcetype/{CALDAV}calendar"
        ) is not None for prop in properties):
            raise CalendarError
        privileges = {
            privilege.tag for prop in properties if prop is not None
            for item in prop.findall(f"{DAV}current-user-privilege-set/{DAV}privilege")
            for privilege in item
        }
        now = datetime.now(UTC)
        store.query(now, now + timedelta(hours=1))
        if (privileges.intersection((DAV + "write", DAV + "all"))
                or {DAV + "bind", DAV + "write-content"} <= privileges):
            return "Erreichbar", "Kalenderabfrage erfolgreich. Der Server meldet Schreibrechte."
        if privileges:
            return "Schreibrecht fehlt", "Die Kalenderfreigabe für das Dienstkonto prüfen."
        return "Erreichbar", "Kalenderabfrage erfolgreich. Der Server meldet keine auswertbaren Schreibrechte."
    except Exception as error:
        return REASONS[calendar_reason(error)]


def check_smtp(settings):
    if not configured(settings)["smtp"]:
        return "Nicht eingerichtet", "SMTP-Server und Absender lokal eintragen."
    try:
        with smtp_session(settings, timeout=4) as client:
            if client.noop()[0] != 250:
                raise OSError
    except Exception:
        return "Prüfung fehlgeschlagen", "Server, Port, TLS und Anmeldung prüfen."
    detail = "TLS-Verbindung und Anmeldung geprüft." if settings.smtp_user else "TLS-Verbindung geprüft."
    return "Erreichbar", detail


def connections(settings):
    with ThreadPoolExecutor(max_workers=2) as executor:
        calendar = executor.submit(check_calendar, settings)
        smtp = executor.submit(check_smtp, settings)
        return {"calendar": calendar.result(), "smtp": smtp.result()}
