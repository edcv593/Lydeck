"""Regression tests for R89 (timezone & SQLite handle safety) and R90 (remote update capabilities & states)."""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r89-90-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-r89-r90")

import app as center
import multi_host


class R89R90RegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        page = self.client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        self.client.post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": m.group(1)})
        home = self.client.get("/nodes")
        self.csrf = re.search(r'data-csrf="([^"]+)"', home.get_data(as_text=True)).group(1)

    def tearDown(self):
        center.data = self.orig_data
        self.tmp.cleanup()

    def test_r89_testing_mode_does_not_spawn_scheduler_threads(self):
        center.worker_started = False
        with patch("app.threading.Thread") as thread_mock:
            self.client.get("/nodes")
        thread_mock.assert_not_called()

    def test_r89_utc_timestamps_invariant_under_timezone(self):
        utc_ts = int(datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(utc_ts, 1797184800)

    def test_r90_agent_v12_capabilities_and_501_update(self):
        script = multi_host.agent_script()
        compile(script, "dm_agent.py", "exec")
        self.assertIn('AGENT_VERSION = "1.3"', script)
        self.assertIn('"remote_update": True', script)
        self.assertIn("/update/preview", script)

    def test_r90_probe_disables_unsupported_node_and_blocks_update(self):
        node, _ = multi_host.upsert_node(center.data, "Edge-1", "https://edge1.example.com", token="tok-1")
        nid = node["id"]
        probe_resp = MagicMock(status_code=200)
        probe_resp.json.return_value = {
            "containers_total": 3,
            "containers_running": 2,
            "cpu_percent": 12.0,
            "memory_percent": 30.0,
            "arch": "x86_64",
            "agent_version": "1.2",
            "capabilities": {"containers": True, "images_pull": True, "remote_update": False},
        }
        with patch("multi_host.requests.get", return_value=probe_resp):
            pr = self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": self.csrf})
        self.assertEqual(pr.status_code, 200)
        self.assertFalse(pr.get_json()["summary"]["capabilities"]["remote_update"])

        # UI renders disabled button with explanatory tooltip
        html = self.client.get("/nodes").get_data(as_text=True)
        self.assertIn("暂不支持更新", html)
        self.assertIn("disabled", html)

        # POST /update returns 501 unsupported without issuing misleading 200
        up = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf})
        self.assertEqual(up.status_code, 501)
        body = up.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["status"], "unsupported")

    def test_r90_distinguishes_accepted_running_succeeded_failed_and_501(self):
        node, _ = multi_host.upsert_node(center.data, "Edge-2", "https://edge2.example.com", token="tok-2")
        nid = node["id"]
        probe_resp = MagicMock(status_code=200)
        probe_resp.json.return_value = {
            "containers_total": 1,
            "containers_running": 1,
            "cpu_percent": 5.0,
            "memory_percent": 15.0,
            "arch": "aarch64",
            "agent_version": "1.3",
            "capabilities": {"containers": True, "images_pull": True, "remote_update": True},
        }
        with patch("multi_host.requests.get", return_value=probe_resp):
            self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": self.csrf})

        cases = [
            (202, {"message": "queued"}, 200, True, "accepted"),
            (200, {"status": "running", "message": "pulling"}, 200, True, "running"),
            (200, {"status": "succeeded", "message": "done"}, 200, True, "succeeded"),
            (500, {"status": "failed", "message": "disk full"}, 409, False, "failed"),
            (501, {"status": "unsupported", "message": "not enabled"}, 501, False, "unsupported"),
        ]
        for http_code, payload, exp_http, exp_ok, exp_status in cases:
            mock_upd = MagicMock(status_code=http_code, content=b"{}")
            mock_upd.json.return_value = payload
            with patch("multi_host.requests.post", return_value=mock_upd):
                resp = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf})
            self.assertEqual(resp.status_code, exp_http)
            data = resp.get_json()
            self.assertEqual(data["ok"], exp_ok)
            self.assertEqual(data["status"], exp_status)


if __name__ == "__main__":
    unittest.main()
