"""Strict upload authorization and per-utterance Qwen fallback, without GPU/API."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ibus_voice_ime import config
from ibus_voice_ime.asr import qwen_asr_runtime as runtime, qwen_asr_server as server
from ibus_voice_ime.asr import qwen_errors, siliconflow_asr as sf, voice
from ibus_voice_ime.asr.qwen_errors import QwenVramError


class FakeCudaOOM(RuntimeError):
    pass


class StrictProtocolTest(unittest.TestCase):
    def setUp(self):
        self.fake_torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=FakeCudaOOM))
        self.patch = mock.patch.dict(sys.modules, {"torch": self.fake_torch})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.env = mock.patch.dict(os.environ, {"VOICE_IME_QWEN_ASR_DEVICE_MAP": "cuda:0"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_only_actual_cuda_oom_type_or_preflight_qualifies(self):
        cases = [
            (FakeCudaOOM("CUDA out of memory"), "cuda:0", "cuda_oom"),
            (FakeCudaOOM("out of memory"), "cuda:1", "cuda_oom"),
            (FakeCudaOOM("CPU allocator out of memory"), "cuda:0", ""),
            (FakeCudaOOM("out of memory"), "cpu", ""),
            (MemoryError("CUDA out of memory"), "cuda:0", ""),
            (RuntimeError("CUDA out of memory"), "cuda:0", ""),
            (OSError("显存不足"), "cuda:0", ""),
            (QwenVramError("preflight", "vram_insufficient"), "cuda:0", "vram_insufficient"),
        ]
        for exc, device, expected in cases:
            with self.subTest(exc=type(exc).__name__, device=device, message=str(exc)):
                self.assertEqual(qwen_errors.cuda_memory_error_code(exc, device), expected)
        self.assertEqual(server._classified_error_payload(FakeCudaOOM("CUDA out of memory"))["error_code"], "cuda_oom")
        self.assertEqual(server._classified_error_payload(RuntimeError("CUDA out of memory"))["error_code"], "oom")

    def test_no_torch_import_for_arbitrary_error(self):
        with mock.patch.dict(sys.modules, {"torch": None}):
            self.assertEqual(qwen_errors.cuda_memory_error_code(RuntimeError("OOM"), "cuda:0"), "")

    def test_only_strict_http500_payload_promotes(self):
        for code in ("cuda_oom", "vram_insufficient"):
            error = runtime._transcribe_error(500, json.dumps({"error": "failed", "error_code": code}))
            self.assertIsInstance(error, QwenVramError)
            self.assertEqual(error.error_code, code)
        invalid = [
            (500, '{"error":"CUDA out of memory","error_code":"oom"}'),
            (500, '{"error":"CPU memory failure","error_code":"cpu_oom"}'),
            (500, '{"error":"CUDA out of memory"}'),
            (500, '{"error_code":"cuda_oom"}'),
            (500, '{"error":"","error_code":"cuda_oom"}'),
            (500, '{"error":4,"error_code":"cuda_oom"}'),
            (500, '{"error":" ","error_code":"cuda_oom"}'),
            (500, '{"error":"failed","error_code":[]}'),
            (500, '{"error":"failed","error_code":{}}'),
            (500, '{"error":"failed","error_code":"unknown"}'),
            (503, '{"error":"failed","error_code":"cuda_oom"}'),
            (401, '{"error":"failed","error_code":"cuda_oom"}'),
            (500, 'CUDA out of memory'), (500, '[]'),
        ]
        for status, body in invalid:
            with self.subTest(status=status, body=body):
                self.assertNotIsInstance(runtime._transcribe_error(status, body), QwenVramError)

    def test_cold_load_keeps_typed_metadata_without_text_promotion(self):
        for failure, code in ((FakeCudaOOM("out of memory"), "cuda_oom"), (QwenVramError("preflight", "vram_insufficient"), "vram_insufficient"), (RuntimeError("CUDA out of memory"), "")):
            with self.subTest(code=code):
                manager = server.ModelManager("/models/Qwen3-ASR-1.7B", None, 0, 1)
                with mock.patch.object(manager, "_ensure_active_locked", side_effect=failure), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    manager.acquire_for_inference()
                    manager.release_after_inference()
                self.assertEqual(manager.load_error_code, code)

    def test_manager_clears_old_eligible_code_on_non_oom_failure_and_success(self):
        manager = server.ModelManager("/models/Qwen3-ASR-1.7B", None, 0, 1)
        failures = [FakeCudaOOM("CUDA allocation failed"), RuntimeError("Python.h missing"), None]
        with mock.patch.dict(os.environ, {"VOICE_IME_QWEN_ASR_FAIL_COOLDOWN": "0"}), mock.patch.object(manager, "_ensure_active_locked", side_effect=failures), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            manager.acquire_for_inference()
            manager.release_after_inference()
            self.assertEqual(manager.load_error_code, "cuda_oom")
            self.assertEqual(manager._load_failed_at, 0.0)
            manager.acquire_for_inference()
            manager.release_after_inference()
            self.assertEqual(manager.load_error_code, "")
            self.assertIn("Python.h", manager.load_error)
            manager.acquire_for_inference()
            manager.release_after_inference()
            self.assertEqual(manager.load_error_code, "")
            self.assertEqual(manager.load_error, "")
            self.assertEqual(manager._load_failed_at, 0.0)

    def test_200_error_body_and_malformed_response_never_promote_to_oom(self):
        cases = [
            {"error": "CUDA out of memory", "error_code": "cuda_oom"},
            {"error": "CUDA out of memory", "error_code": "unknown"},
            {"error": "CUDA out of memory"},
            {"error_code": "cuda_oom"}, [], "not-json", {"text": 4},
        ]
        for payload in cases:
            raw = json.dumps(payload).encode() if payload != "not-json" else b"broken JSON"
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = raw
            with self.subTest(payload=payload), mock.patch.object(runtime, "ensure_server", return_value="http://fake"), mock.patch.object(runtime.voice_terms, "build_asr_context", return_value=""), mock.patch.object(runtime.urllib.request, "urlopen", return_value=response):
                with self.assertRaises(RuntimeError) as caught:
                    runtime.transcribe("/fake/audio.wav")
                self.assertNotIsInstance(caught.exception, QwenVramError)

    def test_dual_models_do_not_load_small_model_when_neither_fits(self):
        manager = server.ModelManager("/models/Qwen3-ASR-1.7B", "/models/Qwen3-ASR-0.6B", 0, 1)
        with self.assertRaises(QwenVramError) as caught:
            manager._pick_target(1999)
        self.assertEqual(caught.exception.error_code, "vram_insufficient")
        self.assertEqual(manager._pick_target(2000), "0.6b")
        self.assertEqual(manager._pick_target(5000), "1.7b")
        self.assertEqual(manager._pick_target(None), "0.6b")

    def test_http_roundtrip_preserves_typed_preflight(self):
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "fake.wav"
            audio.write_bytes(b"fake audio")
            manager = server.ModelManager("/models/Qwen3-ASR-1.7B", None, 0, 1)
            http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(server, "_MANAGER", manager), mock.patch.object(manager, "_probe_free_vram_mib", return_value=100), mock.patch.object(runtime, "ensure_server", return_value=f"http://127.0.0.1:{http.server_port}"), mock.patch.object(runtime.voice_terms, "build_asr_context", return_value=""), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(QwenVramError) as caught:
                        runtime.transcribe(str(audio))
                    self.assertEqual(caught.exception.error_code, "vram_insufficient")
            finally:
                http.shutdown()
                http.server_close()
                thread.join(timeout=2)


class FallbackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"), "VOICE_IME_CONFIG": str(self.root / "config.json"), "VOICE_IME_ASR_BACKEND": "qwen3-asr"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        config.reload()
        self.addCleanup(config.reload)
        self.audio = self.root / "audio.wav"
        with wave.open(str(self.audio), "wb") as recording:
            recording.setnchannels(1)
            recording.setsampwidth(2)
            recording.setframerate(16000)
            recording.writeframes(b"\x00\x00" * 1600)
        self.logs = []
        self.log = mock.patch.object(voice, "_log", side_effect=self.logs.append)
        self.log.start()
        self.addCleanup(self.log.stop)

    def test_disabled_by_default_even_with_credentials(self):
        os.environ["SILICONFLOW_API_KEY"] = "fake-key"
        with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("cuda failure")), mock.patch.object(sf, "transcribe") as cloud:
            with self.assertRaises(QwenVramError): voice._transcribe_with_qwen_asr(str(self.audio))
            cloud.assert_not_called()

    def test_config_key_controls_flag_and_env_wins(self):
        (self.root / "config.json").write_text('{"asr":{"qwen3":{"cloud_fallback":true}}}')
        config.reload()
        self.assertTrue(config.env_bool("VOICE_IME_QWEN_ASR_CLOUD_FALLBACK", False))
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "0"
        self.assertFalse(config.env_bool("VOICE_IME_QWEN_ASR_CLOUD_FALLBACK", False))

    def test_env_consent_matrix_overrides_json_true_fail_closed(self):
        (self.root / "config.json").write_text('{"asr":{"qwen3":{"cloud_fallback":true}}}')
        config.reload()
        denied = ("", " ", "garbage", "enabled", "2", "-1", "0", "false", "off", "no", "null", "[]", "{}")
        allowed = ("1", "true", "TRUE", " yes ", "On")
        for value in (*denied, *allowed):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"VOICE_IME_QWEN_ASR_CLOUD_FALLBACK": value}), mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("preflight", "vram_insufficient")), mock.patch.object(sf, "transcribe", return_value="cloud") as cloud:
                if value in allowed:
                    self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "cloud")
                    cloud.assert_called_once_with(str(self.audio))
                else:
                    with self.assertRaises(QwenVramError):
                        voice._transcribe_with_qwen_asr(str(self.audio))
                    cloud.assert_not_called()

    def test_json_consent_requires_literal_true(self):
        for value in (None, False, "", "garbage", "true", "1", 1, 2, -1, 1.0, [], [True], {}, {"enabled": True}, True):
            with self.subTest(value=value):
                (self.root / "config.json").write_text(json.dumps({"asr": {"qwen3": {"cloud_fallback": value}}}))
                config.reload()
                with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("preflight")), mock.patch.object(sf, "transcribe", return_value="cloud") as cloud:
                    if value is True:
                        self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "cloud")
                        cloud.assert_called_once()
                    else:
                        with self.assertRaises(QwenVramError):
                            voice._transcribe_with_qwen_asr(str(self.audio))
                        cloud.assert_not_called()

    def test_real_loopback_receives_audio_only_after_explicit_consent(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"text":"cloud"}')

            def log_message(self, *_args):
                pass

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        os.environ.update({
            "VOICE_IME_SILICONFLOW_API_KEY": "fake-key",
            "VOICE_IME_SILICONFLOW_BASE_URL": f"http://127.0.0.1:{http.server_port}/v1",
        })
        try:
            for value in ("", "garbage", "2", "1"):
                with self.subTest(value=value), mock.patch.dict(os.environ, {"VOICE_IME_QWEN_ASR_CLOUD_FALLBACK": value}), mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("preflight", "vram_insufficient")):
                    before = len(received)
                    if value == "1":
                        self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "cloud")
                        self.assertEqual(len(received), before + 1)
                        self.assertIn(self.audio.read_bytes(), received[-1])
                    else:
                        with self.assertRaises(QwenVramError):
                            voice._transcribe_with_qwen_asr(str(self.audio))
                        self.assertEqual(len(received), before)
        finally:
            http.shutdown()
            http.server_close()
            thread.join(timeout=2)

    def test_legacy_env_bool_semantics_are_unchanged(self):
        for value in ("", "garbage", "2"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"LEGACY_FLAG": value}):
                self.assertTrue(config.env_bool("LEGACY_FLAG", False))
                self.assertFalse(config.env_consent("LEGACY_FLAG"))

    def test_one_upload_then_next_utterance_local_first_without_config_mutation(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        before = dict(os.environ)
        with mock.patch.object(runtime, "transcribe", side_effect=[QwenVramError("private raw message"), "local recovered"] ) as local, mock.patch.object(sf, "transcribe", return_value="cloud text") as cloud:
            self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "cloud text")
            self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "local recovered")
            self.assertEqual(local.call_count, 2)
            cloud.assert_called_once_with(str(self.audio))
        self.assertEqual(dict(os.environ), before)
        self.assertFalse((self.root / "config.json").exists())
        self.assertNotIn("private raw message", " ".join(self.logs))

    def test_corrupt_empty_or_truncated_wav_plus_typed_oom_never_uploads(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        valid = self.audio.read_bytes()
        empty = self.root / "empty.wav"
        with wave.open(str(empty), "wb") as recording:
            recording.setnchannels(1)
            recording.setsampwidth(2)
            recording.setframerate(16000)
            recording.writeframes(b"")
        for raw in (b"", b"broken WAV", valid[:20], empty.read_bytes(), valid[:-2]):
            with self.subTest(length=len(raw)), mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("preflight", "vram_insufficient")), mock.patch.object(sf, "transcribe") as cloud:
                self.audio.write_bytes(raw)
                with self.assertRaises(voice.VoiceError) as caught:
                    voice._transcribe_with_qwen_asr(str(self.audio))
                cloud.assert_not_called()
                self.assertIn("未上传", str(caught.exception))
                self.assertIn("vram_insufficient", str(caught.exception))

    def test_unreadable_or_missing_wav_plus_typed_oom_never_uploads(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("failure")), mock.patch.object(sf, "transcribe") as cloud, mock.patch.object(voice.wave, "open", side_effect=PermissionError):
            with self.assertRaises(voice.VoiceError): voice._transcribe_with_qwen_asr(str(self.audio))
            cloud.assert_not_called()
        self.audio.unlink()
        with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("failure")), mock.patch.object(sf, "transcribe") as cloud:
            with self.assertRaises(voice.VoiceError): voice._transcribe_with_qwen_asr(str(self.audio))
            cloud.assert_not_called()

    def test_fallback_wav_validation_reads_only_first_and_last_frame(self):
        recording = wave.open(str(self.audio), "rb")
        with mock.patch.object(voice.wave, "open", return_value=recording), mock.patch.object(recording, "readframes", wraps=recording.readframes) as reads, mock.patch.object(recording, "setpos", wraps=recording.setpos) as seek:
            self.assertTrue(voice._valid_fallback_wav(str(self.audio)))
            self.assertEqual(reads.call_args_list, [mock.call(1), mock.call(1)])
            seek.assert_called_once_with(1599)

    def test_all_non_memory_failures_never_call_cloud(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        failures = [MemoryError("CPU out of memory"), RuntimeError("CUDA out of memory"), TimeoutError("timeout"), urllib.error.URLError("disconnected"), RuntimeError("Python.h missing"), RuntimeError("gcc failed triton"), RuntimeError("model file missing"), ValueError("broken JSON"), RuntimeError("missing text"), OSError("file missing"), RuntimeError("startup failed")]
        for failure in failures:
            with self.subTest(failure=repr(failure)), mock.patch.object(runtime, "transcribe", side_effect=failure), mock.patch.object(sf, "transcribe") as cloud:
                with self.assertRaises(type(failure)): voice._transcribe_with_qwen_asr(str(self.audio))
                cloud.assert_not_called()

    def test_empty_local_result_does_not_upload(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        with mock.patch.object(runtime, "transcribe", return_value=""), mock.patch.object(sf, "transcribe") as cloud:
            self.assertEqual(voice._transcribe_with_qwen_asr(str(self.audio)), "")
            cloud.assert_not_called()

    def test_unselected_local_backend_does_not_attempt_fallback(self):
        os.environ["VOICE_IME_ASR_BACKEND"] = "mimo-cloud"
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        with mock.patch.object(runtime, "transcribe") as local, mock.patch.object(sf, "transcribe") as cloud:
            self.assertIsNone(voice._transcribe_with_qwen_asr(str(self.audio)))
            local.assert_not_called()
            cloud.assert_not_called()

    def test_missing_key_causes_no_http_and_preserves_local_context(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("local private raw")), mock.patch.object(sf.urllib.request, "urlopen") as request:
            with self.assertRaises(voice.VoiceError) as caught:
                voice._transcribe_with_qwen_asr(str(self.audio))
            request.assert_not_called()
        self.assertIn("本地 Qwen 显存不足 [cuda_oom]", str(caught.exception))
        self.assertNotIn("local private raw", str(caught.exception))

    def test_cloud_failure_attempts_once_and_never_leaks_raw_response(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        for failure in (RuntimeError("fake-key echoed + raw audio + transcription"), sf.SiliconFlowError("private provider body", "认证失败（401）")):
            with self.subTest(kind=type(failure).__name__), mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("local private raw")), mock.patch.object(sf, "transcribe", side_effect=failure) as cloud:
                with self.assertRaises(voice.VoiceError) as caught: voice._transcribe_with_qwen_asr(str(self.audio))
                cloud.assert_called_once()
                message = str(caught.exception)
                self.assertIn("本地 Qwen 显存不足", message)
                for secret in ("fake-key", "private provider body", "local private raw", "transcription"): self.assertNotIn(secret, message)

    def test_interrupts_are_not_swallowed_or_retried(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        with mock.patch.object(runtime, "transcribe", side_effect=KeyboardInterrupt), mock.patch.object(sf, "transcribe") as cloud:
            with self.assertRaises(KeyboardInterrupt): voice._transcribe_with_qwen_asr(str(self.audio))
            cloud.assert_not_called()
        with mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("failure")), mock.patch.object(sf, "transcribe", side_effect=KeyboardInterrupt) as cloud:
            with self.assertRaises(KeyboardInterrupt): voice._transcribe_with_qwen_asr(str(self.audio))
            cloud.assert_called_once()

    def test_cloud_failure_http_status_survives_without_key_or_body(self):
        os.environ["VOICE_IME_QWEN_ASR_CLOUD_FALLBACK"] = "1"
        os.environ["SILICONFLOW_API_KEY"] = "fake-key"
        for status in (401, 403, 429, 500, 503):
            failure = urllib.error.HTTPError("https://fake.invalid", status, "Error", {}, io.BytesIO(b"fake-key and raw audio"))
            with self.subTest(status=status), mock.patch.object(runtime, "transcribe", side_effect=QwenVramError("local failed")), mock.patch.object(sf.urllib.request, "urlopen", side_effect=failure) as request:
                with self.assertRaises(voice.VoiceError) as caught: voice._transcribe_with_qwen_asr(str(self.audio))
                self.assertIn(str(status), str(caught.exception))
                self.assertNotIn("fake-key", str(caught.exception))
                self.assertNotIn("raw audio", str(caught.exception))
                request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
