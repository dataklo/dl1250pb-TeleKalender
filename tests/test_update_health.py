import os
import signal
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sondercall.updater import UpdateError, boot_health, run


class UpdateHealthTests(unittest.TestCase):
    def test_external_timeout_closes_child_process_group(self):
        process = MagicMock(pid=321)
        process.communicate.side_effect = [subprocess.TimeoutExpired("fixture", 1), (b"", b"")]
        with patch("sondercall.updater.subprocess.Popen") as start, patch("sondercall.updater.os.killpg") as kill:
            start.return_value.__enter__.return_value = process
            with self.assertRaisesRegex(UpdateError, "Zeitüberschreitung"):
                run(["fixture"], timeout=1, failure="Zeitüberschreitung")
        self.assertTrue(start.call_args.kwargs["start_new_session"])
        kill.assert_called_once_with(321, signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)

    def test_retries_bad_responses_without_proxy_or_redirect(self):
        requests = []
        answers = iter((b"[]", None, b" " * 4097, b'{"commit":"release"}'))

        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                data = next(answers) if self.path == "/health" else b'{"commit":"release"}'
                if data is None:
                    self.send_response(302)
                    self.send_header("Location", "/redirect")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                settings = SimpleNamespace(health_url=f"http://127.0.0.1:{server.server_port}/health")
                with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}), \
                        patch("sondercall.updater.time.sleep"):
                    boot_health(settings, "release")
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(requests, ["/health"] * 4)
