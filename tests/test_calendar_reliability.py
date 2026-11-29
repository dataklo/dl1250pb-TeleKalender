import base64
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from caldav.lib.error import AuthorizationError
from lxml import etree
from niquests import exceptions as http_error

from sondercall.booking import CalDAVStore, CalendarError, book, calendar_reason
from sondercall.notifications import process
from sondercall.settings import Settings
from sondercall.storage import db, migrate


CANONICAL = "/remote.php/dav/calendars/fixture/calendar/"
ALIAS = "/calendar-link/"
NUMBER = "+12025550110"
CS = "DL1ABC"
AUTH = "Basic " + base64.b64encode(b"fixture:fixture-password").decode()


class _DAVHandler(BaseHTTPRequestHandler):
    def _record(self):
        self.server.requests.append((self.command, self.path, self.headers.get("Authorization") == AUTH))

    def _send(self, status, body=b"", *, content_type="text/plain", location=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", content_type)
        if location is not None:
            self.send_header("Location", location)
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
        self._send(200 if payload else 404, payload or b"", content_type="text/calendar")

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
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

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
