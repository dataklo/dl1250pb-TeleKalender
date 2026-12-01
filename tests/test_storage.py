import sqlite3
import stat
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sondercall.manage import private_output
from sondercall.storage import backup, db, migrate


class StorageTests(unittest.TestCase):
    def test_competing_migrations_recheck_schema_under_write_lock(self):
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=2) as workers:
            path = Path(folder) / "state.sqlite3"
            with db(path) as held:
                held.execute("BEGIN IMMEDIATE")
                pending = [workers.submit(migrate, path) for _ in range(2)]
                time.sleep(0.1)
            for operation in pending:
                operation.result(timeout=15)
            with db(path) as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_failed_migration_rolls_back_the_database_schema(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            (path.parent / "001.sql").write_text("CREATE TABLE fixture(value TEXT); INSERT INTO fixture VALUES('a;b');\n")
            (path.parent / "002.sql").write_text("INSERT INTO missing VALUES('must fail');\n")
            with self.assertRaises(sqlite3.OperationalError):
                migrate(path, path.parent)
            with db(path) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='fixture'").fetchone())

    def test_backup_is_private_atomic_and_does_not_replace_an_existing_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            destination = path.parent / "snapshot.sqlite3"
            migrate(path)
            with private_output(destination) as temporary:
                backup(path, temporary)
                self.assertFalse(destination.exists())
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
            data = destination.read_bytes()
            with self.assertRaises(FileExistsError):
                with private_output(destination) as temporary:
                    temporary.write_bytes(b"not a backup")
            self.assertEqual(destination.read_bytes(), data)
            self.assertFalse(list(path.parent.glob(".sondercall-backup-*")))
