from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
from tests.test_web import center


class Round38NavigationUpgradeTests(TestCase):
    def test_navigation_template_has_net_switch_bg_and_drag_controls(self):
        html = Path("templates/index.html").read_text(encoding="utf-8")
        self.assertIn('id="nav-net-mode"', html)
        self.assertIn('id="nav-bg-mode"', html)
        self.assertIn('id="nav-order-reset"', html)
        self.assertIn('id="nav-net-dialog"', html)
        self.assertIn('draggable="true"', html)
        self.assertIn('class="drag-handle"', html)
        self.assertIn('data-default-url="{{app.url}}"', html)

    def test_panel_js_wires_round38_storage_keys(self):
        js = Path("static/panel.js").read_text(encoding="utf-8")
        for key in ("dm-nav-bg", "dm-nav-net", "dm-nav-hosts", "dm-nav-order"):
            self.assertIn(key, js)
