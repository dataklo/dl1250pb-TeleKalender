import io
import json
import re
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from werkzeug.security import generate_password_hash

from sondercall.config_export import export_config
from sondercall.settings import Settings
from sondercall.sip_configuration import read_request
from sondercall.storage import ERROR_MAINTENANCE, MANUAL_MAINTENANCE, UPDATE_MAINTENANCE, db, migrate
from sondercall.web import create_app


class WebPreferencesTests(unittest.TestCase):
    password = "only-a-fixture-password"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.path = self.state / "config.toml"
        self.path.write_text(
            f'state = "{self.state}"\n'
            'secret = "fixture-session-only-fixture-session-only"\n'
            'repository = "https://github.com/example/fixture.git"\n'
            'calendar = "https://previous.example.test/calendars/fixture/"\n'
            'password = "existing-calendar-secret"\n'
        )
        self.base = Settings.load(self.path, effective=False)
        migrate(self.base.db)
        with db(self.base.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash(self.password),))
        self.app = create_app(self.base)
        self.client = self.app.test_client()

    @staticmethod
    def csrf(response):
        return re.search(rb'name="csrf" value="([^"]+)"', response.data)[1].decode()

    def login(self, password=None):
        response = self.client.get("/login")
        return self.client.post("/login", data={"csrf": self.csrf(response), "password": password or self.password})

    def submit(self, section, **values):
        form = {"csrf": self.csrf(self.client.get("/settings")), "section": section}
        return self.client.post("/settings", data={**form, **values}, follow_redirects=True)

    def test_settings_require_a_session_and_csrf(self):
        self.assertEqual(self.client.get("/settings").status_code, 302)
        self.assertEqual(self.client.post("/settings").status_code, 401)
        self.assertEqual(self.client.post("/settings/password").status_code, 401)
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.post("/settings", data={"section": "operation"}).status_code, 403)
        self.assertEqual(self.client.post("/settings/password", data={"csrf": "wrong"}).status_code, 403)

    def test_save_and_clear_connection_secrets_without_rendering(self):
        self.login()
        self.assertNotIn(b"existing-calendar-secret", self.client.get("/settings").data)
        response = self.submit(
            "connections", calendar="https://new.example.test/calendars/fixture/", username="calendar-user",
            password="", smtp_host="smtp.example.test", smtp_port="465", smtp_user="smtp-user",
            smtp_password="stored-only-secret", smtp_from="sender@example.test",
        )
        self.assertIn(b"https://new.example.test/calendars/fixture/", response.data)
        self.assertNotIn(b"existing-calendar-secret", response.data)
        self.assertNotIn(b"stored-only-secret", response.data)
        loaded = Settings.load(self.path)
        self.assertEqual(loaded.password, "existing-calendar-secret")
        self.assertEqual(loaded.smtp_password, "stored-only-secret")
        self.assertEqual(loaded.smtp_port, 465)
        self.assertIn('password = "existing-calendar-secret"', self.path.read_text())
        self.submit("connections", clear_calendar_password="1", clear_smtp_password="1")
        loaded = Settings.load(self.path)
        self.assertEqual(loaded.password, "")
        self.assertEqual(loaded.smtp_password, "")

    def test_live_status_and_protected_deployment_options(self):
        self.login()
        self.submit(
            "operation", special="dl0TEST", zone="Europe/Berlin", country="+43",
            contact="setup@example.test", branch="release/next", drain_seconds="42",
            repository="https://github.com/someone/else.git", secret="replace-the-session-secret",
        )
        loaded = Settings.load(self.path)
        self.assertEqual(loaded.special, "DL0TEST")
        self.assertEqual(loaded.branch, "release/next")
        self.assertEqual(loaded.drain_seconds, 42)
        self.assertEqual(loaded.repository, self.base.repository)
        self.assertEqual(loaded.secret, self.base.secret)
        self.submit("connections", username="live-calendar-user")
        csrf = self.csrf(self.client.get("/status"))
        results = {"calendar": ("Erreichbar", ""), "smtp": ("Nicht eingerichtet", "")}
        with patch("sondercall.web.connections", return_value=results) as check:
            self.client.post("/status", data={"csrf": csrf})
            self.assertEqual(check.call_args.args[0].username, "live-calendar-user")
        self.submit("operation", branch="refs/../bad")
        self.assertEqual(Settings.load(self.path).branch, "release/next")

    def test_invalid_connection_does_not_partially_write(self):
        self.login()
        response = self.submit(
            "connections", calendar="https://user:private@example.test/calendars", smtp_port="465",
        )
        self.assertIn("CalDAV-Adresse ist ungültig.", response.get_data(as_text=True))
        self.assertNotIn(b"user:private", response.data)
        self.assertEqual(Settings.load(self.path).smtp_port, 587)
        response = self.submit("connections", calendar="https://calendar.example.test///")
        self.assertIn("CalDAV-Adresse muss den Pfad zum Kalender enthalten.", response.get_data(as_text=True))
        response = self.submit("connections", calendar="https://calendar.example.test/spaced path")
        self.assertIn("CalDAV-Adresse ist ungültig.", response.get_data(as_text=True))
        self.assertEqual(Settings.load(self.path).calendar, self.base.calendar)

    def test_connections_can_be_repaired_during_error_maintenance_only(self):
        self.login()
        (self.state / ERROR_MAINTENANCE).touch()
        page = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("Kalender- und Mail-Einstellungen können während der Fehlerwartung korrigiert werden", page)
        response = self.submit("connections", smtp_host="corrected.example.test")
        self.assertIn("Einstellungen gespeichert.", response.get_data(as_text=True))
        self.assertTrue((self.state / ERROR_MAINTENANCE).exists())
        self.assertEqual(self.submit("operation", special="DL1TEST").status_code, 503)
        for marker in (MANUAL_MAINTENANCE, UPDATE_MAINTENANCE):
            with self.subTest(marker=marker):
                path = self.state / marker
                path.touch()
                self.assertEqual(self.submit("connections", smtp_host="blocked.example.test").status_code, 503)
                path.unlink()
        self.assertEqual(Settings.load(self.path).smtp_host, "corrected.example.test")

    def test_keeps_direct_public_calendar_link_separate_from_caldav(self):
        self.login()
        public = "https://cloud.example.test/apps/calendar/p/test-link/dayGridMonth/now"
        response = self.submit("connections", calendar_public=public)
        self.assertIn(public.encode(), response.data)
        loaded = Settings.load(self.path)
        self.assertEqual(loaded.calendar_public, public)
        self.assertEqual(loaded.calendar, self.base.calendar)
        response = self.submit("connections", calendar_public="http://cloud.example.test")
        self.assertIn("Nextcloud-Freigabelink ist ungültig.", response.get_data(as_text=True))
        self.assertEqual(Settings.load(self.path).calendar_public, public)

    def test_export_requires_password_and_contains_configuration_only(self):
        self.assertEqual(self.client.get("/settings/export").status_code, 302)
        self.assertEqual(self.client.post("/settings/export").status_code, 401)
        self.login()
        self.submit("connections", smtp_password="fixture-smtp-secret", calendar_public="https://example.test/calendar/")
        self.submit("sip", sip_registrar="sipgate.de", sip_username="fixture-operator",
                    sip_password="fixture-sip-secret", sip_networks="sipgate.de", sip_transport="udp")
        with db(self.base.db) as connection:
            connection.execute("INSERT INTO numbers(number,call,active,note) VALUES('+12025550110','DL1ABC',1,'fixture')")
            connection.execute("INSERT INTO jobs(action) VALUES('check')")
            connection.execute("INSERT INTO activity(event) VALUES('Fixture runtime data')")
        page = self.client.get("/settings")
        self.assertNotIn(b"fixture-sip-secret", page.data)
        csrf = self.csrf(page)
        self.assertEqual(self.client.post("/settings/export", data={"export_password": self.password}).status_code, 403)
        wrong = self.client.post("/settings/export", data={"csrf": csrf, "export_password": "wrong"})
        self.assertEqual(wrong.status_code, 303)
        from sondercall.vault import protect
        form = {"csrf": csrf, "export_password": self.password}
        self.assertEqual(self.client.post("/settings/export",data=form).status_code,303)
        response = self.client.post("/settings/export", data={**form,"archive_key":"test-archive-key"})
        self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        with ZipFile(io.BytesIO(protect(response.data,"test-archive-key",decrypt=True))) as archive:
            base = tomllib.loads(archive.read("config.toml").decode())
            self.assertEqual(base["password"], "existing-calendar-secret")
            effective = json.loads(archive.read("einstellungen.json"))
            self.assertEqual(effective["smtp_password"], "fixture-smtp-secret")
            self.assertEqual(effective["calendar_public"], "https://example.test/calendar/")
            self.assertEqual(json.loads(archive.read("sip-request.json"))["config"]["password"], "fixture-sip-secret")
            self.assertFalse(json.loads(archive.read("export.json"))["system_files_included"])
            snapshot = self.state / "exported.sqlite3"
            snapshot.write_bytes(archive.read("configuration.sqlite3"))
        with db(snapshot) as connection:
            self.assertEqual(connection.execute("SELECT call FROM numbers").fetchone()[0], "DL1ABC")
            self.assertIsNotNone(connection.execute("SELECT password FROM admin").fetchone())
            self.assertEqual(connection.execute("SELECT count(*) FROM activity").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_system_export_includes_manual_asterisk_configuration(self):
        directory = self.state / "asterisk"
        directory.mkdir()
        (directory / "pjsip.conf").write_text("; manual fixture configuration\n")
        self.base.password = "fixture-\x7f-🖖"
        with ZipFile(export_config(self.base, system_paths=(directory,))) as archive:
            self.assertTrue(json.loads(archive.read("export.json"))["system_files_included"])
            self.assertNotIn("sip-request.json", archive.namelist())
            self.assertEqual(tomllib.loads(archive.read("config.toml").decode())["password"], self.base.password)
            with tarfile.open(fileobj=io.BytesIO(archive.read("system-config.tar.gz")), mode="r:gz") as system:
                path = str(directory / "pjsip.conf").lstrip("/")
                self.assertEqual(system.extractfile(path).read(), b"; manual fixture configuration\n")

    def test_sip_request_uses_posted_values_and_keeps_password(self):
        self.login()
        values = {
            "sip_transport": "udp", "sip_registrar": "sipgate.de", "sip_username": "1234567e0",
            "sip_password": "synthetic-sip-secret", "sip_networks": "sipgate.de",
        }
        response = self.submit("sip", **values)
        self.assertNotIn(b"synthetic-sip-secret", response.data)
        first = read_request(self.state)
        self.assertEqual(first["config"]["registrar"], "sipgate.de")
        values.update(sip_password="", sip_did="+49123456789")
        self.submit("sip", **values)
        updated = read_request(self.state)
        self.assertNotEqual(first["revision"], updated["revision"])
        self.assertEqual(updated["config"]["password"], "synthetic-sip-secret")
        self.assertEqual(updated["config"]["did"], "+49123456789")
        self.submit("sip", **{**values, "sip_registrar": "sipgate.de\n#include /etc/example"})
        self.assertEqual(read_request(self.state)["revision"], updated["revision"])

    def test_password_change_requires_current_password_and_invalidates_session(self):
        self.login()
        second = self.app.test_client()
        second.post("/login", data={"csrf": self.csrf(second.get("/login")), "password": self.password})
        new = "long-new-fixture-password"
        fields = {"csrf": self.csrf(self.client.get("/settings")), "new_password": new, "confirm_password": new}
        wrong = self.client.post("/settings/password", data={**fields, "current_password": "wrong"})
        self.assertTrue(wrong.location.endswith("/settings"))
        self.assertEqual(second.get("/settings").status_code, 200)
        correct = self.client.post("/settings/password", data={**fields, "current_password": self.password})
        self.assertTrue(correct.location.endswith("/login"))
        self.assertEqual(second.get("/settings").status_code, 302)
        self.assertEqual(self.login(self.password).status_code, 401)
        self.assertEqual(self.login(new).status_code, 302)
