"""Tests for LyDeck multi-style theme presets and custom global wallpaper API."""

import io
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestThemePresetsAndWallpaper(unittest.TestCase):
    def test_theme_presets_assets_and_load_order(self):
        sidebar = (ROOT / "templates/_sidebar.html").read_text(encoding="utf-8")
        self.assertIn('localStorage.getItem("dm-style")', sidebar)
        self.assertIn('localStorage.getItem("dm-wallpaper")', sidebar)
        self.assertIn('id="style-picker-btn"', sidebar)
        self.assertIn('id="theme-toggle"', sidebar)
        # themes.css MUST load after workspace.css and instances.css so overrides win cleanly
        self.assertGreater(sidebar.index("themes.css"), sidebar.index("workspace.css"))
        self.assertGreater(sidebar.index("themes.css"), sidebar.index("instances.css"))

        css = (ROOT / "static/themes.css").read_text(encoding="utf-8")
        for token in (
            ':root[data-style="tech"]',
            ':root[data-style="tech"][data-tech-tone="cyan"]',
            ':root[data-style="tech"][data-tech-tone="violet"]',
            ':root[data-style="tech"][data-tech-grid="dense"]',
            ':root[data-style="tech"]:not([data-tech-scan="0"]) body::after',
            'clip-path: polygon(',
            ':root[data-style="tech"] .dm-su-summary',
            '[data-min-accent="mono"]',
            '[data-min-texture="dots"]',
            ':root[data-style="eyecare"]',
            '[data-eye-tone="matcha"]',
            '[data-eye-tone="amber"]',
            '[data-eye-warm="1"]',
            ':root[data-style="scenic"]',
            '[data-scenic-scene="ocean"]',
            '[data-scenic-scene="sakura"]',
            '[data-scenic-scene="forest"]',
            '[data-scenic-glass="clear"]',
            ':root[data-wallpaper="1"]',
            'dialog#dm-style-dialog',
            'dialog#dm-style-dialog .dm-st-card',
            '#dm-wp-bg',
            'data:image/svg+xml',
        ):
            self.assertIn(token, css)

        js = (ROOT / "static/account.js").read_text(encoding="utf-8")
        for token in ("dmOpenStylePicker", "dmApplyStyle", "/system/api/wallpaper", "dm-wp-file", "dm-wp-op", "dm-wp-bl", "dm-tech-opts", "data-tech-tone", "dm-minimal-opts", "dm-eye-opts", "dm-scenic-opts"):
            self.assertIn(token, js)

        idx = (ROOT / "templates/index.html").read_text(encoding="utf-8")
        for token in ('id="nav-custom-dialog"', 'id="nav-app-override-dialog"', 'id="nav-card-style-switch"', 'id="nav-custom-btn"'):
            self.assertIn(token, idx)

    def test_nav_prefs_api_save_sanitize_and_reset(self):
        import json
        from tests.test_web import center

        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}

        r0 = client.get("/system/api/nav-prefs", headers=auth)
        self.assertEqual(r0.status_code, 200)
        p0 = r0.get_json()["prefs"]
        self.assertEqual(p0["hero_mode"], "minimal")
        self.assertEqual(p0["card_style"], "tile")

        with client.session_transaction() as sess:
            csrf = sess["csrf"]

        payload = {
            "hero_mode": "stats",
            "custom_title": "HomeLab 指挥台",
            "card_style": "icon",
            "columns": "5",
            "section_order": "apps_first",
            "hide_no_url_apps": True,
            "hidden_apps": ["frp", "lydeck-relay", "frp"],
            "app_overrides": {
                "moviepilot": {
                    "title": "影音订阅",
                    "desc": "自动追剧",
                    "icon": "🎬",
                    "url": "https://movie.example.com",
                    "lan_url": "javascript:alert(1)",
                }
            },
        }
        r1 = client.post(
            "/system/api/nav-prefs",
            headers=auth,
            data={"csrf": csrf, "payload": json.dumps(payload)},
        )
        self.assertEqual(r1.status_code, 200)
        saved = r1.get_json()["prefs"]
        self.assertEqual(saved["hero_mode"], "stats")
        self.assertEqual(saved["custom_title"], "HomeLab 指挥台")
        self.assertEqual(saved["card_style"], "icon")
        self.assertEqual(saved["columns"], "5")
        self.assertEqual(saved["section_order"], "apps_first")
        self.assertTrue(saved["hide_no_url_apps"])
        self.assertEqual(saved["hidden_apps"], ["frp", "lydeck-relay"])
        self.assertEqual(saved["app_overrides"]["moviepilot"]["title"], "影音订阅")
        self.assertEqual(saved["app_overrides"]["moviepilot"]["url"], "https://movie.example.com")
        # Non-http(s) URL must be stripped
        self.assertEqual(saved["app_overrides"]["moviepilot"]["lan_url"], "")

        r2 = client.post("/system/api/nav-prefs", headers=auth, data={"csrf": csrf, "action": "reset"})
        self.assertEqual(r2.status_code, 200)
        reset_p = r2.get_json()["prefs"]
        self.assertEqual(reset_p["hero_mode"], "minimal")
        self.assertEqual(reset_p["card_style"], "tile")
        self.assertEqual(reset_p["hidden_apps"], [])
        self.assertEqual(reset_p["app_overrides"], {})

    def test_wallpaper_upload_url_and_clear_api(self):
        from tests.test_web import center

        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}

        r0 = client.get("/system/api/wallpaper", headers=auth)
        self.assertEqual(r0.status_code, 200)
        with client.session_transaction() as sess:
            csrf = sess["csrf"]

        # Reject non-image file
        bad = client.post(
            "/system/api/wallpaper",
            headers=auth,
            data={"csrf": csrf, "file": (io.BytesIO(b"not-an-image"), "bad.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad.status_code, 400)

        # Upload valid PNG header
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        up = client.post(
            "/system/api/wallpaper",
            headers=auth,
            data={"csrf": csrf, "opacity": "40", "blur": "16", "file": (io.BytesIO(png_bytes), "bg.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(up.status_code, 200)
        wp = up.get_json()["wallpaper"]
        self.assertEqual(wp["mode"], "upload")
        self.assertTrue(wp["has_upload"])
        self.assertEqual(wp["opacity"], 40)
        self.assertEqual(wp["blur"], 16)

        img_resp = client.get("/system/api/wallpaper/image", headers=auth)
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.mimetype, "image/png")

        # Switch to URL wallpaper
        u = client.post(
            "/system/api/wallpaper",
            headers=auth,
            data={"csrf": csrf, "url": "https://example.com/scenic.jpg", "opacity": "25", "blur": "10"},
        )
        self.assertEqual(u.status_code, 200)
        self.assertEqual(u.get_json()["wallpaper"]["mode"], "url")

        # Clear wallpaper
        clr = client.post("/system/api/wallpaper", headers=auth, data={"csrf": csrf, "action": "clear"})
        self.assertEqual(clr.status_code, 200)
        self.assertEqual(clr.get_json()["wallpaper"]["mode"], "none")
        self.assertEqual(client.get("/system/api/wallpaper/image", headers=auth).status_code, 404)


if __name__ == "__main__":
    unittest.main()
