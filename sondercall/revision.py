import secrets
from datetime import datetime

from .booking import (
    UTC,
    CalDAVStore,
    events,
    localize,
    matches_telephone_event,
    overlaps,
    require_no_fault,
)
from .notifications import DAY, WEEK
from .operations import report
from .storage import Maintenance, db, lock


def revise(s, row, first, last):
    uid, call = row["uid"], row["call"]
    try:
        start, end = [localize(datetime.strptime(x, "%Y-%m-%dT%H:%M"), s.tz) for x in (first, last)]
    except ValueError:
        return False
    old = [datetime.fromtimestamp(row[key], UTC) for key in ("starts", "ends")]
    if start >= end or [start, end] == old:
        return False
    with lock(s.state, "booking"), lock(s.state, "mail"), db(s.db) as con:
        require_no_fault(s)
        if row != con.execute("SELECT * FROM telephone_bookings WHERE uid=?", (uid,)).fetchone():
            return False
        writing = False
        try:
            store = CalDAVStore(s)
            resource = store.read_for_cancellation(uid, *old)
            if not resource or row["delete_url"]:
                return False
            raw, url, etag = resource
            calendar, entries = events(raw)
            if len(entries) != 1 or not matches_telephone_event(entries[0], uid, call, *old, s.tz):
                return False
            for payload in store.query(start, end):
                _, others = events(payload)
                if len(others) == 1 and matches_telephone_event(others[0], uid, call, *old, s.tz):
                    continue
                if overlaps(payload, start, end, s.tz):
                    return False
            event = entries[0]
            for key in ("DTSTART", "DTEND", "DURATION", "DTSTAMP", "SEQUENCE"):
                event.pop(key, None)
            now = datetime.now(UTC)
            if min(start, old[0]) <= now:
                return False
            event.add("dtstart", start)
            event.add("dtend", end)
            event.add("dtstamp", now)
            store.require_same_origin(url)
            require_no_fault(s)
            writing = True
            response = store.client.put(
                url,
                calendar.to_ical().decode(),
                {"If-Match": etag, "Content-Type": "text/calendar; charset=utf-8"},
            )
            if response.status == 412:
                return False
            _, verified = events(store.read(uid))
            if len(verified) != 1 or not matches_telephone_event(verified[0], uid, call, start, end, s.tz):
                raise ValueError
            a, b, t = int(start.timestamp()), int(end.timestamp()), int(now.timestamp())
            con.execute("UPDATE reservations SET starts=?,ends=? WHERE uid=?", (a, b, uid))
            con.execute(
                "UPDATE telephone_bookings SET starts=?,ends=?,nonce=? WHERE uid=?",
                (a, b, secrets.token_hex(16), uid),
            )
            con.execute("DELETE FROM notifications WHERE uid=?", (uid,))
            notices = [("confirmation", addr, t) for addr in {s.calendar_mail, row["recipient"]} if addr]
            for kind, lead in (("reminder_week", WEEK), ("reminder", DAY)):
                if a - t > lead:
                    notices.append((kind, row["recipient"], a - lead))
            con.executemany(
                "INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due) VALUES(?,?,?,?,?,?,?)",
                [(uid, k, addr, a, b, call, due) for k, addr, due in notices],
            )
            con.commit()
            return True
        except Maintenance:
            raise
        except Exception:
            con.rollback()
            if writing:
                report(s.state, "calendar_error")
            return False
