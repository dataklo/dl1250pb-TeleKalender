import logging
import sqlite3
from datetime import datetime

from .storage import Maintenance, admission, db

LOG = logging.getLogger(__name__)


def write(settings, number):
    try:
        # Keep the log writable during maintenance with no release switch in progress.
        with admission(settings, "calls", allow_manual=True), db(settings.db) as connection:
            connection.execute("PRAGMA busy_timeout=250")
            connection.execute("""
                INSERT INTO call_log(number, call, access)
                SELECT incoming.number, coalesce(numbers.call, ''),
                    CASE WHEN incoming.number = '' THEN 'withheld'
                         WHEN numbers.active = 1 THEN 'allowed'
                         WHEN numbers.active = 0 THEN 'blocked'
                         ELSE 'unknown' END
                FROM (SELECT ? AS number) AS incoming
                LEFT JOIN numbers ON numbers.number = incoming.number
            """, (number,))
    except Maintenance:
        pass
    except (OSError, sqlite3.Error):
        LOG.warning("Der Anruf konnte nicht in der Anrufliste gespeichert werden.")


def recent(settings):
    with db(settings.db) as connection:
        rows = connection.execute("SELECT at,number,call,access FROM call_log ORDER BY id DESC LIMIT 50").fetchall()
    zone = settings.tz
    return [{**row, "at": datetime.fromtimestamp(row["at"], zone).strftime("%d.%m.%Y %H:%M:%S %Z")} for row in rows]
