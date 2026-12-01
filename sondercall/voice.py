"""Offline German speech with a per-call Piper worker and eSpeak fallback."""

import json
import os
import select
import subprocess
import sys
import wave
from pathlib import Path

MODEL = Path("/usr/local/share/sondercall/voice/de_DE-thorsten-medium.onnx")
PIPER_PYTHON = MODEL.parent / "runtime/bin/python"
TIMEOUT = 10


def piper_installed(model=MODEL, python=PIPER_PYTHON):
    return (model.is_file() and model.with_suffix(".onnx.json").is_file()
            and python.is_file() and os.access(python, os.X_OK)
            and (python.parent.parent / "READY").is_file())


class PromptVoice:
    def __init__(self, model=MODEL, python=PIPER_PYTHON):
        self.model = model
        self.python = python
        self.process = None
        self.use_piper = piper_installed(model, python)

    def close(self):
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.process = None

    def piper_wav(self, message, path):
        request = json.dumps([message, str(path)]).encode() + b"\n"
        # At most one Linux pipe buffer, so sending the request cannot block
        # waiting for synthesis. Include model loading in the response timeout.
        if len(request) > 4096:
            raise ValueError("Piper request is too large.")
        if self.process is None:
            self.process = subprocess.Popen(
                [str(self.python), str(Path(__file__).resolve()), str(self.model)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        self.process.stdin.write(request)
        if not select.select([self.process.stdout], [], [], TIMEOUT)[0]:
            raise TimeoutError("Piper synthesis timed out.")
        if self.process.stdout.read(1) != b"1":
            raise ValueError("Piper could not generate audio.")
        return path.read_bytes()

    def render(self, message, target):
        if self.use_piper:
            try:
                wav = self.piper_wav(message, target.with_name("piper.wav"))
                convert(wav, target)
                return
            except (OSError, ValueError, subprocess.SubprocessError):
                self.use_piper = False
                self.close()

        wav = subprocess.run(
            ["espeak-ng", "-v", "de", "-s", "145", "--stdin", "--stdout"],
            input=message.encode(), capture_output=True, timeout=TIMEOUT, check=True,
        )
        convert(wav.stdout, target)


def convert(wav, target):
    subprocess.run(
        ["sox", "-t", "wav", "-", "-r", "8000", "-c", "1", "-b", "16", "-e", "signed-integer",
         "-t", "wav", str(target)],
        input=wav, capture_output=True, timeout=TIMEOUT, check=True,
    )


def piper_worker(model):
    # Only the worker imports the optional engine. Its session is reused for
    # the call and uses one CPU thread, also on hosts with many logical cores.
    from onnxruntime import InferenceSession, SessionOptions
    from piper import PhonemeType, PiperConfig, PiperVoice

    config = PiperConfig.from_dict(json.loads(model.with_suffix(".onnx.json").read_text(encoding="utf-8")))
    if config.phoneme_type != PhonemeType.ESPEAK:
        raise ValueError("Expected an offline Piper eSpeak voice.")
    options = SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
    voice = PiperVoice(session=session, config=config)

    for request in sys.stdin.buffer:
        message, path = json.loads(request)
        with wave.open(path, "wb") as output:
            voice.synthesize_wav(message, output)
        sys.stdout.buffer.write(b"1")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    piper_worker(Path(sys.argv[1]))
