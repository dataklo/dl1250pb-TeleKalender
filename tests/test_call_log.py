import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sondercall.agi import DENIED, MAINTENANCE, conversation
from sondercall.call_log import recent, write
from sondercall.settings import Settings
from sondercall.storage import MANUAL_MAINTENANCE, db, lock, migrate

ALLOWED = "+12025550110"
BLOCKED = "+12025550111"
UNKNOWN = "+12025550112"


class CallLogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.settings = Settings(state=Path(temporary.name))
        migrate(self.settings.db)
        with db(self.settings.db) as connection:
            connection.executemany("INSERT INTO numbers(number,call,active,note) VALUES(?,?,?,'')",
                                   [(ALLOWED, "DL1ABC", 1), (BLOCKED, "DL2ABC", 0)])

    def test_arrival_is_saved_before_the_first_prompt(self):
        phone = Mock()

        def greet(*_):
            first, = recent(self.settings)
            self.assertEqual((first["number"], first["call"], first["access"]), (ALLOWED, "DL1ABC", "allowed"))
            return "0"

        phone.digits.side_effect = greet
        conversation(phone, self.settings, "001 (202) 555-0110")
        phone.digits.assert_called_once()
        self.assertEqual(len(recent(self.settings)), 1)

    def test_blocked_unknown_and_unpresented_numbers(self):
        samples = [(BLOCKED, "0", BLOCKED, "DL2ABC", "blocked"),
                   (UNKNOWN, "1", UNKNOWN, "", "unknown"),
                   ("unknown", None, "", "", "withheld"),
                   (ALLOWED, "32", "", "", "withheld"),
                   (BLOCKED, "67", "", "", "withheld")]
        for caller, presentation, number, call, access in samples:
            with self.subTest(presentation=presentation, access=access):
                phone = Mock()
                conversation(phone, self.settings, caller, presentation=presentation)
                phone.say.assert_called_once_with(DENIED)
                phone.digits.assert_not_called()
                latest = recent(self.settings)[0]
                self.assertEqual((latest["number"], latest["call"], latest["access"]), (number, call, access))
        self.assertEqual(len(recent(self.settings)), len(samples))

    def test_retains_fifty_most_recent_calls_in_database(self):
        write(self.settings, ALLOWED)
        for _ in range(50):
            write(self.settings, BLOCKED)
        write(self.settings, UNKNOWN)
        self.assertEqual([row["number"] for row in recent(self.settings)], [UNKNOWN] + 49 * [BLOCKED])
        with db(self.settings.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM call_log").fetchone()[0], 50)

    def test_maintenance_records_call_without_racing_a_locked_release(self):
        with lock(self.settings.state, "gate"):
            phone = Mock()
            conversation(phone, self.settings, ALLOWED)
            phone.say.assert_called_once_with(MAINTENANCE)
        self.assertEqual(recent(self.settings), [])
        (self.settings.state / MANUAL_MAINTENANCE).touch()
        phone = Mock()
        conversation(phone, self.settings, ALLOWED)
        phone.say.assert_called_once_with(MAINTENANCE)
        self.assertEqual(recent(self.settings)[0]["number"], ALLOWED)

    def test_log_write_failure_preserves_phone_access(self):
        phone = Mock()
        phone.digits.return_value = "0"
        with patch("sondercall.call_log.db", side_effect=sqlite3.OperationalError), \
                self.assertLogs("sondercall.call_log", level="WARNING") as messages:
            conversation(phone, self.settings, ALLOWED)
        phone.digits.assert_called_once()
        self.assertNotIn(ALLOWED, " ".join(messages.output))
