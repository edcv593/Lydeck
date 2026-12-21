from unittest import TestCase
from unittest.mock import MagicMock, patch
import docker
from tests.test_web import center


class Round32ContainerLogExportTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_export_logs_auth_and_validation(self):
        self.assertEqual(self.client.get("/docker/containers/abc123/logs/export").status_code, 401)
        bad_id = self.client.get("/docker/containers/bad$id/logs/export", auth=("admin", "test-only"))
        self.assertEqual(bad_id.status_code, 400)
        bad_tail = self.client.get("/docker/containers/abc123/logs/export?tail=notnum", auth=("admin", "test-only"))
        self.assertEqual(bad_tail.status_code, 400)

    def test_export_logs_success_clamping_and_truncation(self):
        fake_stream = MagicMock()
        fake_stream.__iter__.return_value = iter([b"2026-12-13T12:00:00Z hello\n", b"x" * 600000])
        fake_container = MagicMock()
        fake_container.name = "/demo app@1"
        fake_container.logs.return_value = fake_stream
        fake_docker = MagicMock()
        fake_docker.containers.get.return_value = fake_container

        with patch("console_views.docker.from_env", return_value=fake_docker):
            res = self.client.get("/docker/containers/abc123def456/logs/export?tail=99999", auth=("admin", "test-only"))

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")
        self.assertIn('attachment; filename="demo_app_1-logs.txt"', res.headers.get("Content-Disposition", ""))
        self.assertIn("2026-12-13T12:00:00Z hello", res.get_data(as_text=True))
        self.assertIn("已截断：单次导出上限 512 KB", res.get_data(as_text=True))
        self.assertLessEqual(len(res.data), 524288)
        fake_container.logs.assert_called_once_with(tail=2000, stream=True, follow=False, timestamps=True)
        fake_stream.close.assert_called_once()
        fake_docker.close.assert_called_once()

    def test_export_utf8_budget(self):
        for data, cut in [(b"a"*524288,False),(b"\xff"*200000,True)]:
            with patch("console_views.docker.from_env") as engine:
                container=engine.return_value.containers.get.return_value
                container.name="probe"
                container.logs.return_value.__iter__.return_value=iter([data])
                res=self.client.get("/docker/containers/probe/logs/export",auth=("admin","test-only"))
                self.assertEqual(res.status_code,200)
                self.assertLessEqual(len(res.data),524288)
                self.assertEqual("已截断" in res.data.decode("utf-8"),cut)

    def test_export_logs_not_found(self):
        fake_docker = MagicMock()
        fake_docker.containers.get.side_effect = docker.errors.NotFound("missing")
        with patch("console_views.docker.from_env", return_value=fake_docker):
            res = self.client.get("/docker/containers/missing123/logs/export", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 404)

    def test_containers_page_contains_round32_controls(self):
        fake_docker = MagicMock()
        fake_docker.api.containers.return_value = []
        with patch("console_views.docker.from_env", return_value=fake_docker):
            res = self.client.get("/docker/containers", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="fleet-trait"', html)
        self.assertIn('id="fleet-clear"', html)
        self.assertIn('id="fleet-export-logs"', html)
