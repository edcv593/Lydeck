from unittest import TestCase
from unittest.mock import patch

import yaml

import access_policy
from tests.test_web import center


class AccessPolicyTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {
            "Authorization": "Basic YWRtaW46dGVzdC1vbmx5",
            "X-Requested-With": "XMLHttpRequest",
        }
        self.project = "center-access-demo"
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with center.status_db() as db:
            db.execute("DELETE FROM managed WHERE project IN (?, 'center-excalidraw')", (self.project,))

    def test_rewrite_spec_bind_and_snippets(self):
        spec = yaml.safe_dump({
            "services": {
                "web": {
                    "image": "komari:latest",
                    "ports": ["127.0.0.1:26344:25774", "127.0.0.1:5353:53/udp"],
                }
            }
        })
        updated, count = access_policy.rewrite_spec_bind(spec, "0.0.0.0")
        self.assertEqual(count, 2)
        parsed = yaml.safe_load(updated)
        self.assertEqual(parsed["services"]["web"]["ports"], ["0.0.0.0:26344:25774", "0.0.0.0:5353:53/udp"])

        eps = access_policy.extract_port_endpoints(updated)
        snippets = access_policy.build_proxy_snippets(eps, domain="komari.example.com", ssh_host="161.33.15.27")
        self.assertIn("komari.example.com", snippets["caddy"])
        self.assertIn("reverse_proxy 127.0.0.1:26344", snippets["caddy"])
        self.assertIn("proxy_pass http://127.0.0.1:26344;", snippets["nginx"])
        self.assertIn("-L 26344:127.0.0.1:26344", snippets["ssh"])

    def test_project_access_info_and_bind_mode_switch(self):
        spec = yaml.safe_dump({"services": {"web": {"image": "nginx:alpine", "ports": ["127.0.0.1:26344:25774"]}}})
        with center.status_db() as db:
            db.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", (self.project, 26344, spec))

        with patch("app.docker.from_env") as engine, patch("app.deploy") as deploy_mock:
            engine.return_value.containers.list.return_value = []
            self.client.get("/", headers=self.auth)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf"]

            info = self.client.get(f"/project/{self.project}/access-info?domain=demo.test", headers=self.auth)
            self.assertEqual(info.status_code, 200)
            payload = info.get_json()
            self.assertTrue(payload["managed"])
            self.assertEqual(payload["bind_mode"], "127.0.0.1")
            self.assertIn("demo.test", payload["snippets"]["caddy"])

            res = self.client.post(
                f"/project/{self.project}/bind-mode",
                data={"csrf": csrf, "bind_mode": "0.0.0.0"},
                headers=self.auth,
            )
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.get_json()["bind_mode"], "0.0.0.0")
            deploy_mock.assert_called_once()
            _, _, deployed_spec = deploy_mock.call_args[0]
            self.assertIn("0.0.0.0:26344:25774", deployed_spec)

            info2 = self.client.get(f"/project/{self.project}/access-info", headers=self.auth).get_json()
            self.assertEqual(info2["bind_mode"], "0.0.0.0")

    def test_install_accepts_bind_mode_override(self):
        with patch("app.docker.from_env") as engine, patch("app.deploy") as deploy_mock, patch(
            "app.host_ports.reserved", return_value=set()
        ):
            engine.return_value.containers.list.return_value = []
            home = self.client.get("/", headers=self.auth).get_data(as_text=True)
            self.assertIn('name="bind_mode"', home)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf"]

            resp = self.client.post(
                "/install/excalidraw",
                data={"csrf": csrf, "auto_ports": "0", "port": "28123", "bind_mode": "0.0.0.0"},
                headers=self.auth,
            )
            self.assertIn(resp.status_code, (302, 200))
            deploy_mock.assert_called_once()
            _, _, deployed_spec = deploy_mock.call_args[0]
            self.assertIn("0.0.0.0:${APP_PORT}:80", deployed_spec)
            with center.status_db() as db:
                db.execute("DELETE FROM managed WHERE project='center-excalidraw'")
    def test_store_and_container_linkage_and_sidebar_context(self):
        from types import SimpleNamespace

        spec = yaml.safe_dump({"services": {"web": {"image": "nginx:alpine", "ports": ["127.0.0.1:26344:80"]}}})
        with center.status_db() as db:
            db.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", ("center-excalidraw", 26344, spec))

        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = [
                SimpleNamespace(
                    name="center-excalidraw-web-1",
                    id="b" * 64,
                    labels={"com.docker.compose.project": "center-excalidraw", "com.docker.compose.service": "web"},
                    status="running",
                    attrs={"NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "26344"}]}}, "Config": {"Image": "nginx:alpine"}},
                )
            ]
            home = self.client.get("/", headers=self.auth).get_data(as_text=True)
            self.assertIn("/docker/containers?project=center-excalidraw", home)
            self.assertIn("/workbench/project/center-excalidraw?from=store", home)

            from_containers = self.client.get("/workbench/project/center-excalidraw?from=containers", headers=self.auth).get_data(as_text=True)
            self.assertIn("← 返回容器实例", from_containers)
            self.assertIn('class="nav active" href="/docker/containers"', from_containers)

            from_store = self.client.get("/workbench/project/center-excalidraw?from=store", headers=self.auth).get_data(as_text=True)
            self.assertIn("← 返回应用商店", from_store)

            from_workbench = self.client.get("/workbench/project/center-excalidraw?from=workbench", headers=self.auth).get_data(as_text=True)
            self.assertIn("← Compose 编排", from_workbench)
            self.assertIn('class="nav active" href="/#workbench"', from_workbench)
