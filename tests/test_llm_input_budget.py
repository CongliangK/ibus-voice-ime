"""Conservative final-message budgets, output truncation, and payload safety."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest import mock

from ibus_voice_ime.asr import voice
from ibus_voice_ime.text import llm_cloud_config as cloud, llm_postprocess as llm

VALID = {"base_url": "https://provider.test/v1", "api_key": "fake-private-key", "model": "model-x", "min_chars": 0}
TEXT = "完整听写内容不能截断" * 100 + "末尾验收标记"


class Response:
    def __init__(self, choices=None):
        self.choices = choices or [{"message": {"content": "完整结果"}, "finish_reason": "stop"}]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps({"choices": self.choices}).encode()


class LlmInputBudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="llm-budget-")
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        self.path = home / "llm.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith("VOICE_IME_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), VOICE_IME_LLM_CONFIG=str(self.path))
        self.envpatch = mock.patch.dict(os.environ, env, clear=True)
        self.envpatch.start()
        self.addCleanup(self.envpatch.stop)
        self.logpatch = mock.patch.object(llm, "_log")
        self.log = self.logpatch.start()
        self.addCleanup(self.logpatch.stop)

    def seed(self, **changes):
        self.path.write_text(json.dumps(dict(VALID, **changes)))

    def test_validation_positive_integer_or_omission(self):
        self.seed()
        self.assertIsNone(cloud.load().max_input_tokens)
        for value in (1, 16384, "2048"):
            self.seed(max_input_tokens=value)
            self.assertEqual(cloud.load().max_input_tokens, int(value))
        for value in (None, "", " \t\n "):
            self.seed(max_input_tokens=value)
            cfg, problems = cloud.load_report()
            self.assertEqual(problems, [])
            self.assertIsNotNone(cfg)
            self.assertIsNone(cfg.max_input_tokens)
        for value in (0, -1, True, False, 4.5, 4.0, "4.5", "garbage", "9" * 5000, {}, []):
            self.seed(max_input_tokens=value)
            cfg, problems = cloud.load_report()
            self.assertIsNone(cfg, repr(value))
            self.assertTrue(any("max_input_tokens" in p for p in problems))

    def test_optional_empty_budget_loader_to_real_loopback_payload(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *unused):
                pass

            def do_POST(self):
                requests.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                body = json.dumps({'choices': [{'message': {'content': '完整回环结果'},
                                                 'finish_reason': 'stop'}]}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f'http://127.0.0.1:{server.server_port}/v1'
            # Missing/null/empty/whitespace all send complete messages. Both
            # old default 1024 and explicitly configured 50000 stay unchanged.
            for options in ({}, {'max_input_tokens': None}, {'max_input_tokens': ''},
                            {'max_input_tokens': ' \t\n '},
                            {'max_input_tokens': 50000, 'max_tokens': 50000}):
                with self.subTest(options=options):
                    self.seed(base_url=endpoint, **options)
                    loaded, problems = cloud.load_report()
                    self.assertEqual(problems, [])
                    self.assertIsNotNone(loaded)
                    self.assertEqual(loaded.max_input_tokens, options.get('max_input_tokens')
                                     if type(options.get('max_input_tokens')) is int else None)
                    self.assertEqual(llm.refine_with_fallback(TEXT), '完整回环结果')
                    path, payload = requests[-1]
                    self.assertEqual(path, '/v1/chat/completions')
                    self.assertEqual(payload['max_tokens'], options.get('max_tokens', 1024))
                    self.assertNotIn('max_input_tokens', payload)
                    self.assertIn(TEXT, payload['messages'][-1]['content'])
                    self.assertTrue(payload['messages'][-1]['content'].endswith('末尾验收标记'))
            self.assertEqual(len(requests), 5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    def test_key_hidden_from_config_and_endpoint_repr(self):
        self.seed()
        self.assertNotIn(VALID["api_key"], repr(cloud.load()))
        self.assertNotIn(VALID["api_key"], repr(llm._active_endpoint("dictation")))

    def test_exact_utf8_and_message_overhead_boundary(self):
        messages = [{"role": "system", "content": "a"}, {"role": "user", "content": "中😀"}]
        estimate = 1 + 3 + 4 + 2 * 16 + 32
        llm._check_input_budget(messages, estimate)
        with self.assertRaises(llm.InputBudgetExceeded):
            llm._check_input_budget(messages, estimate - 1)
        llm._check_input_budget(messages, None)

    def test_full_prompt_dictionary_extra_and_transcript_counted(self):
        self.seed()
        with mock.patch.object(llm, "_load_custom_dictionary", return_value="热词" * 200), \
             mock.patch.object(llm.config, "get_prompt", side_effect=lambda name: "系统及格式自定义" * 50), \
             mock.patch.dict(os.environ, VOICE_IME_LLM_EXTRA_PROMPT="额外要求" * 100):
            messages = llm._build_messages(TEXT, "markdown")
            estimate = sum(len(m["content"].encode()) + 16 for m in messages) + 32
            self.assertIn(TEXT, messages[-1]["content"])
            self.assertGreater(estimate, len(TEXT.encode()))
            self.seed(max_input_tokens=estimate - 1)
            with mock.patch("urllib.request.urlopen") as send:
                self.assertEqual(llm.refine(TEXT, mode="markdown"), TEXT)
            send.assert_not_called()
            self.log.assert_not_called()
            self.seed(max_input_tokens=estimate)
            with mock.patch("urllib.request.urlopen", return_value=Response()) as send:
                self.assertEqual(llm.refine(TEXT, mode="markdown"), "完整结果")
            payload = json.loads(send.call_args.args[0].data)
            self.assertEqual(payload["messages"], messages)
            self.assertNotIn("max_input_tokens", payload)

    def test_both_reranking_paths_enforce_budget_and_skip_without_logging(self):
        self.seed(max_input_tokens=1)
        for count in (1, 3):
            with mock.patch.dict(os.environ, VOICE_IME_LLM_TRUST_OUTPUT="0", VOICE_IME_LLM_RERANK="1",
                                 VOICE_IME_LLM_CANDIDATES=str(count), VOICE_IME_LLM_FALLBACK_RAW="0"), \
                 mock.patch("urllib.request.urlopen") as send:
                self.assertEqual(llm.refine_with_fallback(TEXT), TEXT)
            send.assert_not_called()
            self.log.assert_not_called()

    def test_extra_body_cannot_replace_transcript_output_limit_or_leak_budget(self):
        for budget, output_limit in ((None, 512), (999999, 512), (50000, 50000)):
            options = {} if budget is None else {"max_input_tokens": budget}
            self.seed(max_tokens=output_limit, extra_body={"messages": [{"role": "user", "content": "bypass"}],
                      "max_tokens": 999999, "max_input_tokens": 123, "stream": True,
                      "thinking": {"type": "disabled"}, "temperature": 0.3}, **options)
            with mock.patch("urllib.request.urlopen", return_value=Response()) as send:
                self.assertEqual(llm.refine(TEXT), "完整结果")
            payload = json.loads(send.call_args.args[0].data)
            self.assertIn(TEXT, payload["messages"][-1]["content"])
            self.assertEqual(payload["max_tokens"], output_limit)
            self.assertFalse(payload["stream"])
            self.assertNotIn("max_input_tokens", payload)
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertEqual(payload["temperature"], 0.3)

    def test_extra_body_cannot_bypass_over_budget(self):
        self.seed(max_input_tokens=1, extra_body={"messages": [], "max_tokens": 999999})
        with mock.patch("urllib.request.urlopen") as send:
            self.assertEqual(llm.refine_with_fallback(TEXT), TEXT)
        send.assert_not_called()
        self.log.assert_not_called()

    def test_any_length_finish_discards_partial_content_and_returns_complete_input(self):
        self.seed(max_tokens=50000, max_input_tokens=50000)
        for content in ("", "部分输出", [{"type": "text", "text": "部分输出"}]):
            for index in (0, 1):
                choices = [{"message": {"content": "看似完整"}, "finish_reason": "stop"},
                           {"message": {"content": content}, "finish_reason": "length"}]
                if index == 0:
                    choices.reverse()
                with mock.patch("urllib.request.urlopen", return_value=Response(choices)):
                    self.assertEqual(llm.refine_with_fallback(TEXT), TEXT)
                self.assertIn("finish_reason=length", self.log.call_args.kwargs["error"])

    def test_voice_budget_fallback_matches_full_deterministic_raw_path(self):
        self.seed(max_input_tokens=1)
        raw = "今天 晴朗，" + TEXT
        expected = voice.postprocess(raw, skip_llm=True)
        with mock.patch("urllib.request.urlopen") as send:
            actual = voice.postprocess(raw)
        self.assertEqual(actual, expected)
        self.assertTrue(actual.endswith("末尾验收标记"))
        send.assert_not_called()
        self.log.assert_not_called()

    def test_raw_hotkey_never_builds_messages_or_calls_network_even_with_budget(self):
        self.seed(max_input_tokens=50000, max_tokens=50000)
        with mock.patch.object(llm, "_build_messages", side_effect=AssertionError("raw bypass")), \
             mock.patch("urllib.request.urlopen") as send:
            self.assertIn("末尾验收标记", voice.postprocess(TEXT, skip_llm=True))
        send.assert_not_called()

    def test_http_error_echoed_key_redacted_before_cutoff_and_log(self):
        self.seed()
        echoed = "x" * 490 + VALID["api_key"] + " access denied"
        error = urllib.error.HTTPError("https://provider.test/v1", 403, "Forbidden", {}, io.BytesIO(echoed.encode()))
        self.addCleanup(error.close)
        with mock.patch("urllib.request.urlopen", side_effect=error):
            self.assertEqual(llm.refine_with_fallback(TEXT), TEXT)
        diagnostic = self.log.call_args.kwargs["error"]
        self.assertNotIn(VALID["api_key"], diagnostic)
        self.assertNotIn(VALID["api_key"][:10], diagnostic)


if __name__ == "__main__":
    unittest.main()
