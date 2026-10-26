"""Offline helper contract, private atomic storage, and real controlling-TTY IO."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/configure-llm-cloud.py"
spec = importlib.util.spec_from_file_location("configure_llm_cloud", HELPER)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
VALID = {"base_url": "https://provider.test/v1", "model": "model-x", "api_key": "fake-private-key"}


class ConfigureLlmCloudTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="llm-helper-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.path = self.home / "config/ibus-voice-ime/llm.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith("VOICE_IME_")}
        env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config"),
                   VOICE_IME_LLM_CONFIG=str(self.path), PYTHONDONTWRITEBYTECODE="1")
        self.env = env
        self.patch = mock.patch.dict(os.environ, env, clear=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def seed(self, data=VALID, mode=0o600):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.path.chmod(mode)

    def run_main(self, lines="\n\n\n\n", key="", argv=()):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("builtins.open", return_value=io.StringIO(lines)), \
             mock.patch.object(helper.getpass, "getpass", return_value=key), \
             mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr), \
             mock.patch("urllib.request.urlopen", side_effect=AssertionError("no network")):
            code = helper.main(list(argv))
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn(VALID["api_key"], stderr.getvalue())
        return code, stderr.getvalue()

    def test_skip_flags_before_tty_config_or_directory_access(self):
        for args in (("--dry-run",), ("--non-interactive",), ("--dry-run", "--non-interactive")):
            with mock.patch("builtins.open", side_effect=AssertionError("no TTY")), \
                 mock.patch.object(helper.llm_cloud_config, "config_path", side_effect=AssertionError("no config")), \
                 mock.patch.object(helper.getpass, "getpass", side_effect=AssertionError("no secret")), \
                 mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(helper.main(args), 0)
        self.assertFalse(self.path.parent.exists())

    def test_no_tty_is_fast_exit_two_and_never_reads_config(self):
        with mock.patch("builtins.open", side_effect=OSError), \
             mock.patch.object(helper.llm_cloud_config, "config_path", side_effect=AssertionError), \
             mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(helper.main([]), 2)
        self.assertFalse(self.path.parent.exists())

    def test_new_config_empty_key_fails_without_creating_directories(self):
        code, error = self.run_main("https://provider.test/v1\nmodel-x\n4096\n512\n")
        self.assertEqual(code, 1)
        self.assertIn("未提供 API Key", error)
        self.assertFalse(self.path.parent.exists())

    def test_new_config_and_optional_budget(self):
        code, _ = self.run_main("https://provider.test/v1\nmodel-x\n4096\n512\n", VALID["api_key"])
        self.assertEqual(code, 0)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["max_input_tokens"], 4096)
        self.assertEqual(data["max_tokens"], 512)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_empty_answers_preserve_custom_fields_and_disabled_state(self):
        data = dict(VALID, enabled=False, timeout=33, max_tokens=888, max_input_tokens=9000,
                    extra_body={"thinking": {"type": "disabled"}}, prompts={"system": "自定义"}, future=[1, 2])
        self.seed(data)
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(json.loads(self.path.read_text()), data)

    def test_clear_budget_and_keep_stricter_mode(self):
        self.seed(dict(VALID, max_input_tokens=4096), mode=0o400)
        self.assertEqual(self.run_main("\n\n-\n\n")[0], 0)
        self.assertNotIn("max_input_tokens", json.loads(self.path.read_text()))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o400)

    def test_invalid_fields_preserve_exact_old_bytes_and_mode(self):
        for answer in ("0", "-1", "2.5", "true"):
            self.seed()
            before = self.path.read_bytes()
            self.assertEqual(self.run_main(f"\n\n{answer}\n\n")[0], 1)
            self.assertEqual(self.path.read_bytes(), before)
        for answer in ("15", "65537", "999999999", "2.5", "50000.0", "true", "-1", "1e4", "５００００"):
            with self.subTest(max_tokens=answer):
                self.assertEqual(self.run_main(f"\n\n\n{answer}\n")[0], 1)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_output_budget_boundary_values_saved_without_clamping(self):
        for value in (16, 8192, 8193, 50000, 65536):
            with self.subTest(max_tokens=value):
                self.seed()
                self.assertEqual(self.run_main(f"\n\n\n{value}\n")[0], 0)
                self.assertEqual(json.loads(self.path.read_text())["max_tokens"], value)

    def test_cancellation_preserves_old_file(self):
        self.seed()
        before = self.path.read_bytes()
        self.assertEqual(self.run_main("")[0], 130)
        with mock.patch("builtins.open", return_value=io.StringIO("\n" * 4)), \
             mock.patch.object(helper.getpass, "getpass", side_effect=KeyboardInterrupt), \
             mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(helper.main([]), 130)
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_existing_json_not_replaced(self):
        self.seed()
        for raw in ("{broken", "[]", "null"):
            self.path.write_text(raw)
            self.assertEqual(self.run_main()[0], 1)
            self.assertEqual(self.path.read_text(), raw)

    def test_reject_target_and_ancestor_symlinks_and_special_files(self):
        target = self.home / "target"
        target.write_text(json.dumps(VALID))
        self.path.parent.mkdir(parents=True)
        self.path.symlink_to(target)
        self.assertEqual(self.run_main()[0], 1)
        self.assertEqual(json.loads(target.read_text()), VALID)
        # Remove only the test-owned path whose identity/type was just checked.
        self.assertTrue(self.path.is_symlink())
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertEqual(self.run_main()[0], 1)
        self.assertTrue(stat.S_ISFIFO(self.path.stat().st_mode))
        self.path = self.home / "linked/llm.json"
        (self.home / "linked").symlink_to(target.parent, target_is_directory=True)
        os.environ["VOICE_IME_LLM_CONFIG"] = str(self.path)
        self.assertEqual(self.run_main()[0], 1)

    def test_reject_hardlinks_and_writable_parent(self):
        self.seed()
        os.link(self.path, self.home / "hardlink")
        self.assertEqual(self.run_main()[0], 1)
        self.path.parent.chmod(0o777)
        self.assertEqual(self.run_main()[0], 1)

    def test_reject_repository_and_general_config_paths(self):
        for path in (ROOT / "llm-private-test.json", self.home / "config.json", self.home / "general-private.json"):
            with mock.patch.dict(os.environ, VOICE_IME_LLM_CONFIG=str(path), VOICE_IME_CONFIG=str(self.home / "general-private.json")):
                self.assertEqual(self.run_main()[0], 1)
            self.assertFalse(path.exists())

    def test_real_tty_rejects_current_other_git_and_linked_worktree_targets(self):
        from tests.controlling_tty import ControllingTTY

        git_env = dict(self.env, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_AUTHOR_NAME='test', GIT_COMMITTER_NAME='test',
                       GIT_AUTHOR_EMAIL='test@example.invalid', GIT_COMMITTER_EMAIL='test@example.invalid')
        other = self.home / 'other-repo'
        linked = self.home / 'linked-worktree'
        other.mkdir()
        for args in (['init', '-b', 'test'], ['commit', '--allow-empty', '-m', 'test'],
                     ['worktree', 'add', '-b', 'linked', str(linked)]):
            ran = subprocess.run(['git', '-C', str(other), *args], env=git_env,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertTrue((other / '.git').is_dir())
        self.assertTrue((linked / '.git').is_file())
        targets = (ROOT / 'consent-test-private/llm.json',
                   other / 'private/llm.json', linked / 'private/llm.json')
        for target in targets:
            with self.subTest(target=target):
                env = dict(self.env, VOICE_IME_LLM_CONFIG=str(target))
                with ControllingTTY([sys.executable, str(HELPER)], env=env) as tty:
                    self.assertEqual(tty.finish(), 1, tty.text())
                    self.assertIn('拒绝将私有 LLM 配置写入仓库', tty.text())
                    self.assertNotIn('API Key（隐藏输入', tty.text())
                    self.assertNotIn(VALID['api_key'], tty.text())
                self.assertFalse(target.parent.exists())
        # A separate private path still succeeds through the same real terminal.
        with ControllingTTY([sys.executable, str(HELPER)], env=self.env) as tty:
            for marker, answer in (('base_url（', 'https://provider.test/v1'), ('model（', 'model-x'),
                                   ('max_input_tokens 输入', ''), ('max_tokens 输出', '')):
                tty.expect(marker)
                tty.send((answer + '\n').encode())
            tty.expect('API Key（隐藏输入')
            tty.assert_hidden()
            tty.send((VALID['api_key'] + '\n').encode())
            self.assertEqual(tty.finish(), 0, tty.text())
            self.assertNotIn(VALID['api_key'], tty.text())
        self.assertEqual(json.loads(self.path.read_text())['api_key'], VALID['api_key'])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_empty_answers_keep_optional_null_or_blank_input_budget(self):
        for value in (None, '', ' \t '):
            with self.subTest(value=value):
                data = dict(VALID, enabled=False, max_tokens=50000, max_input_tokens=value)
                self.seed(data)
                self.assertEqual(self.run_main()[0], 0)
                self.assertEqual(json.loads(self.path.read_text()), data)

    def test_write_failure_keeps_old_file_and_cleans_private_temp(self):
        self.seed(mode=0o640)
        before = self.path.read_bytes()
        def fail_replace(source, target, **kwargs):
            info = os.stat(source, dir_fd=kwargs["src_dir_fd"], follow_symlinks=False)
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
            raise OSError("fake-private-key must not escape")
        with mock.patch.object(helper.os, "replace", side_effect=fail_replace):
            self.assertEqual(self.run_main(key="new-fake-key")[0], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_fsync_failure_and_getpass_warning_leave_old_bytes_unchanged(self):
        self.seed()
        before = self.path.read_bytes()
        with mock.patch.object(helper.os, "fsync", side_effect=OSError("private diagnostic")):
            self.assertEqual(self.run_main(key="replacement-fake-key")[0], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        with mock.patch("builtins.open", return_value=io.StringIO("\n" * 4)), \
             mock.patch.object(helper.getpass, "getpass", side_effect=helper.getpass.GetPassWarning("no echo control")), \
             mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(helper.main([]), 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_new_defaults_omit_input_budget_and_preserve_key_on_next_edit(self):
        self.assertEqual(self.run_main("https://provider.test/v1\nmodel-x\n\n\n", VALID["api_key"])[0], 0)
        data = json.loads(self.path.read_text())
        self.assertNotIn("max_input_tokens", data)
        self.assertEqual(data["max_tokens"], 1024)
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(json.loads(self.path.read_text()), data)

    def test_concurrent_file_edit_is_not_overwritten(self):
        self.seed()
        store = helper.ConfigStore(self.path)
        self.addCleanup(store.close)
        store.read()
        self.path.write_text("concurrent edit")
        with self.assertRaises(helper.SafeError):
            store.save(VALID)
        self.assertEqual(self.path.read_text(), "concurrent edit")

    def test_wrapper_help_and_unknown_arguments_never_echo_secret(self):
        for args, code in ((("--help",), 0), (("--api-key", "fake-private-key"), 1)):
            ran = subprocess.run(["bash", str(ROOT / "scripts/setup-llm-cloud.sh"), *args], env=self.env,
                                 capture_output=True, text=True, timeout=5, start_new_session=True)
            self.assertEqual(ran.returncode, code)
            self.assertEqual(ran.stdout, "")
            self.assertNotIn("fake-private-key", ran.stderr)

    def test_real_tty_large_budgets_to_private_config_loader_and_http_payload(self):
        from ibus_voice_ime.text import llm_cloud_config, llm_postprocess

        import fcntl
        import pty
        import termios
        master, slave = pty.openpty()
        def controlling_tty():
            os.setsid()
            fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        proc = subprocess.Popen([sys.executable, str(HELPER)], env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(slave,), preexec_fn=controlling_tty)
        os.close(slave)
        output = bytearray()
        def prompt(text):
            deadline = time.monotonic() + 5
            while text.encode() not in output:
                left = deadline - time.monotonic()
                self.assertGreater(left, 0, output.decode(errors="replace"))
                ready, _, _ = select.select([proc.stderr], [], [], left)
                self.assertTrue(ready)
                chunk = os.read(proc.stderr.fileno(), 4096)
                self.assertTrue(chunk, output.decode(errors="replace"))
                output.extend(chunk)
        try:
            for marker, answer in (("base_url（", "https://provider.test/v1"), ("model（", "glm-5.3"),
                                   ("max_input_tokens 输入", "50000"), ("max_tokens 输出", "50000")):
                prompt(marker)
                os.write(master, (answer + "\n").encode())
            prompt("API Key（隐藏输入")
            self.assertNotIn(VALID["api_key"].encode(), Path(f"/proc/{proc.pid}/cmdline").read_bytes())
            os.write(master, (VALID["api_key"] + "\n").encode())
            stdout, stderr = proc.communicate(timeout=5)
            output.extend(stderr)
            self.assertEqual(proc.returncode, 0, output.decode())
            self.assertEqual(stdout, b"")
            self.assertNotIn(VALID["api_key"].encode(), output)
            echoed = bytearray()
            while select.select([master], [], [], 0)[0]:
                try:
                    echoed.extend(os.read(master, 4096))
                except OSError:
                    break
            self.assertNotIn(VALID["api_key"].encode(), echoed)
            saved = json.loads(self.path.read_text())
            self.assertEqual(saved["api_key"], VALID["api_key"])
            self.assertEqual(saved["max_input_tokens"], 50000)
            self.assertEqual(saved["max_tokens"], 50000)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            cloud = llm_cloud_config.load()
            self.assertIsNotNone(cloud)
            self.assertEqual(cloud.model, "glm-5.3")
            self.assertEqual(cloud.max_input_tokens, 50000)
            self.assertEqual(cloud.max_tokens, 50000)
            text = "完整听写内容与末尾都应保留" * 100
            body = json.dumps({"choices": [{"message": {"content": "完整整理结果"}, "finish_reason": "stop"}]}).encode()
            with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(body)) as send, \
                 mock.patch.object(llm_postprocess, "_log"):
                self.assertEqual(llm_postprocess.refine_with_fallback(text), "完整整理结果")
            send.assert_called_once()
            request = send.call_args.args[0]
            self.assertEqual(request.full_url, "https://provider.test/v1/chat/completions")
            payload = json.loads(request.data)
            self.assertEqual(payload["model"], "glm-5.3")
            self.assertEqual(payload["max_tokens"], 50000)
            self.assertNotIn("max_input_tokens", payload)
            self.assertIn(text, payload["messages"][-1]["content"])
            self.assertFalse(payload["stream"])
            # Same configured 50000 budget still rejects full-message UTF-8
            # overages locally, preserving all text without HTTP or logging.
            over_budget = text * 20 + "末尾验收标记"
            with mock.patch("urllib.request.urlopen") as send, \
                 mock.patch.object(llm_postprocess, "_log") as log:
                self.assertEqual(llm_postprocess.refine_with_fallback(over_budget), over_budget)
            send.assert_not_called()
            log.assert_not_called()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
            os.close(master)


if __name__ == "__main__":
    unittest.main()
