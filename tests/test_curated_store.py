"""Unit tests for v1.2 Direction D: Personal Curated GitHub App Store Source."""
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import yaml

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-curated-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-curated-store")

import app as center
import curated_store
import online_store


class _FakeHTTPResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class CuratedStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        self.csrf = self._login()

    def tearDown(self):
        center.data = self.orig_data
        online_store.set_curated_repo(curated_store.DEFAULT_CURATED_REPO, curated_store.DEFAULT_CURATED_BRANCH)
        self.tmp.cleanup()

    def _login(self):
        page = self.client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        token = m.group(1)
        resp = self.client.post(
            "/login",
            data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": token},
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (302, 303))
        home = self.client.get("/nodes")
        m2 = re.search(r'data-csrf="([^"]+)"', home.get_data(as_text=True))
        return m2.group(1)

    def test_config_validation_and_persistence(self):
        res = self.client.get("/store/curated/config")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["repo"], curated_store.DEFAULT_CURATED_REPO)

        ok = self.client.post(
            "/store/curated/config",
            headers={"Accept": "application/json"},
            data={"csrf": self.csrf, "repo": "https://github.com/edcv593/my-apps.git", "branch": "main"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["repo"], "edcv593/my-apps")
        self.assertEqual(online_store.REPOSITORIES["curated"][0], "edcv593/my-apps")

        bad = self.client.post(
            "/store/curated/config",
            headers={"Accept": "application/json"},
            data={"csrf": self.csrf, "repo": "invalid-repo-no-slash", "branch": "main"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_sync_curated_and_metadata_fallback(self):
        curated_store.save_config(center.data, "edcv593/docker-manger-store", "main")
        tree_payload = json.dumps({
            "truncated": False,
            "tree": [
                {"type": "blob", "path": "apps/memos/docker-compose.yml"},
                {"type": "blob", "path": "apps/memos/meta.yml"},
                {"type": "blob", "path": "apps/bare-app/docker-compose.yaml"},
            ],
        }).encode()
        meta_payload = b"title: Memos Curated\ncategories:\n  - \xe6\x95\x88\xe7\x8e\x87\xe5\xb7\xa5\xe5\x85\xb7\ndescription: Fast notes\nicon: logo.png\n"

        def fake_urlopen(url, timeout=15):
            if "api.github.com/repos/edcv593/docker-manger-store/git/trees/main" in url:
                return _FakeHTTPResponse(tree_payload)
            if url.endswith("apps/memos/meta.yml"):
                return _FakeHTTPResponse(meta_payload)
            raise OSError("404 not found")

        with patch.object(online_store, "urlopen", side_effect=fake_urlopen):
            res = self.client.post(
                "/store/sync-curated",
                headers={"Accept": "application/json"},
                data={"csrf": self.csrf},
            )
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["metadata"], 2)

        with center.status_db() as conn:
            rows = dict(conn.execute("SELECT name, meta FROM store_metadata WHERE source='curated'").fetchall())
        memos_meta = json.loads(rows["memos"])
        self.assertEqual(memos_meta["title"], "Memos Curated")
        self.assertTrue(memos_meta["icon"].endswith("apps/memos/logo.png"))
        bare_meta = json.loads(rows["bare-app"])
        self.assertEqual(bare_meta["title"], "bare-app")

    def test_starter_templates_all_pass_normalize_stack(self):
        starter_apps = Path(__file__).resolve().parents[1] / "curated_store_starter" / "apps"
        compose_files = sorted(starter_apps.glob("*/docker-compose.yml"))
        self.assertGreaterEqual(len(compose_files), 5)
        for cf in compose_files:
            slug = cf.parent.name
            spec = yaml.safe_load(cf.read_text(encoding="utf-8"))
            meta, normalized = online_store.normalize_stack("curated", slug, spec)
            self.assertTrue("image" in normalized or "services" in normalized, f"{slug} normalized spec invalid")
            self.assertTrue(meta.get("port") or meta.get("endpoints"), f"{slug} should expose a TCP port")


    def test_sync_curated_default_repo_404_falls_back_to_starter(self):
        from urllib.error import HTTPError
        curated_store.save_config(center.data, curated_store.DEFAULT_CURATED_REPO, "main")

        def fake_404(url, timeout=15):
            raise HTTPError(url, 404, "Not Found", {}, None)

        with patch.object(online_store, "urlopen", side_effect=fake_404):
            res = self.client.post(
                "/store/sync-curated",
                headers={"Accept": "application/json"},
                data={"csrf": self.csrf},
            )
            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertGreaterEqual(body["total"], 5)
            meta, spec = online_store.fetch_template("curated", "apps/beszel/docker-compose.yml")
            self.assertEqual(meta["name"], "beszel")

    def test_sync_curated_custom_repo_404_returns_clear_error(self):
        from urllib.error import HTTPError
        curated_store.save_config(center.data, "somebody/missing-store", "main")

        def fake_404(url, timeout=15):
            raise HTTPError(url, 404, "Not Found", {}, None)

        with patch.object(online_store, "urlopen", side_effect=fake_404):
            res = self.client.post(
                "/store/sync-curated",
                headers={"Accept": "application/json"},
                data={"csrf": self.csrf},
            )
        self.assertEqual(res.status_code, 409)
        self.assertIn("配置精选源仓库", res.get_json()["message"])

if __name__ == "__main__":
    unittest.main()
