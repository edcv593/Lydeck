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
            ':root[data-style="eyecare"]',
            ':root[data-style="scenic"]',
            ':root[data-wallpaper="1"]',
            'dialog#dm-style-dialog',
            '#dm-wp-bg',
            'data:image/svg+xml',
        ):
            self.assertIn(token, css)

        js = (ROOT / "static/account.js").read_text(encoding="utf-8")
        for token in ("dmOpenStylePicker", "dmApplyStyle", "/system/api/wallpaper", "dm-wp-file", "dm-wp-op", "dm-wp-bl"):
            self.assertIn(token, js)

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
