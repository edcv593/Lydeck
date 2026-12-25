import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestV140Release(unittest.TestCase):
    def test_app_version_is_v21614(self):
        text = (ROOT / "backend/app.py").read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r'APP_VERSION\s*=\s*os\.getenv\(\s*"APP_VERSION"\s*,\s*"v2\.16\.14"\s*\)',
        )
        hardening = (ROOT / "backend/release_hardening.py").read_text(encoding="utf-8")
        self.assertIn('PANEL_VERSION = "v2.16.14"', hardening)

    def test_changelog_has_v21614_at_top_and_preserves_v140(self):
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        m = re.search(r"^## \[([^\]]+)\]", text, flags=re.M)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "v2.16.14")
        self.assertIn("## [v2.6.0]", text)
        self.assertIn("## [v2.5.0]", text)
        self.assertIn("## [v2.4.0]", text)
        self.assertIn("## [v2.3.0]", text)
        self.assertIn("## [v2.2.1]", text)
        self.assertIn("## [v2.2.0]", text)
        self.assertIn("## [v2.1.0]", text)
        self.assertIn("## [v2.0.0]", text)
        self.assertIn("## [v1.9.1]", text)
        self.assertIn("## [v1.9.0]", text)
        self.assertIn("## [v1.8.0]", text)
        self.assertIn("## [v1.7.3]", text)
        self.assertIn("## [v1.7.2]", text)
        self.assertIn("## [v1.7.1]", text)
        self.assertIn("## [v1.7.0]", text)
        self.assertIn("## [v1.6.3]", text)
        self.assertIn("## [v1.6.2]", text)
        self.assertIn("## [v1.6.1]", text)
        self.assertIn("## [v1.6.0]", text)
        self.assertIn("## [v1.5.1]", text)
        self.assertIn("## [v1.5.0]", text)
        self.assertIn("## [v1.4.0]", text)
        for token in ("LyDeck", "R102", "R104", "R105", "R106", "R107", "R108", "R112"):
            self.assertIn(token, text)

    def test_verification_status_keeps_untested_platforms_pending(self):
        text = (ROOT / "docs/archive/VERIFICATION_STATUS.md").read_text(encoding="utf-8")
        self.assertIn("v1.5.0", text)
        self.assertIn("v1.4.0", text)
        self.assertIn("R100", text)
        self.assertIn("R101", text)
        self.assertIn("待实测", text)
        for platform in ("AMD64", "极空间", "飞牛", "72 小时"):
            self.assertIn(platform, text)
        # Ensure R100 and R101 rows are strictly marked 待实测, never 已验证
        for line in text.splitlines():
            if "| **R100**" in line or "| **R101**" in line:
                self.assertIn("待实测", line)
                self.assertNotIn("已验证", line)

    def test_roadmap_has_v140_and_v150_sections(self):
        text = (ROOT / "docs/archive/ROADMAP.md").read_text(encoding="utf-8")
        self.assertIn("## v1.4.0", text)
        self.assertIn("## v1.5.0", text)
        self.assertIn("[ ] R100 待实测", text)
        self.assertIn("[ ] R101 待实测", text)
        self.assertIn("[x] R109–R111", text)
        self.assertIn("[x] R114", text)


if __name__ == "__main__":
    unittest.main()
