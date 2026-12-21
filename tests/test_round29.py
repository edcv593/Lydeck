from unittest import TestCase
from tests.test_web import center


class Round29UXTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_login_includes_antiflash_theme_script(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('localStorage.getItem("dm-theme")', html)
        self.assertIn("theme.css", html)

    def test_sidebar_includes_command_palette_and_theme_toggle(self):
        response = self.client.get("/notifications", auth=("admin", "test-only"))
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="cmd-trigger"', html)
        self.assertIn('id="theme-toggle"', html)
        self.assertIn("Ctrl K", html)
