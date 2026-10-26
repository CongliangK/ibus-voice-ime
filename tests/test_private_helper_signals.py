"""Real controlling-PTY cancellation, persistence and caller-state contracts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
import termios
import unittest

from tests.controlling_tty import ControllingTTY

ROOT = Path(__file__).resolve().parents[1]
LLM = ROOT / "scripts/configure-llm-cloud.py"
KEY = "private-helper-FAKE-new-key"
OLD_KEY = "private-helper-FAKE-old-key"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

# Invoke the real main repeatedly with existing caller handlers/wakeup FD.
# Neither getpass nor terminal IO is replaced, and signals come from the parent
# only after the real hidden prompt. The wakeup pipe belongs to the caller.
CALLER = r'''
import os, runpy, signal, sys, termios
kind, root = sys.argv[1:]
sys.path.insert(0, root + '/src')
if kind == 'llm':
    main = runpy.run_path(root + '/scripts/configure-llm-cloud.py')['main']
    args = []
else:
    from ibus_voice_ime.asr.cloud_credentials import main
    args = ['siliconflow', 'configure']
def caller(signum, frame):
    raise AssertionError('temporary handler did not intercept cancellation')
signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
for sig in signals:
    signal.signal(sig, signal.SIG_IGN if sig == signal.SIGHUP else caller)
previous = {sig: signal.getsignal(sig) for sig in signals}
r, w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
old_w = signal.set_wakeup_fd(w)
tty = os.open('/dev/tty', os.O_RDONLY)
attrs = termios.tcgetattr(tty)
fd_count = len(os.listdir('/proc/self/fd'))
try:
    for index, sig in enumerate(signals):
        print('CALL_' + str(index), file=sys.stderr, flush=True)
        assert main(args) == 130
        assert termios.tcgetattr(tty) == attrs, 'full termios changed'
        assert all(signal.getsignal(s) is previous[s] for s in signals)
        assert signal.set_wakeup_fd(w) == w, 'caller wakeup fd replaced'
        assert os.read(r, 100) == bytes([sig]), 'caller wakeup fd not usable'
        assert len(os.listdir('/proc/self/fd')) == fd_count, 'helper leaked fd'
    # The unchanged wakeup FD remains usable after the helper, too.
    signal.signal(signal.SIGUSR1, lambda signum, frame: None)
    os.kill(os.getpid(), signal.SIGUSR1)
    assert os.read(r, 100) == bytes([signal.SIGUSR1])
    print('CALLER_RESTORED', file=sys.stderr, flush=True)
finally:
    signal.set_wakeup_fd(old_w)
    os.close(tty)
    os.close(r)
    os.close(w)
'''


class PrivateHelperSignalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="private-helper-signals-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def environment(self, kind, existing):
        home = Path(tempfile.mkdtemp(dir=self.base))
        path = home / "config/ibus-voice-ime" / ("llm.json" if kind == "llm" else "asr-secrets.json")
        before = None
        if existing:
            path.parent.mkdir(parents=True)
            data = ({"enabled": False, "base_url": "http://127.0.0.1:9/v1",
                     "model": "test-model", "api_key": OLD_KEY, "max_tokens": 50000,
                     "max_input_tokens": 50000, "future": {"keep": 42}} if kind == "llm" else
                    {"version": 1, "siliconflow": {"api_key": OLD_KEY}, "future": {"keep": 42}})
            path.write_text(json.dumps(data) + "\n")
            path.chmod(0o600)
            before = path.read_bytes()
        env = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", HOME=str(home),
                   XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
                   XDG_DATA_HOME=str(home / "data"), XDG_RUNTIME_DIR=str(home / "run"),
                   TMPDIR=str(home / "tmp"), PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=str(ROOT / "src"))
        for directory in (home / "run", home / "tmp"):
            directory.mkdir(mode=0o700)
        return env, path, before

    def command(self, kind):
        return ([sys.executable, str(LLM)] if kind == "llm" else
                [sys.executable, "-m", "ibus_voice_ime.asr.cloud_credentials", "siliconflow", "configure"])

    def hidden_prompt(self, tty, kind):
        if kind == "llm":
            for prompt, value in (("base_url（", b"http://127.0.0.1:9/v1\n"),
                                  ("model（", b"test-model\n"),
                                  ("max_input_tokens 输入", b"50000\n"),
                                  ("max_tokens 输出", b"50000\n")):
                tty.expect(prompt)
                tty.send(value)
        tty.expect("API Key（隐藏输入")
        tty.assert_hidden()
        self.assertTrue(termios.tcgetattr(tty.slave)[3] & termios.ICANON)
        argv = Path(f"/proc/{tty.process.pid}/cmdline").read_bytes()
        for secret in (KEY, OLD_KEY):
            self.assertNotIn(secret.encode(), argv)

    def assert_no_secrets(self, tty):
        for secret in (KEY, OLD_KEY):
            self.assertNotIn(secret, tty.text())
        self.assertNotIn("Traceback", tty.text())
        self.assertEqual(bytes(tty.output["stdout"]), b"")

    def assert_unchanged(self, path, before):
        if before is None:
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.exists())
        else:
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_single_signals_restore_full_terminal_without_more_input(self):
        for kind in ("llm", "asr"):
            for existing in (False, True):
                for sig in SIGNALS:
                    with self.subTest(kind=kind, existing=existing, sig=sig.name):
                        env, path, before = self.environment(kind, existing)
                        with ControllingTTY(self.command(kind), env=env) as tty:
                            self.hidden_prompt(tty, kind)
                            tty.send(KEY.encode())  # unfinished, hidden key; no newline
                            os.kill(tty.process.pid, sig)  # exactly one signal, no extra input
                            self.assertEqual(tty.finish(timeout=3), 130, tty.text())
                            self.assert_no_secrets(tty)
                        self.assert_unchanged(path, before)

    def test_normal_empty_eof_and_terminal_ctrl_c(self):
        for kind in ("llm", "asr"):
            for existing in (False, True):
                for action in ("normal", "empty", "eof", "ctrl-c"):
                    with self.subTest(kind=kind, existing=existing, action=action):
                        env, path, before = self.environment(kind, existing)
                        with ControllingTTY(self.command(kind), env=env) as tty:
                            self.hidden_prompt(tty, kind)
                            tty.send({"normal": (KEY + "\n").encode(), "empty": b"\n",
                                      "eof": b"\x04", "ctrl-c": b"\x03"}[action])
                            expected = (130 if action == "ctrl-c" or action == "eof" and kind == "llm"
                                        else 1 if action == "eof" or action == "empty" and not existing else 0)
                            self.assertEqual(tty.finish(timeout=3), expected, tty.text())
                            self.assert_no_secrets(tty)
                        if action == "normal":
                            data = json.loads(path.read_text())
                            self.assertEqual(data["api_key"] if kind == "llm" else data["siliconflow"]["api_key"], KEY)
                            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                            if existing:
                                self.assertEqual(data["future"], {"keep": 42})
                            if kind == "llm":
                                self.assertEqual(data["max_tokens"], 50000)
                                self.assertEqual(data["max_input_tokens"], 50000)
                                self.assertIs(data["enabled"], not existing)
                        elif action == "empty" and existing and kind == "llm":
                            self.assertEqual(json.loads(path.read_text()), json.loads(before))
                            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                        else:
                            self.assert_unchanged(path, before)

    def test_reused_real_main_restores_caller_handlers_wakeup_fd_and_fds(self):
        for kind in ("llm", "asr"):
            with self.subTest(kind=kind):
                env, path, before = self.environment(kind, True)
                with ControllingTTY([sys.executable, "-c", CALLER, kind, str(ROOT)], env=env) as tty:
                    for index, sig in enumerate(SIGNALS):
                        tty.expect("CALL_" + str(index))
                        self.hidden_prompt(tty, kind)
                        os.kill(tty.process.pid, sig)
                    self.assertEqual(tty.finish(timeout=3), 0, tty.text())
                    self.assertIn("CALLER_RESTORED", tty.text())
                    self.assert_no_secrets(tty)
                self.assert_unchanged(path, before)

    def test_nested_signal_scopes_restore_outer_and_original_handlers(self):
        from ibus_voice_ime.asr import cloud_credentials
        llm = runpy.run_path(str(LLM))
        signals = {sig: signal.getsignal(sig) for sig in SIGNALS}
        fd_count = len(os.listdir("/proc/self/fd"))
        for outer, inner in ((llm["_hidden_input_signals"], cloud_credentials._hidden_input_signals),
                             (cloud_credentials._hidden_input_signals, llm["_hidden_input_signals"])):
            for sig in SIGNALS:
                with outer():
                    handlers = {s: signal.getsignal(s) for s in SIGNALS}
                    with self.assertRaises(KeyboardInterrupt):
                        with inner():
                            os.kill(os.getpid(), sig)
                    self.assertTrue(all(signal.getsignal(s) is handlers[s] for s in SIGNALS))
                self.assertTrue(all(signal.getsignal(s) is signals[s] for s in SIGNALS))
        self.assertEqual(len(os.listdir("/proc/self/fd")), fd_count)


if __name__ == "__main__":
    unittest.main()
