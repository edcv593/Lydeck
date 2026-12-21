"""Unit tests for v1.3 Direction G: Visual unification of /docker/networks, /docker/ports, and /notifications."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-v13ui-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-v13-ui-unify")

import app as center
import console_views


class V13UiUnificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        self._login()

    def tearDown(self):
        center.data = self.orig_data
        self.tmp.cleanup()

    def _login(self):
        page = self.client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        token = m.group(1)
        resp = self.client.post(
            "/login",
            data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": token},
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (302, 303))

    def test_networks_and_ports_render_dense_table_shell_and_ai_audit(self):
        fake_api = SimpleNamespace(
            containers=lambda all=True: [],
            networks=lambda: [
                {
                    "Id": "net1234567890",
                    "Name": "bridge",
                    "Driver": "bridge",
                    "Internal": False,
                    "IPAM": {"Config": [{"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"}]},
                    "Labels": {},
                }
            ],
        )
        fake_client = SimpleNamespace(api=fake_api, close=lambda: None)
        with patch.object(console_views.docker, "from_env", return_value=fake_client):
            net_res = self.client.get("/docker/networks")
            port_res = self.client.get("/docker/ports")

        self.assertEqual(net_res.status_code, 200)
        net_html = net_res.get_data(as_text=True)
        self.assertIn("net-table-shell", net_html)
        self.assertIn("net-table-head", net_html)
        self.assertIn("net-ai-audit", net_html)
        self.assertIn("net-drv-chip", net_html)

        self.assertEqual(port_res.status_code, 200)
        port_html = port_res.get_data(as_text=True)
        self.assertIn("net-table-shell", port_html)
        self.assertIn("port-table-head", port_html)
        self.assertIn("port-ai-audit", port_html)

    def test_notifications_renders_kpi_strip_and_history_table_header(self):
        res = self.client.get("/notifications")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("nt-kpi-row", html)
        self.assertIn("nt-history-shell", html)
        self.assertIn("nt-history-head", html)
        self.assertIn("delivery-search", html)
        self.assertIn("delivery-retry-btn", html)


if __name__ == "__main__":
    unittest.main()
