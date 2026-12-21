"""R104 verification: Agent v1.4 remote read-only logs, sanitized inspect, and deploy templates."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r104-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-r104")

import multi_host


class _FakeResp:
    def __init__(self, code, payload):
        self.status_code = code
        self._payload = payload
        self.content = json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload


class R104AgentInspectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        multi_host.upsert_node(self.data, "SG Node", "https://sg-agent.example.com", token="sg-tok", node_id="sg-1")

    def tearDown(self):
        self.tmp.cleanup()

    def test_agent_script_v14_has_logs_and_inspect(self):
        src = multi_host.agent_script()
        self.assertIn('AGENT_VERSION = "1.4"', src)
        self.assertIn('"logs": True, "inspect": True', src)
        self.assertIn('("logs", "inspect")', src)

    def test_sanitize_inspect_payload_redacts_env_values(self):
        raw = {
            "Id": "abcdef1234567890",
            "Name": "/sg-api",
            "Config": {"Image": "nginx:alpine", "Env": ["DB_PASSWORD=supersecret", "API_KEY=tok123"]},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            "NetworkSettings": {"Networks": {"bridge": {}}, "Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8080"}]}},
            "State": {"Status": "running", "StartedAt": "2026-12-15T00:00:00Z"},
            "Mounts": [{"Source": "/srv/data", "Destination": "/data", "RW": True}],
        }
        cleaned = multi_host._sanitize_inspect_payload(raw)
        dumped = json.dumps(cleaned)
        self.assertNotIn("supersecret", dumped)
        self.assertNotIn("tok123", dumped)
        self.assertEqual(cleaned["env_keys"], ["DB_PASSWORD", "API_KEY"])
        self.assertEqual(cleaned["ports"], ["127.0.0.1:8080->80/tcp"])

    def test_remote_logs_and_inspect_forwarding(self):
        with patch.object(multi_host.requests, "get", return_value=_FakeResp(200, {"ok": True, "lines": "line1\nline2"})):
            res = multi_host.fetch_node_container_logs(None, self.data, "sg-1", "abcdef123456", tail=50)
        self.assertTrue(res["ok"])
        self.assertIn("line1", res["lines"])

        with patch.object(multi_host.requests, "get", return_value=_FakeResp(200, {"ok": True, "inspect": {"name": "sg-api", "env_keys": ["PORT"]}})):
            res2 = multi_host.inspect_node_container(None, self.data, "sg-1", "abcdef123456")
        self.assertEqual(res2["inspect"]["name"], "sg-api")


if __name__ == "__main__":
    unittest.main()
