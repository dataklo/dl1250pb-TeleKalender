import logging
import sqlite3

from .config_import import ConfigImportError, publish_pending_sip
from .notifications import process
from .settings import Settings
from .storage import Maintenance, admission


def main():
    settings = Settings.load()
    try:
        with admission(settings, "admin"):
            publish_pending_sip(settings)
    except Maintenance:
        pass
    except (ConfigImportError, OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("Die SIP-Konfiguration des Imports konnte noch nicht übernommen werden.")
    process(settings)


if __name__ == "__main__":
    main()
