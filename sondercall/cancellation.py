import hmac
from datetime import datetime, timezone

from .storage import permitted, Maintenance, active, db, lock

CODE_LENGTH = 6
CODE_BLOCK = 3
ATTEMPT_WINDOW = 15 * 60
MAX_ATTEMPTS = 5


def cancellation_code(settings, uid, nonce):
    digest = hmac.digest(settings.secret.encode(), f"cancellation:{uid}:{nonce}".encode(), "sha256")
    return f"{int.from_bytes(digest, 'big') % 10**CODE_LENGTH:0{CODE_LENGTH}d}"


def find_booking(settings, number, call, code, now):
    timestamp = int(now.timestamp())
    with lock(settings.state, "booking"), db(settings.db) as connection:
        connection.execute("DELETE FROM cancellation_attempts WHERE time <= ?", (timestamp - ATTEMPT_WINDOW,))
        if connection.execute("SELECT count(*) FROM cancellation_attempts WHERE number=?", (number,)).fetchone()[0] >= MAX_ATTEMPTS:
            return None
        bookings = connection.execute(
            "SELECT * FROM telephone_bookings WHERE number=? AND call=? AND starts>? AND cancelled=0",
            (number, call, timestamp),
        )
        matches = [row for row in bookings if hmac.compare_digest(cancellation_code(settings, row["uid"], row["nonce"]), code)]
        if len(matches) == 1:
            return matches[0]
        connection.execute("INSERT INTO cancellation_attempts VALUES(?,?)", (number, timestamp))
        return None


def cancel(settings, number, call, booking, *, now=None, store_factory=None, operator=False):
    from .booking import CalDAVStore, events, matches_telephone_event, require_no_fault

    now = now or (lambda: datetime.now(timezone.utc))
    store_factory = store_factory or CalDAVStore
    uid = booking["uid"]
    with lock(settings.state, "booking"), lock(settings.state, "mail"), db(settings.db) as connection:
        require_no_fault(settings)
        current = connection.execute("SELECT * FROM telephone_bookings WHERE uid=?", (uid,)).fetchone()
        if (current != booking or current["number"] != number or current["call"] != call
                or current["cancelled"] or current["starts"] <= now().timestamp() or (not operator and active(settings.db, number) != call)):
            return "unavailable"
        if not operator and not permitted(settings.db, call, "cancel", now().timestamp()):
            return "unavailable"
        start = datetime.fromtimestamp(current["starts"], timezone.utc)
        end = datetime.fromtimestamp(current["ends"], timezone.utc)
        try:
            store = store_factory(settings)
            resource = store.read_for_cancellation(uid, start, end)
            if resource is None and not (current["delete_url"] and current["delete_calendar"] == store.configured_url
                                         and store.absent(current["delete_url"])):
                return "unavailable"
            if resource is not None:
                payload, url, etag = resource
                calendar, entries = events(payload)
                if (len(entries) != 1 or any(component.name not in ("VEVENT", "VTIMEZONE")
                                            for component in calendar.subcomponents)
                        or not matches_telephone_event(entries[0], uid, call, start, end, settings.tz)
                        or start <= now()):
                    return "unavailable"
                require_no_fault(settings)
                # Keep evidence of the chosen resource if the process stops after DELETE.
                connection.execute("UPDATE telephone_bookings SET delete_calendar=?, delete_url=? WHERE uid=?",
                                   (store.configured_url, url, uid))
                connection.commit()
                require_no_fault(settings)
                if start <= now() or not store.delete_verified(url, etag):
                    connection.execute("UPDATE telephone_bookings SET delete_calendar='', delete_url='' WHERE uid=?", (uid,))
                    return "unavailable"
        except Maintenance:
            raise
        except Exception:
            return "technical"
        connection.execute("UPDATE telephone_bookings SET cancelled=1, delete_calendar='', delete_url='' WHERE uid=?", (uid,))
        connection.execute("UPDATE notifications SET state='discarded' WHERE uid=? AND state='pending'", (uid,))
        # A new booking of the same slot may reuse the calendar UID. Its earlier
        # cancellation emails belong to this specific booking generation.
        mail_uid = f"{uid}:{current['nonce']}"
        recipients = {address for address in (current["recipient"], settings.calendar_mail) if address}
        connection.executemany(
            """INSERT OR IGNORE INTO notifications(uid,kind,recipient,starts,ends,title,due)
               VALUES(?,'cancellation',?,?,?,?,?)""",
            [(mail_uid, recipient, current["starts"], current["ends"], call, int(now().timestamp()))
             for recipient in recipients],
        )
        return "cancelled"
