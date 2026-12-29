import smtplib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from icalendar import Calendar, Event

from sondercall.booking import BOOKING_PROPERTY, CalendarError
from sondercall.calendar_diagnostics import last_failure
from sondercall.notifications import process
from sondercall.settings import Settings
from sondercall.storage import ERROR_MAINTENANCE, db, migrate

START = 2_000_000_000
END = START + 3600
RECIPIENT = "operator@example.test"


class NotificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings(state=Path(folder.name), calendar_mail="", smtp_host="mail.example.test",
                                 smtp_from="sender@example.test")
        migrate(self.settings.db)

    def pending(self, uid, kind="reminder", recipient=RECIPIENT, due=START - 60):
        with db(self.settings.db) as connection:
            connection.execute(
                "INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due) VALUES(?,?,?,?,?,?,?)",
                (uid, kind, recipient, START, END, "DL1ABC", due),
            )

    def event(self, uid, *, owned=True, recurrence=False):
        calendar = Calendar()
        calendar.add("version", "2.0")
        event = Event()
        event.add("uid", uid)
        event.add("summary", "DL1ABC")
        event.add("dtstart", datetime.fromtimestamp(START, timezone.utc))
        event.add("dtend", datetime.fromtimestamp(END, timezone.utc))
        event.add("status", "CONFIRMED")
        if owned:
            event.add(BOOKING_PROPERTY, "1")
        if recurrence:
            event.add("rrule", {"freq": "daily"})
        calendar.add_component(event)
        return calendar.to_ical()

    def test_reminder_expiring_during_calendar_read_is_discarded(self):
        self.pending("expiring")
        self.pending("subsequent", kind="confirmation")
        now = START - 1

        def read(uid):
            nonlocal now
            now = START
            return self.event(uid)

        sender = Mock()
        store = Mock(read=read)
        with patch("sondercall.notifications.time.time", side_effect=lambda: now):
            process(self.settings, store_factory=lambda _: store, sender=sender)
        sender.assert_called_once()
        self.assertEqual(sender.call_args.args[2]["Subject"], "Reservierung bestätigt: DL1ABC")
        with db(self.settings.db) as connection:
            self.assertEqual(dict(connection.execute("SELECT uid,state FROM notifications")),
                             {"expiring": "discarded", "subsequent": "sent"})

    def test_notifications_do_not_confirm_unowned_or_recurring_events(self):
        self.pending("manual", kind="confirmation")
        self.pending("recurring", kind="confirmation")
        records = {"manual": self.event("manual", owned=False), "recurring": self.event("recurring", recurrence=True)}
        store = Mock(read=records.__getitem__)
        sender = Mock()
        process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=START - 1)
        sender.assert_not_called()
        with db(self.settings.db) as connection:
            self.assertEqual(dict(connection.execute("SELECT uid,state FROM notifications")),
                             {"manual": "discarded", "recurring": "discarded"})
        self.assertFalse((self.settings.state / ERROR_MAINTENANCE).exists())

    def test_only_transient_recipient_refusals_are_retried(self):
        permanent, transient = "permanent@example.test", "transient@example.test"
        self.pending("perm", kind="cancellation", recipient=permanent)
        self.pending("trans", kind="cancellation", recipient=transient)

        def refuse(_, recipient, message):
            status = 550 if recipient == permanent else 450
            raise smtplib.SMTPRecipientsRefused({recipient: (status, b"private fixture reply")})

        process(self.settings, sender=refuse, timestamp=START - 1)
        with db(self.settings.db) as connection:
            result = connection.execute("SELECT uid,state,due FROM notifications ORDER BY uid").fetchall()
            self.assertEqual([tuple(row) for row in result],
                             [("perm", "discarded", START - 60), ("trans", "pending", START + 299)])
            self.assertFalse(connection.execute("SELECT 1 FROM activity WHERE event LIKE '%private fixture reply%'").fetchone())
        self.assertFalse((self.settings.state / ERROR_MAINTENANCE).exists())

    def test_weekly_read_timeout_retries_without_maintenance(self):
        now = START - 7 * 86400
        self.pending("weekly", kind="reminder_week", due=now)
        store = Mock()
        store.read.side_effect = [TimeoutError(), self.event("weekly")]
        sender = Mock()
        for delta in (0, 299):
            process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=now + delta)
            sender.assert_not_called()
            self.assertFalse((self.settings.state / ERROR_MAINTENANCE).exists())
        process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=now + 300)
        sender.assert_called_once()

    def test_network_failure_is_logged_and_expired_reminder_is_not_sent(self):
        self.pending("network")
        store = Mock()
        store.read.side_effect = ConnectionError("private fixture reply")
        sender = Mock()
        process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=START - 60)
        self.assertFalse((self.settings.state / ERROR_MAINTENANCE).exists())
        failure = last_failure(self.settings.state)
        self.assertEqual(failure["stage"], "Termin vor E-Mail-Versand prüfen")
        self.assertEqual(failure["headline"], "Verbindung fehlgeschlagen")
        process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=START + 240)
        sender.assert_not_called()
        store.read.assert_called_once_with("network")
        with db(self.settings.db) as connection:
            self.assertEqual(connection.execute("SELECT state FROM notifications").fetchone()[0], "discarded")
            self.assertFalse(connection.execute("SELECT 1 FROM activity WHERE event LIKE '%private fixture reply%'").fetchone())

    def test_denied_calendar_read_still_blocks(self):
        self.pending("denied")
        store = Mock()
        store.read.side_effect = CalendarError("permissions")
        sender = Mock()
        process(self.settings, store_factory=lambda _: store, sender=sender, timestamp=START - 1)
        sender.assert_not_called()
        self.assertTrue((self.settings.state / ERROR_MAINTENANCE).exists())
