import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from datetime import datetime
from email.message import EmailMessage

from .operations import MESSAGES, report
from .storage import Maintenance, admission, db, lock

DAY = 24 * 60 * 60
WEEK = 7 * DAY
CANCELLATION_MAIL = "qso@dl1250pb.de"
SUBJECTS = {
    "confirmation": "Reservierung bestätigt",
    "reminder_week": "Erinnerung (7 Tage)",
    "reminder": "Erinnerung (24 Stunden)",
}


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
        if participant:
            for kind, lead in (("reminder_week", WEEK), ("reminder", DAY)):
                if start - now > lead:
                    rows.append((kind, participant, start - lead))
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


def send_operations(settings, sender):
    if not settings.calendar_mail:
        return
    try:
        with lock(settings.state, "operation-mail", blocking=False):
            for pending in sorted(settings.state.glob("operation-*.mail"))[:20]:
                fields = pending.stem.split("-")
                if len(fields) != 4 or fields[2] not in MESSAGES:
                    continue
                subject, body = MESSAGES[fields[2]]
                message = EmailMessage()
                message["Subject"] = f"{settings.special} Telefonkalender · {subject}"
                message["From"] = settings.smtp_from
                message["To"] = settings.calendar_mail
                message.set_content(body)
                try:
                    sender(settings, settings.calendar_mail, message)
                except Exception:
                    return  # Keep the message for the next timer run.
                pending.unlink(missing_ok=True)
    except BlockingIOError:
        pass


def notification_message(settings, row, description):
    subject = SUBJECTS[row["kind"]]
    message = EmailMessage()
    message["Subject"] = f'{subject}: {row["title"]}'
    message["From"] = settings.smtp_from
    message["To"] = row["recipient"]
    message["Reply-To"] = CANCELLATION_MAIL
    if row["kind"] == "confirmation":
        intro = f"deine Reservierung für das Sonderrufzeichen {settings.special} ist bestätigt."
    else:
        intro = f"hier ist die Erinnerung an deine Reservierung für das Sonderrufzeichen {settings.special}."
    date_format = "%d.%m.%Y %H:%M %Z"
    start = datetime.fromtimestamp(row["starts"], settings.tz).strftime(date_format)
    end = datetime.fromtimestamp(row["ends"], settings.tz).strftime(date_format)
    body = [f'Hallo {row["title"]},', "", intro, "", f"Beginn: {start}", f"Ende: {end}", *description]
    if settings.calendar_web:
        body.append(settings.calendar_web)
    body.extend(("", f"Falls du den Termin doch nicht wahrnehmen möchtest, sag bitte per E-Mail an "
                     f"{CANCELLATION_MAIL} ab, damit der Zeitraum wieder frei wird.", "",
                 "Viel Spaß bei der Aktivierung und 73", f"Das {settings.special}-Team"))
    message.set_content("\n".join(body))
    return message


def process(settings, *, store_factory=None, sender=send, timestamp=None):
    from .booking import LEGACY_BOOKING_MARKER, UTC, CalDAVStore, bounds, events

    if not settings.smtp_host or not settings.smtp_from:
        return
    send_operations(settings, sender)
    now = int(time.time()) if timestamp is None else timestamp
    try:
        with admission(settings, "admin"), lock(settings.state, "mail", blocking=False):
            with db(settings.db) as connection:
                connection.execute("DELETE FROM notifications WHERE ends < ?", (now - 90 * 86400,))
                rows = connection.execute(
                    "SELECT * FROM notifications WHERE state='pending' AND due<=? ORDER BY due LIMIT 20", (now,)
                ).fetchall()
            for row in rows:
                failure = "calendar_error"
                try:
                    expires = {"confirmation": row["ends"], "reminder_week": row["starts"] - DAY,
                               "reminder": row["starts"]}[row["kind"]]
                    if expires <= now:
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
                            description = str(event.get("DESCRIPTION", "")).splitlines()
                            if description[-1:] == [LEGACY_BOOKING_MARKER]:
                                description.pop()
                            failure = "smtp_error"
                            sender(settings, row["recipient"], notification_message(settings, row, description))
                            outcome = "sent"
                except smtplib.SMTPRecipientsRefused:
                    postpone(settings, row, now)
                    continue
                except Exception:
                    postpone(settings, row, now)
                    report(settings.state, failure)
                    return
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
