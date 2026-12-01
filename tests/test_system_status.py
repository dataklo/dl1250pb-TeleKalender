import re
import smtplib
import socket
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lxml import etree
from werkzeug.security import generate_password_hash

from sondercall.booking import CalendarError
from sondercall.calendar_diagnostics import remember_failure
from sondercall.settings import Settings
from sondercall.storage import db, lock, migrate
from sondercall.system_status import check_calendar, check_smtp, services
from sondercall.web import create_app


class StatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(state=Path(directory.name), secret="status-test-key" * 4)
        migrate(self.settings.db)
        with db(self.settings.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,?)",
                               (generate_password_hash("status-test-password"),))
        self.client = create_app(self.settings).test_client()

    @staticmethod
    def csrf(response):
        return re.search(rb'name="csrf" value="([^"]+)"', response.data)[1].decode()

    def test_status_requires_login_and_never_probes_on_get(self):
        self.assertEqual(self.client.get("/status").status_code, 302)
        self.assertEqual(self.client.post("/status").status_code, 401)
        csrf = self.csrf(self.client.get("/login"))
        response = self.client.post("/login", data={
            "csrf": csrf, "password": "status-test-password",
        })
        self.assertEqual(response.status_code, 302)
        with db(self.settings.db) as connection:
            connection.execute(
                """INSERT INTO notifications(uid,kind,recipient,starts,ends,title,due,state)
                   VALUES ('uid','confirmation','private@example.test',0,0,'private-call',0,'pending')"""
            )
        with patch("sondercall.web.connections") as probe, patch(
            "sondercall.web.sip_status", return_value=("Registriert", "SIP läuft.")
        ):
            probe.return_value = {"calendar": ("Erreichbar", "Kalender gelesen."),
                                  "smtp": ("Prüfung fehlgeschlagen", "SMTP prüfen.")}
            page = self.client.get("/status")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Registriert", page.get_data(as_text=True))
            self.assertIn("Fällig</dt><dd>1", page.get_data(as_text=True))
            self.assertNotIn(b"private@example.test", page.data)
            self.assertNotIn(b"private-call", page.data)
            probe.assert_not_called()
            self.assertEqual(self.client.post("/status", data={"csrf": "falsch"}).status_code, 403)
            probe.assert_not_called()
            response = self.client.post("/status", data={"csrf": self.csrf(page)}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            probe.assert_called_once_with(self.settings)
            content = response.get_data(as_text=True)
            self.assertIn("Kalender gelesen.", content)
            self.assertIn("Prüfung fehlgeschlagen", content)
            self.assertIn("Zuletzt in dieser Sitzung geprüft", content)

    def test_caldav_probe_checks_calendar_resource_and_write_privilege(self):
        self.settings.calendar = "https://calendar.example.test/private"
        self.settings.username = "fixture"
        self.settings.password = "calendar-secret"
        template = """<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:response><d:propstat><d:status>HTTP/1.1 200 OK</d:status><d:prop>
            <d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
            <d:current-user-privilege-set>PRIVILEGES</d:current-user-privilege-set>
          </d:prop></d:propstat></d:response></d:multistatus>"""
        with patch("sondercall.system_status.CalDAVStore") as constructor:
            client = constructor.return_value.client
            cases = [(("read",), "Schreibrecht fehlt"), (("write",), "Erreichbar"),
                     (("bind", "write-content"), "Löschrecht fehlt"),
                     (("bind", "write-content", "unbind"), "Erreichbar")]
            for privileges, label in cases:
                response = SimpleNamespace(
                    status=207, tree=etree.fromstring(template.replace(
                        "PRIVILEGES", "".join(f"<d:privilege><d:{item}/></d:privilege>" for item in privileges),
                    )),
                )
                client.request.return_value = response
                self.assertEqual(check_calendar(self.settings)[0], label)
            self.assertEqual(constructor.return_value.query.call_count, len(cases))
            self.assertEqual(client.request.call_args.args[1], "PROPFIND")
            self.assertEqual(client.request.call_args.args[-1], {"Depth": "0"})
            constructor.return_value.query.side_effect = CalendarError("permissions")
            self.assertEqual(check_calendar(self.settings)[0], "Zugriff abgelehnt")
            client.request.return_value = SimpleNamespace(status=401, tree=None)
            self.assertEqual(check_calendar(self.settings)[0], "Anmeldung abgelehnt")
            client.request.side_effect = OSError("calendar-secret")
            self.assertNotIn("calendar-secret", " ".join(check_calendar(self.settings)))

    def test_concurrent_probe_reports_busy_without_entering_maintenance(self):
        csrf = self.csrf(self.client.get("/login"))
        self.client.post("/login", data={"csrf": csrf, "password": "status-test-password"})
        csrf = self.csrf(self.client.get("/status"))
        with lock(self.settings.state, "status-probe"), patch("sondercall.web.connections") as probe:
            response = self.client.post("/status", data={"csrf": csrf}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Es läuft bereits eine Verbindungsprüfung.", response.get_data(as_text=True))
            probe.assert_not_called()

    def test_health_checks_notifications_table_before_reporting_healthy(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        with db(self.settings.db) as connection:
            connection.execute("ALTER TABLE notifications RENAME TO absent_notifications")
        with self.assertLogs(self.client.application.logger):
            self.assertEqual(self.client.get("/health").status_code, 500)

    def test_status_shows_booking_stage_without_contact_information_or_credentials(self):
        remember_failure(self.settings.state, "write", "verify")
        self.assertEqual(self.client.get("/status").status_code, 302)
        csrf = self.csrf(self.client.get("/login"))
        self.client.post("/login", data={"csrf": csrf, "password": "status-test-password"})
        content = self.client.get("/status").get_data(as_text=True)
        self.assertIn("Letzter technischer Buchungsfehler", content)
        self.assertIn("Buchung bestätigen", content)
        self.assertIn("Speichern fehlgeschlagen", content)
        remember_failure(self.settings.state, "smtp-secret-fixture", "unknown-stage")
        self.assertNotIn("smtp-secret-fixture", self.client.get("/status").get_data(as_text=True))

    def test_smtp_check_opens_session_without_sending_mail_or_leaking_errors(self):
        self.settings.smtp_host = "mail.example.test"
        self.settings.smtp_from = "operator@example.test"
        self.settings.smtp_user = "fixture"
        self.settings.smtp_password = "smtp-secret"
        client = MagicMock()
        client.noop.return_value = (250, b"OK")
        with patch("sondercall.system_status.smtp_session") as session:
            session.return_value.__enter__.return_value = client
            self.assertEqual(check_smtp(self.settings)[0], "Erreichbar")
            session.assert_called_once_with(self.settings, timeout=4)
            client.send_message.assert_not_called()
            client.noop.side_effect = OSError("smtp-secret")
            self.assertNotIn("smtp-secret", " ".join(check_smtp(self.settings)))

    def test_smtp_check_reports_specific_failures_without_provider_text(self):
        self.settings.smtp_host = "mail.example.test"
        self.settings.smtp_from = "operator@example.test"
        self.settings.smtp_user = "fixture"
        self.settings.smtp_password = "fixture-password"
        for method, failure, expected in (
            (None, socket.gaierror("fixture-secret"), "SMTP-Servername nicht auflösbar"),
            (None, ConnectionRefusedError("fixture-secret"), "SMTP-Verbindung abgelehnt"),
            (None, TimeoutError("fixture-secret"), "SMTP-Zeitüberschreitung"),
            ("starttls", ssl.SSLCertVerificationError("fixture-secret"), "SMTP-Zertifikatsprüfung fehlgeschlagen"),
            ("starttls", smtplib.SMTPNotSupportedError("fixture-secret"), "SMTP-TLS fehlgeschlagen"),
            ("login", smtplib.SMTPAuthenticationError(535, b"fixture-secret"), "SMTP-Anmeldung abgelehnt"),
        ):
            with self.subTest(expected=expected), patch("sondercall.notifications.smtplib.SMTP") as smtp:
                if method:
                    getattr(smtp.return_value, method).side_effect = failure
                else:
                    smtp.side_effect = failure
                result = check_smtp(self.settings)
                self.assertEqual(result[0], expected)
                self.assertNotIn("fixture-secret", " ".join(result))

    def test_services_use_fixed_units_and_report_missing_units(self):
        output = ("Id=nginx.service\nLoadState=loaded\nActiveState=active\n\n"
                  "Id=sondercall-web.service\nLoadState=not-found\nActiveState=inactive\n")
        with patch("sondercall.system_status.subprocess.run", return_value=SimpleNamespace(stdout=output)) as runner:
            states = dict(services())
            self.assertEqual(states["Webzugang auf Port 80"], "Aktiv")
            self.assertEqual(states["Webverwaltung"], "Nicht installiert")
            self.assertEqual(states["Asterisk"], "Unbekannt")
            self.assertEqual(runner.call_args.args[0][0], "/usr/bin/systemctl")
            runner.side_effect = subprocess.TimeoutExpired("systemctl", 2)
            self.assertTrue(all(state == "Unbekannt" for _, state in services()))
