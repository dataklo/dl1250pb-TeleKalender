import io
import re
import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from sondercall.config_export import export_config
from sondercall.settings import Settings
from sondercall.storage import db, migrate
from sondercall.web import create_app


class ConfigImportWebTests(unittest.TestCase):
    def test_requires_confirmation_and_password_and_imports_a_real_export(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            old_path = state / "source"
            new_path = state / "target"
            old_path.mkdir()
            new_path.mkdir()
            source = Settings(state=old_path, secret="source" * 10, calendar="https://cloud.example.test/calendar/")
            target = Settings(state=new_path, secret="target" * 10)
            migrate(source.db)
            migrate(target.db)
            with db(source.db) as connection:
                connection.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash("source-fixture-password"),))
                connection.execute("INSERT INTO numbers(number,call,active,note) VALUES('+12025550110','DL1ABC',1,'')")
            password = "target-fixture-password"
            with db(target.db) as connection:
                connection.execute("INSERT INTO admin VALUES(1,?)", (generate_password_hash(password),))
                connection.execute("INSERT INTO activity(event) VALUES('Runtime fixture stays')")
            app = create_app(target)
            content = export_config(source).getvalue()

            def token(page):
                return re.search(rb'name="csrf" value="([^"]+)"', page.data)[1].decode()

            with app.test_client() as client:
                self.assertEqual(client.post("/settings/import").status_code, 401)
                client.post("/login", data={"csrf": token(client.get("/login")), "password": password})
                csrf = token(client.get("/settings"))

                def submit(operator_password, confirmed="1"):
                    return client.post("/settings/import", data={
                        "csrf": csrf, "import_password": operator_password, "confirmed": confirmed,
                        "archive": (io.BytesIO(content), "config.zip"),
                    }, follow_redirects=True)

                self.assertIn("Übernahme bestätigen", submit(password, "").get_data(as_text=True))
                self.assertIn("Betreiberpasswort für den Import ist falsch", submit("wrong").get_data(as_text=True))
                self.assertEqual(target.effective().calendar, "")
                self.assertIn("Konfiguration importiert", submit(password).get_data(as_text=True))
                self.assertEqual(client.get("/settings").status_code, 200)
            self.assertEqual(target.effective().calendar, source.calendar)
            self.assertEqual(target.effective().secret, target.secret)
            with db(target.db) as connection:
                self.assertEqual(connection.execute("SELECT call FROM numbers").fetchone()[0], "DL1ABC")
                self.assertEqual(connection.execute("SELECT event FROM activity").fetchone()[0], "Runtime fixture stays")
