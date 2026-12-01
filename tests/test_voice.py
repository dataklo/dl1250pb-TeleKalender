import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sondercall.agi import AGI, DENIED, SPOKEN_QSO, conversation
from sondercall.voice import PromptVoice, convert


class VoiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.model = self.folder / "voice.onnx"
        self.target = self.folder / "prompt.wav"
        self.python = self.folder / "runtime/bin/python"
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        self.python.chmod(0o755)

    def provision_model(self):
        self.model.touch()
        self.model.with_suffix(".onnx.json").touch()
        (self.python.parent.parent / "READY").touch()

    def test_reuses_piper_worker_and_reaps_it_at_end_of_call(self):
        self.provision_model()
        (self.folder / "piper.wav").write_bytes(b"piper-audio")
        process = Mock()
        process.stdout.read.return_value = b"1"
        voice = PromptVoice(self.model, self.python)
        with patch("sondercall.voice.subprocess.Popen", return_value=process) as start, \
                patch("sondercall.voice.select.select", return_value=([process.stdout], [], [])), \
                patch("sondercall.voice.convert") as normalize:
            voice.render("Erste Ansage", self.target)
            voice.render("Zweite Ansage", self.target)
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0][0], str(self.python))
        self.assertNotIn("Erste Ansage", start.call_args.args[0])
        self.assertEqual(start.call_args.kwargs["stderr"], subprocess.DEVNULL)
        texts = [json.loads(item.args[0])[0] for item in process.stdin.write.call_args_list]
        self.assertEqual(texts, ["Erste Ansage", "Zweite Ansage"])
        self.assertEqual(normalize.call_count, 2)
        normalize.assert_called_with(b"piper-audio", self.target)
        voice.close()
        process.kill.assert_called_once()
        process.wait.assert_called_once()

    def test_uses_local_espeak_after_a_piper_timeout(self):
        self.provision_model()
        voice = PromptVoice(self.model, self.python)
        process = Mock()
        with patch("sondercall.voice.subprocess.Popen", return_value=process) as start, \
                patch("sondercall.voice.select.select", return_value=([], [], [])), \
                patch("sondercall.voice.subprocess.run", return_value=SimpleNamespace(stdout=b"espeak-audio")) as run, \
                patch("sondercall.voice.convert") as normalize:
            voice.render("Ersatzansage", self.target)
            voice.render("Noch eine Ansage", self.target)
        start.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["espeak-ng", "-v", "de", "-s", "145", "--stdin", "--stdout"])
        self.assertEqual(run.call_args.kwargs["input"], b"Noch eine Ansage")
        self.assertEqual(normalize.call_count, 2)

    def test_unfinished_piper_installation_keeps_local_espeak(self):
        self.provision_model()
        (self.python.parent.parent / "READY").unlink()
        voice = PromptVoice(self.model, self.python)
        with patch("sondercall.voice.subprocess.Popen") as start, \
                patch("sondercall.voice.subprocess.run", return_value=SimpleNamespace(stdout=b"espeak-audio")), \
                patch("sondercall.voice.convert") as normalize:
            voice.render("Ersatzansage", self.target)
        start.assert_not_called()
        normalize.assert_called_once_with(b"espeak-audio", self.target)

    def test_nonexecutable_piper_runtime_does_not_claim_to_be_ready(self):
        self.provision_model()
        self.python.chmod(0o644)
        self.assertFalse(PromptVoice(self.model, self.python).use_piper)

    def test_sox_outputs_signed_mono_pcm_for_asterisk(self):
        with patch("sondercall.voice.subprocess.run") as run:
            convert(b"wav", self.target)
        args = run.call_args.args[0]
        for flag, setting in (("-r", "8000"), ("-c", "1"), ("-b", "16"), ("-e", "signed-integer")):
            self.assertEqual(args[args.index(flag) + 1], setting)
        self.assertEqual(args[-1], str(self.target))

    def test_recorded_audio_overrides_speech_synthesis(self):
        message = "Aufgenommene Ansage"
        recorded = self.folder / "recorded"
        recorded.mkdir()
        recording = recorded / hashlib.sha256(message.encode()).hexdigest()
        recording.with_suffix(".wav").touch()
        source = io.StringIO("\n200 result=9\n")
        sink = io.StringIO()
        phone = AGI(SimpleNamespace(sounds=self.folder, seconds=12), source, sink)
        with patch.object(phone.voice, "render") as generate:
            self.assertEqual(phone.digits(message, 1), "9")
        generate.assert_not_called()
        self.assertEqual(sink.getvalue(), f'GET DATA "{recording}" 12000 1\n')

    def test_unreleased_number_hears_contact_and_cannot_book(self):
        phone = Mock()
        reserve = Mock()
        settings = SimpleNamespace(state=self.folder, db=self.folder / "db", country="+49")
        with patch("sondercall.agi.active", return_value=None):
            conversation(phone, settings, "+4930123456", reserve=reserve)
        phone.say.assert_called_once_with(DENIED)
        self.assertIn(SPOKEN_QSO, DENIED)
        phone.digits.assert_not_called()
        reserve.assert_not_called()
