import json
import time
from unittest import TestCase
from unittest.mock import patch

import store_precheck
from test_web import center


class StorePrecheckTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {
            "Authorization": "Basic YWRtaW46dGVzdC1vbmx5",
            "X-Requested-With": "XMLHttpRequest",
        }
        self.keys = ["casaos-precheckok"]
        self.paths = [
            "Apps/PrecheckOk/docker-compose.yml",
            "Apps/PrecheckBad/docker-compose.yml",
            "Apps/PrecheckNet/docker-compose.yml",
        ]
        self.names = ["PrecheckOk", "PrecheckBad", "PrecheckNet"]
        self.addCleanup(self._cleanup)
        with center.status_db() as db:
            for name, path in zip(self.names, self.paths):
                db.execute(
                    "INSERT OR REPLACE INTO store_index VALUES(?,?,?)",
                    ("casaos", name, json.dumps([path])),
                )

    def _cleanup(self):
        with store_precheck._precheck_lock:
            store_precheck._precheck_state.update({
                "running": False,
                "total": 0,
                "done": 0,
                "compatible": 0,
                "incompatible": 0,
                "skipped": 0,
                "last_app": "",
            })
        with center.status_db() as db:
            for name in self.names:
                db.execute("DELETE FROM store_index WHERE source='casaos' AND name=?", (name,))
            for path in self.paths:
                db.execute("DELETE FROM store_compatibility WHERE source='casaos' AND path=?", (path,))
            for key in self.keys:
                db.execute("DELETE FROM online_templates WHERE key=?", (key,))

    def test_bulk_precheck_promotes_compatible_and_skips_network_errors(self):
        def fake_fetch(source, path, version=None):
            if "PrecheckOk" in path:
                meta = {
                    "name": "PrecheckOk",
                    "title": "PrecheckOk",
                    "description": "Ready app",
                    "category": "效率办公",
                    "categories": ["效率办公"],
                    "icon": "",
                    "port": 8188,
                    "target": 80,
                    "image": "nginx:alpine",
                    "services": [["app", "nginx:alpine", ["8188:80"], 0]],
                    "env": {},
                    "required_env": [],
                    "mounts": [],
                }
                spec = {
                    "services": {
                        "app": {"image": "nginx:alpine", "ports": ["8188:80"]}
                    }
                }
                return meta, spec
            if "PrecheckBad" in path:
                raise ValueError("不支持的模板语法")
            raise OSError("temporary network error")

        with patch("app.docker.from_env") as engine, patch(
            "store_precheck.online_store.fetch_template", side_effect=fake_fetch
        ):
            engine.return_value.containers.list.return_value = []
            self.client.get("/", headers=self.auth)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf"]

            res = self.client.post("/store/precheck", data={"csrf": csrf}, headers=self.auth)
            self.assertIn(res.status_code, (200, 202))
            data = res.get_json()
            self.assertGreaterEqual(data["total"], 3)

            deadline = time.time() + 5.0
            status = data
            while status.get("running") and time.time() < deadline:
                time.sleep(0.05)
                status = self.client.get("/store/precheck/status", headers=self.auth).get_json()

            self.assertFalse(status["running"])
            self.assertEqual(status["compatible"], 1)
            self.assertEqual(status["incompatible"], 1)
            self.assertEqual(status["skipped"], 1)

            with center.status_db() as db:
                ok_row = db.execute(
                    "SELECT key, source FROM online_templates WHERE key='casaos-precheckok'"
                ).fetchone()
                bad_row = db.execute(
                    "SELECT reason FROM store_compatibility WHERE source='casaos' AND path=?",
                    ("Apps/PrecheckBad/docker-compose.yml",),
                ).fetchone()
                net_row = db.execute(
                    "SELECT reason FROM store_compatibility WHERE source='casaos' AND path=?",
                    ("Apps/PrecheckNet/docker-compose.yml",),
                ).fetchone()
            self.assertIsNotNone(ok_row)
            self.assertIsNotNone(bad_row)
            self.assertIn("不支持的模板语法", bad_row[0])
            self.assertIsNone(net_row)

            html = self.client.get("/", headers=self.auth).get_data(as_text=True)
            self.assertIn("PrecheckOk", html)
            self.assertIn("一键安装", html)
            self.assertIn("PrecheckBad", html)
            self.assertIn("不兼容", html)
            self.assertIn("btn-store-precheck", html)
