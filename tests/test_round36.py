from pathlib import Path
import re
from unittest import TestCase


class Round36DesignSystemTests(TestCase):
    LEGACY_BLUE_RE = re.compile(r"#(?:325ce2|2856ce|355ee9|2448bf|4874ef|385dd9|365fc7|2462c5)", re.I)

    def test_no_legacy_cobalt_blues_in_active_stylesheets(self):
        for name in ("theme.css", "updates.css", "dashboard.css", "netops.css"):
            css = Path("static", name).read_text(encoding="utf-8")
            self.assertEqual(self.LEGACY_BLUE_RE.findall(css), [], f"Legacy blue found in {name}")

    def test_theme_defines_v028_design_tokens(self):
        css = Path("static/theme.css").read_text(encoding="utf-8")
        for token in ("--font-sans:", "--font-mono:", "--radius-sm:", "--radius-md:", "--radius-lg:", "--space-3:", "--focus-ring:"):
            self.assertIn(token, css)

    def test_all_stylesheets_have_balanced_braces(self):
        for css_file in sorted(Path("static").glob("*.css")):
            text = css_file.read_text(encoding="utf-8")
            self.assertEqual(text.count("{"), text.count("}"), f"Unbalanced braces in {css_file.name}")
