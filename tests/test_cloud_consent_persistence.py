"""Privacy consent must survive real migration/wizard persistence fail-closed."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave
from unittest import mock

from ibus_voice_ime import config
from ibus_voice_ime.asr import voice
from ibus_voice_ime.asr.qwen_errors import QwenVramError

ROOT = Path(__file__).resolve().parents[1]
CONSENT = "VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"


class CloudConsentPersistenceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cloud-consent-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.path = self.home / "config.json"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.home), "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_DATA_HOME": str(self.home / "data"), "XDG_CACHE_HOME": str(self.home / "cache"),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT / "src"),
            "VOICE_IME_CONFIG": str(self.path),
        }
        patch = mock.patch.dict(os.environ, self.env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(config.reload)
        self.wav = self.home / "synthetic.wav"
        with wave.open(str(self.wav), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b"\0\0" * 160)

    def seed(self, value):
        self.path.write_text(json.dumps({"asr": {"qwen3": {"cloud_fallback": value}}}))
        config.reload()

    def run_cli(self, args, env=None, **kwargs):
        ran = subprocess.run([sys.executable, *args], env=env or self.env,
                             capture_output=True, text=True, timeout=10, **kwargs)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran

    def assert_runtime_upload(self, allowed):
        config.reload()
        with mock.patch.object(voice.qwen_asr_runtime, "selected", return_value=True), \
             mock.patch.object(voice.qwen_asr_runtime, "transcribe", side_effect=QwenVramError("synthetic CUDA OOM")), \
             mock.patch.object(voice.siliconflow_asr, "transcribe", return_value="mock cloud text") as upload, \
             mock.patch.object(voice, "_log"):
            if allowed:
                self.assertEqual(voice._transcribe_with_qwen_asr(str(self.wav)), "mock cloud text")
                upload.assert_called_once_with(str(self.wav))
            else:
                with self.assertRaises(QwenVramError):
                    voice._transcribe_with_qwen_asr(str(self.wav))
                upload.assert_not_called()

    def test_real_migrate_remove_env_then_runtime_matrix(self):
        denied = ("", " ", "garbage", "false", "0", "disabled", "2", '"true"', "null")
        granted = ("1", "true", "yes", "on", " TrUe ", " YES ")
        env_file = self.home / "legacy.conf"
        for raw in (*denied, *granted):
            with self.subTest(raw=raw):
                allowed = raw in granted
                # Prove denial overwrites lower-priority existing permission.
                self.seed(True)
                env = dict(self.env, **{CONSENT: raw})
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assert_runtime_upload(allowed)
                env_file.write_text(f"# retained\n{CONSENT}={raw}\nVOICE_IME_VOICE_COMMANDS=garbage\n")
                ran = self.run_cli(["-m", "ibus_voice_ime.config", "migrate-env-file", str(env_file)], env)
                env_file.write_text(ran.stdout)  # Same removal contract as install.sh.
                self.assertEqual(env_file.read_text(), "# retained\n")
                persisted = json.loads(self.path.read_text())
                self.assertIs(persisted["asr"]["qwen3"]["cloud_fallback"], allowed)
                self.assertNotIn(CONSENT, os.environ)
                self.assert_runtime_upload(allowed)
                # No global tightening of unrelated legacy bool flags.
                self.assertIs(config.env_bool("VOICE_IME_VOICE_COMMANDS", False), True)

    def test_real_wizard_enter_apply_then_runtime_json_matrix(self):
        for value in ("false", "garbage", "true", "", 1, 0, None, [], {}, False, True):
            with self.subTest(value=value):
                self.seed(value)
                result = self.home / "selection.json"
                env = dict(self.env, VOICE_IME_WIZARD_RESULT=str(result))
                defaults = self.run_cli([str(ROOT / "scripts/apply-wizard-config.py"), "--wizard-defaults"], env)
                self.assertIs(json.loads(defaults.stdout)["qwen_cloud_fallback"], value is True)
                # Real numbered-menu fallback: every question receives Enter,
                # not --defaults; an existing true also asks the model question.
                ran = subprocess.run(["bash", str(ROOT / "scripts/config-wizard.sh")],
                                     input="\n" * 16, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertIn("当次音频上传硅基流动", ran.stderr)
                self.assertIs(json.loads(result.read_text())["qwen_cloud_fallback"], value is True)
                self.run_cli([str(ROOT / "scripts/apply-wizard-config.py"), str(result)], env)
                self.assertIs(json.loads(self.path.read_text())["asr"]["qwen3"]["cloud_fallback"], value is True)
                self.assert_runtime_upload(value is True)

    def test_invalid_environment_masks_lower_json_grant_through_wizard(self):
        for raw in ("", "garbage", "false"):
            with self.subTest(raw=raw):
                self.seed(True)
                result = self.home / "selection.json"
                env = dict(self.env, **{CONSENT: raw}, VOICE_IME_WIZARD_RESULT=str(result))
                ran = subprocess.run(["bash", str(ROOT / "scripts/config-wizard.sh")], input="\n" * 16,
                                     env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertIs(json.loads(result.read_text())["qwen_cloud_fallback"], False)
                self.run_cli([str(ROOT / "scripts/apply-wizard-config.py"), str(result)], env)
                self.assert_runtime_upload(False)  # Override is now absent.

    def test_invalid_json_masks_lower_default_true_without_changing_legacy_bool(self):
        defaults = self.home / "defaults.json"
        defaults.write_text(json.dumps({"asr": {"qwen3": {"cloud_fallback": True}}}))
        with mock.patch.object(config, "DEFAULTS_PATH", defaults):
            for value in (None, "false", "garbage", 1, [], {}):
                with self.subTest(value=value):
                    self.seed(value)
                    self.assert_runtime_upload(False)
                    if value == "garbage":
                        self.assertTrue(config.env_bool(CONSENT, False))


if __name__ == "__main__":
    unittest.main()
