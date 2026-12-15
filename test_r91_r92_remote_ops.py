"""Regression tests for R91 (remote update preview/execute/backup/rollback) and R92 (cross-node fault isolation)."""
import os
from pathlib import Path
import re
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

import requests

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r91-92-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-r91-r92")

import app as center
import multi_host
import system_admin


class R91R92RemoteOpsTests(unittest.TestCase):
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

    def _add_capable_node(self, name="Node-A", url="https://node-a.example.com", token="tok-a"):
        node, _ = multi_host.upsert_node(center.data, name, url, token=token)
        nid = node["id"]
        probe = MagicMock(status_code=200)
        probe.json.return_value = {
            "containers_total": 2,
            "containers_running": 2,
            "cpu_percent": 10.0,
            "memory_percent": 20.0,
            "arch": "aarch64",
            "agent_version": "1.3",
            "capabilities": {"containers": True, "images_pull": True, "remote_update": True},
        }
        with patch("multi_host.requests.get", return_value=probe):
            self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": self.csrf})
        return nid

    # --- R91 Tests ---

    def test_r91_preview_and_execute_with_rollback_reporting(self):
        nid = self._add_capable_node()
        pv_resp = MagicMock(status_code=200, content=b"{}")
        pv_resp.json.return_value = {
            "ok": True,
            "backup_supported": True,
            "items": [{"name": "demo-web", "current_image": "nginx:1.25", "target_image": "nginx:1.25", "has_update": True}],
        }
        with patch("multi_host.requests.post", return_value=pv_resp):
            pv = self.client.post(f"/nodes/api/{nid}/update/preview", data={"csrf": self.csrf, "targets": "demo-web"})
        self.assertEqual(pv.status_code, 200)
        plan_token = pv.get_json()["plan_token"]
        self.assertEqual(pv.get_json()["items"][0]["name"], "demo-web")

        # Simulated health check failure -> Agent rolled back old image & data
        fail_resp = MagicMock(status_code=409, content=b"{}")
        fail_resp.json.return_value = {
            "ok": False,
            "status": "failed",
            "rolled_back": True,
            "message": "健康检查失败 (unhealthy)",
        }
        with patch("multi_host.requests.post", return_value=fail_resp):
            up = self.client.post(
                f"/nodes/api/{nid}/update",
                data={"csrf": self.csrf, "targets": "demo-web", "plan_token": plan_token, "idempotency_key": "k-fail-1"},
            )
        self.assertEqual(up.status_code, 409)
        self.assertIn("已自动恢复旧镜像与数据", up.get_json()["message"])

    def test_r91_agent_v13_script_executes_and_rolls_back_on_unhealthy(self):
        script = multi_host.agent_script()
        ns = {}
        with patch.dict(os.environ, {"DM_AGENT_TOKEN": "agent-secret"}):
            exec(compile(script, "dm_agent.py", "exec"), ns)

        # Simulate _execute_updates when new container health check fails -> must restore backup_name
        cmds = []

        def fake_run(cmd, **_kwargs):
            cmds.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(ns["subprocess"], "check_output", side_effect=[
            '{"ID":"111122223333","Names":"sample-app","Image":"nginx:1.25","Labels":""}\n',
            '[{"Image":"sha256:oldimg","Config":{"Env":["KEEP=1"],"Cmd":[]},"HostConfig":{"Binds":["/tmp/sample:/data"],"RestartPolicy":{"Name":"unless-stopped"}}}]',
            "sha256:oldimg\n",
            '[{"State":{"Running":true,"Health":{"Status":"unhealthy"}}}]',
        ]), patch.object(ns["subprocess"], "run", side_effect=fake_run):
            code, res = ns["_execute_updates"](["sample-app"], backup=True)

        self.assertEqual(code, 409)
        self.assertTrue(res["rolled_back"])
        self.assertTrue(any(c[:2] == ["docker", "rename"] and c[3] == "sample-app" for c in cmds))
        self.assertTrue(any(c[:2] == ["docker", "start"] and c[2] == "sample-app" for c in cmds))

    # --- R92 Tests ---

    def test_r92_offline_timeout_and_revoked_token_mark_node_status(self):
        nid_off = self._add_capable_node("Off", "https://off.example.com", "t1")
        with patch("multi_host.requests.post", side_effect=requests.exceptions.ConnectionError("refused")):
            r1 = self.client.post(f"/nodes/api/{nid_off}/update", data={"csrf": self.csrf})
        self.assertEqual(r1.status_code, 409)
        self.assertEqual(next(n for n in multi_host.list_nodes(center.data) if n["id"] == nid_off)["status"], "offline")

        nid_to = self._add_capable_node("Timeout", "https://to.example.com", "t2")
        with patch("multi_host.requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            r2 = self.client.post(f"/nodes/api/{nid_to}/update", data={"csrf": self.csrf})
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(next(n for n in multi_host.list_nodes(center.data) if n["id"] == nid_to)["status"], "timeout")

        nid_auth = self._add_capable_node("Auth", "https://auth.example.com", "t3")
        auth_resp = MagicMock(status_code=401, content=b'{"message":"unauthorized"}')
        auth_resp.json.return_value = {"message": "unauthorized"}
        with patch("multi_host.requests.post", return_value=auth_resp):
            r3 = self.client.post(f"/nodes/api/{nid_auth}/update", data={"csrf": self.csrf})
        self.assertEqual(r3.status_code, 409)
        self.assertEqual(next(n for n in multi_host.list_nodes(center.data) if n["id"] == nid_auth)["status"], "auth_error")

    def test_r92_duplicate_idempotency_key_and_readonly_viewer_blocked(self):
        nid = self._add_capable_node("Dedup", "https://dedup.example.com", "t4")
        ok_resp = MagicMock(status_code=200, content=b"{}")
        ok_resp.json.return_value = {"ok": True, "status": "succeeded", "message": "updated"}
        with patch("multi_host.requests.post", return_value=ok_resp) as post_mock:
            first = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf, "idempotency_key": "dup-1"})
            second = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf, "idempotency_key": "dup-1"})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(post_mock.call_count, 1)

        # Read-only viewer cannot preview or trigger remote updates
        system_admin.upsert_user(center.data, "readonly-auditor", role="viewer", password="ViewerPassword123!")
        with self.client.session_transaction() as sess:
            sess["role"] = "viewer"
            sess["user"] = "readonly-auditor"
        with patch("multi_host.requests.post") as viewer_post:
            pv = self.client.post(f"/nodes/api/{nid}/update/preview", data={"csrf": self.csrf, "targets": "web"})
            up = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf, "targets": "web"})
        self.assertEqual(pv.status_code, 403)
        self.assertEqual(up.status_code, 403)
        viewer_post.assert_not_called()

    def test_r92_batch_update_isolates_single_node_failure(self):
        nid_bad = self._add_capable_node("Bad", "https://bad.example.com", "t-bad")
        nid_good = self._add_capable_node("Good", "https://good.example.com", "t-good")

        def side_effect(url, **_kwargs):
            if "bad.example.com" in url:
                raise requests.exceptions.ConnectionError("node down")
            ok = MagicMock(status_code=200, content=b"{}")
            ok.json.return_value = {"ok": True, "status": "succeeded", "message": "updated"}
            return ok

        with patch("multi_host.requests.post", side_effect=side_effect):
            res = self.client.post(
                "/nodes/api/batch-update",
                json={"node_ids": [nid_bad, nid_good], "targets": ["app"]},
                headers={"X-CSRF-Token": self.csrf},
            )
        # Fallback if CSRF checks form/header: pass form if 403
        if res.status_code == 403:
            with patch("multi_host.requests.post", side_effect=side_effect):
                res = self.client.post(
                    "/nodes/api/batch-update",
                    data={"csrf": self.csrf, "node_ids": f"{nid_bad},{nid_good}", "targets": "app"},
                )
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["succeeded"], 1)
        self.assertEqual(body["failed"], 1)
        by_id = {x["node_id"]: x for x in body["results"]}
        self.assertFalse(by_id[nid_bad]["ok"])
        self.assertTrue(by_id[nid_good]["ok"])


if __name__ == "__main__":
    unittest.main()
