import logging
import sqlite3
from datetime import datetime

from .storage import db

LOG = logging.getLogger(__name__)


def write(settings, event):
    try:
        with db(settings.db) as connection:
            connection.execute("INSERT INTO activity(event) VALUES(?)", (event,))
    except sqlite3.Error:
        LOG.warning("Ein Ereignis konnte nicht im Betriebsprotokoll gespeichert werden.")


def recent(settings):
    with db(settings.db) as connection:
        rows = connection.execute("SELECT at,event FROM activity ORDER BY id DESC LIMIT 50").fetchall()
    zone = settings.tz
    return [(datetime.fromtimestamp(row["at"], zone).strftime("%d.%m.%Y %H:%M:%S %Z"), row["event"]) for row in rows]
