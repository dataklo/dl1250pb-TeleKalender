"""Collect a nonsecret summary from the local Asterisk CLI."""

import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

SNAPSHOT = Path("/var/lib/sondercall-sip/status.json")
MAX_AGE = 75
SNAPSHOT_LIMIT = 1024
REGISTRATION = re.compile(
    r"\s{2,}(Registered|Unregistered|Rejected)\s+(?:\(exp\. \d+s(?: ago)?\)|0)$"
)
STATUSES = {
    "registered": ("Registriert", "Asterisk meldet alle SIP-Registrierungen als aktiv."),
    "partial": ("Teilweise registriert", "Asterisk meldet nur einen Teil der SIP-Registrierungen als aktiv."),
    "rejected": ("Abgelehnt", "Der SIP-Anbieter hat mindestens einen Registrierungsversuch abgelehnt."),
    "unregistered": ("Nicht registriert", "Asterisk meldet keine aktive SIP-Registrierung."),
    "unconfigured": ("Nicht eingerichtet", "In Asterisk ist keine ausgehende SIP-Registrierung eingerichtet."),
    "unavailable": ("Nicht erreichbar", "Der Registrierungsstatus konnte nicht von Asterisk gelesen werden."),
}
UNKNOWN = ("Unbekannt", "Der Dienst hat noch keinen aktuellen SIP-Status bereitgestellt.")


def parse_registration(output):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if lines == ["No objects found."]:
        return "unconfigured"
    if len(lines) < 4 or not lines[0].startswith("<Registration/ServerURI"):
        return "unavailable"
    if set(lines[1]) != {"="}:
        return "unavailable"
    count = re.fullmatch(r"Objects found: (\d+)", lines[-1])
    if not count or int(count[1]) != len(lines) - 3:
        return "unavailable"
    rows = [REGISTRATION.search(line) for line in lines[2:-1]]
    if not all(rows):
        return "unavailable"
    statuses = {row[1] for row in rows}
    if statuses == {"Registered"}:
        return "registered"
    if "Registered" in statuses:
        return "partial"
    if "Rejected" in statuses:
        return "rejected"
    return "unregistered"


def collect(path=SNAPSHOT):
    try:
        result = subprocess.run(
            ["/usr/sbin/asterisk", "-C", "/etc/asterisk/asterisk.conf", "-rx", "pjsip show registrations"],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            timeout=3,
        )
        status = parse_registration(result.stdout)
    except (OSError, subprocess.SubprocessError):
        status = "unavailable"

    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump({"status": status, "checked_at": time.time()}, stream)
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_status(path=SNAPSHOT):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > SNAPSHOT_LIMIT:
                return UNKNOWN
            data = stream.read(SNAPSHOT_LIMIT + 1)
            if len(data) > SNAPSHOT_LIMIT:
                return UNKNOWN
        snapshot = json.loads(data)
        checked_at = snapshot["checked_at"]
        if type(checked_at) not in (int, float):
            return UNKNOWN
        now = time.time()
        if not now - MAX_AGE <= checked_at <= now + 10:
            return UNKNOWN
        return STATUSES[snapshot["status"]]
    except (KeyError, OSError, RecursionError, TypeError, ValueError):
        return UNKNOWN


if __name__ == "__main__":
    collect()
