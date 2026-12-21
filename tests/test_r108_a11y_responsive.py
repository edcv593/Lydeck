"""R108 verification: responsive breakpoints, 44px touch targets, focus-visible, reduced-motion, and ARIA live regions."""
from pathlib import Path
import unittest


class R108AccessibilityResponsiveTests(unittest.TestCase):
    def test_updates_css_has_focus_touch_and_reduced_motion(self):
        css = Path("static/updates.css").read_text(encoding="utf-8")
        self.assertIn(":focus-visible", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("prefers-reduced-motion", css)

    def test_nodes_html_has_v14_link_and_mobile_media_query(self):
        html = Path("templates/nodes.html").read_text(encoding="utf-8")
        self.assertIn("下载 Agent v1.4", html)
        self.assertNotIn("下载 Agent v1.3", html)
        self.assertIn("@media (max-width: 760px)", html)
        self.assertIn('aria-pressed="true"', html)
        self.assertIn('role="status"', html)

    def test_key_templates_have_status_live_regions(self):
        for path in ("templates/updates.html", "templates/nodes.html", "templates/notifications.html", "templates/registries.html"):
            txt = Path(path).read_text(encoding="utf-8")
            self.assertIn('role="status"', txt, f"missing role=status in {path}")


if __name__ == "__main__":
    unittest.main()
