from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
from tests.test_web import center


class Round34ProtectionAndUpdatesTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_protection_and_volumes_include_board_clear(self):
        fake_docker = MagicMock()
        fake_docker.containers.list.return_value = []
        fake_docker.api.containers.return_value = []
        fake_docker.api.volumes.return_value = {"Volumes": [], "Warnings": None}
        with patch("console_views.docker.from_env", return_value=fake_docker):
            prot = self.client.get("/docker/protection", auth=("admin", "test-only"))
            vols = self.client.get("/docker/volumes", auth=("admin", "test-only"))
        self.assertEqual(prot.status_code, 200)
        self.assertEqual(vols.status_code, 200)
        self.assertIn('class="board-clear"', prot.get_data(as_text=True))
        self.assertIn('class="board-clear"', vols.get_data(as_text=True))

    def test_updates_css_supports_dark_theme(self):
        css = Path("static/updates.css").read_text(encoding="utf-8")
        self.assertIn('[data-theme="dark"] body', css)
        self.assertIn('[data-theme="dark"] .metrics button', css)
        self.assertEqual(css.count("{"), css.count("}"))
