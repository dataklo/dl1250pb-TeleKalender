import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from sondercall.notifications import process
from sondercall.operations import record
from sondercall.settings import Settings
from sondercall.storage import ERROR_MAINTENANCE, UPDATE_MAINTENANCE, migrate


class OperationTests(unittest.TestCase):
    def test_manual_installation_handoff_clears_update_gate_without_error(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            record(state, "update_start")
            record(state, "update_deferred")
            self.assertFalse((state / UPDATE_MAINTENANCE).exists())
            self.assertFalse((state / ERROR_MAINTENANCE).exists())
            self.assertEqual(len(list(state.glob("operation-*-update_deferred-*.mail"))), 1)

    def test_finished_update_clears_its_gate_if_queueing_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            record(state, "update_start")
            with patch("sondercall.operations.tempfile.NamedTemporaryFile", side_effect=OSError), self.assertRaises(OSError):
                record(state, "update_success")
            self.assertFalse((state / UPDATE_MAINTENANCE).exists())
            self.assertFalse((state / ERROR_MAINTENANCE).exists())

    def test_invalid_operation_files_do_not_block_valid_alerts(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            settings = Settings(state=state, smtp_host="smtp.example.test", smtp_from="from@example.test",
                                calendar_mail="cc@example.test")
            migrate(settings.db)
            for index in range(25):
                (state / f"operation-00000000000000000000-invalid-{index}.mail").touch()
            record(state, "update_success")
            sender = Mock()
            process(settings, sender=sender)
            sender.assert_called_once()
            self.assertFalse(list(state.glob("operation-*-update_success-*.mail")))

    def test_alerts_wait_for_smtp_and_can_send_during_maintenance(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            settings = Settings(state=state, smtp_host="smtp.example.test", smtp_from="from@example.test",
                                calendar_mail="cc@example.test")
            migrate(settings.db)
            record(state, "update_start")
            self.assertTrue((state / UPDATE_MAINTENANCE).exists())
            sender = Mock(side_effect=OSError("SMTP unavailable"))
            process(settings, sender=sender)
            self.assertEqual(len(list(state.glob("operation-*.mail"))), 1)
            record(state, "update_error")
            self.assertFalse((state / UPDATE_MAINTENANCE).exists())
            self.assertTrue((state / ERROR_MAINTENANCE).exists())
            record(state, "calendar_error")
            sender.reset_mock(side_effect=True)
            process(settings, sender=sender)
            self.assertEqual([call.args[1] for call in sender.call_args_list], ["cc@example.test"] * 2)
            self.assertEqual([str(call.args[2]["Subject"]).split(" · ")[-1] for call in sender.call_args_list],
                             ["Update gestartet", "Update fehlgeschlagen"])
            self.assertFalse(list(state.glob("operation-*.mail")))
            self.assertTrue((state / ERROR_MAINTENANCE).exists())
