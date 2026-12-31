import io
import multiprocessing
import re
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from icalendar import Calendar, Event
from lxml import etree

from sondercall.agi import AGI, BOOKING_BUSY, DENIED, MAINTENANCE, Hangup, conversation
from sondercall.booking import CalDAVStore, CalendarError, book, events, overlaps, parse_date, parse_time
from sondercall.notifications import enqueue, process
from sondercall.settings import Settings
from sondercall.storage import active, db, lock, migrate, normalize

UTC = timezone.utc
NOW = datetime(2028, 12, 1, tzinfo=UTC)
START = NOW + timedelta(days=3, hours=13)
END = START + timedelta(hours=2)
NUMBERS = ("+12025550110", "+12025550111")


class MemoryCalendar:
    def __init__(self):
        self.entries = {}
        self.fail = ""
        self.writes = 0

    def read(self, uid):
        if self.fail == "offline":
            raise OSError
        return self.entries.get(uid)

    def query(self, *_):
        if self.fail == "malformed":
            return [b"not a calendar"]
        return list(self.entries.values())

    def create(self, uid, payload):
        self.writes += 1
        if self.fail == "no-write":
            raise TimeoutError
        if uid in self.entries:
            raise RuntimeError
        self.entries[uid] = payload
        if self.fail == "write-timeout":
            raise TimeoutError


class FileCalendar:
    def __init__(self, state):
        self.state = state

    def read(self, uid):
        file = self.state / (uid + ".ics")
        return file.read_bytes() if file.exists() else None

    def query(self, *_):
        return [path.read_bytes() for path in self.state.glob("*.ics")]

    def create(self, uid, payload):
        with (self.state / (uid + ".ics")).open("xb") as stream:
            stream.write(payload)


def parallel_booking(settings, number, call, gate, result):
    gate.wait(timeout=10)
    result.put(book(settings, number, call, START, END,
                    lambda s: FileCalendar(s.state), now=lambda: NOW))


def payload(start, end=None, **fields):
    calendar = Calendar()
    calendar.add("version", "2.0")
    calendar.add("prodid", "-//TEST//TEST//DE")
    item = Event()
    item.add("uid", "test-fixture")
    item.add("dtstart", start)
    if end is not None:
        item.add("dtend", end)
    for name, value in fields.items():
        item.add(name, value)
    calendar.add_component(item)
    return calendar.to_ical()


class Phone:
    def __init__(self, inputs):
        self.inputs = iter(inputs)
        self.spoken = []
        self.hung_up = False

    def say(self, message):
        if self.hung_up:
            raise Hangup
        self.spoken.append(message)

    def digits(self, prompt, size):
        self.spoken.append(prompt)
        value = next(self.inputs)
        if value is None:
            self.hung_up = True
            raise Hangup
        return value


class CoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings(state=Path(folder.name), country="+1")
        migrate(self.settings.db)
        with db(self.settings.db) as connection:
            connection.executemany("INSERT INTO numbers(number,call,active,note,email) VALUES(?,?,1,'',?)",
                                   [(NUMBERS[0], "DL1ABC", "first@example.test"), (NUMBERS[1], "DL2DEF", "")])
        self.store = MemoryCalendar()

    def reserve(self, start=START, end=END, **details):
        return book(self.settings, NUMBERS[0], "DL1ABC", start, end,
                    lambda _: self.store, now=lambda: NOW, **details)

    def test_quick_booking_help_and_correct_time(self):
        for key, offset in (("1", 0), ("2", 1)):
            phone = Phone(["*", key, "1400", "1600", "80", "1", "#", "4", "1430", "1"])
            reserve = Mock(return_value="success")
            conversation(phone, self.settings, NUMBERS[0], reserve=reserve, now=lambda: NOW)
            day = NOW + timedelta(days=offset)
            reserve.assert_called_once_with(self.settings, NUMBERS[0], "DL1ABC",
                                            day + timedelta(hours=13, minutes=30),
                                            day + timedelta(hours=15), details=("80m, ssb",))
            self.assertTrue(any(line.startswith("Hilfe.") for line in phone.spoken))

    def test_alternative_requires_fresh_confirmation(self):
        self.assertEqual(self.reserve(), "success")
        with patch("sondercall.booking.CalDAVStore", return_value=self.store):
            for decision in ("0", "1"):
                phone = Phone(["9", "041228", "1500", "041228", "1700", "#", "#", "1", decision])
                reserve = Mock(side_effect=["collision", "success"])
                conversation(phone, self.settings, NUMBERS[0], reserve=reserve, now=lambda: NOW)
                self.assertEqual(reserve.call_count, 1 + int(decision))
                self.assertTrue(any("stattdessen" in line for line in phone.spoken))
                if decision == "1":
                    self.assertEqual(reserve.call_args.args[-2:], (END, END + timedelta(hours=2)))

    def test_numbers(self):
        number = "+4930123456"
        for variant in ("+49 (30) 123456", "0049-30-123456", "030/123 456"):
            self.assertEqual(normalize(variant, "+49"), number)
        for bad in ("", "anonymous", "+49;30123456", "12345", "+0123456789"):
            with self.assertRaises(ValueError):
                normalize(bad, "+49")
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET call='DL1ABC' WHERE number=?", (NUMBERS[1],))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO numbers(number,call,active,note) VALUES(?, 'DL8ABC',1,'')", (NUMBERS[0],))
        self.assertEqual(active(self.settings.db, NUMBERS[1]), "DL1ABC")
        self.assertIsNone(active(self.settings.db, "+12025550119"))

    def test_dates_dst_and_order(self):
        berlin = self.settings.tz
        self.assertEqual(parse_date("031226"), date(2026, 12, 3))
        for bad in ("310426", "290227", "1226"):
            with self.assertRaises(ValueError):
                parse_date(bad)
        for day, clock in [(date(2028, 3, 26), "0230"), (date(2028, 10, 29), "0230"),
                           (date(2028, 1, 1), "2400"), (date(2028, 1, 1), "1260")]:
            with self.assertRaises(ValueError):
                parse_time(day, clock, berlin)
        self.assertEqual(parse_time(date(2028, 6, 2), "1400", berlin).hour, 12)
        self.assertEqual(parse_time(date(2028, 12, 2), "1400", berlin).hour, 13)
        self.assertEqual(self.reserve(START, START), "invalid")
        self.assertEqual(self.reserve(START, START - timedelta(hours=1)), "invalid")
        self.assertEqual(self.reserve(NOW - timedelta(seconds=1)), "invalid")
        self.assertEqual(self.reserve(datetime(2028, 12, 31, tzinfo=UTC),
                                      datetime(2029, 1, 2, tzinfo=UTC)), "success")

    def test_conflicts(self):
        hour = timedelta(hours=1)
        self.store.entries["existing"] = payload(START, END, transp="TRANSPARENT")
        for low, high in ((START-hour, START+hour), (START+hour, END+hour), (START, END),
                          (START-hour, END+hour), (START + hour/2, END-hour/2)):
            self.assertEqual(self.reserve(low, high), "collision")
        self.assertEqual(self.reserve(END, END + hour), "success")

    def test_recurrence_exceptions_and_all_day_calendar(self):
        hour = timedelta(hours=1)
        calendar = Calendar.from_ical(payload(START, END, rrule={"freq": "daily", "count": 3}))
        master = calendar.walk("VEVENT")[0]
        master.add("exdate", START + timedelta(days=1))
        moved = Event()
        third = START + timedelta(days=2)
        for key, value in {"uid": "test-fixture", "recurrence-id": third, "dtstart": third + 3*hour,
                           "dtend": third + 4*hour, "status": "CONFIRMED"}.items():
            moved.add(key, value)
        calendar.add_component(moved)
        self.assertTrue(overlaps(calendar.to_ical(), START, END, self.settings.tz))
        self.assertFalse(overlaps(calendar.to_ical(), START+timedelta(days=1), END+timedelta(days=1), self.settings.tz))
        self.assertFalse(overlaps(calendar.to_ical(), third, third+hour, self.settings.tz))
        self.assertTrue(overlaps(calendar.to_ical(), third+3*hour, third+4*hour, self.settings.tz))
        last = START + timedelta(days=4)
        master["RRULE"]["COUNT"] = [5]
        cancellation = Event()
        cancellation.add("uid", "test-fixture")
        cancellation.add("recurrence-id", last)
        cancellation.add("status", "CANCELLED")
        calendar.add_component(cancellation)
        self.assertFalse(overlaps(calendar.to_ical(), last, last+hour, self.settings.tz))
        self.assertTrue(overlaps(payload(START.date()), START, END, self.settings.tz))
        self.assertFalse(overlaps(payload(START), START-hour, END, self.settings.tz))
        self.assertTrue(overlaps(payload(START, duration=hour), START, END, self.settings.tz))
        self.assertFalse(overlaps(payload(START, END, status="CANCELLED"), START, END, self.settings.tz))

    def test_calendar_failure_idempotency_and_payload(self):
        for failure in ("offline", "malformed", "no-write"):
            self.store.fail = failure
            self.assertEqual(self.reserve(), "technical")
            self.assertFalse(self.store.entries)
        self.store.fail = "write-timeout"
        self.assertEqual(self.reserve(details=("10m, ssb", "10m, ft8", "70cm, ssb", "80m", "digi")), "success")
        self.assertEqual(self.reserve(details=("QO100, SAT",)), "success")
        self.assertEqual(self.store.writes, 2)
        _, entries = events(next(iter(self.store.entries.values())))
        self.assertEqual(str(entries[0]["SUMMARY"]), "DL1ABC")
        self.assertEqual(str(entries[0]["DESCRIPTION"]), "10m SSB\n10m FT8\n70cm SSB\n80m\nDIGI")
        self.assertNotIn(NUMBERS[0], str(entries[0]))
        uid = next(iter(self.store.entries))
        legacy = Calendar.from_ical(self.store.entries[uid])
        legacy_event = legacy.walk("VEVENT")[0]
        del legacy_event["X-DL1250PB-BOOKING"]
        del legacy_event["DESCRIPTION"]
        legacy_event.add("DESCRIPTION", "80m, ssb / 10m, digi\nTelefonische Reservierung")
        self.store.entries[uid] = legacy.to_ical()
        self.assertEqual(self.reserve(), "success")
        self.store.entries[uid] = payload(START, END)
        self.assertEqual(self.reserve(), "technical")
        self.assertEqual(self.store.writes, 2)

    def test_parallel(self):
        ctx = multiprocessing.get_context("spawn")
        gate = ctx.Barrier(2)
        result = ctx.Queue()
        children = [ctx.Process(target=parallel_booking, args=(self.settings, number, call, gate, result))
                    for number, call in zip(NUMBERS, ("DL1ABC", "DL2DEF"))]
        for process_item in children:
            process_item.start()
        try:
            self.assertEqual(sorted(result.get(timeout=15) for _ in children), ["collision", "success"])
            self.assertEqual(len(list(self.settings.state.glob("*.ics"))), 1)
        finally:
            for process_item in children:
                if process_item.is_alive():
                    process_item.join(3)
                if process_item.is_alive():
                    process_item.terminate()
                    process_item.join()
                self.assertEqual(process_item.exitcode, 0)

    def test_hangup_restart_choices_and_whitelist_changes(self):
        times = ["", "310228", "041228", "1660", "1400", "051228", "1600"]
        options = ["80", "1", "1", "99", "7", "1", "10", "6", "1", "20", "4", "1", "40", "5", "1",
                   "02", "2", "1", "07", "3", "#"]
        good = ["041228", "1400", "051228", "1600", "#", "#"]
        received = Mock(return_value="success")
        for end in ("0", None):
            phone = Phone(["9"] + good + [end])
            try:
                conversation(phone, self.settings, NUMBERS[0], reserve=received, now=lambda: NOW)
            except Hangup:
                if end is not None:
                    raise
        old = Phone(["", "", ""])
        with self.assertRaises(Hangup):
            conversation(old, self.settings, NUMBERS[0], reserve=received, now=lambda: NOW)
        start = Phone(["0"])
        conversation(start, self.settings, NUMBERS[0], reserve=received, now=lambda: NOW)
        self.assertIn("neun", start.spoken[0])
        self.assertIn("Q S O", start.spoken[0])
        self.assertIn("Bestätigung per E-Mail eingetroffen", start.spoken[0])
        received.assert_not_called()
        phone = Phone(["9"] + good + ["2"] + times + options + ["1"])
        conversation(phone, self.settings, NUMBERS[0], reserve=received, now=lambda: NOW)
        received.assert_called_once()
        self.assertEqual(received.call_args.kwargs["details"],
                         ("80m, ssb", "QO100, SAT", "10m, digi", "20m, ft8", "40m, ft4", "2m, cw", "70cm, fm"))
        self.assertTrue(any("das Band eintragen? Gib zwei Ziffern ein" in line for line in phone.spoken))
        self.assertTrue(any("die Betriebsart eintragen? Gib eine Ziffer ein" in line for line in phone.spoken))
        self.assertIn("Bitte gib die Startzeit vierstellig in Ortszeit ein.", phone.spoken)
        self.assertIn("Bitte gib die Endzeit vierstellig in Ortszeit ein.", phone.spoken)
        self.assertTrue(any("Sonstige digitale Betriebsarten" in line for line in phone.spoken))
        self.assertTrue(any("abgelaufen" in line for line in phone.spoken))
        self.assertTrue(any("Uhrzeit gibt es nicht" in line for line in phone.spoken))
        phone = Phone(["9"] + good + ["1"])

        def write_and_hangup(*args, **kwargs):
            phone.hung_up = True
            return book(*args, **kwargs, store_factory=lambda _: self.store, now=lambda: NOW)

        with self.assertRaises(Hangup):
            conversation(phone, self.settings, NUMBERS[0], reserve=write_and_hangup, now=lambda: NOW)
        self.assertEqual(len(self.store.entries), 1)
        _, booked = events(next(iter(self.store.entries.values())))
        self.assertNotIn("DESCRIPTION", booked[0])
        for command in ("UPDATE numbers SET call='DL8BBB'", "UPDATE numbers SET active=0"):
            def changed(*args, **kwargs):
                with db(self.settings.db) as connection:
                    connection.execute(command)
                return book(*args, **kwargs, store_factory=lambda _: self.store, now=lambda: NOW)
            phone = Phone(["9"] + good + ["1"])
            conversation(phone, self.settings, NUMBERS[0], reserve=changed, now=lambda: NOW)
            self.assertEqual(phone.spoken[-1], DENIED)
        phone = Phone([])
        conversation(phone, self.settings, "anonymous", reserve=received, now=lambda: NOW)
        self.assertEqual(phone.spoken, [DENIED])

    def test_calendar_error_activates_maintenance_for_the_next_caller(self):
        phone = Phone(["9", "041228", "1400", "051228", "1600", "#", "#", "1"])
        reserve = Mock(return_value="technical")
        conversation(phone, self.settings, NUMBERS[0], reserve=reserve, now=lambda: NOW)
        reserve.assert_called_once()
        self.assertEqual(len(list(self.settings.state.glob("operation-*-calendar_error-*.mail"))), 1)
        blocked = Phone([])
        conversation(blocked, self.settings, NUMBERS[0], now=lambda: NOW)
        self.assertEqual(blocked.spoken, [MAINTENANCE])

    def test_another_call_cannot_start_a_booking_while_one_is_in_progress(self):
        blocked = Phone(["9"])
        reserve = Mock(return_value="success")
        with lock(self.settings.state, "booking-session"):
            conversation(blocked, self.settings, NUMBERS[0], reserve=reserve, now=lambda: NOW)
        self.assertEqual(blocked.spoken[-1], BOOKING_BUSY)
        reserve.assert_not_called()
        next_phone = Phone(["9", "041228", "1400", "051228", "1600", "#", "#", "1"])
        conversation(next_phone, self.settings, NUMBERS[0], reserve=reserve, now=lambda: NOW)
        reserve.assert_called_once()

    def test_agi_protocol_distinguishes_hash_and_timeout(self):
        source = io.StringIO("agi_callerid: +12025550110\n\n200 result=\n200 result= (timeout)\n"
                             "200 result=8 (timeout)\n200 result=80\n200 result=-1\n")
        phone = AGI(self.settings, source, io.StringIO())
        self.assertEqual(phone.env["agi_callerid"], NUMBERS[0])
        self.assertEqual([phone.command("GET DATA x 1000 2") for _ in range(4)], ["#", "", "", "80"])
        with self.assertRaises(Hangup):
            phone.command("GET DATA x 1000 2")

    def test_report_status_and_conditional_create(self):
        self.settings.calendar = "https://example.test/remote.php/dav/calendars/u/c/"
        client = CalDAVStore(self.settings)
        client.client = Mock()
        dav = "{DAV:}"
        root = etree.Element(dav + "multistatus")
        entry = etree.SubElement(root, dav + "response")
        etree.SubElement(entry, dav + "href").text = "/event"
        propstat = etree.SubElement(entry, dav + "propstat")
        status = etree.SubElement(propstat, dav + "status")
        status.text = "HTTP/1.1 200 OK"
        data = etree.SubElement(etree.SubElement(propstat, dav + "prop"),
                                "{urn:ietf:params:xml:ns:caldav}calendar-data")
        data.text = payload(START, END).decode()
        client.client.report.return_value = SimpleNamespace(status=207, tree=root)
        self.assertEqual(client.query(START, END), [data.text])
        self.assertIn("time-range", client.client.report.call_args.args[1])
        status.text = "HTTP/1.1 403 Forbidden"
        with self.assertRaises(CalendarError):
            client.query(START, END)
        client.client.put.return_value = SimpleNamespace(status=201)
        client.create("unique", b"calendar")
        self.assertEqual(client.client.put.call_args.args[2],
                         {"If-None-Match": "*", "Content-Type": "text/calendar; charset=utf-8"})

    def test_confirmations_reminder_and_no_phantom_mail(self):
        self.settings.smtp_host = "mail.example.test"
        self.settings.smtp_from = "sender@example.test"
        sender = Mock()
        self.store.fail = "no-write"
        self.assertEqual(self.reserve(), "technical")
        run = lambda stamp: process(self.settings, store_factory=lambda _: self.store,
                                    sender=sender, timestamp=int(stamp.timestamp()))
        run(NOW)
        sender.assert_not_called()
        self.store.fail = "write-timeout"
        self.assertEqual(self.reserve(details=("QO100, SAT",)), "success")
        uid, serialized = next(iter(self.store.entries.items()))
        legacy = Calendar.from_ical(serialized)
        legacy_event = legacy.walk("VEVENT")[0]
        del legacy_event["X-DL1250PB-BOOKING"]
        del legacy_event["DESCRIPTION"]
        legacy_event.add("DESCRIPTION", "QO100, SAT\nTelefonische Reservierung")
        self.store.entries[uid] = legacy.to_ical()
        run(NOW + timedelta(minutes=5))
        self.assertEqual({item.args[1] for item in sender.call_args_list},
                         {"first@example.test", "kalender-eintrag@dl1250pb.de"})
        self.assertIn("QO100, SAT", sender.call_args.args[2].get_content())
        self.assertNotIn("Telefonische Reservierung", sender.call_args.args[2].get_content())
        run(START - timedelta(hours=24, seconds=1))
        self.assertEqual(sender.call_count, 2)
        run(START - timedelta(hours=24))
        run(START - timedelta(hours=23))
        self.assertEqual(sender.call_count, 3)
        self.assertIn("Erinnerung", sender.call_args.args[2]["Subject"])
        self.assertNotIn("Telefonische Reservierung", sender.call_args.args[2].get_content())
        self.assertEqual(sender.call_args.args[1], "first@example.test")

    def test_week_and_day_reminders_and_cancellation_text(self):
        self.settings.smtp_host = "mail.example.test"
        self.settings.smtp_from = "sender@example.test"
        self.settings.calendar_web = "https://example.test/#kalender"
        self.settings.calendar_public = "https://cloud.example.test/apps/calendar/p/test-link/dayGridMonth/now"
        start = NOW + timedelta(days=10)
        self.assertEqual(self.reserve(start, start + timedelta(hours=2), details=("10m, ssb", "10m, ft8")), "success")
        sender = Mock()

        def run(when):
            process(self.settings, store_factory=lambda _: self.store, sender=sender,
                    timestamp=int(when.timestamp()))

        run(NOW)
        run(start - timedelta(days=7, seconds=1))
        self.assertEqual(sender.call_count, 2)
        run(start - timedelta(days=7))
        run(start - timedelta(hours=24, seconds=1))
        self.assertEqual(sender.call_count, 3)
        run(start - timedelta(hours=24))
        self.assertEqual(sender.call_count, 4)
        mails = [call.args[2] for call in sender.call_args_list]
        self.assertEqual([mail["To"] for mail in mails[-2:]], ["first@example.test"] * 2)
        self.assertEqual([mail["Subject"] for mail in mails[-2:]],
                         ["Erinnerung (7 Tage): DL1ABC", "Erinnerung (24 Stunden): DL1ABC"])
        participant = [mail for mail in mails if mail["To"] == "first@example.test"]
        codes = [re.search(r"Absagecode lautet ([0-9]{3} [0-9]{3})", mail.get_content())[1] for mail in participant]
        self.assertEqual(len(set(codes)), 1)
        for mail in mails:
            self.assertEqual(mail["Reply-To"], "qso@dl1250pb.de")
            self.assertIn("qso@dl1250pb.de ab", mail.get_content())
            self.assertIn("DL1250PB", mail.get_content())
            self.assertIn("in den Kalendern eingetragenen Zeitraums", mail.get_content())
            self.assertIn("10m SSB\n10m FT8\n", mail.get_content())
            self.assertIn(self.settings.calendar_web, mail.get_content())
            self.assertIn(self.settings.calendar_public, mail.get_content())
            self.assertIn("alle 15 Minuten aktualisiert.\n" + self.settings.calendar_web, mail.get_content())
            self.assertIn("nahezu in Echtzeit.\n" + self.settings.calendar_public, mail.get_content())

    def test_reminders_require_more_than_their_lead_time(self):
        now = int(NOW.timestamp())
        for days in (1, 7):
            start = int((NOW + timedelta(days=days)).timestamp())
            enqueue(self.settings, str(days), NUMBERS[0], "DL1ABC", start, start + 3600, now)
        with db(self.settings.db) as connection:
            reminders = connection.execute("SELECT uid, kind FROM notifications WHERE kind != 'confirmation'")
            self.assertEqual([tuple(row) for row in reminders], [("7", "reminder")])

    def test_week_reminder_migration_preserves_existing_mail(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            migrations = Path(__file__).resolve().parents[1] / "sondercall" / "migrations"
            for number in range(1, 4):
                name = f"{number:03}.sql"
                (folder / name).write_bytes((migrations / name).read_bytes())
            database = folder / "legacy.sqlite3"
            migrate(database, folder)
            with db(database) as connection:
                now = connection.execute("SELECT unixepoch()").fetchone()[0]
                start = now + 10 * 86400
                connection.executemany(
                    "INSERT INTO notifications VALUES(?, ?, 'first@example.test', ?, ?, 'DL1ABC', ?, ?)",
                    [("future", "confirmation", start, start + 3600, now, "sent"),
                     ("future", "reminder", start, start + 3600, start - 86400, "pending"),
                     ("soon", "reminder", now + 2 * 86400, now + 2 * 86400 + 3600, now + 86400, "pending")],
                )
            migrate(database)
            migrate(database)
            with db(database) as connection:
                rows = connection.execute("SELECT uid, kind, due, state FROM notifications ORDER BY uid, kind")
                self.assertEqual([tuple(row) for row in rows], [
                    ("future", "confirmation", now, "sent"),
                    ("future", "reminder", start - 86400, "pending"),
                    ("future", "reminder_week", start - 7 * 86400, "pending"),
                    ("soon", "reminder", now + 86400, "pending"),
                ])
