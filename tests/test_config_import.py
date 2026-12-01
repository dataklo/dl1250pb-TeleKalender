import io
import json
import stat
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from sondercall.config_export import export_config
from sondercall.config_import import MAX_EXPANDED_BYTES, MAX_IMPORT_BYTES, PENDING_SIP, ConfigImportError, import_config, publish_pending_sip
from sondercall.mailer import main as mail_tick
from sondercall.operator_settings import load_preferences, store_preferences
from sondercall.settings import Settings
from sondercall.sip_configuration import _write_json, read_request, save_request
from sondercall.storage import Maintenance, db, lock, migrate


SIP = {"registrar": "sipgate.de", "transport": "udp", "username": "test-id",
       "password": "synthetic-test-secret", "networks": "sipgate.de"}


class ConfigImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.source = Settings(state=root / "source", secret="source-test-secret", repository="https://source.example.test")
        self.target = Settings(state=root / "target", secret="target-test-secret", repository="https://target.example.test")
        for settings in (self.source, self.target):
            settings.state.mkdir()
            migrate(settings.db)
        with db(self.source.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,'source-test-hash')")
            connection.execute("INSERT INTO numbers(number,call,active,note,email) VALUES('+12025550110','DL1ABC',1,'new note','test@example.test')")
        with db(self.target.db) as connection:
            connection.execute("INSERT INTO admin VALUES(1,'target-test-hash')")
            connection.execute("INSERT INTO numbers(number,call,active,note) VALUES('+12025550111','DL2ABC',0,'old note')")
            connection.execute("INSERT INTO jobs(action) VALUES('check')")
            connection.execute("INSERT INTO activity(event) VALUES('runtime marker')")
            connection.execute("INSERT INTO notifications VALUES('runtime','confirmation','safe@example.test',2000000000,2000003600,'DL2ABC',2000000000,'pending')")
        store_preferences(self.source.db, {"special": "DL3ABC", "smtp_password": "", "calendar_public": "https://nextcloud.example.test/calendar"})
        store_preferences(self.target.db, {"special": "DL2ABC", "smtp_password": "old-test-password"})
        self.old_sip = save_request(self.target.state, {**SIP, "username": "old-id"})

    def files(self):
        with ZipFile(export_config(self.source)) as archive:
            return {name: archive.read(name) for name in archive.namelist()}

    @staticmethod
    def archive(files):
        stream = io.BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as archive:
            for name, value in files:
                archive.writestr(name, value)
        stream.seek(0)
        return stream

    def test_imports_web_settings_assignments_and_sip_with_local_backup(self):
        save_request(self.source.state, SIP)
        path = import_config(self.target, export_config(self.source))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse(path.parent.stat().st_mode & 0o077)
        with ZipFile(path) as old:
            self.assertEqual(json.loads(old.read("rufnummern.json"))[0]["call"], "DL2ABC")
            self.assertEqual(json.loads(old.read("sip-request.json"))["revision"], self.old_sip)
        self.assertEqual(self.target.effective().special, "DL3ABC")
        self.assertEqual(self.target.effective().smtp_password, "")
        self.assertEqual(self.target.effective().secret, "target-test-secret")
        self.assertEqual(self.target.effective().repository, "https://target.example.test")
        self.assertEqual(self.target.effective().calendar_public, "https://nextcloud.example.test/calendar")
        sip = read_request(self.target.state)
        self.assertNotEqual(sip["revision"], read_request(self.source.state)["revision"])
        self.assertEqual(sip["config"]["username"], "test-id")
        with db(self.target.db) as connection:
            self.assertEqual(connection.execute("SELECT password FROM admin").fetchone()[0], "target-test-hash")
            self.assertEqual(connection.execute("SELECT call,email FROM numbers").fetchone()[:], ("DL1ABC", "test@example.test"))
            self.assertEqual(connection.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertIsNotNone(connection.execute("SELECT * FROM activity WHERE event='runtime marker'").fetchone())
            self.assertEqual(connection.execute("SELECT uid FROM notifications").fetchone()[0], "runtime")
        import_config(self.target, export_config(self.source))
        self.assertEqual(read_request(self.target.state)["revision"], sip["revision"])

    def test_without_sip_keeps_the_existing_configuration(self):
        import_config(self.target, export_config(self.source))
        self.assertEqual(read_request(self.target.state)["revision"], self.old_sip)

    def test_invalid_uploads_leave_no_changes_or_backup(self):
        files = self.files()
        too_large = {**files, "system-config.tar.gz": b"x" * (MAX_EXPANDED_BYTES + 1)}
        duplicate_number = json.loads(files["rufnummern.json"])[0]
        duplicate_numbers = {**files, "rufnummern.json": json.dumps([duplicate_number, {**duplicate_number, "number": "+1 202 555 0110"}])}
        modified_preferences = json.loads(files["einstellungen.json"])
        modified_preferences["smtp_port"] = True
        malformed_preferences = {**files, "einstellungen.json": json.dumps(modified_preferences)}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=UserWarning)
            duplicate_member = self.archive(list(files.items()) + [("export.json", files["export.json"])])
        candidates = [
            ("not a zip", io.BytesIO(b"invalid")), ("large upload", io.BytesIO(b"x" * (MAX_IMPORT_BYTES + 1))),
            ("large expansion", self.archive(too_large.items())), ("duplicate member", duplicate_member),
            ("traversal", self.archive(list(files.items()) + [("../configuration.sqlite3", b"anything")])),
            ("duplicate number", self.archive(duplicate_numbers.items())),
            ("wrong preference type", self.archive(malformed_preferences.items())),
            ("malformed SIP config", self.archive(list(files.items()) + [
                ("sip-request.json", json.dumps({"revision": "1" * 32, "config": []})),
            ])),
        ]
        for case, stream in candidates:
            with self.subTest(case=case), self.assertRaises(ConfigImportError):
                import_config(self.target, stream)
        self.assertEqual(self.target.effective().special, "DL2ABC")
        self.assertEqual(read_request(self.target.state)["revision"], self.old_sip)
        self.assertFalse((self.target.state / "config-import-backups").exists())

    def test_busy_or_failed_import_preserves_original_configuration(self):
        save_request(self.source.state, SIP)
        with lock(self.target.state, "calls", shared=True), self.assertRaises(Maintenance):
            import_config(self.target, export_config(self.source))

        with db(self.target.db) as connection:
            connection.execute(f"""CREATE TRIGGER fail_import BEFORE INSERT ON operator_settings
                WHEN new.name = '{PENDING_SIP}' BEGIN SELECT RAISE(FAIL, 'fixture import failure'); END""")
        with self.assertRaises(ConfigImportError):
            import_config(self.target, export_config(self.source))
        self.assertEqual(load_preferences(self.target.db), {"special": "DL2ABC", "smtp_password": "old-test-password"})
        self.assertEqual(read_request(self.target.state)["revision"], self.old_sip)
        with db(self.target.db) as connection:
            self.assertEqual(connection.execute("SELECT call FROM numbers").fetchone()[0], "DL2ABC")
        self.assertEqual(len(list((self.target.state / "config-import-backups").glob("*.zip"))), 1)

    def test_sip_publishes_after_commit_and_recovers_without_smtp(self):
        save_request(self.source.state, SIP)
        with patch("sondercall.config_import._write_json", side_effect=OSError), self.assertLogs(level="WARNING"):
            import_config(self.target, export_config(self.source))
        self.assertEqual(self.target.effective().special, "DL3ABC")
        self.assertEqual(read_request(self.target.state)["revision"], self.old_sip)

        def partial_publish(path, request):
            _write_json(path, request)
            raise OSError("simulated error after replacement")

        with patch("sondercall.config_import._write_json", side_effect=partial_publish), self.assertRaises(OSError):
            publish_pending_sip(self.target)
        new_sip = read_request(self.target.state)
        self.assertEqual(new_sip["config"]["username"], "test-id")
        self.assertEqual(self.target.smtp_host, "")
        with patch("sondercall.mailer.Settings.load", return_value=self.target), patch("sondercall.config_import._write_json") as write:
            mail_tick()
        write.assert_not_called()
        self.assertEqual(read_request(self.target.state), new_sip)
        with db(self.target.db) as connection:
            self.assertIsNone(connection.execute("SELECT * FROM operator_settings WHERE name=?", (PENDING_SIP,)).fetchone())

    def test_delayed_publication_does_not_replace_a_newer_sip_edit(self):
        save_request(self.source.state, SIP)
        with patch("sondercall.config_import._write_json", side_effect=OSError), self.assertLogs(level="WARNING"):
            import_config(self.target, export_config(self.source))
        newer = save_request(self.target.state, {**SIP, "username": "newer-id"})
        publish_pending_sip(self.target)
        self.assertEqual(read_request(self.target.state)["revision"], newer)
        with db(self.target.db) as connection:
            self.assertIsNone(connection.execute("SELECT * FROM operator_settings WHERE name=?", (PENDING_SIP,)).fetchone())
