import base64
import fcntl
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from sondercall import sip_configuration as sip


CONFIG = {
    "transport": "TLS",
    "registrar": "sipgate.de:05061",
    "username": "example-auth",
    "password": "Synthetic-Password!#",
    "identity": "+491234567890",
    "proxy": "proxy.example.invalid",
    "networks": "192.0.2.5/24,\nIn.EXAMPLE.invalid\n192.0.2.0/24",
    "did": "+491234567890",
    "local_net": "10.16.0.0/16",
    "external_address": "phone.example.invalid",
}


class Service:
    def __init__(self, *, active=False, enabled=False, ready=True):
        self.active_state = active
        self.enabled_state = enabled
        self.ready_state = ready
        self.actions = []
        self.restart_error = False

    def active(self):
        return self.active_state

    def enabled(self):
        return self.enabled_state

    def restart(self):
        self.actions.append("restart")
        if self.restart_error:
            raise subprocess.CalledProcessError(1, ["service"])
        self.active_state = True

    def ready(self, *, project=True):
        return self.ready_state if project else self.active_state

    def enable(self):
        self.actions.append("enable")
        self.enabled_state = True

    def stop(self):
        self.actions.append("stop")
        self.active_state = False

    def disable(self):
        self.actions.append("disable")
        self.enabled_state = False


class TestSipConfiguration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.state = root / "state"
        self.result = root / "result"
        self.config = root / "asterisk"
        for path in (self.state, self.result, self.config):
            path.mkdir()
        self.pjsip = self.config / "pjsip.conf"
        self.extensions = self.config / "extensions.conf"
        self.service = Service()

    def apply(self):
        sip.apply_pending(self.state, self.result, self.config, service=self.service)

    def test_validate_and_render_sipgate(self):
        config = sip.validate(CONFIG)
        self.assertEqual(config["transport"], "tls")
        self.assertEqual(config["registrar"], "sipgate.de:5061")
        self.assertEqual(config["networks"], "192.0.2.0/24\nin.example.invalid")
        self.assertEqual(sip.validate(dict(CONFIG, identity=""))["identity"], CONFIG["username"])
        pjsip, extensions = (data.decode() for data in sip._render(config))
        self.assertIn("server_uri=sip:sipgate.de:5061\\;transport=tls\n", pjsip)
        self.assertIn("outbound_proxy=sip:proxy.example.invalid\\;transport=tls\\;lr\n", pjsip)
        self.assertIn("verify_server=yes\n", pjsip)
        self.assertIn("type=identify\nendpoint=sondercall-provider\nmatch=192.0.2.0/24", pjsip)
        self.assertIn("trust_id_inbound=no\n", pjsip)
        self.assertIn("exten => +491234567890,1,Goto(s,1)", extensions)
        self.assertIn("AGI(sondercall-agi)", extensions)

    def test_selects_transport_for_ipv6_sip_peer(self):
        values = dict(CONFIG, transport="udp", registrar="[2001:db8::1]:05060", proxy="",
                      networks="2001:db8::1", external_address="2001:db8::2")
        pjsip, _ = sip._render(sip.validate(values))
        self.assertIn(b"bind=[::]:5060\n", pjsip)
        self.assertIn(b"server_uri=sip:[2001:db8::1]:5060\n", pjsip)
        self.assertIn(b"external_signaling_address=2001:db8::2\n", pjsip)
        self.assertIn(b"match=2001:db8::1\n", pjsip)
        through_proxy = dict(values, registrar="192.0.2.10", proxy="[2001:db8::1]", external_address="")
        pjsip, _ = sip._render(sip.validate(through_proxy))
        self.assertIn(b"bind=[::]:5060\n", pjsip)
        self.assertIn(b"outbound_proxy=sip:[2001:db8::1]\\;lr\n", pjsip)
        with self.assertRaisesRegex(ValueError, "dieselbe IP-Version"):
            sip.validate(dict(values, external_address="192.0.2.10"))

    def test_unsafe_directives_and_open_networks_rejected(self):
        fields = {
            "transport": ("udp\n#exec /bin/sh", "ws"),
            "registrar": ("example.net\n[extra]", "user@example.net", "example.net:99999"),
            "username": ("name\n#include evil", "$ENV{PATH}"),
            "identity": ("sip:username@domain", "username;transport=tls"),
            "password": ("hello\n[#exec]", "hello;comment", "hello\\;escaped"),
            "proxy": ("example.invalid/evil", "host;lr"),
            "networks": ("sipgate.de\n[extra]", "0.0.0.0/0", "::/0", "0.0.0.0", "*"),
            "did": ("_X.", "555,1,Dial(SIP/example)"),
            "local_net": ("test.example\nexternal_signaling_address=127.0.0.1",),
            "external_address": ("host;comment", "host:5060"),
        }
        for field, payloads in fields.items():
            for payload in payloads:
                with self.subTest(field=field, payload=payload), self.assertRaises(ValueError):
                    sip.validate(dict(CONFIG, **{field: payload}))
        with self.assertRaises(ValueError):
            sip.validate(dict(CONFIG, include="/etc/shadow"))

    def test_request_is_private_and_untrusted_request_revalidated(self):
        self.assertIsNone(sip.read_request(self.state))
        revision = sip.save_request(self.state, CONFIG)
        request_file = self.state / sip.REQUEST
        self.assertEqual(stat.S_IMODE(request_file.stat().st_mode), 0o600)
        self.assertEqual(sip.read_request(self.state)["revision"], revision)
        request_file.write_text(json.dumps({
            "revision": revision,
            "config": dict(CONFIG, username="name\n#include /etc/shadow"),
        }))
        self.assertIsNone(sip.read_request(self.state))
        self.apply()
        self.assertEqual(self.service.actions, [])
        self.assertFalse(self.pjsip.exists())

    def test_never_follows_request_symlink_or_blocks_on_fifo(self):
        source = self.state.parent / "target"
        source.write_text(json.dumps({"revision": "0" * 32, "config": CONFIG}))
        request_file = self.state / sip.REQUEST
        request_file.symlink_to(source)
        self.assertIsNone(sip.read_request(self.state))
        request_file.unlink()
        os.mkfifo(request_file, 0o600)
        self.assertIsNone(sip.read_request(self.state))
        self.assertEqual(json.loads(source.read_text())["config"], CONFIG)

    def test_first_apply_starts_and_enables_health_checked_service(self):
        self.pjsip.write_bytes(b"initial custom configuration")
        self.apply()
        self.assertEqual(self.service.actions, [])
        self.assertEqual(self.pjsip.read_bytes(), b"initial custom configuration")
        revision = sip.save_request(self.state, CONFIG)
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "enable"])
        self.assertEqual(
            sip.read_result(self.result / sip.RESULT), {"revision": revision, "state": "applied"},
        )
        self.assertTrue(self.service.active())
        self.assertTrue(self.service.enabled())
        self.assertIn(b"password=Synthetic-Password!#", self.pjsip.read_bytes())
        self.assertEqual(stat.S_IMODE(self.pjsip.stat().st_mode), 0o640)
        backup = self.result / sip.ORIGINAL
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(base64.b64decode(json.loads(backup.read_text())["files"]["pjsip.conf"]["data"]),
                         b"initial custom configuration")
        self.assertNotIn("Synthetic-Password", (self.result / sip.RESULT).read_text())
        self.assertEqual(stat.S_IMODE((self.result / sip.RESULT).stat().st_mode), 0o640)
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "enable"])

    def test_failed_candidate_restores_prior_files_and_service(self):
        self.pjsip.write_bytes(b"original")
        self.pjsip.chmod(0o604)
        self.extensions.write_bytes(b"dialplan")
        self.service = Service(active=True, enabled=True, ready=False)
        revision = sip.save_request(self.state, CONFIG)
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "restart"])
        self.assertEqual(self.pjsip.read_bytes(), b"original")
        self.assertEqual(stat.S_IMODE(self.pjsip.stat().st_mode), 0o604)
        self.assertEqual(self.extensions.read_bytes(), b"dialplan")
        self.assertEqual(sip.read_result(self.result / sip.RESULT), {"revision": revision, "state": "failed"})
        self.assertFalse((self.result / sip.JOURNAL).exists())
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "restart"])
        self.service.ready_state = True
        latest = sip.save_request(self.state, dict(CONFIG, registrar="sip.example.invalid"))
        self.apply()
        self.assertEqual(sip.read_result(self.result / sip.RESULT), {"revision": latest, "state": "applied"})

    def test_failed_first_start_removes_generated_files(self):
        self.service.restart_error = True
        revision = sip.save_request(self.state, CONFIG)
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "stop"])
        self.assertFalse(self.pjsip.exists())
        self.assertFalse(self.extensions.exists())
        self.assertEqual(sip.read_result(self.result / sip.RESULT), {"revision": revision, "state": "failed"})

    def test_pending_apply_waits_for_calls_and_does_not_follow_lock_symlinks(self):
        sip.save_request(self.state, CONFIG)
        with (self.state / "calls.lock").open("wb") as calls:
            fcntl.flock(calls, fcntl.LOCK_SH)
            self.apply()
            self.assertIsNone(sip.read_result(self.result / sip.RESULT))
            self.assertEqual(self.service.actions, [])
        marker = self.state / "maintenance-manual"
        marker.touch()
        self.apply()
        self.assertEqual(self.service.actions, [])
        marker.unlink()
        self.apply()
        self.assertEqual(self.service.actions, ["restart", "enable"])
        sip.save_request(self.state, CONFIG)
        gate = self.state / "gate.lock"
        gate.unlink()
        gate.symlink_to(self.pjsip)
        with self.assertRaises(OSError):
            self.apply()
        self.assertEqual(self.service.actions, ["restart", "enable"])

    def test_interrupted_transaction_is_rolled_back_before_new_request(self):
        original = b"existing configuration"
        self.pjsip.write_bytes(original)
        revision = sip.save_request(self.state, CONFIG)
        snapshot = sip._snapshot(self.config, revision, self.service)
        sip._write_json(self.result / sip.JOURNAL, snapshot)
        self.pjsip.write_bytes(b"partially written configuration")
        latest = sip.save_request(self.state, CONFIG)
        self.apply()
        self.assertEqual(self.pjsip.read_bytes(), original)
        self.assertEqual(sip.read_result(self.result / sip.RESULT), {"revision": revision, "state": "failed"})
        self.apply()
        self.assertEqual(sip.read_result(self.result / sip.RESULT), {"revision": latest, "state": "applied"})
