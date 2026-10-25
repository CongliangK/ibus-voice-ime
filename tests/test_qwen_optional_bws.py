"""Run the real startup shell against fake BWS/engine in a disposable clone."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OptionalBwsStartupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "clone with spaces"
        self.root.mkdir()
        (self.root / "scripts").mkdir()
        (self.root / "src/ibus_voice_ime").mkdir(parents=True)
        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/python").symlink_to(sys.executable)
        for path in ("run-engine.sh", "scripts/env-sanitize.sh", "scripts/env-file-load.sh"):
            shutil.copy2(ROOT / path, self.root / path)
        engine = self.root / "src/ibus_voice_ime/engine.py"
        engine.write_text('''import json, os, sys
from pathlib import Path
from ibus_voice_ime.asr.cloud_credentials import _resolve
try:
    key, source = _resolve()
except RuntimeError:
    key, source = "", "invalid"
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({"event":"engine", "source":source, "ready":bool(key)}) + "\\n")
sys.exit(int(os.environ.get("ENGINE_EXIT", "0")))
''')
        bws = self.root / "scripts/bws"
        bws.write_text('''#!/usr/bin/env bash
printf '{"event":"bws"}\\n' >> "$EVENTS"
[[ "${BWS_FAIL:-0}" != 1 ]] || exit 44
export CUSTOM_ASR_SECRET=fake-bws-secret
exec bash -c "${!#}"
''')
        bws.chmod(0o755)
        self.home = Path(self.temp.name) / "home"
        self.home.mkdir()
        self.bws_env = self.home / "bws.env"
        self.bws_env.write_text("BWS_ACCESS_TOKEN=fake-bws-token\nVOICE_IME_BWS_PROJECT_ID=fake-project\n")
        self.events = self.home / "events.jsonl"
        self.env = {
            "PATH": str(self.root / "scripts") + ":" + os.defpath,
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / "xdg"),
            "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
            "VOICE_IME_CONFIG": str(self.home / "config.json"),
            "VOICE_IME_BWS_ENV_FILE": str(self.bws_env),
            "VOICE_IME_ASR_BACKEND": "qwen3-asr", "VOICE_IME_QWEN_ASR_CLOUD_FALLBACK": "1",
            "VOICE_IME_SILICONFLOW_API_KEY_SECRET": "CUSTOM_ASR_SECRET",
            "EVENTS": str(self.events),
        }

    def run_engine(self, **env):
        result = subprocess.run(["bash", str(self.root / "run-engine.sh")], env=dict(self.env, **env), text=True, capture_output=True, timeout=10)
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        log = (self.home / ".local/share/ibus-voice-ime/engine.log").read_text()
        for key in ("fake-bws-secret", "fake-explicit-key", "fake-bws-token"):
            self.assertNotIn(key, log + result.stdout + result.stderr + self.events.read_text())
        return result.returncode, events

    def test_optional_bws_failure_keeps_local_engine_available(self):
        code, events = self.run_engine(BWS_FAIL="1")
        self.assertEqual(code, 0)
        self.assertEqual(events, [{"event": "bws"}, {"event": "engine", "source": "none", "ready": False}])

    def test_custom_injected_secret_resolves_without_shell_aliasing(self):
        code, events = self.run_engine()
        self.assertEqual(code, 0)
        self.assertEqual(events, [{"event": "bws"}, {"event": "engine", "source": "secret_env", "ready": True}])

    def test_engine_failure_is_not_restarted(self):
        code, events = self.run_engine(ENGINE_EXIT="7")
        self.assertEqual(code, 7)
        self.assertEqual(len([event for event in events if event["event"] == "engine"]), 1)

    def test_explicit_key_bypasses_bws(self):
        code, events = self.run_engine(VOICE_IME_SILICONFLOW_API_KEY="fake-explicit-key")
        self.assertEqual(code, 0)
        self.assertEqual(events, [{"event": "engine", "source": "env", "ready": True}])

    def test_fallback_disabled_does_not_attempt_bws(self):
        code, events = self.run_engine(VOICE_IME_QWEN_ASR_CLOUD_FALLBACK="0")
        self.assertEqual(code, 0)
        self.assertEqual(events, [{"event": "engine", "source": "none", "ready": False}])

    def test_untrusted_secret_name_is_not_executed(self):
        marker = self.home / "injection-was-executed"
        code, events = self.run_engine(VOICE_IME_SILICONFLOW_API_KEY_SECRET=f"$(touch {marker})")
        self.assertEqual(code, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(events[-1], {"event": "engine", "source": "invalid", "ready": False})


if __name__ == "__main__":
    unittest.main()
