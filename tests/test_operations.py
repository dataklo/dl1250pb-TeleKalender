import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from sondercall.notifications import process
from sondercall.operations import record
from sondercall.settings import Settings
from sondercall.storage import ERROR_MAINTENANCE, UPDATE_MAINTENANCE, migrate


class OperationTests(unittest.TestCase):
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
