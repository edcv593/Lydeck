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
        precheck = patch("store_precheck.after_sync", return_value="自动预检")
        self.schedule = precheck.start()
        self.addCleanup(precheck.stop)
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
        self.schedule.assert_called_once()
        self.assertEqual(self.schedule.call_args.args[1], ["curated"])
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
        import store_compose

        starter_apps = Path(__file__).resolve().parents[1] / "curated_store_starter" / "apps"
        compose_files = sorted(starter_apps.glob("*/docker-compose.yml"))
        self.assertGreaterEqual(len(compose_files), 5)
        for cf in compose_files:
            slug = cf.parent.name
            raw_text = cf.read_text(encoding="utf-8")
            spec = yaml.safe_load(raw_text)
            uses_docker_sock = any(
                str(v.get("source", "") if isinstance(v, dict) else v).startswith("/var/run/docker.sock")
                for sdef in (spec.get("services") or {}).values()
                if isinstance(sdef, dict)
                for v in (sdef.get("volumes") or [])
            )
            if uses_docker_sock:
                # Apps requiring /var/run/docker.sock (e.g., Symedia) deploy via the Store's modular Compose editor.
                compat_ok, _src, issues, _adapt = store_compose.check_source_compatibility("curated", spec)
                self.assertTrue(compat_ok, f"{slug} compatibility issues: {issues}")
                parsed = store_compose.parse_compose_form(raw_text)
                self.assertTrue(parsed["services"], f"{slug} failed modular compose parsing")
                continue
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

    @patch.object(online_store, "_fetch_bytes", side_effect=OSError("verify bundled catalog offline"))
    def test_curated_starter_includes_50_popular_nas_apps_and_auto_symlink(self, _offline):
        import store_compose

        listings, metadata = online_store.local_curated_catalog()
        self.assertGreaterEqual(len(listings), 50)
        for slug in (
            "auto-symlink", "symedia", "strmbank", "moviepilot", "clouddrive2", "openlist", "qmediasync",
            "qbittorrent", "transmission", "iyuuplus", "emby", "ani-rss",
            "music-tag-web", "navidrome", "lucky", "ddns-go", "bark-server", "ntfy",
        ):
            self.assertIn(slug, listings, f"missing curated NAS app: {slug}")
            self.assertIn(slug, metadata)

        as_meta = metadata["auto-symlink"]
        self.assertIn("shenxianmq/auto_symlink:latest", as_meta.get("images", []))
        self.assertIn("auto_symlink", as_meta.get("keywords", []))

        sym_meta = metadata["symedia"]
        self.assertIn("shenxianmq/symedia:latest", sym_meta.get("images", []))
        self.assertIn("symedia", sym_meta.get("keywords", []))
        slug, sym_yaml, sym_warns = online_store.fetch_raw_compose("curated", "apps/symedia/docker-compose.yml")
        self.assertEqual(slug, "symedia")
        self.assertIn("shenxianmq/symedia:latest", sym_yaml)
        self.assertIn("/var/run/docker.sock:/var/run/docker.sock", sym_yaml)
        self.assertIn("LICENSE_KEY", sym_yaml)
        self.assertTrue(any("Docker Socket" in w for w in sym_warns))

        sb_meta = metadata["strmbank"]
        self.assertIn("ghcr.io/daisyyijin/strmbank:latest", sb_meta.get("images", []))
        self.assertIn("strmbank", sb_meta.get("keywords", []))
        sb_slug, sb_yaml, _sb_warns = online_store.fetch_raw_compose("curated", "apps/strmbank/docker-compose.yml")
        self.assertEqual(sb_slug, "strmbank")
        self.assertIn("6060:6060", sb_yaml)
        self.assertIn("6086:6086", sb_yaml)

        # Every curated starter compose file must parse cleanly into the v2.15.0 modular form
        starter_root = Path(__file__).resolve().parents[1] / "curated_store_starter"
        for slug, paths in listings.items():
            raw_yaml = (starter_root / paths[0]).read_text(encoding="utf-8")
            parsed = store_compose.parse_compose_form(raw_yaml)
            self.assertTrue(parsed["services"], f"{slug} failed modular compose parsing")

    def test_seed_starter_catalog_and_offline_network_fallback(self):
        curated_store.save_config(center.data, curated_store.DEFAULT_CURATED_REPO, "main")
        seeded = curated_store.seed_starter_catalog(center.data, center.status_db)
        self.assertGreaterEqual(seeded, 50)
        # Second call should be a fast no-op
        self.assertEqual(curated_store.seed_starter_catalog(center.data, center.status_db), 0)

        with center.status_db() as conn:
            row = conn.execute(
                "SELECT meta FROM store_metadata WHERE source='curated' AND name='auto-symlink'"
            ).fetchone()
        self.assertIsNotNone(row)
        meta = json.loads(row[0])
        self.assertIn("shenxianmq/auto_symlink:latest", meta.get("images", []))

        # Offline / blocked GitHub timeout must still fall back to local starter seamlessly
        with patch.object(online_store, "urlopen", side_effect=OSError("network unreachable")):
            total, meta_count, _repo = curated_store.sync_curated_catalog(center.data, center.status_db)
            self.assertGreaterEqual(total, 50)
            self.assertEqual(total, meta_count)
            slug, cleaned_yaml, _warns = online_store.fetch_raw_compose(
                "curated", "apps/auto-symlink/docker-compose.yml"
            )
            self.assertEqual(slug, "auto-symlink")
            self.assertIn("shenxianmq/auto_symlink:latest", cleaned_yaml)
            tmpl_meta, _spec = online_store.fetch_template(
                "curated", "apps/auto-symlink/docker-compose.yml"
            )
            self.assertEqual(tmpl_meta["name"], "auto-symlink")

        # Custom repo must NOT be overwritten by starter seeding
        curated_store.save_config(center.data, "somebody/custom-store", "main")
        self.assertEqual(curated_store.seed_starter_catalog(center.data, center.status_db), 0)

    def test_container_edit_spec_reports_compose_project_redirect(self):
        from unittest.mock import MagicMock
        with patch("console_views.docker.from_env") as engine:
            c = MagicMock()
            c.attrs = {
                "Id": "abc1234567890",
                "Name": "/auto_symlink",
                "Config": {
                    "Image": "shenxianmq/auto_symlink:latest",
                    "Labels": {"com.docker.compose.project": "center-auto-symlink"},
                },
                "HostConfig": {"NetworkMode": "center-auto-symlink_default"},
                "Mounts": [],
            }
            engine.return_value.containers.get.return_value = c
            res = self.client.get("/docker/containers/abc1234567890/edit")
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertEqual(body["compose_project"], "center-auto-symlink")
        self.assertEqual(body["compose_url"], "/workbench/project/center-auto-symlink?tab=compose")

        # JSON POST with csrf in JSON body must pass CSRF validation (no false 403)
        with patch("console_views.docker.from_env") as engine:
            c2 = MagicMock()
            c2.attrs = {
                "Id": "standalone12345",
                "Name": "/standalone_app",
                "State": {"Status": "running"},
                "Config": {"Image": "nginx:alpine"},
                "HostConfig": {"NetworkMode": "bridge", "PortBindings": {"80/tcp": [{"HostPort": "8080"}]}},
                "Mounts": [],
            }
            engine.return_value.containers.get.return_value = c2
            p_ok = self.client.post(
                "/docker/containers/standalone12345/edit/preview",
                json={"csrf": self.csrf, "ports": "8088:80/tcp"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            p_bad = self.client.post(
                "/docker/containers/standalone12345/edit/preview",
                json={"ports": "8088:80/tcp"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        self.assertEqual(p_ok.status_code, 200)
        self.assertTrue(p_ok.get_json().get("token"))
        self.assertEqual(p_bad.status_code, 403)

    def test_compose_save_and_apply_now_updates_port_and_redeploys(self):
        import hashlib
        from unittest.mock import MagicMock
        project = "center-auto-symlink"
        old_spec = "services:\n  auto-symlink:\n    image: shenxianmq/auto_symlink:latest\n    ports:\n      - '35432:8095'\n"
        new_spec = "services:\n  auto-symlink:\n    image: shenxianmq/auto_symlink:latest\n    ports:\n      - '35713:8095'\n"
        with center.status_db() as conn:
            conn.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", (project, 35432, old_spec))
        base_hash = hashlib.sha256(old_spec.encode()).hexdigest()

        with patch.object(center, "cli", return_value="") as mock_cli, \
             patch.object(center, "deploy") as mock_deploy, \
             patch.object(center, "service_containers", return_value={"auto-symlink": MagicMock()}), \
             patch.object(center, "pin_snapshot", return_value=old_spec), \
             patch.object(center, "make_backup", return_value="snap-1"), \
             patch.object(center.docker, "from_env", return_value=MagicMock()):
            res = self.client.post(
                f"/workbench/project/{project}",
                data={
                    "csrf": self.csrf,
                    "revision": "0",
                    "base": base_hash,
                    "compose": new_spec,
                    "apply_now": "1",
                },
                follow_redirects=False,
            )
        self.assertEqual(res.status_code, 302)
        mock_cli.assert_called_once()
        mock_deploy.assert_called_once()
        self.assertEqual(mock_deploy.call_args.args[0], project)
        self.assertEqual(mock_deploy.call_args.args[1], 35713)
        with center.status_db() as conn:
            port, spec = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
        self.assertEqual(port, 35713)
        self.assertIn("35713:8095", spec)

    def test_nas_port_advisory_and_safe_random_port_api(self):
        import ports as host_ports
        # Advisory catches used ports, browser unsafe, NAS reserved, privileged, and ephemeral >= 32768
        self.assertEqual(host_ports.port_advisory(8095, {8095: "容器 auto_symlink"})["level"], "error")
        self.assertEqual(host_ports.port_advisory(10080)["level"], "warn")
        self.assertEqual(host_ports.port_advisory(5000)["level"], "warn")
        self.assertEqual(host_ports.port_advisory(5666)["level"], "warn")
        self.assertEqual(host_ports.port_advisory(35432)["level"], "warn")
        self.assertEqual(host_ports.port_advisory(35713)["level"], "warn")
        self.assertEqual(host_ports.port_advisory(443)["level"], "warn")
        self.assertIsNone(host_ports.port_advisory(18095, {8095: "容器 auto_symlink"}))

        # pick_random_ports excludes used, exclude list, NAS reserved, browser unsafe, and stays in 10000..29999
        used = {10000, 18095, 20001}
        picked = host_ports.pick_random_ports(used, count=5, exclude={18096, 18097}, probe_loopback=False)
        self.assertEqual(len(picked), 5)
        self.assertEqual(len(set(picked)), 5)
        for p in picked:
            self.assertGreaterEqual(p, 10000)
            self.assertLess(p, 30000)
            self.assertNotIn(p, used)
            self.assertNotIn(p, {18096, 18097})
            self.assertNotIn(p, host_ports.AUTO_AVOID_PORTS)

        # HTTP endpoints /api/ports/status & /api/ports/random
        with patch.object(center, "_live_port_owners", return_value={8095: "容器 auto_symlink", 18080: "容器 web"}), \
             patch.object(host_ports, "_loopback_in_use", return_value=False):
            st = self.client.get("/api/ports/status")
            self.assertEqual(st.status_code, 200)
            st_body = st.get_json()
            self.assertEqual(st_body["used"]["8095"], "容器 auto_symlink")
            self.assertIn("5000", st_body["nas_reserved"])
            self.assertIn("35432", st_body["nas_reserved"])

            rnd = self.client.post(
                "/api/ports/random",
                data={"csrf": self.csrf, "count": "3", "exclude": "15000,15001"},
            )
            self.assertEqual(rnd.status_code, 200)
            rnd_body = rnd.get_json()
            self.assertEqual(len(rnd_body["ports"]), 3)
            for p in rnd_body["ports"]:
                self.assertNotIn(p, {8095, 18080, 15000, 15001})
                self.assertNotIn(p, host_ports.AUTO_AVOID_PORTS)

if __name__ == "__main__":
    unittest.main()
