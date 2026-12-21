from pathlib import Path
from unittest import TestCase


class Round39To42UIUpgradeTests(TestCase):
    def test_r39_sidebar_collapse_groups_and_breadcrumbs(self):
        sb = Path("templates/_sidebar.html").read_text(encoding="utf-8")
        js = Path("static/account.js").read_text(encoding="utf-8")
        self.assertIn('id="rail-collapse"', sb)
        self.assertIn('dm-rail-collapsed', sb)
        self.assertIn('data-rail-group="{{group}}"', sb)
        self.assertIn("dm-breadcrumb", js)
        self.assertIn("dm-rail-groups", js)

    def test_r40_feedback_progress_skeleton_and_toast(self):
        js = Path("static/account.js").read_text(encoding="utf-8")
        css = Path("static/theme.css").read_text(encoding="utf-8")
        self.assertIn("dm-top-progress", js)
        self.assertIn("window.dmToast", js)
        self.assertIn(".dm-skeleton", css)
        self.assertIn('#dm-toast[data-tone="error"]', css)

    def test_r41_mobile_bottom_nav_and_drawer(self):
        sb = Path("templates/_sidebar.html").read_text(encoding="utf-8")
        js = Path("static/account.js").read_text(encoding="utf-8")
        css = Path("static/theme.css").read_text(encoding="utf-8")
        self.assertIn('id="dm-mobile-nav"', sb)
        self.assertIn('id="dm-drawer-toggle"', sb)
        self.assertIn('id="dm-drawer-backdrop"', sb)
        self.assertIn("is-drawer-open", js)
        self.assertIn("min-height: 44px", css)

    def test_r42_dark_mode_audit_coverage(self):
        theme = Path("static/theme.css").read_text(encoding="utf-8")
        updates = Path("static/updates.css").read_text(encoding="utf-8")
        dash = Path("static/dashboard.css").read_text(encoding="utf-8")
        self.assertIn('[data-theme="dark"] .dm-mobile-nav', theme)
        self.assertIn('[data-theme="dark"] dialog', theme)
        self.assertIn('[data-theme="dark"] select option', theme)
        self.assertIn('[data-theme="dark"] body', updates)
        self.assertIn('[data-theme="dark"] .meter-bar', dash)
