import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from email.message import EmailMessage

from .storage import Maintenance, admission, db, lock


class SMTPStartTLSError(smtplib.SMTPException):
    pass


def email_address(value):
    value = value.strip()
    if value and (len(value) > 254 or not re.fullmatch(
        r"[A-Za-z0-9_+%-]+(?:\.[A-Za-z0-9_+%-]+)*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value
    )):
        raise ValueError("Ungültige E-Mail-Adresse.")
    return value


def enqueue(settings, uid, number, title, start, end, now):
    with db(settings.db) as connection:
        row = connection.execute("SELECT email FROM numbers WHERE number=?", (number,)).fetchone()
        participant = row["email"] if row else ""
        confirmation = {address for address in (settings.calendar_mail, participant) if address}
        rows = [("confirmation", address, now) for address in sorted(confirmation)]
        if participant and start > now + 86400:
            rows.append(("reminder", participant, start - 86400))
        connection.executemany(
            """INSERT OR IGNORE INTO notifications(uid,kind,recipient,starts,ends,title,due)
               VALUES(?,?,?,?,?,?,?)""",
            [(uid, kind, address, start, end, title, due) for kind, address, due in rows],
        )


@contextmanager
def smtp_session(settings, *, timeout=15):
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        client = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout)
    with client:
        if settings.smtp_port != 465:
            try:
                client.starttls(context=context)
            except (smtplib.SMTPNotSupportedError, smtplib.SMTPResponseException):
                raise SMTPStartTLSError from None
        if settings.smtp_user:
            client.login(settings.smtp_user, settings.smtp_password)
        yield client


def send(settings, recipient, message):
    with smtp_session(settings) as client:
        client.send_message(message, from_addr=settings.smtp_from, to_addrs=[recipient])


def process(settings, *, store_factory=None, sender=send, timestamp=None):
    from datetime import datetime
    from .booking import LEGACY_BOOKING_MARKER, UTC, CalDAVStore, bounds, events

    if not settings.smtp_host or not settings.smtp_from:
        return
    now = int(time.time()) if timestamp is None else timestamp
    try:
        with admission(settings, "admin"), lock(settings.state, "mail", blocking=False):
            with db(settings.db) as connection:
                connection.execute("DELETE FROM notifications WHERE ends < ?", (now - 90 * 86400,))
                rows = connection.execute(
                    "SELECT * FROM notifications WHERE state='pending' AND due<=? ORDER BY due LIMIT 20", (now,)
                ).fetchall()
            for row in rows:
                try:
                    if row["ends"] <= now or (row["kind"] == "reminder" and row["starts"] <= now):
                        outcome = "discarded"
                    else:
                        if store_factory is None:
                            window = (datetime.fromtimestamp(row["starts"], UTC),
                                      datetime.fromtimestamp(row["ends"], UTC))
                            payload = CalDAVStore(settings).read(row["uid"], window=window)
                        else:
                            payload = store_factory(settings).read(row["uid"])
                        if payload is None:
                            postpone(settings, row, now)
                            continue
                        _, entries = events(payload)
                        if len(entries) != 1:
                            raise ValueError
                        event = entries[0]
                        start, end = bounds(event, settings.tz)
                        if (str(event.get("UID")) != row["uid"] or str(event.get("SUMMARY")) != row["title"]
                                or event.get("STATUS") != "CONFIRMED"
                                or (int(start.timestamp()), int(end.timestamp())) != (row["starts"], row["ends"])):
                            outcome = "discarded"
                        else:
                            message = EmailMessage()
                            reminder = row["kind"] == "reminder"
                            message["Subject"] = ("Erinnerung: " if reminder else "Reservierung bestätigt: ") + row["title"]
                            message["From"] = settings.smtp_from
                            message["To"] = row["recipient"]
                            body = [
                                row["title"],
                                "Beginn: " + datetime.fromtimestamp(row["starts"], UTC).astimezone(settings.tz).strftime("%d.%m.%Y %H:%M %Z"),
                                "Ende: " + datetime.fromtimestamp(row["ends"], UTC).astimezone(settings.tz).strftime("%d.%m.%Y %H:%M %Z"),
                            ]
                            description = str(event.get("DESCRIPTION", "")).splitlines()
                            if description[-1:] == [LEGACY_BOOKING_MARKER]:
                                description.pop()
                            body.extend(description)
                            if settings.calendar_web:
                                body.append(settings.calendar_web)
                            message.set_content("\n".join(body))
                            sender(settings, row["recipient"], message)
                            outcome = "sent"
                except Exception:
                    postpone(settings, row, now)
                    continue
                with db(settings.db) as connection:
                    connection.execute(
                        "UPDATE notifications SET state=? WHERE uid=? AND kind=? AND recipient=?",
                        (outcome, row["uid"], row["kind"], row["recipient"]),
                    )
    except (Maintenance, BlockingIOError):
        pass


def postpone(settings, row, now):
    with db(settings.db) as connection:
        connection.execute(
            "UPDATE notifications SET due=? WHERE uid=? AND kind=? AND recipient=?",
            (now + 300, row["uid"], row["kind"], row["recipient"]),
        )
