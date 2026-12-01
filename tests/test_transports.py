import os
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from sondercall.booking import CalDAVStore, CalendarError, book
from sondercall.notifications import send
from sondercall.settings import Settings
from sondercall.storage import db, migrate
from sondercall.system_status import check_calendar, check_smtp


class CalendarHandler(BaseHTTPRequestHandler):
    def response(self, status, mime, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_REPORT(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/calendar/" or self.headers.get("Depth") != "1" or b"time-range" not in body:
            self.response(400, "text/plain")
            return
        self.response(207, "application/xml", b'<d:multistatus xmlns:d="DAV:"/>')

    def do_PROPFIND(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path != "/calendar/" or self.headers.get("Depth") != "0" or b"current-user-privilege-set" not in body:
            self.response(400, "text/plain")
            return
        self.response(207, "application/xml", b"""<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:response><d:href>/calendar/</d:href><d:propstat><d:prop>
          <d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
          <d:current-user-privilege-set><d:privilege><d:write/></d:privilege></d:current-user-privilege-set>
          </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>""")

    def do_GET(self):
        payload = self.server.events.get(self.path)
        self.response(200 if payload else 404, "text/calendar", payload or b"")

    def do_PUT(self):
        payload = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("If-None-Match") != "*" or self.headers.get_content_type() != "text/calendar":
            self.response(400, "text/plain")
        elif self.path in self.server.events:
            self.response(412, "text/plain")
        else:
            self.server.events[self.path] = payload
            self.response(201, "text/plain")

    def log_message(self, *_):
        pass


class SMTPHandler(socketserver.BaseRequestHandler):
    def handle(self):
        connection = self.request
        connection.settimeout(5)
        connection.sendall(b"220 fixture ESMTP\r\n")
        tls = False
        try:
            while True:
                command = self.line(connection)
                if command.upper().startswith(b"EHLO"):
                    connection.sendall(b"250 fixture\r\n" if tls else b"250-fixture\r\n250 STARTTLS\r\n")
                elif command.upper() == b"STARTTLS\r\n" and not tls:
                    connection.sendall(b"220 Start TLS\r\n")
                    connection = self.server.context.wrap_socket(connection, server_side=True)
                    tls = True
                elif tls and command.upper().startswith(b"MAIL FROM:"):
                    connection.sendall(b"250 sender OK\r\n")
                elif tls and command.upper() == b"NOOP\r\n":
                    connection.sendall(b"250 alive\r\n")
                elif tls and command.upper().startswith(b"RCPT TO:"):
                    self.server.recipient = command
                    connection.sendall(b"250 recipient OK\r\n")
                elif tls and command.upper() == b"DATA\r\n":
                    connection.sendall(b"354 Send message\r\n")
                    body = b""
                    while (item := self.line(connection)) != b".\r\n":
                        body += item
                    self.server.received = body
                    connection.sendall(b"250 queued\r\n")
                elif command.upper() == b"QUIT\r\n":
                    connection.sendall(getattr(self.server, "quit_reply", b"221 bye\r\n"))
                    return
                else:
                    connection.sendall(b"530 TLS required\r\n")
        finally:
            connection.close()

    @staticmethod
    def line(connection):
        buffer = bytearray()
        while not buffer.endswith(b"\r\n"):
            char = connection.recv(1)
            if not char:
                raise EOFError
            buffer.extend(char)
        return bytes(buffer)


class TransportTests(unittest.TestCase):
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

    def server(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return server

    def test_real_caldav_https_report_put_get_and_conflict_precondition(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), CalendarHandler)
        server.socket = self.context.wrap_socket(server.socket, server_side=True)
        server.events = {}
        self.server(server)
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(state=Path(folder), calendar=f"https://127.0.0.1:{server.server_port}/calendar/",
                                username="fixture", password="fixture-only")
            migrate(settings.db)
            with db(settings.db) as connection:
                connection.execute("INSERT INTO numbers(number,call,active,note) VALUES('+12025550110','DL1ABC',1,'')")
            start = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(days=2)
            end = start + timedelta(hours=1)
            with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": self.cert, "SSL_CERT_FILE": self.cert,
                                         "NO_PROXY": "127.0.0.1,localhost"}):
                self.assertEqual(check_calendar(settings)[0], "Erreichbar")
                self.assertFalse(server.events)
                self.assertEqual(book(settings, "+12025550110", "DL1ABC", start, end,
                                      details=("80m, ssb",)), "success")
                self.assertEqual(book(settings, "+12025550110", "DL1ABC", start, end), "success")
                self.assertEqual(len(server.events), 1)
                store = CalDAVStore(settings)
                last = list(server.events)[-1]
                with self.assertRaises(CalendarError):
                    store.create(last.rsplit("/", 1)[1][:-4], server.events[last])

    def test_real_smtp_starttls_and_recipient(self):
        server = socketserver.TCPServer(("127.0.0.1", 0), SMTPHandler)
        server.context = self.context
        self.server(server)
        settings = Settings(smtp_host="127.0.0.1", smtp_port=server.server_address[1],
                            smtp_from="sender@example.test")
        message = EmailMessage()
        message["From"] = settings.smtp_from
        message["To"] = "om@example.test"
        message["Subject"] = "Küchenzeit"
        message.set_content("80m, ssb")
        with patch.dict(os.environ, {"SSL_CERT_FILE": self.cert}):
            self.assertEqual(check_smtp(settings)[0], "Erreichbar")
            self.assertFalse(hasattr(server, "recipient"))
            send(settings, "om@example.test", message)
        self.assertIn(b"om@example.test", server.recipient)
        self.assertIn(b"80m, ssb", server.received)

    def test_real_smtp_quit_error_after_acceptance_does_not_cancel_delivery(self):
        server = socketserver.TCPServer(("127.0.0.1", 0), SMTPHandler)
        server.context = self.context
        server.quit_reply = b"421 timeout\r\n"
        self.server(server)
        settings = Settings(smtp_host="127.0.0.1", smtp_port=server.server_address[1],
                            smtp_from="sender@example.test")
        message = EmailMessage()
        message["From"] = settings.smtp_from
        message["To"] = "om@example.test"
        message.set_content("Booking received")
        with patch.dict(os.environ, {"SSL_CERT_FILE": self.cert}):
            send(settings, "om@example.test", message)
        self.assertIn(b"Booking received", server.received)
