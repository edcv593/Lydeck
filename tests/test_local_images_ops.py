"""Unit tests for Local Images rename, safe image deletion, and dangling prune."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-imgops-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-local-images")

import app as center
import console_views


class LocalImagesOpsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        self.csrf = self._login()

    def tearDown(self):
        center.data = self.orig_data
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

    def test_images_page_renamed_and_has_prune_and_ai(self):
        fake_api = SimpleNamespace(
            containers=lambda all=True: [],
            images=lambda: [],
        )
        fake_client = SimpleNamespace(api=fake_api, close=lambda: None)
        with patch.object(console_views.docker, "from_env", return_value=fake_client):
            res = self.client.get("/docker/images")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn("本地镜像", html)
        self.assertIn("im-prune-dangling", html)
        self.assertIn("im-ai-audit", html)
        self.assertIn("无标签", html)

    def test_delete_unused_image_and_block_in_use(self):
        removed = []
        fake_api = SimpleNamespace(
            containers=lambda all=True: [{"ImageID": "sha256:inuse111"}],
            remove_image=lambda img, force=False: removed.append((img, force)),
        )
        fake_client = SimpleNamespace(api=fake_api, close=lambda: None)
        with patch.object(console_views.docker, "from_env", return_value=fake_client):
            blocked = self.client.post("/docker/images/delete", data={"csrf": self.csrf, "image": "sha256:inuse111"})
            self.assertEqual(blocked.status_code, 409)
            self.assertEqual(removed, [])

            ok = self.client.post("/docker/images/delete", data={"csrf": self.csrf, "image": "sha256:unused222"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(removed, [("sha256:unused222", False)])

    def test_delete_multi_repo_image_untags_all_repos_without_force(self):
        removed = []
        img_id = "sha256:" + "f" * 64
        tags = ["lydeck-rollback/panel:v2.16.6-1798169593", "ghcr.io/edcv593/lydeck:v2.16.6"]
        inspect_calls = {"n": 0}

        def fake_inspect(ref):
            inspect_calls["n"] += 1
            if inspect_calls["n"] == 1:
                return {"Id": img_id, "RepoTags": tags}
            raise console_views.docker.errors.NotFound("gone")

        fake_api = SimpleNamespace(
            containers=lambda all=True: [],
            inspect_image=fake_inspect,
            remove_image=lambda ref, force=False: removed.append((ref, force)),
        )
        fake_client = SimpleNamespace(api=fake_api, close=lambda: None)
        with patch.object(console_views.docker, "from_env", return_value=fake_client):
            res = self.client.post("/docker/images/delete", data={"csrf": self.csrf, "image": img_id})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(removed, [(tags[0], False), (tags[1], False)])

    def test_delete_404_requires_missing_image(self):
        from unittest.mock import Mock
        engine = Mock()
        engine.api.containers.return_value = []
        engine.api.remove_image.side_effect = console_views.docker.errors.NotFound("missing")
        form = {"csrf":self.csrf, "image":"sha256:absent"}
        with patch.object(console_views.docker, "from_env", return_value=engine):
            self.assertEqual(self.client.post("/docker/images/delete", data=form).status_code, 409)
            engine.api.inspect_image.side_effect = console_views.docker.errors.NotFound("missing")
            self.assertTrue(self.client.post("/docker/images/delete", data=form).get_json()["missing"])

    def test_archive_blocks_alias_delete_and_prune(self):
        client = MagicMock()
        client.api.containers.return_value = []
        client.api.inspect_image.return_value = {"Id": "sha256:protected"}
        client.api.images.return_value = [client.api.inspect_image.return_value]
        with patch.object(console_views.storage, "archived_refs", return_value={"sha256:protected"}), patch.object(
                console_views.docker, "from_env", return_value=client):
            for action in ("delete", "prune-dangling"):
                res = self.client.post("/docker/images/" + action, data={"csrf": self.csrf, "image": "alias:latest"})
                self.assertEqual(res.status_code, 409)
            client.api.remove_image.assert_not_called()
            client.api.prune_images.assert_not_called()

    def test_prune_dangling_images(self):
        fake_api = SimpleNamespace(
            prune_images=lambda filters=None: {
                "ImagesDeleted": [{"Deleted": "sha256:a"}, {"Deleted": "sha256:b"}],
                "SpaceReclaimed": 104857600,
            }
        )
        fake_client = SimpleNamespace(api=fake_api, close=lambda: None)
        with patch.object(console_views.docker, "from_env", return_value=fake_client):
            res = self.client.post("/docker/images/prune-dangling", data={"csrf": self.csrf})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["reclaimed"], 104857600)


if __name__ == "__main__":
    unittest.main()
