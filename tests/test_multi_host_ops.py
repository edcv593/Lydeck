"""Unit tests for v1.2 Direction C: Multi-host container control, image pull, and Agent v1.1."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-mhops-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-multi-host-ops")

import app as center
import multi_host


class _FakeContainer:
    def __init__(self, cid, name, image, status="running", project="", ports=None):
        self.id = cid
        self.short_id = cid[:12]
        self.name = name
        self.status = status
        self.labels = {"com.docker.compose.project": project} if project else {}
        self.image = SimpleNamespace(tags=[image] if image else [])
        self.attrs = {
            "Config": {"Image": image, "Labels": self.labels},
            "State": {"Status": status},
            "NetworkSettings": {"Ports": ports or {}},
        }
        self.actions = []

    def start(self):
        self.actions.append("start")
        self.status = "running"

    def stop(self):
        self.actions.append("stop")
        self.status = "exited"

    def restart(self):
        self.actions.append("restart")
        self.status = "running"


class _FakeEngine:
    def __init__(self, containers):
        self._containers = {c.short_id: c for c in containers}
        self._containers.update({c.id: c for c in containers})
        self._containers.update({c.name: c for c in containers})
        self.pulled = []
        self.containers = SimpleNamespace(
            list=lambda all=True: list(containers),
            get=lambda cid: self._containers[cid],
        )
        self.images = SimpleNamespace(pull=lambda ref: self.pulled.append(ref))

    def close(self):
        pass


class MultiHostOpsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        self.csrf = self._login()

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
        home = self.client.get("/nodes")
        m2 = re.search(r'data-csrf="([^"]+)"', home.get_data(as_text=True))
        return m2.group(1)

    def test_nodes_page_renders_console(self):
        fake = _FakeEngine([])
        with patch.object(center.docker, "from_env", return_value=fake):
            res = self.client.get("/nodes")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("节点容器与镜像操控台", html)
        self.assertIn("nc-pull-form", html)
        self.assertIn("inspect-node", html)

    def test_local_containers_list_and_control(self):
        c1 = _FakeContainer(
            "aaaa111122223333",
            "web-app",
            "nginx:alpine",
            status="exited",
            project="center-web",
        )
        c2 = _FakeContainer(
            "bbbb444455556666",
            "db-main",
            "postgres:16",
            status="running",
            project="center-db",
            ports={"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15432"}]},
        )
        fake = _FakeEngine([c1, c2])

        with patch.object(center.docker, "from_env", return_value=fake):
            res = self.client.get("/nodes/api/local/containers")
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertEqual(body["node_id"], "local")
            self.assertEqual([x["name"] for x in body["containers"]], ["db-main", "web-app"])
            self.assertIn("127.0.0.1:15432->5432/tcp", body["containers"][0]["ports"])

            r_start = self.client.post("/nodes/api/local/containers/aaaa11112222/start", data={"csrf": self.csrf})
            self.assertEqual(r_start.status_code, 200)
            self.assertEqual(c1.actions, ["start"])

            r_bad = self.client.post("/nodes/api/local/containers/aaaa11112222/kill", data={"csrf": self.csrf})
            self.assertEqual(r_bad.status_code, 400)

    def test_local_self_container_protection(self):
        self_c = _FakeContainer("cccc777788889999", "docker-manger-center", "docker-manger:local", status="running")
        fake = _FakeEngine([self_c])
        with patch.dict(os.environ, {"HOSTNAME": "cccc77778888"}), patch.object(center.docker, "from_env", return_value=fake):
            res = self.client.post("/nodes/api/local/containers/cccc77778888/stop", data={"csrf": self.csrf})
        self.assertEqual(res.status_code, 400)
        self.assertIn("自身容器", res.get_json()["message"])
        self.assertEqual(self_c.actions, [])

    def test_local_image_pull_and_validation(self):
        fake = _FakeEngine([])
        with patch.object(center.docker, "from_env", return_value=fake):
            ok_res = self.client.post("/nodes/api/local/images/pull", data={"csrf": self.csrf, "image": "alpine:3.20"})
            self.assertEqual(ok_res.status_code, 200)
            self.assertEqual(fake.pulled, ["alpine:3.20"])

            bad_res = self.client.post("/nodes/api/local/images/pull", data={"csrf": self.csrf, "image": "--all-tags alpine"})
            self.assertEqual(bad_res.status_code, 400)

    def test_remote_node_containers_control_and_pull(self):
        node, _tok = multi_host.upsert_node(center.data, "Tokyo Edge", "https://edge.example.com", token="sec-tok-123")
        nid = node["id"]

        mock_get = MagicMock(status_code=200, content=b"{}")
        mock_get.json.return_value = {
            "containers": [
                {"id": "111122223333", "name": "edge-api", "image": "caddy:2", "state": "running", "ports": "443->443/tcp", "project": "edge"}
            ]
        }
        with patch.object(multi_host.requests, "get", return_value=mock_get) as m_get:
            res = self.client.get(f"/nodes/api/{nid}/containers")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["containers"][0]["name"], "edge-api")
        self.assertEqual(m_get.call_args.kwargs["headers"]["Authorization"], "Bearer sec-tok-123")

        mock_post = MagicMock(status_code=200, content=b'{"ok": true, "message": "container 111122223333 restart ok"}')
        mock_post.json.return_value = {"ok": True, "message": "container 111122223333 restart ok"}
        with patch.object(multi_host.requests, "post", return_value=mock_post) as m_post:
            res_act = self.client.post(f"/nodes/api/{nid}/containers/111122223333/restart", data={"csrf": self.csrf})
        self.assertEqual(res_act.status_code, 200)
        self.assertTrue(m_post.call_args.args[0].endswith("/containers/111122223333/restart"))

        mock_pull = MagicMock(status_code=200, content=b'{"ok": true, "message": "pulled redis:7"}')
        mock_pull.json.return_value = {"ok": True, "message": "pulled redis:7"}
        with patch.object(multi_host.requests, "post", return_value=mock_pull) as m_pull:
            res_pull = self.client.post(f"/nodes/api/{nid}/images/pull", data={"csrf": self.csrf, "image": "redis:7"})
        self.assertEqual(res_pull.status_code, 200)
        self.assertEqual(m_pull.call_args.kwargs["json"], {"image": "redis:7"})

        miss = self.client.get("/nodes/api/nonexistent/containers")
        self.assertEqual(miss.status_code, 404)

    def test_agent_script_v11_compiles_and_has_endpoints(self):
        script = multi_host.agent_script()
        compile(script, "dm_agent.py", "exec")
        self.assertIn('AGENT_VERSION = "1.4"', script)
        self.assertIn('"/containers"', script)
        self.assertIn('"/images/pull"', script)
        self.assertIn("_host_metrics", script)


    def test_rollback_image_prefers_real_tag(self):
        c = _FakeContainer("dddd111122223333", "zabbix-srv", "docker-manger-rollback/9b948da5:2", status="running", project="zabbix")
        c.image = SimpleNamespace(tags=["docker-manger-rollback/9b948da5:2", "zabbix/zabbix-server-mysql:ubuntu-8.0.0"])
        fake = _FakeEngine([c])
        with patch.object(center.docker, "from_env", return_value=fake):
            res = self.client.get("/nodes/api/local/containers")
        self.assertEqual(res.status_code, 200)
        item = res.get_json()["containers"][0]
        self.assertEqual(item["image"], "zabbix/zabbix-server-mysql:ubuntu-8.0.0")
        self.assertTrue(item["is_rollback"])
        self.assertEqual(item["raw_image"], "docker-manger-rollback/9b948da5:2")

if __name__ == "__main__":
    unittest.main()
