"""Real startup must never invoke BWS or read a BWS token file (Linux, no GPU/API)."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import shutil
import signal
import select
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]


class NoSecretManagerStartupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="no-bws-startup-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.home = Path(self.temp.name) / "home"
        self.root.mkdir()
        self.home.mkdir()
        (self.root / "scripts").mkdir()
        (self.root / "src/ibus_voice_ime").mkdir(parents=True)
        for name in ("run-engine.sh",):
            shutil.copy2(ROOT / name, self.root / name)
        for name in ("env-file-load.sh", "env-sanitize.sh", "python-select.sh"):
            shutil.copy2(ROOT / "scripts" / name, self.root / "scripts" / name)
        for source in (ROOT / "src/ibus_voice_ime").glob("*.py"):
            shutil.copy2(source, self.root / "src/ibus_voice_ime" / source.name)
        for package in ("asr", "text", "memory"):
            shutil.copytree(ROOT / "src/ibus_voice_ime" / package, self.root / "src/ibus_voice_ime" / package)
        shutil.copytree(ROOT / "config", self.root / "config")
        self.events = self.home / "events.jsonl"
        self.marker = self.home / "bws-invoked"
        self.config = self.home / "config.json"
        self.config.write_text(json.dumps({"asr": {"backend": "qwen3-asr", "qwen3": {"cloud_fallback": True}, "siliconflow": {"api_key_secret": "CUSTOM_ASR_SECRET"}}}))
        engine = self.root / "src/ibus_voice_ime/engine.py"
        engine.write_text('''import json, os, signal, sys
from pathlib import Path
from ibus_voice_ime.asr.cloud_credentials import _resolve
key, source = _resolve()
if os.environ.get("ENGINE_FALLBACK_WAV"):
    from unittest.mock import patch
    from ibus_voice_ime.asr import voice, qwen_asr_runtime
    from ibus_voice_ime.asr.qwen_errors import QwenVramError
    with patch.object(qwen_asr_runtime, "transcribe", side_effect=[QwenVramError("preflight", "vram_insufficient"), "local recovered"]) as local:
        assert voice._transcribe_with_qwen_asr(os.environ["ENGINE_FALLBACK_WAV"]) == "cloud"
        assert voice._transcribe_with_qwen_asr(os.environ["ENGINE_FALLBACK_WAV"]) == "local recovered"
        assert local.call_count == 2
with Path(os.environ["EVENTS"]).open("a") as stream:
    stream.write(json.dumps({"event": "engine", "ready": bool(key), "source": source,
        "mimo": bool(os.environ.get("VOICE_IME_MIMO_API_KEY")),
        "volc": bool(os.environ.get("VOICE_IME_VOLC_API_KEY")), "args": sys.argv[1:], "pid": os.getpid()}) + "\\n")
if os.environ.get("ENGINE_READY_FD"):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(17))
    os.write(int(os.environ["ENGINE_READY_FD"]), b"ready")
    signal.pause()
sys.exit(int(os.environ.get("ENGINE_EXIT", "0")))
''')
        canary = self.root / "scripts/bws"
        canary.write_text('#!/bin/sh\nprintf called > "$BWS_MARKER"\nexit 99\n')
        canary.chmod(0o755)
        # Both old override paths and the old implicit default must stay untouched.
        self.tokens = [self.home / "voice-bws.env", self.home / "pi-bws.env", self.home / ".config/pi-secrets/bws.env"]
        for token in self.tokens:
            token.parent.mkdir(parents=True, exist_ok=True)
            token.write_text('BWS_ACCESS_TOKEN=fake-token-do-not-read\nVOICE_IME_BWS_PROJECT_ID=fake-project\nprintf sourced > "$BWS_MARKER"\n')
        self.env = {
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
            "PATH": f"{self.root / 'scripts'}:/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
            "VOICE_IME_CONFIG": str(self.config), "EVENTS": str(self.events),
            "BWS_MARKER": str(self.marker), "VOICE_IME_SIDECAR_PREWARM": "0",
        }
        self.assertIsNone(shutil.which("bws", path="/usr/bin:/bin"))
        self.assertEqual(shutil.which("bws", path=self.env["PATH"]), str(canary))
        # IN_OPEN|IN_ACCESS observes a safe-parser read too, not just shell sourcing.
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.watch = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.watch < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.addCleanup(os.close, self.watch)
        for token in self.tokens:
            self.assertGreaterEqual(self.libc.inotify_add_watch(self.watch, os.fsencode(token), 0x21), 0)

    def run_engine(self, overrides=None, *, expected_ready=False, expected_source="none", args=(), expected_exit=0):
        before = self.config.read_bytes()
        result = subprocess.run(["bash", str(self.root / "run-engine.sh"), *args], env=dict(self.env, **(overrides or {})), stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, expected_exit, result.stderr.decode(errors="replace"))
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        self.assertEqual(len(events), 1, "engine must execute exactly once")
        self.assertEqual(events[0]["ready"], expected_ready)
        self.assertEqual(events[0]["source"], expected_source)
        self.assertEqual(events[0]["args"], list(args))
        self.assertFalse(self.marker.exists(), "startup invoked the canary BWS")
        with self.assertRaises(BlockingIOError, msg="startup opened/read a token file"):
            os.read(self.watch, 8192)
        self.assertEqual(self.config.read_bytes(), before)
        logs = b"".join(p.read_bytes() for p in (self.home / ".local/share/ibus-voice-ime").glob("*.log"))
        output = logs + result.stdout + result.stderr
        for secret in (b"fake-token-do-not-read", b"fake-explicit-key", b"fake-custom-key", b"fake-private-key"):
            self.assertNotIn(secret, output)
        self.events.unlink()
        return events[0]

    def test_qwen_fallback_enabled_without_key_never_reads_any_token_path(self):
        for overrides in ({}, {"VOICE_IME_BWS_ENV_FILE": str(self.tokens[0])}, {"PI_BWS_ENV_FILE": str(self.tokens[1])}):
            with self.subTest(overrides=overrides):
                self.run_engine(overrides, args=("--fake", "two words"))

    def test_qwen_explicit_and_custom_alias_keys_do_not_invoke_bws(self):
        for env, source in (({"VOICE_IME_SILICONFLOW_API_KEY": "fake-explicit-key"}, "env"), ({"CUSTOM_ASR_SECRET": "fake-custom-key"}, "secret_env")):
            with self.subTest(source=source):
                self.run_engine(env, expected_ready=True, expected_source=source)

    def test_private_siliconflow_key_remains_available_without_bws(self):
        private = self.home / ".config/ibus-voice-ime/asr-secrets.json"
        private.parent.mkdir(parents=True)
        private.write_text('{"version":1,"siliconflow":{"api_key":"fake-private-key"}}')
        private.chmod(0o600)
        self.run_engine(expected_ready=True, expected_source="file")

    def test_main_cloud_backends_do_not_require_bws_and_keep_aliases(self):
        for backend, key, field in (("mimo-cloud-asr", "XIAOMI_TOKEN_PLAN_CN_API_KEY", "mimo"), ("volc-bigmodel-asr", "VOLC_BIGMODEL_ASR_API_KEY", "volc"), ("siliconflow-asr", "CUSTOM_ASR_SECRET", None)):
            with self.subTest(backend=backend):
                overrides = {"VOICE_IME_ASR_BACKEND": backend}
                self.run_engine(overrides)
                overrides[key] = "fake-custom-key"
                event = self.run_engine(overrides, expected_ready=field is None, expected_source="secret_env" if field is None else "none")
                if field:
                    self.assertTrue(event[field], "already-exported alias must still reach its cloud consumer")

    def test_env_and_private_keys_allow_one_real_loopback_upload_then_local_again(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.headers.get("Authorization"), self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"text":"cloud"}')

            def log_message(self, *_args):
                pass

        audio = self.home / "fake.wav"
        with wave.open(str(audio), "wb") as recording:
            recording.setnchannels(1)
            recording.setsampwidth(2)
            recording.setframerate(16000)
            recording.writeframes(b"\x00\x00" * 1600)
        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            for source in ("env", "file"):
                with self.subTest(source=source):
                    overrides = {
                        "ENGINE_FALLBACK_WAV": str(audio),
                        "VOICE_IME_SILICONFLOW_BASE_URL": f"http://127.0.0.1:{http.server_port}/v1",
                    }
                    if source == "env":
                        overrides["VOICE_IME_SILICONFLOW_API_KEY"] = "fake-explicit-key"
                    else:
                        private = self.home / ".config/ibus-voice-ime/asr-secrets.json"
                        private.parent.mkdir(parents=True)
                        private.write_text('{"version":1,"siliconflow":{"api_key":"fake-private-key"}}')
                        private.chmod(0o600)
                    before = len(received)
                    self.run_engine(overrides, expected_ready=True, expected_source=source)
                    self.assertEqual(len(received), before + 1)
                    self.assertEqual(received[-1][0], "Bearer " + ("fake-explicit-key" if source == "env" else "fake-private-key"))
                    self.assertIn(audio.read_bytes(), received[-1][1])
        finally:
            http.shutdown()
            http.server_close()
            thread.join(timeout=2)

    def test_engine_failure_exit_and_arguments_propagate_without_retry(self):
        self.run_engine({"ENGINE_EXIT": "23"}, expected_exit=23, args=("--fake", "two words", "$(not-shell)"))

    def test_long_lived_engine_executes_once_and_handles_signal_without_wrapper(self):
        read_fd, write_fd = os.pipe()
        process = None
        before = self.config.read_bytes()
        try:
            process = subprocess.Popen(
                ["bash", str(self.root / "run-engine.sh"), "--long-lived"],
                env=dict(self.env, ENGINE_READY_FD=str(write_fd)),
                pass_fds=(write_fd,), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            os.close(write_fd)
            write_fd = None
            self.assertTrue(select.select([read_fd], [], [], 10)[0], "engine must become ready")
            self.assertEqual(os.read(read_fd, 5), b"ready")
            self.assertIsNone(process.poll(), "engine must remain alive after startup")
            events = [json.loads(line) for line in self.events.read_text().splitlines()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["pid"], process.pid, "shell must exec engine, not wrap it")
            self.assertEqual(events[0]["args"], ["--long-lived"])
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=5)
            self.assertEqual(process.returncode, 17)
            self.assertEqual(len(self.events.read_text().splitlines()), 1)
            self.assertFalse(self.marker.exists())
            with self.assertRaises(BlockingIOError):
                os.read(self.watch, 8192)
            self.assertEqual(self.config.read_bytes(), before)
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_no_bws_binary_or_token_file_is_also_valid(self):
        # All paths are fixture-owned, fixed absolute paths verified before deletion.
        canary = self.root / "scripts/bws"
        self.assertEqual(canary.resolve().parent, (self.root / "scripts").resolve())
        canary.unlink()
        for token in self.tokens:
            self.assertTrue(token.resolve().is_relative_to(self.home.resolve()))
            token.unlink()
        # inotify emits IN_IGNORED when a watched file is deleted; drain that
        # fixture action before observing the startup itself.
        os.read(self.watch, 8192)
        self.run_engine()


if __name__ == "__main__":
    unittest.main()
