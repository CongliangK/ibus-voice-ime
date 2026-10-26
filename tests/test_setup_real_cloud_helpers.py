"""Offline real setup/remote → wizard/applier → both real private helpers.

Only asset preparation, desktop registration and network access are blocked/stubbed.
The product helpers and config schema are copied unchanged, never protocol mocks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.controlling_tty import ControllingTTY
from tests import test_setup_cloud_ui as protocol_ui

ROOT = Path(__file__).resolve().parents[1]
LLM_KEY = 'llm-real-helper-FAKE-SECRET'
ASR_KEY = 'asr-real-helper-FAKE-SECRET'

# Observe every Python child and disallow real network activity. This hook does
# not replace helper functions, terminal handling, schema, or persistence code.
AUDIT = '''import json, os, sys
with open(os.environ['TEST_AUDIT'], 'a') as stream:
    stream.write(json.dumps({'argv': sys.orig_argv,
        'secret_env': any(key in value for key in
                          ('llm-real-helper-FAKE-SECRET', 'asr-real-helper-FAKE-SECRET')
                          for value in os.environ.values())}) + '\\n')
def audit(event, args):
    if event in ('socket.connect', 'socket.connect_ex', 'socket.bind', 'socket.getaddrinfo'):
        raise AssertionError('Real network forbidden in install integration')
sys.addaudithook(audit)
'''

BOUNDARY = '''import json, os, pathlib, sys
name = pathlib.Path(__file__).name
llm = pathlib.Path(os.environ['VOICE_IME_LLM_CONFIG'])
asr = pathlib.Path(os.environ['VOICE_IME_ASR_SECRETS_CONFIG'])
with open(os.environ['TEST_BOUNDARIES'], 'a') as stream:
    data = json.loads(llm.read_text()) if llm.exists() else {}
    stream.write(json.dumps({'name': name, 'argv': sys.argv,
        'llm': {key: data[key] for key in ('enabled', 'model', 'max_tokens', 'max_input_tokens') if key in data},
        'asr_ready': asr.exists(),
        'sizes': os.environ.get('VOICE_IME_QWEN_ASR_SIZES'),
        'model': os.environ.get('VOICE_IME_QWEN_ASR_MODEL')}) + '\\n')
if name != 'init.sh':
    raise SystemExit('Unexpected desktop/model/switch boundary: ' + name)
print('VOICE_IME_INIT_STATE\\tvoice=ok')
'''


class SetupRealCloudHelpersTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='setup-real-helpers-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        # HOME must be outside the source checkout: private writers correctly
        # reject storing credentials anywhere inside their own source tree.
        self.repo, self.home = self.base / 'repo', self.base / 'home'
        self.repo.mkdir()
        self.home.mkdir()
        (self.repo / 'scripts').mkdir()
        for name in ('src', 'config'):
            shutil.copytree(ROOT / name, self.repo / name, ignore=shutil.ignore_patterns('__pycache__'))
        for name in ('setup.sh', 'remote-install.sh', 'scripts/config-wizard.sh',
                     'scripts/tui-select.py', 'scripts/apply-wizard-config.py', 'scripts/configure-llm-cloud.py'):
            shutil.copy2(ROOT / name, self.repo / name)
        self.llm = self.home / '.config/ibus-voice-ime/llm.json'
        self.asr = self.home / '.config/ibus-voice-ime/asr-secrets.json'
        self.config = self.home / '.config/ibus-voice-ime/config.json'
        self.selection = self.home / 'selection.json'
        self.audit = self.base / 'python-argv.jsonl'
        self.boundaries = self.base / 'boundaries.jsonl'
        audit_dir = self.base / 'audit'
        audit_dir.mkdir()
        (audit_dir / 'sitecustomize.py').write_text(AUDIT)
        self.env = {
            'PATH': os.environ.get('PATH', os.defpath), 'LANG': 'C.UTF-8',
            'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.home / '.config'),
            'XDG_CACHE_HOME': str(self.home / '.cache'), 'XDG_DATA_HOME': str(self.home / '.local/share'),
            'XDG_RUNTIME_DIR': str(self.base / 'runtime'), 'TMPDIR': str(self.base / 'tmp'),
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(audit_dir),
            'VOICE_IME_LLM_CONFIG': str(self.llm), 'VOICE_IME_ASR_SECRETS_CONFIG': str(self.asr),
            'VOICE_IME_CONFIG': str(self.config), 'VOICE_IME_WIZARD_RESULT': str(self.selection),
            'TEST_AUDIT': str(self.audit), 'TEST_BOUNDARIES': str(self.boundaries),
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_AUTHOR_NAME': 'test', 'GIT_COMMITTER_NAME': 'test',
            'GIT_AUTHOR_EMAIL': 'test@example.invalid', 'GIT_COMMITTER_EMAIL': 'test@example.invalid',
        }
        (self.base / 'runtime').mkdir(mode=0o700)
        (self.base / 'tmp').mkdir()
        for name in ('init.sh', 'install.sh', 'scripts/doctor.sh', 'scripts/setup-qwen-asr.sh',
                     'scripts/switch-siliconflow-asr.sh', 'scripts/switch-mimo-cloud-asr.sh',
                     'scripts/switch-volc-bigmodel-asr.sh'):
            path = self.repo / name
            path.write_text(f'#!{sys.executable}\n' + BOUNDARY)
            path.chmod(0o755)
        for name in ('scripts/configure-llm-cloud.py', 'src/ibus_voice_ime/asr/cloud_credentials.py',
                     'scripts/apply-wizard-config.py', 'scripts/config-wizard.sh', 'config/defaults.json'):
            self.assertEqual((self.repo / name).read_bytes(), (ROOT / name).read_bytes())

    def git(self, *args):
        ran = subprocess.run(['git', '-C', str(self.repo), *args], env=self.env,
                             text=True, capture_output=True, timeout=10)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran

    def command(self, remote=False):
        if not remote:
            return ['bash', str(self.repo / 'setup.sh'), '--skip-verify', '--skip-doctor']
        self.git('init', '-b', 'test')
        self.git('add', '.')
        self.git('commit', '-m', 'offline real helpers')
        self.env.update(IBUS_VOICE_IME_DIR=str(self.base / 'clone'), IBUS_VOICE_IME_REF='test',
                        IBUS_VOICE_IME_REPO=self.repo.as_uri())
        # Equivalent to curl | bash: pipe the bootstrap script on stdin while
        # preserving the controlling terminal for real interactive setup.
        return [sys.executable, '-c',
                'import pathlib,subprocess,sys; '
                'raise SystemExit(subprocess.run(["bash","-s","--",*sys.argv[2:]], '
                'input=pathlib.Path(sys.argv[1]).read_bytes()).returncode)',
                str(ROOT / 'remote-install.sh'), '--skip-verify', '--skip-doctor']

    def read_events(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_safe(self, tty):
        output = tty.text() + (self.audit.read_text() if self.audit.exists() else '')
        output += self.boundaries.read_text() if self.boundaries.exists() else ''
        for path in (self.config, self.selection):
            if path.exists():
                output += path.read_text()
        for key in (LLM_KEY, ASR_KEY, 'old-private-key'):
            self.assertNotIn(key, output)
        self.assertFalse(any(event['secret_env'] for event in self.read_events(self.audit)))

    def drive(self, steps, *, remote=False, args=None):
        command = self.command(remote) if args is None else ['bash', str(self.repo / 'setup.sh'), *args]
        with ControllingTTY(command, env=self.env, interactive=True) as tty:
            for prompt, answer in steps:
                tty.expect(prompt)
                if 'API Key（隐藏输入' in prompt:
                    tty.assert_hidden()
                tty.send(answer)
            code = tty.finish()
            self.assert_safe(tty)
            return code, tty.text()

    def details(self, key=LLM_KEY):
        return [('base_url（', b'https://provider.invalid/v1\n'), ('model（', b'glm-5.3\n'),
                ('max_input_tokens 输入', b'50000\n'), ('max_tokens 输出', b'50000\n'),
                ('API Key（隐藏输入', (key + '\n').encode())]

    def assert_configured(self, enabled=True):
        llm = json.loads(self.llm.read_text())
        self.assertEqual(llm['api_key'], LLM_KEY)
        self.assertEqual(llm['base_url'], 'https://provider.invalid/v1')
        self.assertEqual(llm['model'], 'glm-5.3')
        self.assertEqual(llm['max_input_tokens'], 50000)
        self.assertEqual(llm['max_tokens'], 50000)
        self.assertEqual(llm['enabled'], enabled)
        self.assertEqual(json.loads(self.asr.read_text()), {'version': 1, 'siliconflow': {'api_key': ASR_KEY}})
        for path in (self.llm, self.asr):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        cfg = json.loads(self.config.read_text())
        self.assertEqual(cfg['asr']['backend'], 'qwen3-asr')
        self.assertTrue(cfg['asr']['qwen3']['cloud_fallback'])
        self.assertFalse(cfg['asr']['siliconflow']['enabled'])
        self.assertEqual(cfg['asr']['siliconflow']['model'], 'Qwen/Qwen3-ASR-1.7B')
        events = self.read_events(self.boundaries)
        self.assertEqual([event['name'] for event in events], ['init.sh'])
        self.assertTrue(events[0]['asr_ready'])
        self.assertEqual(events[0]['llm'], {'enabled': enabled, 'model': 'glm-5.3',
                                          'max_tokens': 50000, 'max_input_tokens': 50000})
        self.assertEqual((events[0]['sizes'], events[0]['model']), ('1.7B', '1.7b'))
        argv = [event['argv'] for event in self.read_events(self.audit)]
        helpers = [args for args in argv if any('configure-llm-cloud.py' in arg or
                   arg == 'ibus_voice_ime.asr.cloud_credentials' for arg in args)]
        self.assertEqual(len(helpers), 4, helpers)  # LLM, status, configure, status
        self.assertEqual([args[-1] for args in helpers[1:]], ['status', 'configure', 'status'])
        self.assertEqual(set(json.loads(self.selection.read_text())),
                         {'voice_plan', 'qwen_sizes', 'qwen_model', 'hotkeys', 'postprocess', 'assets',
                          'reconfigure', 'pip_index', 'pip_index_url', 'llm_configure', 'qwen_cloud_fallback', 'siliconflow_model'})

    def test_real_setup_configures_both_helpers_and_large_budgets(self):
        steps = protocol_ui.SetupCloudUiTest.choices(model=b'Qwen/Qwen3-ASR-1.7B\n')
        steps += [('继续执行？', b'y\n'), *self.details(), ('API Key（隐藏输入', (ASR_KEY + '\n').encode())]
        code, output = self.drive(steps)
        self.assertEqual(code, 0, output)
        self.assertIn('可能计费', output)
        self.assertIn('原文热键', output)
        self.assert_configured()

    def test_real_remote_pipe_configures_both_helpers(self):
        steps = protocol_ui.SetupCloudUiTest.choices(model=b'Qwen/Qwen3-ASR-1.7B\n')
        steps += [('继续执行？', b'y\n'), *self.details(), ('API Key（隐藏输入', (ASR_KEY + '\n').encode())]
        code, output = self.drive(steps, remote=True)
        self.assertEqual(code, 0, output)
        self.assert_configured()

    def seed_disabled_llm(self):
        self.llm.parent.mkdir(parents=True)
        self.llm.write_text(json.dumps({'enabled': False, 'api_key': 'old-private-key',
                                       'base_url': 'https://old.invalid/v1', 'model': 'old', 'future': 42}))
        self.llm.chmod(0o600)

    def test_real_detail_edit_obeys_explicit_postprocess_choice(self):
        self.seed_disabled_llm()
        steps = protocol_ui.SetupCloudUiTest.choices(model=b'Qwen/Qwen3-ASR-1.7B\n')
        # Detail editing alone preserves False; choosing y is a separate decision.
        steps.insert(7, ('启用 LLM 后处理？y/n', b'1'))
        steps += [('继续执行？', b'y\n'), *self.details(), ('API Key（隐藏输入', (ASR_KEY + '\n').encode())]
        code, output = self.drive(steps)
        self.assertEqual(code, 0, output)
        self.assert_configured(enabled=True)
        self.assertEqual(json.loads(self.llm.read_text())['future'], 42)

    def test_real_detail_edit_does_not_implicitly_enable_existing_llm(self):
        self.seed_disabled_llm()
        steps = protocol_ui.SetupCloudUiTest.choices(model=b'Qwen/Qwen3-ASR-1.7B\n')
        steps.insert(7, ('启用 LLM 后处理？y/n', b'\r'))
        steps += [('继续执行？', b'y\n'), *self.details(), ('API Key（隐藏输入', (ASR_KEY + '\n').encode())]
        code, output = self.drive(steps)
        self.assertEqual(code, 0, output)
        self.assert_configured(enabled=False)

    def test_real_llm_cancellation_stops_before_apply_and_assets(self):
        self.seed_disabled_llm()
        before = self.llm.read_bytes()
        steps = protocol_ui.SetupCloudUiTest.choices(fallback=False)
        steps.insert(7, ('启用 LLM 后处理？y/n', b'1'))
        steps += [('继续执行？', b'y\n'), *self.details()[:-1], ('API Key（隐藏输入', b'\x03')]
        code, output = self.drive(steps)
        self.assertEqual(code, 130, output)
        self.assertEqual(self.llm.read_bytes(), before)
        self.assertFalse(self.asr.exists())
        self.assertFalse(self.config.exists())
        self.assertEqual(self.read_events(self.boundaries), [])

    def test_real_asr_eof_does_not_enable_fallback_or_run_assets(self):
        steps = protocol_ui.SetupCloudUiTest.choices(llm=False)
        steps += [('继续执行？', b'y\n'), ('API Key（隐藏输入', b'\x04')]
        code, output = self.drive(steps)
        self.assertEqual(code, 1, output)
        self.assertFalse(self.llm.exists())
        self.assertFalse(self.asr.exists())
        self.assertFalse(self.config.exists())
        self.assertEqual(self.read_events(self.boundaries), [])

    def runtime_fallback_uploads(self):
        # Use the copied runtime under the same isolated HOME after setup exits;
        # only local inference and cloud transport are mocked, not consent reads.
        probe = '''import json, sys, wave
from unittest import mock
from ibus_voice_ime.asr import voice
from ibus_voice_ime.asr.qwen_errors import QwenVramError
path = sys.argv[1]
with wave.open(path, 'wb') as stream:
    stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(16000)
    stream.writeframes(b'\\0\\0' * 160)
with mock.patch.object(voice.qwen_asr_runtime, 'selected', return_value=True), \\
     mock.patch.object(voice.qwen_asr_runtime, 'transcribe', side_effect=QwenVramError('synthetic')), \\
     mock.patch.object(voice.siliconflow_asr, 'transcribe', return_value='mock cloud') as upload, \\
     mock.patch.object(voice, '_log'):
    try:
        voice._transcribe_with_qwen_asr(path)
    except QwenVramError:
        pass
    print(json.dumps({'uploads': upload.call_count}))
'''
        env = dict(self.env, PYTHONPATH=self.env['PYTHONPATH'] + os.pathsep + str(self.repo / 'src'))
        env.pop('VOICE_IME_QWEN_ASR_CLOUD_FALLBACK', None)
        ran = subprocess.run([sys.executable, '-c', probe, str(self.base / 'synthetic.wav')],
                             env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return json.loads(ran.stdout)['uploads']

    def check_enter_consent(self, value, expected, override=None):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(json.dumps({'asr': {'qwen3': {'cloud_fallback': value}}}))
        # Explicit true may check ready credentials, but must never ask for a key.
        self.asr.write_text(json.dumps({'version': 1, 'siliconflow': {'api_key': ASR_KEY}}))
        self.asr.chmod(0o600)
        if override is not None:
            self.env['VOICE_IME_QWEN_ASR_CLOUD_FALLBACK'] = override
        self.audit.write_text('')
        self.boundaries.write_text('')
        steps = protocol_ui.SetupCloudUiTest.choices(llm=False, fallback=expected)
        # Even true is kept with Enter, never explicitly selected by a number.
        steps = [(prompt, b'\r') for prompt, unused in steps]
        steps += [('继续执行？', b'y\n')]
        code, output = self.drive(steps)
        self.assertEqual(code, 0, output)
        self.assertIn('可能计费', output)
        self.assertIs(json.loads(self.selection.read_text())['qwen_cloud_fallback'], expected)
        self.assertIs(json.loads(self.config.read_text())['asr']['qwen3']['cloud_fallback'], expected)
        self.assertEqual(self.runtime_fallback_uploads(), int(expected))
        self.assertNotIn('API Key（隐藏输入', output)
        self.assertEqual([event['name'] for event in self.read_events(self.boundaries)], ['init.sh'])

    def test_real_setup_enter_preserves_only_literal_true_consent(self):
        for value in ('false', 'garbage', None, 1, False, True):
            with self.subTest(value=value):
                self.check_enter_consent(value, value is True)

    def test_real_setup_enter_persists_denial_over_invalid_high_priority_env(self):
        for raw in ('', 'garbage'):
            with self.subTest(raw=raw):
                self.check_enter_consent(True, False, override=raw)

    def test_real_dry_run_decline_and_noninteractive_never_launch_helpers(self):
        for args, steps in ((['--dry-run'], protocol_ui.SetupCloudUiTest.choices()),
                            ([], protocol_ui.SetupCloudUiTest.choices() + [('继续执行？', b'n\n')]),
                            (['--non-interactive', '--skip-verify', '--skip-doctor'], [])):
            with self.subTest(args=args):
                self.audit.write_text('')
                code, output = self.drive(steps, args=args)
                self.assertEqual(code, 0, output)
                self.assertFalse(self.llm.exists())
                self.assertFalse(self.asr.exists())
                argv = [event['argv'] for event in self.read_events(self.audit)]
                self.assertFalse(any('configure-llm-cloud.py' in arg or
                                     arg == 'ibus_voice_ime.asr.cloud_credentials'
                                     for args in argv for arg in args), argv)


if __name__ == '__main__':
    unittest.main()
