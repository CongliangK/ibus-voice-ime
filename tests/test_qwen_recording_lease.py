"""Recording lease protocol over loopback, without loading Qwen or torch."""
from __future__ import annotations

import http.client
import io
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ibus_voice_ime.asr import qwen_asr_server  # noqa: E402


class RecordingLeaseEndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self.model_path = "/models/Qwen3-ASR-1.7B"
        self.manager = qwen_asr_server.ModelManager(self.model_path, None, 5, 1)
        manager_patch = mock.patch.object(qwen_asr_server, "_MANAGER", self.manager)
        manager_patch.start()
        self.addCleanup(manager_patch.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), qwen_asr_server.Handler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(self.server.shutdown)

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            with connection.getresponse() as response:
                return response.status, json.load(response)
        finally:
            connection.close()

    def test_plain_warm_keeps_response_shape_and_leased_warm_clamps_duration(self) -> None:
        self.manager._set_model_for_test("1.7b", object())
        self.manager._set_state_for_test("1.7b")
        legacy = {"status": "warm", "model": self.model_path, "alias": "1.7b", "loaded": True}
        self.assertEqual(self._post("/warm", {}), (200, legacy))
        with mock.patch.object(qwen_asr_server.time, "monotonic", return_value=100.0):
            status, body = self._post("/warm", {"hold_seconds": 99999999})
            self.assertEqual(status, 200)
            token = body.pop("recording_lease")
            self.assertRegex(token, r"\A[0-9a-f]{32}\Z")
            self.assertEqual(body, legacy)
            self.assertEqual(self.manager._recording_leases[token], 86500.0)
            self.assertEqual(self._post("/release", {"recording_lease": token}), (200, {"status": "released"}))
            self.assertFalse(self.manager._recording_leases)

    def test_invalid_hold_and_unknown_release_do_not_attempt_activation(self) -> None:
        activity = self.manager._last_activity
        with mock.patch.object(self.manager, "_ensure_active_locked") as activate:
            for value in (True, None, "30", 1.0, 0, -1, []):
                with self.subTest(value=value):
                    status, body = self._post("/warm", {"hold_seconds": value})
                    self.assertEqual(status, 400)
                    self.assertIn("hold_seconds", body["error"])
            self.assertEqual(self._post("/release", {"recording_lease": "unknown"})[0], 200)
            self.assertEqual(self._post("/release", {"recording_lease": 123})[0], 400)
            activate.assert_not_called()
        self.assertEqual(self.manager._last_activity, activity)
        self.assertFalse(self.manager._recording_leases)

    def test_failed_warm_does_not_grant_lease(self) -> None:
        with mock.patch.object(self.manager, "_ensure_active_locked", side_effect=RuntimeError("load failed")):
            status, body = self._post("/warm", {"hold_seconds": 30})
        self.assertEqual(status, 500)
        self.assertNotIn("recording_lease", body)
        self.assertFalse(self.manager._recording_leases)

    def test_failed_warm_response_revokes_only_its_lease(self) -> None:
        self.manager._set_model_for_test("1.7b", object())
        self.manager._set_state_for_test("1.7b")
        _, prior = self._post("/warm", {"hold_seconds": 60})

        payload = b'{"hold_seconds": 60}'
        handler = mock.Mock(headers={"Content-Length": str(len(payload))}, rfile=io.BytesIO(payload))
        handler.wfile.write.side_effect = BrokenPipeError
        with self.assertRaises(BrokenPipeError):
            qwen_asr_server._handle_warm(handler)

        self.assertEqual(set(self.manager._recording_leases), {prior["recording_lease"]})
        self.assertEqual(self._post("/release", prior)[0], 200)  # The inference lock was released.



if __name__ == "__main__":
    unittest.main()
