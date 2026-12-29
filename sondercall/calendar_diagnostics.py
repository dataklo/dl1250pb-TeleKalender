import json
import os
import stat
import tempfile
import time
from pathlib import Path

DIAGNOSTIC = "calendar-failure.json"
REASONS = {
    "config": ("Nicht eingerichtet", "CalDAV-Adresse, Nextcloud-Benutzer und App-Passwort unter Einstellungen eintragen."),
    "authentication": ("Anmeldung abgelehnt", "Nextcloud-Benutzer und App-Passwort prüfen."),
    "permissions": ("Zugriff abgelehnt", "Die Freigabe für das Nextcloud-Konto prüfen. Buchungen erfordern Schreibrechte."),
    "not_found": ("Kalender nicht gefunden", "Die CalDAV-Adresse des konkreten Kalenders prüfen."),
    "redirect": ("Weiterleitung", "Die endgültige HTTPS-CalDAV-Adresse des Kalenders eintragen."),
    "timeout": ("Zeitüberschreitung", "Nextcloud und die Netzwerkverbindung vom Container aus prüfen."),
    "tls": ("TLS-Prüfung fehlgeschlagen", "Die Zertifikatskette von Nextcloud und den CA-Speicher im Container prüfen."),
    "network": ("Verbindung fehlgeschlagen", "Die Erreichbarkeit von Nextcloud und DNS aus dem Container prüfen."),
    "response": ("Unerwartete Kalenderantwort", "Die HTTPS-CalDAV-Adresse prüfen. Sie muss direkt auf einen Kalender zeigen."),
    "write": ("Speichern fehlgeschlagen", "Schreibrechte prüfen und im Kalender nachsehen, bevor du die Buchung wiederholst."),
    "readback": ("Buchung nicht bestätigt", "Im Kalender prüfen, ob der Termin schon vorhanden ist."),
    "unknown": ("Kalenderprüfung fehlgeschlagen", "Die Einstellungen und den Nextcloud-Dienst prüfen."),
}
STAGES = {
    "setup": "Kalenderzugang",
    "read": "Vorhandene Buchung prüfen",
    "query": "Kalendertermine lesen",
    "write": "Buchung speichern",
    "verify": "Buchung bestätigen",
    "notification": "Termin vor E-Mail-Versand prüfen",
}


def remember_failure(state, reason, stage):
    record = {
        "reason": reason if reason in REASONS else "response",
        "stage": stage if stage in STAGES else "setup",
        "at": int(time.time()),
    }
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=state, prefix=".calendar-failure-", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o640)
                json.dump(record, stream)
                stream.flush()
                temporary.replace(Path(state) / DIAGNOSTIC)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        pass


def last_failure(state):
    try:
        descriptor = os.open(Path(state) / DIAGNOSTIC, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            record = json.loads(stream.read(512))
        if (type(record["at"]) is not int or not 0 < record["at"] <= int(time.time()) + 60
                or record["reason"] not in REASONS or record["stage"] not in STAGES):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    headline, detail = REASONS[record["reason"]]
    return {
        "at": record["at"], "stage": STAGES[record["stage"]],
        "headline": headline, "detail": detail,
    }
