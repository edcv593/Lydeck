import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("ADMIN_PASSWORD", "test-pass-123")
os.environ.setdefault("SESSION_SECRET", "test-secret-123")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import app as panel_app
import store_compose


class TestRound60To67(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_data = panel_app.data
        panel_app.data = Path(self.tmp.name)
        self.addCleanup(setattr, panel_app, "data", self.old_data)

    def _client(self):
        panel_app.app.config["TESTING"] = True
        client = panel_app.app.test_client()
        with client.session_transaction() as sess:
            sess["csrf"] = "test-csrf"
        client.post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": "test-csrf"})
        with client.session_transaction() as sess:
            self.csrf = sess.get("csrf", "test-csrf")
        return client

    def test_enterprise_ui_sidebar_modules(self):
        sb = Path("templates/_sidebar.html").read_text(encoding="utf-8")
        for group in ("工作台", "容器引擎", "存储与网络", "应用与运维"):
            self.assertIn(group, sb)
        theme = Path("static/theme.css").read_text(encoding="utf-8")
        self.assertIn("#09090b", theme)
        self.assertIn("#f7f8fa", theme)

    def test_r60_deduplicate_and_normalize_categories(self):
        listings = [
            ("casaos", "jellyfin", ["Apps/Jellyfin/docker-compose.yml"], {"title": "Jellyfin", "categories": ["Media"]}),
            ("fnos", "jellyfin", ["apps/jellyfin/fnos/docker/docker-compose.yaml"], {"title": "Jellyfin", "categories": ["media"]}),
            ("1panel", "memos", ["apps/memos/1.0/docker-compose.yml"], {"title": "Memos", "categories": ["效率工具"]}),
        ]
        deduped = store_compose.deduplicate_catalog([], listings)
        self.assertEqual(len(deduped), 2)
        self.assertEqual(deduped[0][0], "fnos")
        self.assertEqual(deduped[0][3]["categories"], ["影音娱乐"])

    def test_r61_r62_r63_detail_compat_and_wizard(self):
        detail = store_compose.app_detail_payload("1panel", "memos", {"title": "Memos", "categories": ["效率工具"]})
        self.assertIn("1Panel-dev/appstore", detail["repo_url"])

        ok, _, issues, adapts = store_compose.check_source_compatibility(
            "1panel",
            {"services": {"web": {"image": "neosmemo/memos:latest"}}, "networks": {"1panel-network": {"external": True}}},
        )
        self.assertTrue(ok)
        self.assertTrue(adapts)

        bad_ok, _, bad_issues, _ = store_compose.check_source_compatibility(
            "casaos",
            {"services": {"web": {"image": "demo:1", "privileged": True}}},
        )
        self.assertFalse(bad_ok)
        self.assertTrue(bad_issues)

        wiz = store_compose.install_wizard_defaults("Memos", {"mounts": [{"target": "/var/opt/memos"}], "env": {"TZ": "Asia/Shanghai"}})
        self.assertEqual(wiz["mounts"][0]["recommended"], "/srv/docker/memos/memos")
        self.assertIn("时区", wiz["env_hints"]["TZ"])

    def test_r64_preflight_endpoint(self):
        client = self._client()
        resp = client.post("/store/preflight", data={
            "csrf": self.csrf,
            "ports": "65432",
            "mounts": self.tmp.name,
            "spec": "services:\n  app:\n    image: nginx:alpine\n",
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ready"])
        self.assertTrue(any(c["item"] == "磁盘空间" for c in data["checks"]))

    def test_r65_yaml_validate_and_format(self):
        client = self._client()
        bad = client.post("/workbench/yaml-validate", data={"csrf": self.csrf, "yaml": "services:\n  app:\n    image: [unclosed"})
        self.assertFalse(bad.get_json()["valid"])
        self.assertGreaterEqual(bad.get_json()["line"], 1)

        good = client.post("/workbench/yaml-validate", data={"csrf": self.csrf, "yaml": "services:\n  app:\n    image: nginx:alpine\n"})
        self.assertTrue(good.get_json()["valid"])
        self.assertEqual(good.get_json()["services"], ["app"])

    def test_r66_github_import_and_ssrf_guard(self):
        with self.assertRaises(ValueError):
            store_compose.parse_github_compose_url("http://127.0.0.1/docker-compose.yml")
        owner, repo, branch, path, raw = store_compose.parse_github_compose_url(
            "https://github.com/edcv593/demo/blob/main/compose.yaml"
        )
        self.assertEqual((owner, repo, branch, path), ("edcv593", "demo", "main", "compose.yaml"))
        self.assertTrue(raw.startswith("https://raw.githubusercontent.com/"))

        client = self._client()
        with patch("store_compose.fetch_github_compose", return_value={
            "project": "demo", "owner": "edcv593", "repo": "demo", "branch": "main",
            "path": "compose.yaml", "raw_url": raw, "spec": "services:\n  app:\n    image: nginx:alpine\n", "services": ["app"],
        }):
            resp = client.post("/workbench/import-github", data={"csrf": self.csrf, "url": "https://github.com/edcv593/demo"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["services"], ["app"])

    def test_r67_custom_store_and_favorites(self):
        client = self._client()
        fav = client.post("/store/favorite", data={"csrf": self.csrf, "key": "memos"})
        self.assertIn("memos", fav.get_json()["favorites"])

        custom = client.post("/store/custom", data={
            "csrf": self.csrf,
            "name": "my-redis",
            "title": "自定义 Redis",
            "category": "数据库",
            "description": "内部缓存实例",
            "spec": "services:\n  redis:\n    image: redis:7.4-alpine\n",
        })
        self.assertEqual(custom.status_code, 200)
        self.assertEqual(custom.get_json()["custom_apps"][0]["name"], "my-redis")


    def test_r67_upstream_preview_preserves_local_changes(self):
        client = self._client()
        def post(action, **kw):
            return client.post("/store/template/"+action,data=dict(name="notes",csrf=self.csrf,**kw))
        first = "services: {web: {image: 'nginx:1'}}"
        new = "services: {web: {image: 'nginx:2'}}"
        fields = dict(name="notes",spec=first,csrf=self.csrf)
        self.assertEqual(client.post("/store/custom",data=fields).status_code,200)
        self.assertEqual(client.post("/store/custom",data=fields).status_code,400)
        fields = dict(base=post("read").json["base"],url="https://github.com/example/service/blob/v1/compose.yml")
        with patch("store_compose.fetch_github_compose",return_value={"spec":new,"raw_url":fields["url"]}):
            plan = post("preview",**fields).json
            self.assertTrue(plan["diff"])
            self.assertEqual(post("sync",target="wrong",**fields).status_code,409)
            self.assertEqual(post("sync",target=plan["target"],**fields).status_code,200)
            self.assertEqual(post("delete",**fields).status_code,409)
            self.assertEqual(post("edit",base=post("read").json["base"],spec=first).status_code,200)
            fields["base"] = post("read").json["base"]
            self.assertEqual(post("sync",target=plan["target"],**fields).status_code,409)

    def test_panel_versions_ignore_sha_and_older(self):
        import update_policy as policy
        self.assertFalse(policy.panel_update_info("v0.31.0-beta.1","abc","v0.29.0-beta.1")["has_update"])
        self.assertFalse(policy.release_key("sha-123"))
        self.assertTrue(policy.panel_update_info("v0.31.0-beta.1","abc","v0.31.0")["has_update"])

    def test_incomplete_version_link_rejected(self):
        with self.assertRaises(ValueError):
            store_compose.parse_github_compose_url("https://github.com/demo/project/blob/old")

if __name__ == "__main__":
    unittest.main()
