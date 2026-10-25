"""离线 PTY 安装回归：真实 remote/setup/wizard/applier，A/B helper 为协议 mock。

不验证真实 helper、GPU、麦克风或 API；只校验入口、调用时序及秘密边界。
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import sys
import termios
import time
import unittest

from tests.test_config_wizard import set_pty_winsize
from tests import test_setup_wizard_integration as integration

ROOT = Path(__file__).resolve().parents[1]

# 只在临时仓库模拟冻结 helper 协议；绝不在产品目录补一份 helper 实现。
MOCK_HELPER = '''import getpass, json, os, pathlib, sys
kind = 'asr' if __name__ == '__main__' and 'siliconflow' in sys.argv else 'llm'
root = pathlib.Path(os.environ['STUB_ROOT'])
status = kind == 'asr' and sys.argv[-1] == 'status'
path = pathlib.Path(os.environ['VOICE_IME_ASR_SECRETS_CONFIG' if kind == 'asr' else 'VOICE_IME_LLM_CONFIG'])
with (root / 'events.jsonl').open('a') as stream:
    stream.write(json.dumps({'name': kind + ('-status' if status else '-configure'), 'args': sys.argv[1:]}) + '\\n')
if status:
    ready = path.exists() or bool(os.environ.get('VOICE_IME_SILICONFLOW_API_KEY'))
    print(json.dumps({'status': 'ready' if ready else 'missing', 'source': 'mock'}))
    sys.exit(0 if ready else 1)
rc = int(os.environ.get('STUB_' + kind.upper() + '_RC', '0'))
if rc:
    sys.exit(rc)
if '--dry-run' in sys.argv or '--non-interactive' in sys.argv:
    sys.exit(0)
# /dev/tty + getpass，与冻结协议相同；测试密钥不在 argv 或事件流里。
with open('/dev/tty', 'w') as tty:
    key = getpass.getpass(kind + ' MOCK KEY: ', stream=tty)
if not key:
    sys.exit(1)
previous = json.loads(path.read_text()) if path.exists() else {}
path.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'w') as stream:
    json.dump({'version': 1, 'siliconflow': {'api_key': key}} if kind == 'asr' else
              {'enabled': previous.get('enabled', True), 'base_url': 'https://mock.invalid/v1', 'model': 'mock', 'api_key': key,
               'max_input_tokens': 4096, 'max_tokens': 1024}, stream)
'''


class SetupCloudUiTest(unittest.TestCase):
    def setUp(self):
        self.fixture = integration.SetupWizardIntegrationTest(methodName='test_real_wizard_and_apply_interface_defaults')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        # 样本候选 schema：只在临时树模拟尚未合并的 B 字段，产品 schema 不动。
        source = f.root / 'src'
        self.assertEqual(source.resolve(), (ROOT / 'src').resolve())
        self.assertTrue(source.is_symlink())
        source.unlink()
        shutil.copytree(ROOT / 'src', source, ignore=shutil.ignore_patterns('__pycache__'))
        (f.root / 'config').mkdir()
        defaults = json.loads((ROOT / 'config/defaults.json').read_text())
        defaults['asr']['qwen3']['cloud_fallback'] = False
        (f.root / 'config/defaults.json').write_text(json.dumps(defaults))
        for name in ('config-wizard.sh', 'tui-select.py'):
            shutil.copy2(ROOT / 'scripts' / name, f.root / 'scripts' / name)
        (f.root / 'scripts/configure-llm-cloud.py').write_text(MOCK_HELPER)
        (source / 'ibus_voice_ime/asr/cloud_credentials.py').write_text(MOCK_HELPER)
        f.env.update(VOICE_IME_LLM_CONFIG=str(f.llm),
                     VOICE_IME_ASR_SECRETS_CONFIG=str(f.home / 'private/asr-secrets.json'),
                     XDG_CONFIG_HOME=str(f.home / '.config'))
        f.llm.parent.mkdir(parents=True, exist_ok=True)

    def tty(self, steps, *args, remote=False, **environment):
        f = self.fixture
        env = dict(f.env, **environment)
        master, slave = pty.openpty()
        set_pty_winsize(slave, 30, 180)
        process = None
        output = b''
        try:
            # 真正的控制终端：helper 不能只依靠 stdin 的 isatty。
            def control_terminal():
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            command = ['bash', str(f.root / 'setup.sh'), *args]
            if remote:
                command = [sys.executable, '-c',
                           'import pathlib,subprocess,sys; '
                           'raise SystemExit(subprocess.run(["bash","-s","--",*sys.argv[2:]], '
                           'input=pathlib.Path(sys.argv[1]).read_bytes()).returncode)',
                           str(ROOT / 'remote-install.sh'), *args]
            process = subprocess.Popen(command, env=env, stdin=slave, stdout=slave, stderr=slave,
                                       start_new_session=True, preexec_fn=control_terminal)
            for prompt, keys in steps:
                pending = b''
                deadline = time.monotonic() + 10
                while prompt.encode() not in pending:
                    remaining = deadline - time.monotonic()
                    self.assertGreater(remaining, 0, output.decode(errors='replace'))
                    ready, _, _ = select.select([master], [], [], remaining)
                    self.assertTrue(ready, output.decode(errors='replace'))
                    chunk = os.read(master, 16384)
                    pending += chunk
                    output += chunk
                os.write(master, keys)
            # 保留 slave 以核对 echo 恢复；select 轮询只排空活跃 PTY 输出，不等待后台 job。
            deadline = time.monotonic() + 15
            while process.poll() is None:
                self.assertLess(time.monotonic(), deadline, output.decode(errors='replace'))
                if select.select([master], [], [], 0.1)[0]:
                    output += os.read(master, 16384)
            while select.select([master], [], [], 0)[0]:
                output += os.read(master, 16384)
            self.assertTrue(termios.tcgetattr(slave)[3] & termios.ECHO)
            return process.returncode, output.decode(errors='replace')
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            os.close(master)
            os.close(slave)

    @staticmethod
    def choices(llm=True, fallback=True, model=b'\r'):
        steps = [('5) 仅键盘输入', b'\r'), ('3) 双档', b'\r'),
                 ('默认 Qwen 模型', b'\r'), ('2) 官方 PyPI', b'\r')]
        steps += [('3) 保持当前/默认', b'\r')] * 3
        steps += [('现在配置/编辑 LLM', b'2' if llm else b'\r'),
                  ('Qwen 显存不足时使用硅基流动云兜底', b'2' if fallback else b'\r')]
        if fallback:
            steps += [('硅基流动 ASR 模型 [当前/默认：', model)]
        return steps + [('安装 RNNoise 降噪资产', b'\r')]

    def events(self):
        # 向导读默认值/校验热键也调用同一 Python 入口，但它们并不应用配置。
        return [event for event in self.fixture.events()
                if event['name'] != 'apply' or not event['args'][0].startswith('--')]

    def names(self):
        return [event['name'] for event in self.events()]

    def assert_private_boundary(self, output):
        f = self.fixture
        for marker in ('llm-PTY-SECRET', 'asr-PTY-SECRET'):
            self.assertNotIn(marker, output + f.log.read_text())
            if f.config.exists():
                self.assertNotIn(marker, f.config.read_text())
            for path in f.root.glob('*selection.json'):
                self.assertNotIn(marker, path.read_text())

    def test_confirmed_local_install_configures_both_before_apply(self):
        f = self.fixture
        selection = f.root / 'selection.json'
        steps = self.choices(model=b'Qwen/Qwen3-ASR-1.7B\n')
        steps += [('继续执行？', b'y\n'), ('llm MOCK KEY: ', b'llm-PTY-SECRET\n'),
                  ('asr MOCK KEY: ', b'asr-PTY-SECRET\n')]
        rc, output = self.tty(steps, '--skip-verify', '--skip-doctor', VOICE_IME_WIZARD_RESULT=str(selection))
        self.assertEqual(rc, 0, output)
        self.assertEqual(self.names(), ['llm-configure', 'asr-status', 'asr-configure', 'asr-status', 'apply', 'init.sh'])
        config = json.loads(f.config.read_text())
        self.assertEqual(config['asr']['backend'], 'qwen3-asr')
        self.assertTrue(config['asr']['qwen3']['cloud_fallback'])
        self.assertFalse(config['asr']['siliconflow']['enabled'])
        self.assertEqual(config['asr']['siliconflow']['model'], 'Qwen/Qwen3-ASR-1.7B')
        for path in (f.llm, Path(f.env['VOICE_IME_ASR_SECRETS_CONFIG'])):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(json.loads(f.llm.read_text())['enabled'])
        self.assert_private_boundary(output)

    def test_detail_edit_preserves_explicit_postprocess_choice(self):
        f = self.fixture
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                f.log.write_text('')
                f.llm.write_text(json.dumps({'enabled': False, 'base_url': 'https://old.invalid/v1',
                                            'model': 'old', 'api_key': 'old-key'}))
                f.llm.chmod(0o600)
                steps = self.choices(fallback=False)
                steps.insert(7, ('启用 LLM 后处理？y/n', b'1' if enabled else b'\r'))
                steps += [('继续执行？', b'y\n'), ('llm MOCK KEY: ', b'llm-PTY-SECRET\n')]
                rc, output = self.tty(steps, '--skip-verify', '--skip-doctor')
                self.assertEqual(rc, 0, output)
                self.assertEqual(json.loads(f.llm.read_text())['enabled'], enabled)
                self.assertEqual(self.names(), ['llm-configure', 'apply', 'init.sh'])
                self.assert_private_boundary(output)

    def test_detail_failure_does_not_apply_pending_enabled_change(self):
        f = self.fixture
        original = json.dumps({'enabled': False, 'base_url': 'https://old.invalid/v1',
                               'model': 'old', 'api_key': 'old-key'})
        f.llm.write_text(original)
        f.llm.chmod(0o600)
        for code in ('1', '2', '130'):
            with self.subTest(code=code):
                f.log.write_text('')
                steps = self.choices(fallback=False)
                steps.insert(7, ('启用 LLM 后处理？y/n', b'1'))
                steps += [('继续执行？', b'y\n')]
                rc, output = self.tty(steps, STUB_LLM_RC=code)
                self.assertEqual(rc, int(code), output)
                self.assertEqual(f.llm.read_text(), original)
                self.assertFalse(f.config.exists())
                self.assertEqual(self.names(), ['llm-configure'])

    def test_existing_environment_credentials_do_not_prompt_again(self):
        f = self.fixture
        steps = self.choices(llm=False) + [('继续执行？', b'y\n')]
        rc, output = self.tty(steps, '--skip-verify', '--skip-doctor',
                              VOICE_IME_SILICONFLOW_API_KEY='already-injected-key')
        self.assertEqual(rc, 0, output)
        self.assertEqual(self.names(), ['asr-status', 'asr-status', 'apply', 'init.sh'])
        self.assertNotIn('MOCK KEY:', output)
        self.assertFalse(Path(f.env['VOICE_IME_ASR_SECRETS_CONFIG']).exists())
        self.assertNotIn('already-injected-key', output + f.log.read_text() + f.config.read_text())

    def test_dry_run_and_execution_decline_never_call_helpers(self):
        f = self.fixture
        for dry in (True, False):
            with self.subTest(dry=dry):
                steps = self.choices()
                if not dry:
                    steps += [('继续执行？', b'n\n')]
                rc, output = self.tty(steps, *(['--dry-run'] if dry else []))
                self.assertEqual(rc, 0, output)
                self.assertEqual(self.events(), [])
                self.assertFalse(f.config.exists())
                self.assertFalse(f.llm.exists())
                self.assertFalse(Path(f.env['VOICE_IME_ASR_SECRETS_CONFIG']).exists())
                self.assertIn('可能计费', output)

    def test_helper_errors_and_cancel_stop_before_apply_or_init(self):
        f = self.fixture
        for helper, code in (('LLM', '1'), ('LLM', '2'), ('LLM', '130'),
                             ('ASR', '1'), ('ASR', '2'), ('ASR', '130')):
            with self.subTest(helper=helper, code=code):
                f.log.write_text('')
                steps = self.choices(llm=helper == 'LLM') + [('继续执行？', b'y\n')]
                rc, output = self.tty(steps, **{'STUB_' + helper + '_RC': code})
                self.assertEqual(rc, int(code), output)
                self.assertNotIn('apply', self.names())
                self.assertNotIn('init.sh', self.names())
                self.assertFalse(f.config.exists())

    def test_defaults_yes_prepare_and_reconfigure_do_not_offer_secret_entry(self):
        f = self.fixture
        for flags in (['--defaults', '--yes'], ['--yes'], ['--non-interactive'],
                      ['--prepare-only', '--defaults', '--yes'], ['--reconfigure', '--defaults', '--yes']):
            with self.subTest(flags=flags):
                f.log.write_text('')
                if '--reconfigure' in flags:
                    f.config.write_text('{}')
                result = f.run_setup(*flags, '--skip-verify', '--skip-doctor')
                f.assert_success(result)
                self.assertNotIn('configure', ' '.join(self.names()))
                self.assertNotIn('现在配置/编辑', result.stdout + result.stderr)
                self.assertFalse(f.llm.exists())
                self.assertFalse(Path(f.env['VOICE_IME_ASR_SECRETS_CONFIG']).exists())

    def test_enter_defaults_keep_current_fallback_model_and_no_new_secret(self):
        f = self.fixture
        before = {'asr': {'qwen3': {'cloud_fallback': True}, 'siliconflow': {'model': 'existing/model'}}}
        f.config.write_text(json.dumps(before))
        result = f.run_setup('--defaults', '--yes', '--skip-verify', '--skip-doctor')
        f.assert_success(result)
        config = json.loads(f.config.read_text())
        self.assertTrue(config['asr']['qwen3']['cloud_fallback'])
        self.assertEqual(config['asr']['siliconflow']['model'], 'existing/model')
        self.assertNotIn('asr-status', self.names())
        self.assertFalse(f.llm.exists())

    def test_remote_script_pipe_reconnects_tty_to_both_configuration_entries(self):
        f = self.fixture
        # 完整离线 file:// 克隆；源树仅为测试资产，git 不接触用户仓库。
        remote = f.root / 'remote'
        remote.mkdir()
        for name in ('src', 'config', 'scripts'):
            shutil.copytree(f.root / name, remote / name)
        for name in ('setup.sh', 'init.sh', 'install.sh'):
            shutil.copy2(f.root / name, remote / name)
        env = dict(f.env, GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME='test', GIT_COMMITTER_NAME='test',
                   GIT_AUTHOR_EMAIL='test@example.invalid', GIT_COMMITTER_EMAIL='test@example.invalid')
        for args in (('init', '-b', 'test'), ('add', '.'), ('commit', '-m', 'offline candidate')):
            result = subprocess.run(['git', '-C', str(remote), *args], env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
        steps = self.choices() + [('继续执行？', b'y\n'), ('llm MOCK KEY: ', b'llm-PTY-SECRET\n'),
                                 ('asr MOCK KEY: ', b'asr-PTY-SECRET\n')]
        rc, output = self.tty(steps, '--skip-verify', '--skip-doctor', remote=True,
                              IBUS_VOICE_IME_DIR=str(f.root / 'clone'), IBUS_VOICE_IME_REF='test',
                              IBUS_VOICE_IME_REPO=remote.as_uri(), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        self.assertEqual(rc, 0, output)
        self.assertIn('llm-configure', self.names())
        self.assertIn('asr-configure', self.names())
        self.assert_private_boundary(output)


if __name__ == '__main__':
    unittest.main()
