"""Tests for LyDeck multi-style theme presets (Minimal / Tech / Eye Care / Scenic)."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestThemePresets(unittest.TestCase):
    def test_theme_presets_assets_and_sidebar_picker(self):
        sidebar = (ROOT / "templates/_sidebar.html").read_text(encoding="utf-8")
        self.assertIn('localStorage.getItem("dm-style")', sidebar)
        self.assertIn("themes.css", sidebar)
        self.assertIn('id="style-picker-btn"', sidebar)
        self.assertIn('id="theme-toggle"', sidebar)

        css = (ROOT / "static/themes.css").read_text(encoding="utf-8")
        for token in (
            '[data-style="tech"]',
            '[data-style="eyecare"]',
            '[data-style="scenic"]',
            'dialog#dm-style-dialog',
            'data:image/svg+xml',
        ):
            self.assertIn(token, css)

        js = (ROOT / "static/account.js").read_text(encoding="utf-8")
        for token in ("dmOpenStylePicker", "dmApplyStyle", "dm-style", "eyecare", "scenic", "tech"):
            self.assertIn(token, js)


if __name__ == "__main__":
    unittest.main()
