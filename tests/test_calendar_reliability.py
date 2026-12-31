import base64
import hashlib
import os
import re
import ssl
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from caldav.lib.error import AuthorizationError
from lxml import etree
from niquests import exceptions as http_error

from sondercall.agi import conversation
from sondercall.booking import CalDAVStore, CalendarError, book, calendar_reason, overlaps
from sondercall.cancellation import cancel, cancellation_code, find_booking
from sondercall.notifications import process
from sondercall.settings import Settings
from sondercall.storage import ERROR_MAINTENANCE, Maintenance, db, migrate


CANONICAL = "/remote.php/dav/calendars/fixture/calendar/"
ALIAS = "/calendar-link/"
NUMBER = "+12025550110"
CS = "DL1ABC"
AUTH = "Basic " + base64.b64encode(b"fixture:fixture-password").decode()


def etag(payload):
    return f'"{hashlib.sha256(payload).hexdigest()}"'


class _DAVHandler(BaseHTTPRequestHandler):
    def _record(self):
        self.server.requests.append((self.command, self.path, self.headers.get("Authorization") == AUTH))

    def _send(self, status, body=b"", *, content_type="text/plain", location=None, tag=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        if location is not None:
            self.send_header("Location", location)
        if tag is not None:
            self.send_header("ETag", tag)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if self.headers.get("Authorization") != AUTH:
            # A protected reverse proxy can redirect requests missing credentials to its login page.
            self._send(302, location="/login")
            return False
        return True

    def do_GET(self):
        self._record()
        if not self._authorized():
            return
        if self.server.redirect_get and self.path.startswith(ALIAS):
            self._send(self.server.redirect_get_status, location=self.server.redirect_get)
            return
        payload = self.server.entries.get(self.path)
        self._send(200 if payload else 404, payload or b"", content_type="text/calendar",
                   tag=(self.server.response_etag or etag(payload)) if payload else None)

    def do_REPORT(self):
        self._record()
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self._authorized():
            return
        if self.path == ALIAS:
            self._send(301, location="../remote.php/dav/calendars/fixture/calendar/")
            return
        if self.path != CANONICAL:
            self._send(404)
            return
        if self.headers.get("Depth") != "1" or b"time-range" not in body:
            self._send(400)
            return
        dav, cal = "{DAV:}", "{urn:ietf:params:xml:ns:caldav}"
        root = etree.Element(dav + "multistatus", nsmap={"d": "DAV:", "c": cal[1:-1]})
        for path, payload in self.server.entries.items():
            response = etree.SubElement(root, dav + "response")
            etree.SubElement(response, dav + "href").text = path.rsplit("/", 1)[-1]
            good = etree.SubElement(response, dav + "propstat")
            etree.SubElement(good, dav + "status").text = "HTTP/1.1 200 OK"
            etree.SubElement(etree.SubElement(good, dav + "prop"), cal + "calendar-data").text = payload.decode()
            optional = etree.SubElement(response, dav + "propstat")
            etree.SubElement(optional, dav + "status").text = "HTTP/1.1 404 Not Found"
            etree.SubElement(etree.SubElement(optional, dav + "prop"), dav + "getetag")
        self._send(207, etree.tostring(root), content_type="application/xml")

    def do_PUT(self):
        self._record()
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self._authorized():
            return
        if self.server.reject_put:
            self._send(self.server.reject_put, location="/unrelated/event.ics")
            return
        if self.headers.get("If-Match") and self.path in self.server.entries:
            if self.headers["If-Match"] != etag(self.server.entries[self.path]):
                self._send(412)
                return
            self.server.entries[self.path] = body
            self._send(204)
            return
        if not self.path.startswith(CANONICAL) or self.headers.get("If-None-Match") != "*":
            self._send(409)
            return
        if self.path in self.server.entries:
            self._send(412)
            return
        self.server.entries[self.path] = body
        self._send(201)

    def log_message(self, *_):
        pass

    def do_DELETE(self):
        self._record()
        if not self._authorized():
            return
        payload = self.server.entries.get(self.path)
        if not payload:
            self._send(404)
        elif self.server.reject_delete or self.headers.get("If-Match") != etag(payload):
            self._send(412)
        else:
            del self.server.entries[self.path]
            self._send(204)


class Phone:
    hung_up = False

    def __init__(self, *inputs):
        self.inputs = iter(inputs)
        self.spoken = []

    def digits(self, prompt, size):
        self.spoken.append(prompt)
        return next(self.inputs)

    def say(self, message):
        self.spoken.append(message)


def calendar_event(*lines):
    return "\r\n".join(("BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN", "BEGIN:VEVENT",
                        "UID:dst-test", "DTSTAMP:20261001T100000Z", *lines, "END:VEVENT", "END:VCALENDAR", ""))


class CalendarOverlapTests(unittest.TestCase):
    def test_exact_hours_span_both_clock_changes(self):
        zone = ZoneInfo("Europe/Berlin")
        for date, end in (("20270328", "2027-03-28T02:30:00+00:00"),
                          ("20271031", "2027-10-31T01:30:00+00:00")):
            with self.subTest(date=date):
                payload = calendar_event(f"DTSTART;TZID=Europe/Berlin:{date}T013000", "DURATION:PT2H")
                boundary = datetime.fromisoformat(end)
                self.assertTrue(overlaps(payload, boundary - timedelta(minutes=15), boundary, zone))
                self.assertFalse(overlaps(payload, boundary, boundary + timedelta(minutes=15), zone))

    def test_recurring_exact_duration_and_explicit_rdate_period(self):
        payload = calendar_event(
            "DTSTART;TZID=Europe/Berlin:20270326T120000", "DURATION:PT24H", "RRULE:FREQ=DAILY;COUNT=2",
            "RDATE;TZID=Europe/Berlin:20270329T013000", "RDATE;VALUE=PERIOD:20270331T000000Z/20270331T003000Z",
        )
        zone = ZoneInfo("Europe/Berlin")
        for start, expected in (("2027-03-28T10:55:00+00:00", True), ("2027-03-28T11:00:00+00:00", False),
                                ("2027-03-29T08:00:00+00:00", True), ("2027-03-31T00:25:00+00:00", True),
                                ("2027-03-31T00:30:00+00:00", False)):
            with self.subTest(start=start):
                low = datetime.fromisoformat(start)
                self.assertEqual(overlaps(payload, low, low + timedelta(minutes=5), zone), expected)

    def test_recurring_local_day_can_be_shorter_than_twenty_four_hours(self):
        payload = calendar_event("DTSTART;TZID=Europe/Berlin:20270327T120000", "DURATION:P1D",
                                 "RRULE:FREQ=WEEKLY;COUNT=2")
        low = datetime(2027, 3, 28, 10, 0, tzinfo=timezone.utc)
        zone = ZoneInfo("Europe/Berlin")
        self.assertTrue(overlaps(payload, low - timedelta(minutes=5), low, zone))
        self.assertFalse(overlaps(payload, low, low + timedelta(minutes=5), zone))


class CalDAVReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cert, key = Path(folder.name) / "cert.pem", Path(folder.name) / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        cls.cert = str(cert)
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cert, key)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.server = self._server()
        self.settings = Settings(
            state=Path(folder.name), calendar=f"https://127.0.0.1:{self.server.server_port}{ALIAS.rstrip('/')}",
            username="fixture", password="fixture-password",
        )
        migrate(self.settings.db)
        with db(self.settings.db) as connection:
            connection.execute("INSERT INTO numbers(number, call, active, note) VALUES(?,?,1,'')", (NUMBER, CS))
        with_cert = patch.dict(os.environ, {
            "REQUESTS_CA_BUNDLE": self.cert, "SSL_CERT_FILE": self.cert, "NO_PROXY": "127.0.0.1,localhost",
        })
        with_cert.start()
        self.addCleanup(with_cert.stop)
        self.start = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=2)
        self.end = self.start + timedelta(hours=1)

    def _server(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _DAVHandler)
        server.socket = self.context.wrap_socket(server.socket, server_side=True)
        server.requests = []
        server.entries = {}
        server.redirect_get = None
        server.redirect_get_status = 307
        server.reject_put = None
        server.reject_delete = False
        server.response_etag = None
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def test_confirmed_phone_cancellation_releases_the_slot_and_rotates_the_code(self):
        self.settings.smtp_host = "smtp.example.test"
        self.settings.smtp_from = "from@example.test"
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        mails = {}
        process(self.settings, sender=lambda _, address, message: mails.update({address: message.get_content()}))
        first, last = re.search(r"Absagecode lautet ([0-9]{3}) ([0-9]{3})", mails["operator@example.test"]).groups()
        code = first + last
        self.assertNotIn("Absagecode lautet", mails[self.settings.calendar_mail])
        self.assertIn("Kopie an die Kalenderadresse", mails[self.settings.calendar_mail])
        self.assertNotIn(b"Absagecode", next(iter(self.server.entries.values())))
        conversation(Phone("8", first, "#"), self.settings, NUMBER)
        conversation(Phone("8", first, last, "0"), self.settings, NUMBER)
        self.assertEqual(len(self.server.entries), 1)
        phone = Phone("8", first, last, "1")
        conversation(phone, self.settings, NUMBER)
        self.assertIn("ersten drei Ziffern", " ".join(phone.spoken))
        self.assertIn("letzten drei Ziffern", " ".join(phone.spoken))
        self.assertIn("Zum verbindlichen Absagen", " ".join(phone.spoken))
        self.assertIn("Dein Termin wurde abgesagt.", phone.spoken[-1])
        self.assertFalse(self.server.entries)
        self.assertEqual(sum(method == "DELETE" for method, _, _ in self.server.requests), 1)
        self.assertIsNone(find_booking(self.settings, NUMBER, CS, code, datetime.now(timezone.utc)))
        with db(self.settings.db) as connection:
            self.assertEqual(connection.execute("SELECT state FROM notifications WHERE kind='reminder'").fetchone()[0],
                             "discarded")
            old_nonce = connection.execute("SELECT nonce FROM telephone_bookings").fetchone()[0]
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            self.assertNotEqual(connection.execute("SELECT nonce FROM telephone_bookings").fetchone()[0], old_nonce)
            self.assertEqual(connection.execute("SELECT count(*) FROM notifications WHERE state='pending'").fetchone()[0], 5)
        sent = []
        process(self.settings, sender=lambda _, address, message: sent.append((address, message)))
        cancelled = [(address, message) for address, message in sent if message["Subject"].startswith("Absage bestätigt")]
        self.assertEqual({address for address, _ in cancelled}, {"operator@example.test", self.settings.calendar_mail})
        self.assertTrue(all("wurde abgesagt" in message.get_content() for _, message in cancelled))

    def test_cancellation_respects_identity_attempt_limit_and_calendar_precondition(self):
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            row = connection.execute("SELECT * FROM telephone_bookings").fetchone()
        code = cancellation_code(self.settings, row["uid"], row["nonce"])
        now = datetime.now(timezone.utc)
        self.assertIsNone(find_booking(self.settings, "+12025550111", CS, code, now))
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.assertIsNone(find_booking(self.settings, NUMBER, CS, wrong, now))
        self.assertIsNone(find_booking(self.settings, NUMBER, CS, code, now))
        self.assertEqual(find_booking(self.settings, NUMBER, CS, code, now + timedelta(minutes=15)), row)
        path, payload = next(iter(self.server.entries.items()))
        self.server.entries[path] = payload.replace(b"SUMMARY:DL1ABC", b"SUMMARY:DL9XYZ")
        self.assertEqual(cancel(self.settings, NUMBER, CS, row), "unavailable")
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.server.requests))
        self.server.entries[path] = payload
        self.server.reject_delete = True
        self.assertEqual(cancel(self.settings, NUMBER, CS, row), "unavailable")
        self.assertEqual(len(self.server.entries), 1)

    def test_only_one_strong_etag_can_authorize_cancellation(self):
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            row = connection.execute("SELECT * FROM telephone_bookings").fetchone()
        actual = etag(next(iter(self.server.entries.values())))
        for tag in (f"W/{actual}", f'{actual}, "other"', "*"):
            with self.subTest(tag=tag):
                self.server.response_etag = tag
                self.assertEqual(cancel(self.settings, NUMBER, CS, row), "unavailable")
                self.assertFalse(any(method == "DELETE" for method, _, _ in self.server.requests))

    def test_automatic_fault_blocks_calendar_writes_already_in_progress(self):
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        marker = self.settings.state / ERROR_MAINTENANCE
        query = CalDAVStore.query

        def find_then_pause(store, start, end):
            result = query(store, start, end)
            marker.touch()
            return result

        with patch.object(CalDAVStore, "query", find_then_pause), self.assertRaises(Maintenance):
            book(self.settings, NUMBER, CS, self.start, self.end)
        self.assertFalse(any(method == "PUT" for method, _, _ in self.server.requests))
        with db(self.settings.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM notifications").fetchone()[0], 0)
        marker.unlink()
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            row = connection.execute("SELECT * FROM telephone_bookings").fetchone()
        read = CalDAVStore.read_for_cancellation

        def read_then_pause(store, uid, start, end):
            result = read(store, uid, start, end)
            marker.touch()
            return result

        with patch.object(CalDAVStore, "read_for_cancellation", read_then_pause), self.assertRaises(Maintenance):
            cancel(self.settings, NUMBER, CS, row)
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.server.requests))
        self.assertEqual(len(self.server.entries), 1)

    def test_cancellation_recovers_after_interruption_following_calendar_delete(self):
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            row = connection.execute("SELECT * FROM telephone_bookings").fetchone()
        delete = CalDAVStore.delete_verified

        def interrupted(store, url, tag):
            self.assertTrue(delete(store, url, tag))
            raise KeyboardInterrupt

        with patch.object(CalDAVStore, "delete_verified", interrupted), self.assertRaises(KeyboardInterrupt):
            cancel(self.settings, NUMBER, CS, row)
        code = cancellation_code(self.settings, row["uid"], row["nonce"])
        persisted = find_booking(self.settings, NUMBER, CS, code, datetime.now(timezone.utc))
        self.assertEqual(cancel(self.settings, NUMBER, CS, persisted), "cancelled")
        self.assertEqual(sum(method == "DELETE" for method, _, _ in self.server.requests), 1)

    def test_started_and_finished_reservations_cannot_be_cancelled(self):
        with db(self.settings.db) as connection:
            connection.execute("UPDATE numbers SET email='operator@example.test' WHERE number=?", (NUMBER,))
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as connection:
            row = connection.execute("SELECT * FROM telephone_bookings").fetchone()
        code = cancellation_code(self.settings, row["uid"], row["nonce"])
        for when in (self.start, self.end + timedelta(seconds=1)):
            with self.subTest(when=when):
                self.assertIsNone(find_booking(self.settings, NUMBER, CS, code, when))
                self.assertEqual(cancel(self.settings, NUMBER, CS, row, now=lambda: when), "unavailable")
        before = self.start - timedelta(seconds=1)
        times = iter((before, before, self.start))
        self.assertEqual(cancel(self.settings, NUMBER, CS, row, now=lambda: next(times)), "unavailable")
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.server.requests))
        self.assertEqual(len(self.server.entries), 1)

    def test_admin_reschedule_keeps_uid_and_releases_old_slot(self):
        from sondercall.revision import revise
        self.settings.zone = "UTC"
        with db(self.settings.db) as con:
            con.execute("UPDATE numbers SET email='a@example.test'")
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        with db(self.settings.db) as con:
            row = con.execute("SELECT * FROM telephone_bookings").fetchone()
        new = self.end + timedelta(hours=1)
        self.assertTrue(revise(self.settings, row, self.end.strftime("%Y-%m-%dT%H:%M"),
                               new.strftime("%Y-%m-%dT%H:%M")))
        with db(self.settings.db) as con:
            updated = con.execute("SELECT * FROM telephone_bookings").fetchone()
        self.assertEqual(updated["uid"], row["uid"])
        self.assertNotEqual(updated["nonce"], row["nonce"])
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        self.assertEqual(len(self.server.entries), 2)

    def test_upgrade_sends_one_code_for_an_identifiable_legacy_booking(self):
        folder = self.settings.state / "schema-five"
        folder.mkdir()
        migrations = Path(__file__).resolve().parents[1] / "sondercall" / "migrations"
        for number in range(1, 6):
            name = f"{number:03}.sql"
            (folder / name).write_bytes((migrations / name).read_bytes())
        self.settings.state = folder
        self.settings.smtp_host = "smtp.example.test"
        self.settings.smtp_from = "from@example.test"
        migrate(self.settings.db, folder)
        known, ambiguous = "known@example.test", "ambiguous@example.test"
        with db(self.settings.db) as connection:
            connection.executemany("INSERT INTO numbers(number,call,email,active,note) VALUES(?,?,?,1,'')", [
                (NUMBER, CS, known), ("+12025550111", "DL2ABC", ambiguous),
                ("+12025550112", "DL2ABC", ambiguous),
            ])
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        self.assertEqual(book(self.settings, "+12025550111", "DL2ABC", self.end, self.end + timedelta(hours=1)), "success")
        path = next(path for path, value in self.server.entries.items() if b"SUMMARY:DL1ABC" in value)
        self.server.entries[path] = self.server.entries[path].replace(
            b"X-DL1250PB-BOOKING:1", b"DESCRIPTION:Telefonische Reservierung")
        with db(self.settings.db) as connection:
            connection.execute("DELETE FROM telephone_bookings")
            connection.execute("UPDATE notifications SET state='sent' WHERE kind='confirmation'")
        migrate(self.settings.db)
        migrate(self.settings.db)
        sent = []
        process(self.settings, sender=lambda _, address, message: sent.append((address, message)))
        process(self.settings, sender=lambda _, address, message: sent.append((address, message)))
        self.assertEqual([address for address, _ in sent], [known])
        first, last = re.search(r"Absagecode lautet ([0-9]{3}) ([0-9]{3})", sent[0][1].get_content()).groups()
        phone = Phone("8", first, last, "1")
        conversation(phone, self.settings, NUMBER)
        self.assertIn("Dein Termin wurde abgesagt.", phone.spoken[-1])
        self.assertEqual(len(self.server.entries), 1)

    def test_basic_credentials_and_relative_report_redirect_keep_booking_idempotent(self):
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        self.assertEqual(len(self.server.entries), 1)
        self.assertIn(("REPORT", ALIAS, True), self.server.requests)
        self.assertIn(("REPORT", CANONICAL, True), self.server.requests)
        writes = [(path, authorized) for method, path, authorized in self.server.requests if method == "PUT"]
        self.assertEqual(writes, [(next(iter(self.server.entries)), True)])
        self.assertTrue(all(authorized for _, _, authorized in self.server.requests))

    def test_get_redirect_does_not_contact_another_port(self):
        other = self._server()
        self.server.redirect_get = f"https://127.0.0.1:{other.server_port}/resource.ics"
        with self.assertRaises(CalendarError) as result:
            CalDAVStore(self.settings).read("absent")
        self.assertEqual(result.exception.reason, "redirect")
        self.assertEqual(other.requests, [])

    def test_get_can_follow_same_origin_see_other(self):
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        path = next(iter(self.server.entries))
        self.server.redirect_get = ".." + path
        self.server.redirect_get_status = 303
        uid = path.rsplit("/", 1)[-1][:-4]
        response = CalDAVStore(self.settings).read(uid)
        self.assertIsNotNone(response)
        self.assertIn(f"UID:{uid}", response)
        self.assertIn(("GET", path, True), self.server.requests)

    def test_confirmation_mail_reads_booked_event_after_collection_redirect(self):
        self.settings.smtp_host = "smtp.example.test"
        self.settings.smtp_from = "booking@example.test"
        self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "success")
        sent = []

        def collect(_settings, recipient, message):
            sent.append((recipient, message["Subject"]))

        process(self.settings, sender=collect)
        self.assertEqual(sent, [(self.settings.calendar_mail, f"Reservierung bestätigt: {CS}")])

    def test_does_not_follow_put_redirect_and_reports_original_write_failure(self):
        self.server.reject_put = 307
        with patch("sondercall.booking.remember_failure") as diagnostic, self.assertLogs("sondercall.booking") as logs:
            self.assertEqual(book(self.settings, NUMBER, CS, self.start, self.end), "technical")
        diagnostic.assert_called_once_with(self.settings.state, "redirect", "write")
        self.assertEqual([method for method, _, _ in self.server.requests].count("PUT"), 1)
        self.assertFalse(any(path.startswith("/unrelated/") for _, path, _ in self.server.requests))
        self.assertNotIn(self.settings.password, " ".join(logs.output))

    def test_status_and_exception_reasons_are_sanitized(self):
        self.settings.calendar = f"https://127.0.0.1:{self.server.server_port}/incorrect/"
        with self.assertRaises(CalendarError) as result:
            CalDAVStore(self.settings).query(self.start, self.end)
        self.assertEqual(result.exception.reason, "not_found")
        for error, reason in [
            (AuthorizationError(status=401, reason="raw-secret"), "authentication"),
            (AuthorizationError(status=403, reason="raw-secret"), "permissions"),
            (http_error.SSLError("raw-secret"), "tls"),
            (http_error.Timeout("raw-secret"), "timeout"),
            (http_error.ConnectionError("raw-secret"), "network"),
            (RuntimeError("raw-secret"), "unknown"),
        ]:
            with self.subTest(reason=reason):
                self.assertEqual(calendar_reason(error), reason)
        self.assertEqual(str(CalendarError("unvalidated-data")), "unknown")
