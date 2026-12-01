import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sondercall.sip_status import MAX_AGE, SNAPSHOT_LIMIT, UNKNOWN, collect, parse_registration, read_status


def registrations(*statuses):
    header = " <Registration/ServerURI.......>  <Auth........>  <Status.......>\n"
    rows = "".join(
        f" provider/sip:private-uri-{index:34}  private-auth         {status:16}  (exp. 25s)\n"
        for index, status in enumerate(statuses)
    )
    return f"\n{header}{'=' * 90}\n\n{rows}\nObjects found: {len(statuses)}\n"


class SIPStatusTest(unittest.TestCase):
    def test_asterisk_registration_results(self):
        self.assertEqual(parse_registration(registrations("Registered")), "registered")
        self.assertEqual(parse_registration(registrations("Registered", "Rejected")), "partial")
        self.assertEqual(parse_registration(registrations("Rejected", "Unregistered")), "rejected")
        self.assertEqual(parse_registration(registrations("Unregistered")), "unregistered")
        no_active_state = registrations("Unregistered").replace("(exp. 25s)", "0")
        self.assertEqual(parse_registration(no_active_state), "unregistered")
        self.assertEqual(parse_registration("No objects found.\n\n"), "unconfigured")
        self.assertEqual(parse_registration("Unable to connect to remote Asterisk"), "unavailable")
        self.assertEqual(parse_registration(registrations("Registered").replace("found: 1", "found: 2")), "unavailable")

    def test_collector_writes_only_state_and_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            output = subprocess.CompletedProcess([], 0, stdout=registrations("Registered"))
            with patch("sondercall.sip_status.subprocess.run", return_value=output) as run:
                collect(path)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][-1], "pjsip show registrations")
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
            self.assertEqual(set(json.loads(path.read_text())), {"status", "checked_at"})
            self.assertEqual(read_status(path)[0], "Registriert")
            with patch("sondercall.sip_status.subprocess.run", side_effect=subprocess.TimeoutExpired([], 3)):
                collect(path)
            self.assertEqual(read_status(path)[0], "Nicht erreichbar")

    def test_missing_stale_and_invalid_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "status.json"
            self.assertEqual(read_status(path), UNKNOWN)
            with patch("sondercall.sip_status.time.time", return_value=1000):
                for checked_at in (999 - MAX_AGE, 1011, "1000", True, float("nan")):
                    path.write_text(json.dumps({"status": "registered", "checked_at": checked_at}))
                    self.assertEqual(read_status(path), UNKNOWN)
            path.write_text("{")
            self.assertEqual(read_status(path), UNKNOWN)

    def test_snapshot_rejects_symlink_fifo_and_oversized_file(self):
        with tempfile.TemporaryDirectory() as temporary, patch("sondercall.sip_status.time.time", return_value=1000):
            folder = Path(temporary)
            path = folder / "status.json"
            valid = folder / "valid.json"
            valid.write_text('{"status":"registered","checked_at":1000}')
            path.symlink_to(valid)
            self.assertEqual(read_status(path), UNKNOWN)
            path.unlink()
            os.mkfifo(path)
            self.assertEqual(read_status(path), UNKNOWN)
            path.unlink()
            path.write_text(valid.read_text().ljust(SNAPSHOT_LIMIT + 1))
            self.assertEqual(read_status(path), UNKNOWN)
