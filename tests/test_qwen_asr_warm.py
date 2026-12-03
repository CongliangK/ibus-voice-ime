# -*- coding: utf-8 -*-
"""Tests for the Qwen3-ASR ``/warm`` pre-loading endpoint and client.

Hermetic (stdlib-only): the server test spawns a real ``ThreadingHTTPServer``
but stubs ``_MANAGER`` so no model is loaded; the client test mocks
``urllib.request.urlopen`` so no network is touched.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ibus_voice_ime.asr import qwen_asr_runtime  # noqa: E402
from ibus_voice_ime.asr import qwen_asr_server  # noqa: E402


# --------------------------------------------------------------------------- #
# Server side: the /warm endpoint routes to ModelManager acquire/release.
# --------------------------------------------------------------------------- #
class _FakeManager:
    """Records acquire/release calls; stands in for the module-level _MANAGER."""

    def __init__(self, active_id: str = "/m/Qwen3-ASR-1.7B", alias: str | None = "1.7b") -> None:
        self._active_id = active_id
        self._alias = alias
        self.acquire_calls = 0
        self.release_calls = 0
        self.load_error = ""

    def active_model(self):
        return object() if self._alias is not None else None

    def acquire_for_inference(self) -> None:
        self.acquire_calls += 1

    def release_after_inference(self) -> None:
        self.release_calls += 1

    @property
    def active_id(self) -> str:
        return self._active_id

    @property
    def active_alias(self) -> str | None:
        return self._alias


def _post_warm(port: int) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/warm",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:  # noqa: S310 - local endpoint
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class WarmEndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_manager = qwen_asr_server._MANAGER
        self._fake = _FakeManager()
        qwen_asr_server._MANAGER = self._fake

    def tearDown(self) -> None:
        qwen_asr_server._MANAGER = self._prev_manager

    def _serve_once(self) -> tuple[int, dict[str, Any]]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), qwen_asr_server.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return _post_warm(server.server_port)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)

    def test_warm_calls_acquire_and_release(self) -> None:
        status, body = self._serve_once()
        self.assertEqual(status, 200)
        self.assertEqual(self._fake.acquire_calls, 1)
        self.assertEqual(self._fake.release_calls, 1)

    def test_warm_fails_when_no_model_was_loaded(self) -> None:
        self._fake._alias = None
        self._fake.load_error = "gcc returned non-zero exit status 1"
        # Headers present on this interpreter → classification stays generic.
        with mock.patch.object(qwen_asr_server, "missing_python_header_hint", return_value=""):
            status, body = self._serve_once()
        self.assertEqual(status, 500)
        self.assertEqual(body["error_code"], "triton_compile")
        self.assertEqual(self._fake.release_calls, 1)

    def test_triton_error_upgrades_to_python_headers_when_probe_fails(self) -> None:
        # Reproduces the reported incident: Triton's CalledProcessError carries
        # only a gcc command + exit status; gcc's "fatal error: Python.h" line
        # goes to stderr and never reaches the HTTP body.  The header probe
        # must turn the generic triton_compile into an actionable fix.
        self._fake._alias = None
        self._fake.load_error = (
            "Command '['/usr/bin/gcc', '.../triton/backends/nvidia/driver.c', '-O3', "
            "'-I/usr/include/python3.14']' returned non-zero exit status 1."
        )
        hint = "已检测到当前解释器（Python 3.14）缺少 Python.h。修复：sudo dnf install python3.14-devel。"
        with mock.patch.object(qwen_asr_server, "missing_python_header_hint", return_value=hint):
            status, body = self._serve_once()
        self.assertEqual(status, 500)
        self.assertEqual(body["error_code"], "python_headers")
        self.assertIn("缺少 Python.h", body["error"])
        self.assertIn("dnf install", body["error"])
        # Client-side re-classification of the enriched body must agree.
        from ibus_voice_ime.asr.qwen_diagnostics import classify_error

        self.assertEqual(classify_error(body["error"])[0], "python_headers")

    def test_warm_fails_even_when_stale_model_remains_after_load_error(self) -> None:
        self._fake.load_error = "CUDA out of memory"
        status, body = self._serve_once()
        self.assertEqual(status, 500)
        self.assertEqual(body["error_code"], "oom")

    def test_warm_reports_active_model_and_alias(self) -> None:
        status, body = self._serve_once()
        self.assertEqual(body["status"], "warm")
        self.assertEqual(body["model"], "/m/Qwen3-ASR-1.7B")
        self.assertEqual(body["alias"], "1.7b")

    def test_warm_release_runs_even_on_error(self) -> None:
        # If building the response body raises, the handler should still
        # release the manager lock (the finally block must run).
        fake = _FakeManager()
        qwen_asr_server._MANAGER = fake
        # Make active_id raise to force the try-body in _handle_warm to error.
        p = mock.patch.object(type(fake), "active_id", new_callable=mock.PropertyMock)
        active_id_prop = p.start()
        active_id_prop.side_effect = RuntimeError("boom")
        try:
            status, body = self._serve_once()
        finally:
            p.stop()
        self.assertEqual(status, 500)
        self.assertIn("error", body)
        # acquire happened, and release must still have happened (finally block).
        self.assertEqual(fake.acquire_calls, 1)
        self.assertEqual(fake.release_calls, 1)


# --------------------------------------------------------------------------- #
# Client side: qwen_asr_runtime.warm() best-effort behavior.
# --------------------------------------------------------------------------- #
class _FakeResp:
    def __init__(self, status: int = 200, body: bytes = b'{"status":"warm","loaded":true}') -> None:
        self.status = status
        self._body = body

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_args: Any) -> None:
        return False


class WarmClientTest(unittest.TestCase):
    def setUp(self) -> None:
        # Force selected() True and ensure_server to a fixed URL.
        self._prev_env = (
            os.environ.get("VOICE_IME_ASR_BACKEND"),
            os.environ.get("VOICE_IME_QWEN_ASR"),
        )
        os.environ["VOICE_IME_ASR_BACKEND"] = "qwen3-asr"
        os.environ["VOICE_IME_QWEN_ASR"] = "1"
        # Patch ensure_server so warm() does not try to spawn a real process.
        patcher = mock.patch.object(qwen_asr_runtime, "ensure_server", return_value="http://127.0.0.1:18081")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        backend, qwen = self._prev_env
        if backend is None:
            os.environ.pop("VOICE_IME_ASR_BACKEND", None)
        else:
            os.environ["VOICE_IME_ASR_BACKEND"] = backend
        if qwen is None:
            os.environ.pop("VOICE_IME_QWEN_ASR", None)
        else:
            os.environ["VOICE_IME_QWEN_ASR"] = qwen

    def test_warm_returns_true_on_200(self) -> None:
        with mock.patch.object(urllib.request, "urlopen", return_value=_FakeResp(200)) as urlopen:
            self.assertTrue(qwen_asr_runtime.warm())
        urlopen.assert_called_once()
        self.assertEqual(urlopen.call_args.args[0].data, b"{}")

    def test_recording_warm_accepts_legacy_response_without_lease(self) -> None:
        done = threading.Event()
        with mock.patch.object(urllib.request, "urlopen", return_value=_FakeResp()) as urlopen, \
                mock.patch.object(done, "wait") as wait:
            self.assertTrue(qwen_asr_runtime.warm(recording_done=done, hold_seconds=30))
        urlopen.assert_called_once()
        self.assertEqual(json.loads(urlopen.call_args.args[0].data), {"hold_seconds": 30})
        wait.assert_not_called()

    def test_recording_ended_before_or_during_ensure_skips_warm(self) -> None:
        for already_done in (True, False):
            with self.subTest(already_done=already_done):
                done = threading.Event()
                if already_done:
                    done.set()

                def ensure() -> str:
                    done.set()
                    return "http://127.0.0.1:18081"

                with mock.patch.object(qwen_asr_runtime, "ensure_server", side_effect=ensure) as ensure_server, \
                        mock.patch.object(urllib.request, "urlopen") as urlopen:
                    self.assertFalse(qwen_asr_runtime.warm(recording_done=done, hold_seconds=30))
                    self.assertEqual(ensure_server.call_count, 0 if already_done else 1)
                    urlopen.assert_not_called()

    def test_recording_lease_waits_with_server_cap_and_cleans_up_on_expiry(self) -> None:
        done = threading.Event()
        warm_response = _FakeResp(body=b'{"status":"warm","loaded":true,"recording_lease":"token-1"}')
        with mock.patch.object(urllib.request, "urlopen", side_effect=[warm_response, _FakeResp()]) as urlopen:
            def expire(*, timeout: float) -> bool:
                urlopen.assert_called_once()  # no release before the wait finishes
                self.assertEqual(timeout, 86400)
                return False

            with mock.patch.object(done, "wait", side_effect=expire) as wait:
                self.assertTrue(qwen_asr_runtime.warm(recording_done=done, hold_seconds=99999))
            wait.assert_called_once_with(timeout=86400)
        warm, release = (call.args[0] for call in urlopen.call_args_list)
        self.assertEqual(json.loads(warm.data), {"hold_seconds": 86400})
        self.assertEqual(release.full_url, "http://127.0.0.1:18081/release")
        self.assertEqual(release.get_method(), "POST")
        self.assertEqual(json.loads(release.data), {"recording_lease": "token-1"})

    def test_late_warm_after_cancel_releases_to_original_url_even_if_release_fails(self) -> None:
        done = threading.Event()
        original_url = "http://127.0.0.1:18081"
        next_url = "http://127.0.0.1:18082"

        def request(req: urllib.request.Request, *, timeout: float) -> _FakeResp:
            if req.full_url == original_url + "/warm":
                # Cancel while warm is in flight; the next recording may reuse
                # a sidecar while this request is still returning its lease.
                done.set()
                base_url.return_value = next_url
                return _FakeResp(body=b'{"status":"warm","loaded":true,"recording_lease":"late-token"}')
            raise TimeoutError("release timed out")

        with mock.patch.object(qwen_asr_runtime, "base_url", return_value=original_url) as base_url, \
                mock.patch.object(qwen_asr_runtime, "ensure_server", side_effect=base_url) as ensure_server, \
                mock.patch.object(qwen_asr_runtime, "recover_timeout") as recover, \
                mock.patch.object(urllib.request, "urlopen", side_effect=request) as urlopen, \
                mock.patch.object(done, "wait", wraps=done.wait) as wait:
            self.assertTrue(qwen_asr_runtime.warm(recording_done=done, hold_seconds=30))
        ensure_server.assert_called_once_with()
        base_url.assert_called_once_with()
        recover.assert_not_called()
        self.assertEqual(urlopen.call_count, 2)
        release_call = urlopen.call_args
        self.assertEqual(release_call.args[0].full_url, original_url + "/release")
        self.assertEqual(json.loads(release_call.args[0].data), {"recording_lease": "late-token"})
        self.assertGreater(release_call.kwargs["timeout"], 0)
        self.assertLessEqual(release_call.kwargs["timeout"], 5)
        wait.assert_called_once_with(timeout=30)

    def test_only_legacy_warm_recovers_on_timeout(self) -> None:
        done = threading.Event()
        owner = mock.Mock()

        def timeout(*_args, **_kwargs) -> None:
            done.set()
            raise urllib.error.URLError(TimeoutError("warm timed out"))

        with mock.patch.object(qwen_asr_runtime, "_PROCESS", owner), \
                mock.patch.object(qwen_asr_runtime, "recover_timeout") as recover, \
                mock.patch.object(urllib.request, "urlopen", side_effect=timeout) as urlopen:
            self.assertFalse(qwen_asr_runtime.warm(recording_done=done, hold_seconds=30))
            urlopen.assert_called_once()
            recover.assert_not_called()
            self.assertFalse(qwen_asr_runtime.warm())
            recover.assert_called_once_with(owner)

    def test_warm_does_not_trust_200_without_loaded_model(self) -> None:
        for body in (b'{"status":"warm"}', b'{"status":"warm","loaded":false}', b'[]', b'not json'):
            with self.subTest(body=body):
                with mock.patch("ibus_voice_ime.asr.qwen_asr_runtime.urllib.request.urlopen", return_value=_FakeResp(200, body)):
                    self.assertFalse(qwen_asr_runtime.warm())

    def test_warm_returns_false_on_http_error(self) -> None:
        with mock.patch(
            "ibus_voice_ime.asr.qwen_asr_runtime.urllib.request.urlopen",
            side_effect=urllib.error.HTTPError("u", 500, "err", {}, None),  # type: ignore[arg-type]
        ):
            self.assertFalse(qwen_asr_runtime.warm())

    def test_warm_returns_false_on_connection_error(self) -> None:
        with mock.patch(
            "ibus_voice_ime.asr.qwen_asr_runtime.urllib.request.urlopen",
            side_effect=ConnectionError("refused"),
        ):
            self.assertFalse(qwen_asr_runtime.warm())

    def test_warm_skipped_when_not_selected(self) -> None:
        # Override selected() to False even though env says qwen3-asr.
        with mock.patch.object(qwen_asr_runtime, "selected", return_value=False):
            with mock.patch("ibus_voice_ime.asr.qwen_asr_runtime.urllib.request.urlopen") as urlopen:
                self.assertFalse(qwen_asr_runtime.warm())
                urlopen.assert_not_called()

    def test_warm_returns_false_if_ensure_server_raises(self) -> None:
        with mock.patch.object(qwen_asr_runtime, "ensure_server", side_effect=RuntimeError("no sidecar")):
            self.assertFalse(qwen_asr_runtime.warm())


if __name__ == "__main__":
    unittest.main()
