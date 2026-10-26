"""Run the real startup shell against fake BWS/engine in a disposable clone."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ibus_voice_ime.asr import cloud_bws_wrapper as wrapper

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
        engine.write_text('''import json, os, sys, time
from pathlib import Path
from ibus_voice_ime.asr.cloud_credentials import _resolve
try:
    key, source = _resolve()
except RuntimeError:
    key, source = "", "invalid"
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({"event":"engine", "source":source, "ready":bool(key)}) + "\\n")
time.sleep(float(os.environ.get("ENGINE_SLEEP", "0")))
sys.exit(int(os.environ.get("ENGINE_EXIT", "0")))
''')
        bws = self.root / "scripts/bws"
        bws.write_text('''#!/usr/bin/python3
import json, os, signal, subprocess, sys
from pathlib import Path
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({"event": "bws"}) + "\\n")
# Record argv (never secret values) to assert both command boundaries.
Path(os.environ["BWS_ARGV"]).write_text(json.dumps(sys.argv))
if os.environ.get("BWS_HANG") == "1":
    Path(os.environ["BWS_PID"]).write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.pause()
if os.environ.get("BWS_FAIL") == "1":
    print("fake-bws-secret fake-bws-token", file=sys.stderr)
    raise SystemExit(44)
os.environ["CUSTOM_ASR_SECRET"] = "fake-bws-secret"
if os.environ.get("BWS_DESCENDANT") == "1":
    child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
    Path(os.environ["BWS_PID"]).write_text(str(child.pid))
if os.environ.get("BWS_BAD_JSON") == "1":
    print("fake-bws-secret not valid JSON")
    raise SystemExit(0)
os.execvp("bash", ["bash", "-c", sys.argv[-1]])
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
            "XDG_DATA_HOME": str(self.home / "data"), "XDG_CACHE_HOME": str(self.home / "cache"),
            "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
            "VOICE_IME_CONFIG": str(self.home / "config.json"),
            "VOICE_IME_BWS_ENV_FILE": str(self.bws_env),
            "VOICE_IME_ASR_BACKEND": "qwen3-asr", "VOICE_IME_QWEN_ASR_CLOUD_FALLBACK": "1",
            "VOICE_IME_SILICONFLOW_API_KEY_SECRET": "CUSTOM_ASR_SECRET",
            "EVENTS": str(self.events),
            "BWS_ARGV": str(self.home / "bws-argv.json"),
            "BWS_PID": str(self.home / "bws.pid"),
            "VOICE_IME_OPTIONAL_BWS_TIMEOUT": "0.3",
        }

    def run_engine(self, **env):
        self.events.write_text("")
        started = time.monotonic()
        result = subprocess.run(["bash", str(self.root / "run-engine.sh")], env=dict(self.env, **env), text=True, capture_output=True, timeout=10)
        self.elapsed = time.monotonic() - started
        events = [json.loads(line) for line in self.events.read_text().splitlines()]
        log = (self.home / ".local/share/ibus-voice-ime/engine.log").read_text()
        argv = self.home / "bws-argv.json"
        captured = log + result.stdout + result.stderr + self.events.read_text()
        if argv.exists():
            captured += argv.read_text()
        for key in ("fake-bws-secret", "fake-explicit-key", "fake-bws-token"):
            self.assertNotIn(key, captured)
        self.assertEqual(sum(event["event"] == "engine" for event in events), 1)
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

    def test_hung_bws_is_killed_and_reaped_before_local_start(self):
        code, events = self.run_engine(BWS_HANG="1")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1], {"event": "engine", "source": "none", "ready": False})
        self.assertLess(self.elapsed, 3)
        pid = int((self.home / "bws.pid").read_text())
        self.assertFalse(Path(f"/proc/{pid}").exists(), "BWS child must be waited, not left as a zombie")

    def test_cancelling_credential_stage_reaps_bws_without_launching_engine(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                self.events.write_text("")
                pid_path = self.home / "bws.pid"
                pid_path.unlink(missing_ok=True)
                proc = subprocess.Popen(
                    ["bash", str(self.root / "run-engine.sh")],
                    env=dict(self.env, BWS_HANG="1", VOICE_IME_OPTIONAL_BWS_TIMEOUT="5"),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                bws_pid = None
                try:
                    deadline = time.monotonic() + 3
                    while not pid_path.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(pid_path.exists(), "fake BWS must reach the credential stage")
                    bws_pid = int(pid_path.read_text())
                    proc.send_signal(sig)
                    out, err = proc.communicate(timeout=3)
                    self.assertEqual(proc.returncode, 128 + sig)
                    self.assertFalse(Path(f"/proc/{bws_pid}").exists(), "cancelled BWS must be reaped")
                    events = [json.loads(line) for line in self.events.read_text().splitlines()]
                    self.assertEqual(events, [{"event": "bws"}])
                    for secret in ("fake-bws-secret", "fake-bws-token"):
                        self.assertNotIn(secret, out + err)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate(timeout=3)
                    if bws_pid is not None:
                        try:
                            os.killpg(bws_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_hung_exporter_descendant_does_not_keep_pipe_or_local_start_blocked(self):
        code, events = self.run_engine(BWS_DESCENDANT="1")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["event"], "engine")
        self.assertLess(self.elapsed, 3)
        pid = int((self.home / "bws.pid").read_text())
        stat = Path(f"/proc/{pid}/stat")
        self.assertTrue(not stat.exists() or stat.read_text().split(") ", 1)[1].startswith("Z"), "descendant must not remain running")

    def test_bad_credential_output_is_silent_local_fallback(self):
        code, events = self.run_engine(BWS_BAD_JSON="1")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1], {"event": "engine", "source": "none", "ready": False})

    def test_long_lived_engine_outlasts_credential_budget_and_propagates_exit(self):
        for credentials in ({}, {"BWS_FAIL": "1"}, {"BWS_HANG": "1"}):
            with self.subTest(credentials=credentials):
                code, events = self.run_engine(ENGINE_SLEEP="0.8", ENGINE_EXIT="9", **credentials)
                self.assertEqual(code, 9)
                self.assertGreater(self.elapsed, 0.8)
                self.assertLess(self.elapsed, 3)
                self.assertEqual(len(events), 2)

    def test_shell_env_authorization_uses_strict_runtime_policy(self):
        (self.home / "config.json").write_text('{"asr":{"qwen3":{"cloud_fallback":true}}}')
        for value in ("", "garbage", "2", "enabled", "false", "1", " True ", "YES", "on"):
            with self.subTest(value=value):
                code, events = self.run_engine(VOICE_IME_QWEN_ASR_CLOUD_FALLBACK=value)
                self.assertEqual(code, 0)
                expected = value.strip().lower() in {"1", "true", "yes", "on"}
                self.assertEqual(any(event["event"] == "bws" for event in events), expected)

    def test_shell_json_authorization_only_accepts_true(self):
        self.env.pop("VOICE_IME_QWEN_ASR_CLOUD_FALLBACK")
        for value in (None, "true", "garbage", 1, [], {"enabled": True}, False, True):
            with self.subTest(value=value):
                (self.home / "config.json").write_text(json.dumps({"asr": {"qwen3": {"cloud_fallback": value}}}))
                code, events = self.run_engine()
                self.assertEqual(code, 0)
                self.assertEqual(any(event["event"] == "bws" for event in events), value is True)

    def test_untrusted_secret_name_is_not_executed(self):
        marker = self.home / "injection-was-executed"
        code, events = self.run_engine(VOICE_IME_SILICONFLOW_API_KEY_SECRET=f"$(touch {marker})")
        self.assertEqual(code, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(events[-1], {"event": "engine", "source": "invalid", "ready": False})


class CredentialBudgetTest(unittest.TestCase):
    def test_timeout_is_finite_small_and_configurable(self):
        for raw, expected in (("", 2), ("garbage", 2), ("nan", 2), ("inf", 2), ("0", 2), ("-1", 2), ("11", 2), ("0.1", 0.1), ("3", 3), ("10", 10)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {"VOICE_IME_OPTIONAL_BWS_TIMEOUT": raw}):
                self.assertEqual(wrapper.credential_timeout(), expected)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(wrapper.credential_timeout(), 2)

    def test_credential_signal_handlers_are_restored_before_engine_exec(self):
        before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                proc = mock.Mock(pid=123456, returncode=0)
                proc.communicate.side_effect = (
                    [subprocess.TimeoutExpired("fake-bws", 0.1), (b"", None)]
                    if timeout else [(b'"fake-bws-secret"', None), (b"", None)]
                )

                def execute(*_args):
                    self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)
                    raise SystemExit(0)

                with mock.patch.dict(os.environ, {}), mock.patch.object(wrapper.subprocess, "Popen", return_value=proc), mock.patch.object(wrapper.os, "killpg") as kill_group, mock.patch.object(wrapper.os, "execv", side_effect=execute), mock.patch.object(wrapper.config, "env_str", return_value="TEST_SECRET"):
                    with self.assertRaises(SystemExit):
                        wrapper.main(["project", "/fake/python", "/fake/engine"])
                    kill_group.assert_called_once_with(123456, signal.SIGKILL)
                    self.assertEqual(proc.communicate.call_count, 2)

    def test_missing_bws_is_best_effort_and_engine_executes_once(self):
        with mock.patch.object(wrapper.subprocess, "Popen", side_effect=FileNotFoundError), mock.patch.object(wrapper.os, "execv", side_effect=SystemExit(0)) as execute, mock.patch.object(wrapper.config, "env_str", return_value="SILICONFLOW_API_KEY"):
            with self.assertRaises(SystemExit):
                wrapper.main(["project", "/fake/python", "/fake/engine", "arg"])
            execute.assert_called_once_with("/fake/python", ["/fake/python", "/fake/engine", "arg"])


if __name__ == "__main__":
    unittest.main()
