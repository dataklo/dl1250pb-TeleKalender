import io
import subprocess
import tempfile
import time
import unittest
from email.policy import SMTP
from pathlib import Path

import pyotp
from werkzeug.security import generate_password_hash

from sondercall.notifications import notification_message, sign_message
from sondercall.settings import Settings
from sondercall.storage import db, migrate, permitted
from sondercall.vault import protect
from sondercall.web import create_app


class Features(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Settings(state=Path(tmp.name), secret="test-only" * 5, smtp_from="post@example.test")
        migrate(self.s.db)
        with db(self.s.db) as con:
            con.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash("testpass"),))
        app = create_app(self.s)
        app.testing = True
        self.client = app.test_client()
        self.client.get("/login")
        self.post("/login", password="testpass")
        self.client.get("/")

    def post(self, path="/verwaltung", **fields):
        with self.client.session_transaction() as session:
            fields["csrf"] = session["csrf"]
        return self.client.post(path, data=fields)

    def test_import_dashboard(self):
        data = "Rufzeichen;Telefon;E-Mail\nDL1ABC;+4930123456;a@example.test\nDL2ABC;030123456;b@example.test"
        page = self.post(op="preview", csv=(io.BytesIO(data.encode()), "test.csv"))
        self.assertIn(b"Duplikat", page.data)
        self.assertEqual(self.post(op="import", data=data).status_code, 302)
        self.assertIn(b"DL1ABC", self.client.get("/verwaltung").data)
        self.post(op="group", group="Gast", booking="on")
        self.post(
            op="profile",
            call="DL1ABC",
            group="Gast",
            until="",
            minutes="60",
            count="1",
            enabled="on",
            **{"from": ""},
        )
        self.assertTrue(permitted(self.s.db, "DL1ABC", "booking", time.time(), 3600))
        self.assertFalse(permitted(self.s.db, "DL1ABC", "booking", time.time(), 3601))
        self.assertFalse(permitted(self.s.db, "DL1ABC", "cancel", time.time()))
        with db(self.s.db) as con:
            con.execute(
                "INSERT INTO reservations VALUES('test','DL1ABC',unixepoch(),unixepoch()+3600,'80m CW',0)"
            )
        self.assertFalse(permitted(self.s.db, "DL1ABC", "booking", time.time(), 3600))
        for url in (
            "/dashboard",
            "/einrichtung",
            "/dashboard?format=xlsx",
            "/dashboard?format=pdf",
            "/dashboard?format=csv",
        ):
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_factor(self):
        self.post(op="prepare", password="testpass")
        with self.client.session_transaction() as session:
            code = pyotp.TOTP(session["setup_key"]).now()
        self.post(op="enable", password="testpass", otp=code)
        self.client.get("/login")
        self.assertEqual(self.post("/login", password="testpass", otp=code).status_code, 401)
        self.assertEqual(self.post("/login", password="testpass").status_code, 401)

    def test_archive(self):
        key = "backup-testpass"
        blob = self.post("/settings/export", export_password="testpass", archive_key=key).data
        self.assertTrue(protect(blob, key, decrypt=True).startswith(b"PK"))
        with self.assertRaises(ValueError):
            protect(blob, key + "X", decrypt=True)

    def test_signature(self):
        self.post(op="mail", kind="confirmation", body="Grüße an {rufzeichen} <test>")
        folder = self.s.state
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=Test/emailAddress=post@example.test",
                "-keyout",
                str(folder / "sender.key"),
                "-out",
                str(folder / "sender.pem"),
            ],
            capture_output=True,
            check=True,
        )
        mail = notification_message(
            self.s,
            dict(
                kind="confirmation", uid="abc", title="DL1ABC", recipient="a@example.test", starts=1, ends=2
            ),
            [],
        )
        self.assertEqual(mail.get_content_type(), "text/html")
        self.assertIn("Grüße an DL1ABC &lt;test&gt;", mail.get_content())
        self.assertIn("Buchungsnummer: ABC", mail.get_content())
        signed = sign_message(mail, folder)
        proc = subprocess.run(
            ["openssl", "smime", "-verify", "-CAfile", str(folder / "sender.pem")],
            input=signed.as_bytes(policy=SMTP),
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
