import io
import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

from traffic_api.health import check_database, check_relay


class HealthProbeTests(unittest.TestCase):
    def test_relay_available_is_distinct_from_api_reachability(self):
        data = {"items": [{"name": "alain-camera-01", "available": False, "ready": True}]}
        with patch("traffic_api.health.urlopen", return_value=io.BytesIO(json.dumps(data).encode())) as request:
            result = check_relay()
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["stream_ready"])
        self.assertTrue(request.call_args.args[0].endswith("/v3/paths/list"))
        self.assertLessEqual(request.call_args.kwargs["timeout"], 2)

    def test_relay_path_missing_is_not_a_ready_stream(self):
        with patch("traffic_api.health.urlopen", return_value=io.BytesIO(b'{"items": []}')):
            self.assertFalse(check_relay()["stream_ready"])

    def test_relay_failure_has_actionable_safe_detail(self):
        with patch("traffic_api.health.urlopen", side_effect=URLError("private internals")):
            result = check_relay()
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["stream_ready"])
        self.assertNotIn("private internals", result["detail"])

    def test_database_failure_does_not_expose_connection_details(self):
        with patch("traffic_api.health.engine.connect", side_effect=RuntimeError("a-secret-password")):
            result = check_database()
        self.assertEqual(result["status"], "error")
        self.assertNotIn("a-secret-password", result["detail"])


if __name__ == "__main__":
    unittest.main()
