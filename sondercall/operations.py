import logging
import os
import sys
import tempfile
import time
from pathlib import Path

from .storage import ERROR_MAINTENANCE, UPDATE_MAINTENANCE, lock

LOG = logging.getLogger(__name__)
MESSAGES = {
    "monitor": ("Systemwarnung", "Bitte die Systemmeldungen in der Übersicht prüfen. Bei Verbindungsproblemen die Tests unter Status ausführen."),
    "update_start": ("Update gestartet", "Der Telefonkalender ist während des Updates im Wartungsmodus."),
    "update_success": ("Update abgeschlossen", "Das Update wurde installiert und der Dienst geprüft."),
    "update_deferred": ("Manuelles Update erforderlich", "Dieser Stand benötigt die Installation als root im Container. Der bisherige Stand bleibt aktiv."),
    "update_error": ("Update fehlgeschlagen", "Der Wartungsmodus bleibt aktiv. Bitte prüfe den Update-Status."),
    "calendar_error": ("Kalenderfehler", "Der Wartungsmodus wurde aktiviert. Bitte prüfe den Kalenderzugang im Status."),
    "smtp_error": ("Mailversand fehlgeschlagen", "Der Wartungsmodus wurde aktiviert. Bitte prüfe den SMTP-Zugang im Status."),
}


def record(state, event):
    if event not in MESSAGES:
        raise ValueError("Unbekanntes Betriebsereignis.")
    with lock(state, "operations"):
        if event == "update_start":
            try:
                (state / UPDATE_MAINTENANCE).touch(exist_ok=False)
            except FileExistsError:
                pass
        if event.endswith("_error"):
            try:
                (state / ERROR_MAINTENANCE).touch(exist_ok=False)
            except FileExistsError:
                if event != "update_error":
                    return
        try:
            # Atomic rename keeps the mail worker from picking up a partial entry.
            with tempfile.NamedTemporaryFile(dir=state, prefix=".operations-", delete=False) as pending:
                temporary = Path(pending.name)
                try:
                    os.fchmod(pending.fileno(), 0o660)
                    name = f"operation-{time.time_ns():020d}-{event}-{temporary.name.rsplit('-', 1)[-1]}.mail"
                    temporary.rename(state / name)
                finally:
                    temporary.unlink(missing_ok=True)
        finally:
            # A failed alert write must not leave a completed update marked as
            # in progress. For update_error, the persistent error gate is set first.
            if event in ("update_success", "update_deferred", "update_error"):
                (state / UPDATE_MAINTENANCE).unlink(missing_ok=True)


def report(state, event):
    try:
        record(state, event)
    except OSError:
        LOG.error("Betriebsereignis konnte nicht gespeichert werden: %s", event)


def main():
    record(Path(sys.argv[1]), sys.argv[2])


if __name__ == "__main__":
    main()
