"""Unit tests for persistent container aliases and notes across pages."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-cmeta-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-container-meta")

import app as center
import console_views
import container_meta


class ContainerMetaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        # console_views captures `data` closure from app at register time; patch container_meta path via save/load or app.data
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

    def test_save_load_and_clear_container_meta(self):
        saved = container_meta.save_meta(self.tmp.name, "/center-1panel-zabbix-server-1", alias="Zabbix 核心", note="监控主库")
        self.assertEqual(saved["name"], "center-1panel-zabbix-server-1")
        self.assertEqual(saved["alias"], "Zabbix 核心")
        loaded = container_meta.load_meta(self.tmp.name)
        self.assertEqual(loaded["center-1panel-zabbix-server-1"]["note"], "监控主库")

        # Clearing both alias and note removes the entry
        container_meta.save_meta(self.tmp.name, "center-1panel-zabbix-server-1", alias="", note="")
        self.assertNotIn("center-1panel-zabbix-server-1", container_meta.load_meta(self.tmp.name))

    def test_container_rows_and_nodes_api_include_alias_and_note(self):
        container_meta.save_meta(center.data, "center-fnos-actual-budget-web-1", alias="记账系统", note="家庭财务")

        fake_api = SimpleNamespace(
            containers=lambda all=True: [{
                "Id": "ad92151581ba0000",
                "Names": ["/center-fnos-actual-budget-web-1"],
                "Image": "actualbudget/actual-server:26.12.0",
                "State": "running",
                "Status": "Up 2 hours",
                "Created": 1700000000,
                "Labels": {"com.docker.compose.project": "center-fnos-actual-budget"},
                "Ports": [],
                "NetworkSettings": {"Networks": {}},
                "Mounts": [],
            }]
        )
        rows = console_views.container_rows(fake_api, center.data)
        self.assertEqual(rows[0]["alias"], "记账系统")
        self.assertEqual(rows[0]["note"], "家庭财务")
        self.assertEqual(rows[0]["display_name"], "记账系统")

        fake_c = SimpleNamespace(
            id="ad92151581ba0000",
            short_id="ad92151581ba",
            name="center-fnos-actual-budget-web-1",
            status="running",
            labels={"com.docker.compose.project": "center-fnos-actual-budget"},
            image=SimpleNamespace(tags=["actualbudget/actual-server:26.12.0"]),
            attrs={"Config": {"Image": "actualbudget/actual-server:26.12.0"}, "State": {"Status": "running"}, "NetworkSettings": {"Ports": {}}},
        )
        fake_engine = SimpleNamespace(containers=SimpleNamespace(list=lambda all=True: [fake_c]), close=lambda: None)
        with patch.object(center.docker, "from_env", return_value=fake_engine):
            res = self.client.get("/nodes/api/local/containers")
        self.assertEqual(res.status_code, 200)
        item = res.get_json()["containers"][0]
        self.assertEqual(item["alias"], "记账系统")
        self.assertEqual(item["note"], "家庭财务")
        self.assertEqual(item["display_name"], "记账系统")

    def test_update_center_meta_submission(self):
        import shutil
        import subprocess
        from pathlib import Path
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js unavailable")
        subprocess.run([node, str(Path(__file__).with_name("update_meta.cjs"))], check=True, timeout=15)

    def test_meta_api_endpoint_roundtrip(self):
        r = self.client.post(
            "/docker/containers/meta",
            data={"csrf": self.csrf, "name": "demo-app-1", "alias": "演示服务", "note": "测试用途"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["alias"], "演示服务")
        g = self.client.get("/docker/containers/meta")
        self.assertEqual(g.status_code, 200)
        self.assertEqual(g.get_json()["meta"]["demo-app-1"]["note"], "测试用途")

        # Cleanup
        self.client.post("/docker/containers/meta", data={"csrf": self.csrf, "name": "demo-app-1", "alias": "", "note": ""})


if __name__ == "__main__":
    unittest.main()
