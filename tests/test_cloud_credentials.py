"""Hermetic ASR credential protocol and real controlling-PTY regression tests."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ibus_voice_ime import config
from ibus_voice_ime.asr import cloud_credentials as creds, cloud_bws_wrapper as bws


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "VOICE_IME_CONFIG": str(self.root / "config.json"),
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        config.reload()
        self.addCleanup(config.reload)
        self.path = self.root / "xdg/ibus-voice-ime/asr-secrets.json"

    def write(self, data, mode=0o600):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.path.chmod(0o600)
        self.path.write_text(json.dumps(data))
        self.path.chmod(mode)

    def cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            code = creds.main(["siliconflow", *args])
        return code, out.getvalue(), err.getvalue()

    def test_default_path_and_missing_status_no_directory_creation(self):
        self.assertEqual(creds._path(), self.path)
        self.assertEqual(creds.resolve_siliconflow_api_key(), "")
        code, out, _ = self.cli("status")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {"status": "missing", "source": "none"})
        self.assertFalse(self.path.parent.exists())

    def test_xdg_fallback_and_override(self):
        os.environ.pop("XDG_CONFIG_HOME")
        self.assertEqual(creds._path(), self.root / ".config/ibus-voice-ime/asr-secrets.json")
        os.environ["VOICE_IME_ASR_SECRETS_CONFIG"] = str(self.root / "custom.json")
        creds.save_siliconflow_api_key("fake-override")
        self.assertEqual(creds.resolve_siliconflow_api_key(), "fake-override")

    def test_save_private_atomic_and_preserves_unknown_fields(self):
        self.write({"version": 1, "future": {"secret": "private-future"}, "siliconflow": {"api_key": "old-fake", "future": 9}})
        old = self.path.stat().st_ino
        code, out, err = self.cli("save", stdin="fake-new\n")
        self.assertEqual(code, 0)
        self.assertNotIn("fake-new", out + err)
        self.assertNotEqual(self.path.stat().st_ino, old)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["future"], {"secret": "private-future"})
        self.assertEqual(data["siliconflow"], {"api_key": "fake-new", "future": 9})
        self.assertEqual(self.cli("status")[:2], (0, '{"status": "ready", "source": "file"}\n'))

    def test_new_directories_private_even_with_permissive_umask(self):
        old = os.umask(0)
        try:
            creds.save_siliconflow_api_key("fake")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_resolution_precedence_and_custom_injected_env(self):
        self.write({"version": 1, "siliconflow": {"api_key": "fake-file"}})
        os.environ["VOICE_IME_SILICONFLOW_API_KEY_SECRET"] = "CUSTOM_ASR_SECRET"
        os.environ["CUSTOM_ASR_SECRET"] = "fake-injected"
        self.assertEqual(creds._resolve(), ("fake-injected", "secret_env"))
        os.environ["SILICONFLOW_API_KEY"] = "fake-generic"
        self.assertEqual(creds.resolve_siliconflow_api_key(), "fake-generic")
        os.environ["VOICE_IME_SILICONFLOW_API_KEY"] = "fake-explicit"
        self.assertEqual(creds.resolve_siliconflow_api_key(), "fake-explicit")

    def test_env_override_does_not_open_invalid_file(self):
        self.write({"version": 99}, mode=0o644)
        os.environ["SILICONFLOW_API_KEY"] = "fake-env"
        self.assertEqual(creds.resolve_siliconflow_api_key(), "fake-env")

    def test_configured_secret_name_is_not_shell_code(self):
        os.environ["VOICE_IME_SILICONFLOW_API_KEY_SECRET"] = "$(touch nope)"
        with self.assertRaises(creds.CredentialError):
            creds.resolve_siliconflow_api_key()
        self.assertFalse((self.root / "nope").exists())

    def test_reject_unsafe_file_without_changing_it(self):
        for mode in (0o644, 0o660, 0o400, 0o700):
            with self.subTest(mode=mode):
                self.write({"version": 1, "siliconflow": {"api_key": "fake-old"}}, mode)
                before = self.path.read_bytes()
                self.assertEqual(self.cli("status")[0], 2)
                self.assertEqual(self.cli("save", stdin="fake-new")[0], 2)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), mode)

    def test_reject_invalid_json_version_and_provider(self):
        for data in ([], {"version": True}, {"version": 2}, {"version": 1, "siliconflow": []}, {"version": 1, "siliconflow": {"api_key": 4}}):
            with self.subTest(data=data):
                self.write(data)
                before = self.path.read_bytes()
                self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)
                self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text('{broken')
        self.assertEqual(self.cli("status")[0], 2)

    def test_reject_key_control_characters_and_overlong_input(self):
        for value in ("", "key\nsecret", "key\x00secret", "x" * 16385):
            with self.subTest(length=len(value)):
                self.assertEqual(self.cli("save", stdin=value)[0], 2)
        self.assertFalse(self.path.exists())

    def test_reject_file_symlink_hardlink_fifo_and_directory(self):
        target = self.root / "target.json"
        target.write_text('{"version":1}')
        target.chmod(0o600)
        self.path.parent.mkdir(parents=True)
        for kind in ("symlink", "hardlink", "fifo", "directory"):
            with self.subTest(kind=kind):
                if kind == "symlink": self.path.symlink_to(target)
                elif kind == "hardlink": os.link(target, self.path)
                elif kind == "fifo": os.mkfifo(self.path, 0o600)
                else: self.path.mkdir()
                self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)
                if kind == "directory": self.path.rmdir()
                else: self.path.unlink()
                self.assertEqual(target.read_text(), '{"version":1}')

    def test_reject_symlink_parent_and_writable_directory(self):
        actual = self.root / "actual"
        actual.mkdir()
        (self.root / "xdg").symlink_to(actual, target_is_directory=True)
        self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)
        self.assertEqual(list(actual.iterdir()), [])
        (self.root / "xdg").unlink()
        self.path.parent.mkdir(parents=True)
        self.path.parent.chmod(0o777)
        self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)

    def test_refuse_ordinary_config_and_own_source_tree_targets(self):
        ordinary = self.root / 'general-settings.json'
        ordinary.write_text('{"untouched": true}')
        os.environ['VOICE_IME_CONFIG'] = str(ordinary)
        source_snapshot = self.root / 'source-snapshot'
        own_target = source_snapshot / 'credentials.json'
        for path in (self.root / 'config.json', ordinary, own_target):
            with self.subTest(path=path), mock.patch.object(creds, '_ROOT', source_snapshot), mock.patch.dict(os.environ, VOICE_IME_ASR_SECRETS_CONFIG=str(path)):
                before = path.read_bytes() if path.exists() else None
                code, out, err = self.cli('save', stdin='fake-private-key')
                self.assertEqual(code, 2)
                self.assertEqual(out, '')
                self.assertNotIn('fake-private-key', err)
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                self.assertEqual(self.cli('status')[:2], (2, '{"status": "invalid", "source": "none"}\n'))

    def test_refuse_other_git_checkouts_and_linked_worktree_markers(self):
        for kind in ('directory', 'file'):
            with self.subTest(kind=kind):
                checkout = self.root / kind
                checkout.mkdir()
                marker = checkout / '.git'
                if kind == 'directory':
                    marker.mkdir()
                else:
                    marker.write_text('gitdir: /test-only/linked-worktree')
                target = checkout / 'nested/credentials.json'
                with mock.patch.dict(os.environ, VOICE_IME_ASR_SECRETS_CONFIG=str(target)):
                    self.assertEqual(self.cli('save', stdin='fake-repo-key')[0], 2)
                self.assertFalse(target.parent.exists())
                target.parent.mkdir()
                target.write_text('{"version": 1, "future": 42}')
                target.chmod(0o600)
                before = target.read_bytes()
                with mock.patch.dict(os.environ, VOICE_IME_ASR_SECRETS_CONFIG=str(target)):
                    self.assertEqual(self.cli('save', stdin='fake-repo-key')[0], 2)
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_parser_never_echoes_unknown_options_actions_or_providers(self):
        for args in (('siliconflow', 'configure', '--api-key', 'fake-argv-key'),
                     ('siliconflow', 'fake-argv-key'), ('fake-argv-key', 'status')):
            with self.subTest(args=args):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, 'stdout', out), mock.patch.object(sys, 'stderr', err):
                    with self.assertRaises(SystemExit) as stopped:
                        creds.main(args)
                self.assertEqual(stopped.exception.code, 2)
                self.assertEqual(out.getvalue(), '')
                self.assertNotIn('fake-argv-key', err.getvalue())
                self.assertIn('参数错误', err.getvalue())

    def test_atomic_replace_failure_keeps_old_file_and_removes_temp(self):
        self.write({"version": 1, "siliconflow": {"api_key": "fake-old"}})
        before = self.path.read_bytes()
        with mock.patch.object(creds.os, "replace", side_effect=OSError("fake failure")):
            self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_wrong_owner_rejected(self):
        self.write({"version": 1})
        with mock.patch.object(creds.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.cli("save", stdin="new-fake")[0], 2)

    def test_configure_skip_never_reads_file_opens_tty_or_creates_directory(self):
        with mock.patch.object(creds, "_resolve", side_effect=AssertionError), mock.patch("builtins.open", side_effect=AssertionError):
            for flag in ("--dry-run", "--non-interactive"):
                self.assertEqual(self.cli("configure", flag)[0], 0)
        self.assertFalse(self.path.parent.exists())

    def configure(self, value):
        tty = io.StringIO()
        with mock.patch("builtins.open", return_value=tty), mock.patch.object(creds.getpass, "getpass", side_effect=value if isinstance(value, BaseException) else None, return_value=value):
            return self.cli("configure")

    def test_configure_missing_cancel_and_existing_enter(self):
        self.assertEqual(self.configure("")[0], 1)
        self.assertFalse(self.path.exists())
        self.write({"version": 1, "siliconflow": {"api_key": "fake-old"}, "future": 5})
        before = self.path.read_bytes()
        self.assertEqual(self.configure("")[0], 0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_configure_interrupt_or_no_tty_keeps_old_file(self):
        self.write({"version": 1, "siliconflow": {"api_key": "fake-old"}})
        before = self.path.read_bytes()
        self.assertEqual(self.configure(KeyboardInterrupt())[0], 130)
        self.assertEqual(self.configure(EOFError())[0], 1)
        with mock.patch("builtins.open", side_effect=OSError):
            self.assertEqual(self.cli("configure")[0], 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_configure_saves_hidden_input_without_stdout_secret(self):
        code, out, err = self.configure("fake-hidden")
        self.assertEqual(code, 0)
        self.assertNotIn("fake-hidden", out + err)
        self.assertEqual(creds.resolve_siliconflow_api_key(), "fake-hidden")

    def test_real_cli_save_and_status_secret_never_in_argv_or_output(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONDONTWRITEBYTECODE="1")
        command = [sys.executable, "-m", "ibus_voice_ime.asr.cloud_credentials", "siliconflow"]
        saved = subprocess.run([*command, "save"], input="fake-from-stdin\n", text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertNotIn("fake-from-stdin", saved.stdout + saved.stderr)
        status = subprocess.run([*command, "status"], text=True, capture_output=True, env=env, timeout=5)
        self.assertEqual(status.returncode, 0)
        self.assertEqual(json.loads(status.stdout), {"status": "ready", "source": "file"})


class OptionalBwsTest(unittest.TestCase):
    def test_bws_failure_starts_local_engine_once(self):
        for failure in (subprocess.CompletedProcess([], 1), OSError("missing")):
            with self.subTest(failure=failure), mock.patch.object(bws.subprocess, "run", side_effect=failure if isinstance(failure, OSError) else None, return_value=failure), mock.patch.object(bws.os, "execv", side_effect=SystemExit(0)) as execute:
                with self.assertRaises(SystemExit):
                    bws.main(["project", "/fake/python", "/fake/engine", "arg"])
                execute.assert_called_once_with("/fake/python", ["/fake/python", "/fake/engine", "arg"])

    def test_started_engine_failure_never_restarts_engine(self):
        def run(command, **kwargs):
            import shlex
            script = shlex.split(command[-1])
            Path(script[2].rstrip(";")).touch()
            return subprocess.CompletedProcess(command, 7)
        with mock.patch.object(bws.subprocess, "run", side_effect=run), mock.patch.object(bws.os, "execv") as execute:
            self.assertEqual(bws.main(["project", "/fake/python", "/fake/engine"]), 7)
            execute.assert_not_called()


class CredentialsPtyTest(unittest.TestCase):
    """Exercise the real /dev/tty and getpass, with stdin deliberately a pipe."""

    def setUp(self):
        from tests.controlling_tty import ControllingTTY
        self.tty_driver = ControllingTTY
        temporary = tempfile.TemporaryDirectory(prefix='credentials-pty-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / '.config/ibus-voice-ime/asr-secrets.json'
        self.env = {
            'PATH': os.environ.get('PATH', os.defpath), 'LANG': 'C.UTF-8',
            'HOME': str(self.root), 'XDG_CONFIG_HOME': str(self.root / '.config'),
            'XDG_DATA_HOME': str(self.root / '.local/share'),
            'XDG_CACHE_HOME': str(self.root / '.cache'),
            'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.command = [sys.executable, '-m', 'ibus_voice_ime.asr.cloud_credentials',
                        'siliconflow', 'configure']

    def seed(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({'version': 1, 'siliconflow': {'api_key': 'fake-old-key'}, 'future': 42}))
        self.path.chmod(0o600)

    def configure(self, answer, expected):
        with self.tty_driver(self.command, env=self.env) as tty:
            tty.expect('API Key（隐藏输入')
            tty.assert_hidden()
            self.assertNotIn(b'fake-PTY-key', Path(f'/proc/{tty.process.pid}/cmdline').read_bytes())
            tty.send(answer)
            self.assertEqual(tty.finish(), expected, tty.text())
            self.assertEqual(bytes(tty.output['stdout']), b'')
            self.assertIn('原凭据未更改' if expected == 130 else
                          '凭据已安全保存' if answer == b'fake-PTY-key\n' else
                          '保留已有凭据' if expected == 0 else '未配置', tty.text())
            self.assertNotIn('fake-PTY-key', tty.text())
            self.assertNotIn('fake-old-key', tty.text())

    def test_real_controlling_tty_saves_hidden_key(self):
        self.configure(b'fake-PTY-key\n', 0)
        data = json.loads(self.path.read_text())
        self.assertEqual(data, {'version': 1, 'siliconflow': {'api_key': 'fake-PTY-key'}})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_real_controlling_tty_replaces_key_and_preserves_fields(self):
        self.seed()
        self.configure(b'fake-PTY-key\n', 0)
        self.assertEqual(json.loads(self.path.read_text()),
                         {'version': 1, 'siliconflow': {'api_key': 'fake-PTY-key'}, 'future': 42})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_empty_new_key_cancels_without_files(self):
        self.configure(b'\n', 1)
        self.assertFalse(self.path.parent.exists())

    def test_enter_interrupt_and_eof_restore_tty_and_preserve_existing_file(self):
        self.seed()
        before, identity = self.path.read_bytes(), self.path.stat().st_ino
        for answer, code in ((b'\n', 0), (b'\x03', 130), (b'\x04', 1)):
            with self.subTest(answer=answer):
                self.configure(answer, code)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(self.path.stat().st_ino, identity)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_no_controlling_tty_does_not_fall_back_to_stdin(self):
        self.seed()
        before = self.path.read_bytes()
        ran = subprocess.run(self.command, input='fake-piped-key\n', text=True, capture_output=True,
                             env=self.env, start_new_session=True, timeout=5)
        self.assertEqual(ran.returncode, 1, ran.stderr)
        self.assertEqual(ran.stdout, '')
        self.assertIn('无法获取安全终端输入', ran.stderr)
        self.assertNotIn('fake-piped-key', ran.stderr)
        self.assertEqual(self.path.read_bytes(), before)

    def test_real_skip_flags_leave_unsafe_target_untouched_without_tty(self):
        # This must skip before even noticing an intentionally broken target.
        self.path.parent.mkdir(parents=True)
        self.path.symlink_to(self.root / 'missing-target')
        for flag in ('--dry-run', '--non-interactive'):
            with self.subTest(flag=flag):
                ran = subprocess.run([*self.command, flag], input='fake-piped-key\n', text=True,
                                     capture_output=True, env=self.env, start_new_session=True, timeout=5)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(ran.stdout, '')
                self.assertNotIn('fake-piped-key', ran.stderr)
                self.assertTrue(self.path.is_symlink())
                self.assertFalse((self.root / 'missing-target').exists())
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
