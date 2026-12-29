import re
import secrets
import smtplib
import ssl
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from email.message import EmailMessage

from .activity import write as log_activity
from .calendar_diagnostics import REASONS, remember_failure
from .cancellation import CODE_BLOCK, cancellation_code
from .operations import MESSAGES, report
from .storage import Maintenance, admission, db, lock

DAY = 24 * 60 * 60
WEEK = 7 * DAY
BATCH_SIZE = 20
RUN_BUDGET = 60
RETRY_DELAY = 300
CANCELLATION_MAIL = "qso@dl1250pb.de"
SUBJECTS = {
    "confirmation": "Reservierung bestätigt",
    "reminder_week": "Erinnerung (7 Tage)",
    "reminder": "Erinnerung (24 Stunden)",
    "cancellation": "Absage bestätigt",
    "code_update": "Dein Absagecode",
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
        previous = connection.execute("SELECT cancelled, delete_url FROM telephone_bookings WHERE uid=?", (uid,)).fetchone()
        if previous and (previous["cancelled"] or previous["delete_url"]):
            connection.execute("DELETE FROM notifications WHERE uid=?", (uid,))
            connection.execute("DELETE FROM telephone_bookings WHERE uid=?", (uid,))
        if participant:
            connection.execute(
                """INSERT OR IGNORE INTO telephone_bookings(uid,number,call,recipient,starts,ends,nonce)
                   VALUES(?,?,?,?,?,?,?)""",
                (uid, number, title, participant, start, end, secrets.token_hex(16)),
            )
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
    try:
        if settings.smtp_port != 465:
            try:
                client.starttls(context=context)
            except (smtplib.SMTPNotSupportedError, smtplib.SMTPResponseException):
                raise SMTPStartTLSError from None
        if settings.smtp_user:
            client.login(settings.smtp_user, settings.smtp_password)
        yield client
    finally:
        # A failed QUIT does not change delivery after DATA was accepted. It
        # must also preserve the original exception when a command failed.
        with suppress(OSError):
            if client.sock is not None:
                client.sock.settimeout(min(timeout, 2))
                client.quit()
        with suppress(OSError):
            client.close()


def send(settings, recipient, message):
    with smtp_session(settings) as client:
        client.send_message(message, from_addr=settings.smtp_from, to_addrs=[recipient])


def send_operations(settings, sender, deadline):
    if not settings.calendar_mail:
        return
    try:
        with lock(settings.state, "operation-mail", blocking=False):
            notices = []
            for pending in sorted(settings.state.glob("operation-*.mail")):
                fields = pending.stem.split("-")
                if len(fields) == 4 and fields[2] in MESSAGES and pending.is_file() and not pending.is_symlink():
                    notices.append((pending, fields[2]))
            for pending, event in notices[:BATCH_SIZE]:
                if time.monotonic() >= deadline:
                    return
                subject, body = MESSAGES[event]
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


def notification_message(settings, row, description, code=None):
    subject = SUBJECTS[row["kind"]]
    message = EmailMessage()
    message["Subject"] = f'{subject}: {row["title"]}'
    message["From"] = settings.smtp_from
    message["To"] = row["recipient"]
    message["Reply-To"] = CANCELLATION_MAIL
    if row["kind"] == "confirmation":
        intro = f"deine Reservierung für das Sonderrufzeichen {settings.special} ist bestätigt."
    elif row["kind"] == "cancellation":
        intro = f"deine Reservierung für das Sonderrufzeichen {settings.special} wurde abgesagt."
    elif row["kind"] == "code_update":
        intro = f"hier ist dein aktueller Absagecode für deine Reservierung von {settings.special}."
    else:
        intro = f"hier ist die Erinnerung an deine Reservierung für das Sonderrufzeichen {settings.special}."
    date_format = "%d.%m.%Y %H:%M %Z"
    start = datetime.fromtimestamp(row["starts"], settings.tz).strftime(date_format)
    end = datetime.fromtimestamp(row["ends"], settings.tz).strftime(date_format)
    body = [f'Hallo {row["title"]},', "", intro, "", f"Beginn: {start}", f"Ende: {end}", *description]
    if row["recipient"] == settings.calendar_mail and not code:
        body.extend(("", "Dies ist die Kopie an die Kalenderadresse."))
    if settings.calendar_web and settings.calendar_web != settings.calendar_public:
        body.extend(("", "Der Kalender auf der DL1250PB-Webseite wird alle 15 Minuten aktualisiert.",
                     settings.calendar_web))
    if settings.calendar_public:
        body.extend(("", "Im direkten Nextcloud-Kalender erscheinen Einträge nahezu in Echtzeit.",
                     settings.calendar_public))
    if row["kind"] == "cancellation":
        body.extend(("", "73", f"Das {settings.special}-Team"))
    else:
        body.extend(("", f"Nutze {settings.special} erst nach Eingang der Bestätigung und nur innerhalb des "
                         "in den Kalendern eingetragenen Zeitraums."))
        if code:
            body.extend(("", "Für eine telefonische Absage rufe von der Buchungsnummer an und drücke 8.",
                         f"Dein Absagecode lautet {code[:CODE_BLOCK]} {code[CODE_BLOCK:]}.",
                         "Gib am Telefon zuerst die ersten drei und nach der Ansage die letzten drei Ziffern ein."))
        reply_method = "alternativ per E-Mail" if code else "per E-Mail"
        body.extend(("", f"Falls du den Termin doch nicht wahrnehmen möchtest, sag bitte vor Beginn {reply_method} an "
                         f"{CANCELLATION_MAIL} ab, damit der Zeitraum wieder frei wird.", "",
                     "Viel Spaß bei der Aktivierung und 73", f"Das {settings.special}-Team"))
    message.set_content("\n".join(body))
    return message


def delivery_payload(settings, row, clock, store_factory):
    from .booking import LEGACY_BOOKING_MARKER, UTC, CalDAVStore, calendar_reason, events, matches_telephone_event

    expires = {"confirmation": row["ends"], "reminder_week": row["starts"] - DAY,
               "reminder": row["starts"], "code_update": row["starts"],
               "cancellation": row["ends"] + 90 * DAY}[row["kind"]]
    if expires <= clock():
        return "discarded", None
    if row["kind"] == "cancellation":
        # This notice is queued after a verified delete. A new booking of the
        # same slot may exist when the notice is eventually sent.
        return "pending", notification_message(settings, row, [])
    start = datetime.fromtimestamp(row["starts"], UTC)
    end = datetime.fromtimestamp(row["ends"], UTC)
    try:
        if store_factory is None:
            payload = CalDAVStore(settings).read(row["uid"], window=(start, end))
        else:
            payload = store_factory(settings).read(row["uid"])
    except Exception as error:
        reason = calendar_reason(error)
        remember_failure(settings.state, reason, "notification")
        if reason not in ("timeout", "network"):
            raise
        log_activity(settings, f"Kalenderprüfung für {SUBJECTS[row['kind']]} · {REASONS[reason][0]} · "
                               f"erneuter Versuch in {RETRY_DELAY // 60} Minuten")
        return "pending", None
    now = clock()
    if expires <= now:
        return "discarded", None
    if payload is None:
        return "pending", None
    _, entries = events(payload)
    if len(entries) != 1 or not matches_telephone_event(entries[0], row["uid"], row["title"], start, end, settings.tz):
        return "discarded", None
    description = str(entries[0].get("DESCRIPTION", "")).splitlines()
    if description[-1:] == [LEGACY_BOOKING_MARKER]:
        description.pop()
    code = cancellation_code(settings, row["uid"], row["nonce"]) if row["starts"] > now and row["nonce"] else None
    if row["kind"] == "code_update" and not code:
        return "discarded", None
    return "pending", notification_message(settings, row, description, code)


def finish_delivery(settings, row, state, now):
    due = now + RETRY_DELAY if state == "pending" else row["due"]
    with db(settings.db) as connection:
        connection.execute(
            """UPDATE notifications SET state=?, due=?
               WHERE rowid=? AND uid=? AND kind=? AND recipient=? AND state='pending' AND due=?
               AND (SELECT b.nonce FROM telephone_bookings b WHERE b.uid=notifications.uid
                    AND b.recipient=notifications.recipient AND b.cancelled=0) IS ?""",
            (state, due, row["delivery_id"], row["uid"], row["kind"], row["recipient"], row["due"], row["nonce"]),
        )


def deliver(settings, row, clock, store_factory, sender):
    failure = "calendar_error"
    try:
        outcome, message = delivery_payload(settings, row, clock, store_factory)
        if message is not None:
            failure = "smtp_error"
            sender(settings, row["recipient"], message)
            outcome = "sent"
    except smtplib.SMTPRecipientsRefused as refusal:
        status = refusal.recipients.get(row["recipient"], (0, b""))[0]
        outcome = "discarded" if 500 <= status < 600 else "pending"
        log_activity(settings, "E-Mail dauerhaft abgelehnt" if outcome == "discarded" else "E-Mail vorübergehend abgelehnt")
    except Exception:
        finish_delivery(settings, row, "pending", clock())
        report(settings.state, failure)
        log_activity(settings, "Mailversand fehlgeschlagen" if failure == "smtp_error" else "Kalenderprüfung für E-Mail fehlgeschlagen")
        return False
    finish_delivery(settings, row, outcome, clock())
    if outcome == "sent":
        log_activity(settings, f"E-Mail versandt · {SUBJECTS[row['kind']]}")
    return True


def process(settings, *, store_factory=None, sender=send, timestamp=None):
    if not settings.smtp_host or not settings.smtp_from:
        return
    deadline = time.monotonic() + RUN_BUDGET
    send_operations(settings, sender, deadline)

    def clock():
        return int(time.time()) if timestamp is None else timestamp

    try:
        for index in range(BATCH_SIZE):
            if time.monotonic() >= deadline:
                return
            # Release admission and the mail lock between messages so a
            # cancellation or maintenance transition need not wait for a batch.
            with admission(settings, "admin"), lock(settings.state, "mail", blocking=False):
                now = clock()
                with db(settings.db) as connection:
                    if not index:
                        connection.execute("DELETE FROM notifications WHERE ends < ?", (now - 90 * DAY,))
                        connection.execute("DELETE FROM telephone_bookings WHERE ends <= ?", (now,))
                    row = connection.execute(
                        """SELECT n.rowid AS delivery_id, n.*, b.nonce FROM notifications n LEFT JOIN telephone_bookings b
                           ON b.uid=n.uid AND b.recipient=n.recipient AND b.cancelled=0
                           WHERE n.state='pending' AND n.due<=?
                           ORDER BY n.due, n.kind!='cancellation', n.rowid LIMIT 1""", (now,)
                    ).fetchone()
                if not row or not deliver(settings, row, clock, store_factory, sender):
                    return
    except (Maintenance, BlockingIOError):
        pass
