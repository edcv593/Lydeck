from unittest import TestCase
from unittest.mock import MagicMock, patch
import docker
import console_views
from tests.test_web import center


class Round43And44ContainerUpgradeTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_safe_container_details_redacts_secrets_and_formats_limits(self):
        attrs = {
            "Id": "abc123def456",
            "Name": "/actual-budget",
            "Config": {
                "Image": "actualbudget/actual-server:latest",
                "Env": ["TZ=Asia/Tokyo", "MYSQL_ROOT_PASSWORD=supersecret", "API_TOKEN=tok123"],
                "Cmd": ["node", "app.js"],
                "WorkingDir": "/app",
            },
            "HostConfig": {
                "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                "NanoCpus": 1500000000,
                "Memory": 536870912,
                "NetworkMode": "bridge",
            },
            "NetworkSettings": {
                "Networks": {"bridge": {"IPAddress": "172.17.0.5", "Gateway": "172.17.0.1", "Aliases": ["actual"]}},
                "Ports": {"5006/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5006"}]},
            },
            "Mounts": [{"Type": "volume", "Name": "actual_data", "Destination": "/data", "RW": True}],
        }
        details = console_views.safe_container_details(attrs)
        self.assertEqual(details["restart_policy"], "unless-stopped")
        self.assertEqual(details["limits"]["cpu_cores"], 1.5)
        self.assertEqual(details["limits"]["memory_bytes"], 536870912)
        env_map = {e["key"]: e for e in details["env"]}
        self.assertEqual(env_map["TZ"]["value"], "Asia/Tokyo")
        self.assertFalse(env_map["TZ"]["masked"])
        self.assertEqual(env_map["MYSQL_ROOT_PASSWORD"]["value"], "••••••")
        self.assertTrue(env_map["MYSQL_ROOT_PASSWORD"]["masked"])
        self.assertTrue(env_map["API_TOKEN"]["masked"])
        self.assertEqual(details["networks"][0]["ip"], "172.17.0.5")

    def test_details_endpoint_auth_validation_and_response(self):
        self.assertEqual(self.client.get("/docker/containers/abc123/details").status_code, 401)
        self.assertEqual(self.client.get("/docker/containers/bad$id/details", auth=("admin", "test-only")).status_code, 400)
        fake_docker = MagicMock()
        fake_docker.containers.get.side_effect = docker.errors.NotFound("missing")
        with patch("console_views.docker.from_env", return_value=fake_docker):
            self.assertEqual(self.client.get("/docker/containers/missing123/details", auth=("admin", "test-only")).status_code, 404)

        fake_container = MagicMock()
        fake_container.attrs = {"Id": "abc123", "Name": "/demo", "Config": {"Image": "nginx:alpine", "Env": ["SECRET_KEY=abc"]}, "HostConfig": {}, "NetworkSettings": {}, "Mounts": []}
        fake_docker2 = MagicMock()
        fake_docker2.containers.get.return_value = fake_container
        with patch("console_views.docker.from_env", return_value=fake_docker2):
            res = self.client.get("/docker/containers/abc123/details", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")
        self.assertNotIn("Config", res.json)
        self.assertEqual(res.json["env"][0]["value"], "••••••")

    def test_containers_page_has_view_switch_and_custom_columns(self):
        fake_docker = MagicMock()
        fake_docker.api.containers.return_value = []
        with patch("console_views.docker.from_env", return_value=fake_docker):
            res = self.client.get("/docker/containers", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="fleet-view-mode"', html)
        self.assertIn('id="fleet-cols"', html)
