import logging
import sqlite3

from .config_import import ConfigImportError, publish_pending_sip
from .notifications import process
from .settings import Settings
from .storage import Maintenance, admission, db


def main():
    settings = Settings.load()
    try:
        with admission(settings, "admin"):
            with db(settings.db) as con:
                con.execute("DELETE FROM call_log WHERE at < unixepoch() - 86400*(SELECT retention FROM security)")
            publish_pending_sip(settings)
    except Maintenance:
        pass
    except (ConfigImportError, OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("Die SIP-Konfiguration des Imports konnte noch nicht übernommen werden.")
    process(settings)
    try:
        from .monitor import monitor
        with admission(settings, "admin", allow_manual=True):
            monitor(settings)
    except Maintenance:
        pass
    except Exception:
        logging.getLogger(__name__).warning("Systemprüfung unvollständig.")


if __name__ == "__main__":
    main()
