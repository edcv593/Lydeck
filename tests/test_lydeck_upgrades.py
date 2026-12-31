"""Regression tests for LyDeck brand refactor, multi-user RBAC, batch image cleanup, hardening, and unified task center."""
import base64
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-lydeck-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-lydeck")
os.environ.setdefault("LAN_HOST", "localhost")

import app as dm_app
import brand
import image_pull
import storage
import system_admin

M = 1024 ** 2


class LyDeckUpgradesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = dm_app.data
        dm_app.data = Path(self.tmp.name)
        dm_app.app.config["TESTING"] = True
        dm_app.worker_started = True
        self.client = dm_app.app.test_client()

    def tearDown(self):
        dm_app.data = self.old_data
        self.tmp.cleanup()

    def _login(self, client, username="admin", password=None):
        if password is None:
            password = os.environ["ADMIN_PASSWORD"]
        page = client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        self.assertIsNotNone(m, "Missing CSRF token on /login")
        resp = client.post(
            "/login",
            data={"username": username, "password": password, "csrf": m.group(1)},
            follow_redirects=False,
        )
        return resp

    def _csrf(self, client):
        with client.session_transaction() as sess:
            return sess["csrf"]

    # --- 1. Branding & Backward Compatibility ---

    def test_lydeck_branding_and_compat(self):
        self.assertEqual(brand.APP_NAME, "LyDeck")
        self.assertEqual(brand.APP_SLUG, "lydeck")
        self.assertTrue(brand.is_panel_project("lydeck"))
        self.assertTrue(brand.is_panel_project("lydeck-osaka-prod"))
        self.assertTrue(brand.is_panel_project("docker-manger-osaka-test"))
        self.assertFalse(brand.is_panel_project("nginx-proxy"))

        login_html = self.client.get("/login").get_data(as_text=True)
        self.assertIn("LyDeck", login_html)
        self.assertNotIn("Docker Manger", login_html)

        uri = system_admin.otpauth_uri("JBSWY3DPEHPK3PXP", account="admin")
        self.assertIn("LyDeck%3Aadmin", uri)
        self.assertIn("issuer=LyDeck", uri)

        resp = self._login(self.client)
        self.assertIn(resp.status_code, (302, 303))
        exp = self.client.get("/system/api/export?download=1")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("lydeck-config.json", exp.headers.get("Content-Disposition", ""))
        self.assertEqual(exp.get_json()["schema"], "docker-manger-config/v1")

    # --- 2. Multi-User RBAC Real Login & Enforcement ---

    def test_subuser_login_rbac_and_revocation(self):
        system_admin.upsert_user(dm_app.data, "audit1", "viewer", "ViewerPass1234!", enabled=True)
        system_admin.upsert_user(dm_app.data, "ops1", "operator", "OperPass1234!", enabled=True)

        # Viewer login
        viewer = dm_app.app.test_client()
        r = self._login(viewer, "audit1", "ViewerPass1234!")
        self.assertEqual(r.status_code, 303)
        acct_html = viewer.get("/account").get_data(as_text=True)
        self.assertIn("audit1", acct_html)
        self.assertNotIn('name="current"', acct_html)

        v_csrf = self._csrf(viewer)
        self.assertEqual(viewer.post("/system/api/settings", data={"csrf": v_csrf}).status_code, 403)
        self.assertEqual(viewer.post("/docker/images/batch-delete", data={"csrf": v_csrf}).status_code, 403)
        self.assertEqual(viewer.get("/system/api/export").status_code, 403)
        self.assertEqual(viewer.post("/logout", data={"csrf": v_csrf}).status_code, 303)

        # Operator login
        ops = dm_app.app.test_client()
        r2 = self._login(ops, "ops1", "OperPass1234!")
        self.assertEqual(r2.status_code, 303)
        o_csrf = self._csrf(ops)
        self.assertEqual(ops.post("/system/api/users", data={"csrf": o_csrf, "username": "x"}).status_code, 403)
        self.assertEqual(ops.post("/system/api/settings", data={"csrf": o_csrf}).status_code, 403)
        self.assertEqual(ops.post("/account", data={"csrf": o_csrf}).status_code, 403)
        self.assertEqual(ops.get("/system/api/export").status_code, 403)

        # Operator IS allowed to access operational routes (reaches handler -> 400 missing ids, NOT 403)
        with patch("storage.docker.from_env") as mock_docker:
            mock_docker.return_value.api.containers.return_value = []
            mock_docker.return_value.api.images.return_value = []
            op_res = ops.post("/docker/images/batch-delete", data={"csrf": o_csrf, "mode": "selected", "action": "preview"})
            self.assertEqual(op_res.status_code, 400)

        # Disabling subuser immediately invalidates their active session
        system_admin.upsert_user(dm_app.data, "ops1", "operator", "", enabled=False)
        self.assertEqual(ops.get("/docker/tasks/status").status_code, 401)

        # Basic Auth as viewer still enforces RBAC
        token = base64.b64encode(b"audit1:ViewerPass1234!").decode()
        anon = dm_app.app.test_client()
        self.assertEqual(anon.get("/system/api/export", headers={"Authorization": f"Basic {token}"}).status_code, 403)

    # --- 3. Batch Image Delete & Keep-Last-N ---

    def test_batch_delete_keep_recent_and_selected(self):
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        img_v5 = "sha256:" + "5" * 64
        img_v4 = "sha256:" + "4" * 64
        img_v3 = "sha256:" + "3" * 64
        img_v2 = "sha256:" + "2" * 64
        img_v1 = "sha256:" + "1" * 64
        img_rb = "sha256:" + "9" * 64
        img_redis = "sha256:" + "8" * 64
        img_local = "sha256:" + "7" * 64

        images = [
            dict(Id=img_v5, RepoTags=["lydeck-ui:v5"], Size=200 * M, Created=1700000500),
            dict(Id=img_v4, RepoTags=["lydeck-ui:v4"], Size=200 * M, Created=1700000400),
            dict(Id=img_v3, RepoTags=["lydeck-ui:v3"], Size=200 * M, Created=1700000300),
            dict(Id=img_v2, RepoTags=["lydeck-ui:v2"], Size=200 * M, Created=1700000200),
            dict(Id=img_v1, RepoTags=["lydeck-ui:v1"], Size=200 * M, Created=1700000100),
            dict(Id=img_rb, RepoTags=["docker-manger-rollback/demo:20260101"], Size=150 * M, Created=1700000050),
            dict(Id=img_redis, RepoTags=["redis:7"], Size=50 * M, Created=1700000150),
            dict(Id=img_local, RepoTags=["docker-manger-local:dev-1212"], Size=100 * M, Created=1700000120),
        ]
        containers = [dict(Id="c1", ImageID=img_v5, State="running")]

        with patch("storage.docker.from_env") as mock_docker:
            api = mock_docker.return_value.api
            api.containers.return_value = containers
            api.images.return_value = images
            api.remove_image.return_value = [{"Deleted": "ok"}]

            # Keep last 2 tags per repo (keeps v5 running + v4 latest unused -> deletes v3, v2, v1)
            prev = self.client.post(
                "/docker/images/batch-delete",
                data={"csrf": csrf, "mode": "keep_recent", "keep": "2", "action": "preview"},
            )
            self.assertEqual(prev.status_code, 200)
            pdata = prev.get_json()
            self.assertEqual(pdata["count"], 3)
            preview_ids = {item["id"] for item in pdata["items"]}
            self.assertEqual(preview_ids, {img_v3, img_v2, img_v1})

            # Apply in background
            applied = self.client.post(
                "/docker/images/batch-delete",
                data={"csrf": csrf, "action": "apply", "token": pdata["token"]},
            )
            self.assertEqual(applied.status_code, 202)

            # Wait for background worker
            for _ in range(100):
                st = self.client.get("/docker/cleanup/status").get_json()
                if st["state"] != "running":
                    break
                time.sleep(0.02)

            self.assertEqual(st["state"], "done")
            self.assertEqual(st["mode"], "image_batch")
            self.assertEqual(st["done"], 3)
            self.assertEqual(st["images_done"], 3)
            removed_refs = {call.args[0] for call in api.remove_image.call_args_list}
            self.assertEqual(removed_refs, {img_v3, img_v2, img_v1})

            # Preview token cannot be reused
            reuse = self.client.post(
                "/docker/images/batch-delete",
                data={"csrf": csrf, "action": "apply", "token": pdata["token"]},
            )
            self.assertEqual(reuse.status_code, 409)

            # Selected mode excludes in-use image (v5) and rollback image, but ALLOWS unused docker-manger-local:* dev builds
            api.remove_image.reset_mock()
            sel = self.client.post(
                "/docker/images/batch-delete",
                data={"csrf": csrf, "mode": "selected", "action": "preview", "ids": f"{img_v5},{img_rb},{img_redis},{img_local}"},
            )
            self.assertEqual(sel.status_code, 200)
            sdata = sel.get_json()
            self.assertEqual(sdata["count"], 2)
            self.assertEqual({item["id"] for item in sdata["items"]}, {img_redis, img_local})

    # --- 4. Hardening ---

    def test_security_headers_wal_proxyfix_and_utcnow(self):
        r = self.client.get("/login")
        self.assertIn("default-src 'self'", r.headers.get("Content-Security-Policy", ""))
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

        db_path = Path(self.tmp.name) / "wal-check.sqlite3"
        conn = brand.connect_db(db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
        finally:
            conn.close()

        test_app = Flask(__name__)
        with patch.dict(os.environ, {"DM_TRUST_PROXY": "0"}):
            dm_app._apply_proxy_fix(test_app)
            self.assertNotIsInstance(test_app.wsgi_app, ProxyFix)
        with patch.dict(os.environ, {"DM_TRUST_PROXY": "1"}):
            dm_app._apply_proxy_fix(test_app)
            self.assertIsInstance(test_app.wsgi_app, ProxyFix)

        auto_src = (Path(__file__).resolve().parents[1] / "backend/automation_ops.py").read_text(encoding="utf-8")
        self.assertNotIn("datetime.utcnow", auto_src)

        acct_js = (Path(__file__).resolve().parents[1] / "static" / "account.js").read_text(encoding="utf-8")
        self.assertNotIn('createElement("aside")', acct_js)
        polish_css = (Path(__file__).resolve().parents[1] / "static" / "console-polish.css").read_text(encoding="utf-8")
        self.assertIn("height: auto;", polish_css)

    # --- 5. Unified Global Task Center ---

    def test_global_tasks_status_and_pull_progress(self):
        self._login(self.client)
        res = self.client.get("/docker/tasks/status")
        self.assertEqual(res.status_code, 200)
        self.assertIn("no-store", res.headers.get("Cache-Control", ""))
        payload = res.get_json()
        self.assertIn("cleanup", payload)
        self.assertIn("pull", payload)
        self.assertIn("active", payload)
        self.assertIsInstance(payload["active"], list)
        for key in ("id", "state", "layers_done", "layers_total", "percent"):
            self.assertIn(key, payload["pull"])

        pull = image_pull.Pull()
        pull.job = {
            "id": "p1",
            "state": "running",
            "layers": {
                "aaa": {"label": "完成", "current": 100, "total": 100},
                "bbb": {"label": "下载中", "current": 50, "total": 100},
            },
        }
        snap = pull.snapshot()
        self.assertEqual(snap["id"], "p1")
        self.assertEqual(snap["layers_total"], 2)
        self.assertEqual(snap["layers_done"], 1)
        self.assertEqual(snap["percent"], 50)

    # --- 6. Full-Module Template & Route Smoke Audit ---

    def test_all_templates_and_module_pages_smoke(self):
        root = Path(__file__).resolve().parents[1]
        # Parse every Jinja2 template to verify zero syntax errors
        tpl_files = sorted((root / "templates").glob("*.html"))
        self.assertGreaterEqual(len(tpl_files), 25)
        for tpl in tpl_files:
            src = tpl.read_text(encoding="utf-8")
            dm_app.app.jinja_env.parse(src)

        # Verify latest JS select-all and auto-reload hooks
        console_js = (root / "static" / "console.js").read_text(encoding="utf-8")
        for token in ("#im-select-all-btn", "#im-check-all", "isRollbackImage", "dm-images-done-banner"):
            self.assertIn(token, console_js)
        acct_js = (root / "static" / "account.js").read_text(encoding="utf-8")
        self.assertIn("dm-images-done-banner", acct_js)
        updates_js = (root / "static" / "updates.js").read_text(encoding="utf-8")
        for token in ("syncRowUpdateBtn", "previewRows", "autoselect", "uc-focus-row"):
            self.assertIn(token, updates_js)
        updates_tpl = (root / "templates" / "updates.html").read_text(encoding="utf-8")
        self.assertIn("row-update-btn", updates_tpl)

        # Login and smoke-render every primary module page
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)

        pages = [
            "/",
            "/account",
            "/docker/dashboard",
            "/docker/containers",
            "/docker/images",
            "/docker/logs",
            "/docker/volumes",
            "/docker/networks",
            "/docker/ports",
            "/docker/cleanup",
            "/docker/protection",
            "/update-center",
            "/ai",
            "/automation",
            "/nodes",
            "/notifications",
            "/system",
            "/settings/advanced",
            "/diagnostics",
        ]
        with patch("console_views.docker.from_env") as mock_cv, \
             patch("app.docker.from_env") as mock_app, \
             patch("storage.docker.from_env") as mock_st:
            for m in (mock_cv, mock_app, mock_st):
                cli = m.return_value
                cli.containers.list.return_value = []
                cli.info.return_value = {"Name": "lydeck-test", "ServerVersion": "27.0.0", "NCPU": 4, "MemTotal": 4 * 1024**3}
                cli.api._version = "1.47"
                cli.api.containers.return_value = []
                cli.api.images.return_value = []
                cli.api.volumes.return_value = {"Volumes": []}
                cli.api.networks.return_value = []
                cli.api.df.return_value = {"LayersSize": 0, "Images": [], "BuildCache": [], "Containers": [], "Volumes": []}
            for route in pages:
                r = self.client.get(route)
                self.assertEqual(r.status_code, 200, f"Route {route} returned {r.status_code}")
                html = r.get_data(as_text=True)
                self.assertIn("LyDeck", html, f"Route {route} missing LyDeck brand")
                self.assertNotIn("Docker Manger", html, f"Route {route} leaked old brand")
                self.assertIn("default-src 'self'", r.headers.get("Content-Security-Policy", ""), f"Route {route} missing CSP")
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff", f"Route {route} missing nosniff")
                if route == "/docker/images":
                    for elem in ("im-keep-recent", "im-select-all-btn", "im-batch-del", "im-check-all", "im-batch-modal"):
                        self.assertIn(elem, html)
                if route == "/docker/containers":
                    self.assertIn('data-act="remove"', html)
                    self.assertIn('value="updatable"', html)
                    self.assertIn('id="fleet-update"', html)

    # --- 7. Container Removal & App/Project Uninstall ---

    def test_container_remove_and_project_uninstall(self):
        from unittest.mock import MagicMock
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        running_c = MagicMock()
        running_c.id = "c_run_111111111111"
        running_c.short_id = "c_run_111111"
        running_c.name = "demo-app-web-1"
        running_c.status = "running"
        running_c.labels = {"com.docker.compose.project": "center-demo"}

        stopped_c = MagicMock()
        stopped_c.id = "c_stop_222222222222"
        stopped_c.short_id = "c_stop_222222"
        stopped_c.name = "demo-app-worker-1"
        stopped_c.status = "exited"
        stopped_c.labels = {"com.docker.compose.project": "center-demo"}

        panel_c = MagicMock()
        panel_c.id = "c_panel_333333333333"
        panel_c.short_id = "c_panel_3333"
        panel_c.name = "lydeck-center-1"
        panel_c.status = "exited"
        panel_c.labels = {"com.docker.compose.project": "lydeck-prod"}

        with patch("app.docker.from_env") as mock_docker:
            cli = mock_docker.return_value
            # 1) Reject removing a running container (409)
            cli.containers.get.return_value = running_c
            r_run = self.client.post("/containers/remove", data={
                "csrf": csrf, "name": running_c.name, "expected_id": running_c.id, "expected_state": "running"
            })
            self.assertEqual(r_run.status_code, 409)
            running_c.remove.assert_not_called()

            # 2) Reject removing panel's own container (409)
            cli.containers.get.return_value = panel_c
            r_self = self.client.post("/containers/remove", data={
                "csrf": csrf, "name": panel_c.name, "expected_id": panel_c.id, "expected_state": "exited"
            })
            self.assertEqual(r_self.status_code, 409)
            panel_c.remove.assert_not_called()

            # 3) Allow removing a stopped container (v=False, force=False)
            cli.containers.get.return_value = stopped_c
            r_ok = self.client.post("/containers/remove", data={
                "csrf": csrf, "name": stopped_c.name, "expected_id": stopped_c.id, "expected_state": "exited"
            })
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.get_json(), {"id": stopped_c.id, "state": "removed"})
            stopped_c.remove.assert_called_once_with(v=False, force=False)

            # 4) Reject uninstalling panel project itself (409)
            r_un_self = self.client.post("/workbench/project/lydeck-prod/uninstall", data={
                "csrf": csrf, "confirm_project": "lydeck-prod"
            })
            self.assertEqual(r_un_self.status_code, 409)

            # 5) Reject uninstall with mismatched confirmation name (redirects back, does not remove)
            r_bad_confirm = self.client.post("/workbench/project/center-demo/uninstall", data={
                "csrf": csrf, "confirm_project": "wrong-name"
            })
            self.assertEqual(r_bad_confirm.status_code, 303)

            # 6) Successful managed project uninstall: removes DB registration & containers, preserves backups
            with dm_app.status_db() as conn:
                conn.execute("INSERT OR REPLACE INTO managed VALUES (?,?,?)", ("center-demo", 20001, "services:\n  web:\n    image: nginx:alpine\n"))
                conn.execute("INSERT OR REPLACE INTO backups VALUES (?,?,?,?)", ("center-demo", "snap-1", 1700000000, "manual"))
            cli.containers.list.side_effect = [[running_c, stopped_c], []]
            with patch("app.cli") as mock_cli:
                r_un = self.client.post("/workbench/project/center-demo/uninstall", data={
                    "csrf": csrf, "confirm_project": "center-demo", "return_to": "store"
                })
                self.assertEqual(r_un.status_code, 303)
                self.assertTrue(r_un.location.endswith("/#store"))
                down_cmd = mock_cli.call_args.args[0]
                self.assertIn("down", down_cmd)
                self.assertNotIn("--volumes", down_cmd)
            with dm_app.status_db() as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM managed WHERE project=?", ("center-demo",)).fetchone())
                self.assertIsNotNone(conn.execute("SELECT 1 FROM backups WHERE project=?", ("center-demo",)).fetchone())

    # --- 8. Raw Store Compose Fetch & Direct Compose Deployment ---

    def test_store_raw_compose_and_direct_compose_deploy(self):
        from io import BytesIO
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        raw_upstream = """version: "3"
x-casaos:
  title:
    en_us: Jellyfin
networks:
  1panel-network:
    external: true
services:
  jellyfin:
    image: jellyfin/jellyfin:latest
    network_mode: host
    privileged: true
    devices:
      - /dev/dri:/dev/dri
    networks:
      - 1panel-network
    volumes:
      - ${DATA_PATH:-./data}:/config
      - /var/run/docker.sock:/var/run/docker.sock:ro
"""
        with (patch("online_store.net_accel.proxy_map", return_value={}),
              patch("online_store.net_accel.relay_config", return_value=None),
              patch("online_store.urlopen", return_value=BytesIO(raw_upstream.encode("utf-8")))):
            r_raw = self.client.post("/store/raw-compose", data={
                "csrf": csrf, "source": "casaos", "path": "Apps/Jellyfin/docker-compose.yml"
            })
        self.assertEqual(r_raw.status_code, 200)
        rdata = r_raw.get_json()
        self.assertTrue(rdata["ok"])
        self.assertEqual(rdata["project"], "jellyfin")
        self.assertIn("network_mode: host", rdata["yaml"])
        self.assertIn("/dev/dri:/dev/dri", rdata["yaml"])
        self.assertNotIn("1panel-network", rdata["yaml"])
        self.assertNotIn("x-casaos", rdata["yaml"])
        self.assertTrue(any("host" in w for w in rdata["warnings"]))
        self.assertTrue(any("privileged" in w for w in rdata["warnings"]))

        # Reject deploying over panel project
        r_bad_panel = self.client.post("/workbench/compose-deploy", data={
            "csrf": csrf, "project": "lydeck-prod", "spec": rdata["yaml"]
        })
        self.assertEqual(r_bad_panel.status_code, 409)

        # Reject build: local context
        r_bad_build = self.client.post("/workbench/compose-deploy", data={
            "csrf": csrf, "project": "custom-build", "spec": "services:\n  app:\n    build: .\n"
        })
        self.assertEqual(r_bad_build.status_code, 400)

        # Successful direct Compose deploy with host network + devices + privileged
        with patch("app.docker.from_env") as mock_docker, patch("app.deploy") as mock_deploy:
            mock_docker.return_value.containers.list.return_value = []
            route = "/workbench/compose-deploy"
            request = {"csrf":csrf, "project":"jellyfin-raw", "spec":rdata["yaml"]}
            challenge = self.client.post(route, data=request)
            self.assertEqual(challenge.status_code, 409)
            self.assertGreaterEqual(len(challenge.json["risks"]), 3)
            request.update(approval=challenge.json["approval"], confirm_project=" center-jellyfin-raw ")
            for changed in ({"project":"other"}, {"confirm_project":"wrong"},
                            {"spec":rdata["yaml"].replace("latest","next")}):
                self.assertEqual(self.client.post(route, data={**request, **changed}).status_code, 409)
            mock_deploy.assert_not_called()
            r_dep = self.client.post(route, data=request)
            self.assertEqual(r_dep.status_code, 200)
            ddata = r_dep.get_json()
            self.assertTrue(ddata["ok"])
            self.assertEqual(ddata["project"], "center-jellyfin-raw")
            self.assertIn("/workbench/project/center-jellyfin-raw", ddata["url"])
            mock_deploy.assert_called_once()
            self.assertEqual(mock_deploy.call_args.args[0], "center-jellyfin-raw")
            self.assertIsNone(mock_deploy.call_args.args[1])

            # Duplicate project rejected with 409
            r_dup = self.client.post("/workbench/compose-deploy", data={
                "csrf": csrf, "project": "jellyfin-raw", "spec": rdata["yaml"]
            })
            self.assertEqual(r_dup.status_code, 409)

    # --- 9. Dashboard Order & Navigation LAN Port Auto-Detection / Sniffer ---

    def test_dashboard_order_and_nav_lan_sniffer(self):
        from unittest.mock import MagicMock
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        # Dashboard places .shortcuts between #host-summary and .tiles
        dash_tpl = (Path(__file__).resolve().parents[1] / "templates" / "_dashboard.html").read_text(encoding="utf-8")
        pos_host = dash_tpl.index('id="host-summary"')
        pos_short = dash_tpl.index('class="shortcuts"')
        pos_tiles = dash_tpl.index('class="tiles"')
        self.assertLess(pos_host, pos_short)
        self.assertLess(pos_short, pos_tiles)

        # Smart passive LAN URL detection
        self.assertEqual(
            dm_app._guess_container_lan_url({"5006/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18088"}]}, "192.168.1.10"),
            "http://192.168.1.10:18088",
        )
        self.assertEqual(
            dm_app._guess_container_lan_url({"8443/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9443"}]}, "nas.local"),
            "https://nas.local:9443",
        )
        self.assertEqual(
            dm_app._guess_container_lan_url({"3306/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3306"}]}, "192.168.1.10"),
            "",
        )

        # Active one-click LAN sniffer endpoint
        web_c = MagicMock()
        web_c.name = "nav-sniff-demo"
        web_c.short_id = "sniff1234567"
        web_c.status = "running"
        web_c.labels = {"com.docker.compose.project": "demo-app"}
        web_c.attrs = {"NetworkSettings": {"Ports": {"3001/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18084"}]}}}

        with patch("app.docker.from_env") as mock_docker, \
             patch("app._probe_local_http", return_value=("http", 200)):
            mock_docker.return_value.containers.list.return_value = [web_c]
            r = self.client.post("/nav/sniff-lan", data={"csrf": csrf, "lan_host": "192.168.1.88"})
            self.assertEqual(r.status_code, 200)
            payload = r.get_json()
            self.assertTrue(payload["ok"])
            self.assertEqual(len(payload["updated"]), 1)
            self.assertEqual(payload["updated"][0]["lan"], "http://192.168.1.88:18084")
            with dm_app.status_db() as conn:
                row = conn.execute("SELECT lan FROM links WHERE name=?", ("nav-sniff-demo",)).fetchone()
                self.assertEqual(row[0], "http://192.168.1.88:18084")

        # Navigation page removes duplicate '设置入口' and manual sniff buttons (auto LAN/WAN discovery by default)
        idx_tpl = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn(">设置入口<", idx_tpl)
        self.assertNotIn('id="nav-sniff-all"', idx_tpl)
        self.assertNotIn("⚡ 嗅探入口", idx_tpl)
        self.assertIn("↻ 自动识别", idx_tpl)
        polish_css = (Path(__file__).resolve().parents[1] / "static" / "console-polish.css").read_text(encoding="utf-8")
        self.assertIn("#installed .library-tools #nav-bg-mode", polish_css)
        self.assertIn("width: auto;", polish_css)
        self.assertIn(".shell #fleet .fleet-tools .fleet-cols:not([open]) .fleet-cols-menu", polish_css)
        containers_js = (Path(__file__).resolve().parents[1] / "static" / "containers.js").read_text(encoding="utf-8")
        self.assertIn('c.health!=="none"', containers_js)

    def test_update_center_auto_refresh_and_adopt_display(self):
        root = Path(__file__).resolve().parents[1]
        updates_js = (root / "static" / "updates.js").read_text(encoding="utf-8")
        self.assertIn("dm-uc-done-banner", updates_js)
        self.assertIn("triggerAutoReload", updates_js)
        self.assertIn("pendingRecheckProjects", updates_js)
        self.assertNotIn("任务结束 · 请刷新", updates_js)

        instances_js = (root / "static" / "instances.js").read_text(encoding="utf-8")
        self.assertIn('owner.startsWith("adopt-")', instances_js)
        self.assertIn('service==="container"', instances_js)

        uc_py = (root / "backend/update_center.py").read_text(encoding="utf-8")
        self.assertIn("discovery.wake.set()", uc_py)

    def test_panel_self_update_lifecycle_and_rbac(self):
        import self_update
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        # 1. Remote check detects v9.9.0 via pick_latest_panel_tag (ignoring sha- tags)
        fake_me = MagicMock()
        fake_me.id = "abcdef1234567890"
        fake_me.name = "lydeck-center-1"
        fake_me.attrs = {"Config": {"Image": "ghcr.io/edcv593/docker-manger:v1.7.0"}, "Image": "sha256:old123"}
        fake_img = MagicMock()
        fake_img.short_id = "sha256:new999888777"
        fake_img.attrs = {"RepoDigests": ["ghcr.io/edcv593/docker-manger@sha256:new999888777666555"]}
        fake_engine = MagicMock()
        fake_engine.containers.get.return_value = fake_me
        fake_engine.containers.list.return_value = [fake_me]
        fake_engine.images.get.return_value = fake_img
        fake_engine.api.pull.return_value = [
            {"id": "layer1", "status": "Downloading"},
            {"id": "layer1", "status": "Pull complete"},
        ]

        with patch("self_update.reg_mod.registry_tags", return_value=["sha-ffff", "v1.6.3", "v9.9.0"]), \
             patch("self_update._fetch_github_latest_release", return_value={"tag": "v9.9.0", "notes": "New release!", "url": "https://github.com/edcv593/docker-manger/releases/tag/v9.9.0"}), \
             patch("app.docker.from_env", return_value=fake_engine), \
             patch("self_update.find_self_container", return_value=fake_me):
            r = self.client.post("/system/api/self-update/check", data={"csrf": csrf})
            self.assertEqual(r.status_code, 200)
            payload = r.get_json()
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["has_update"])
            self.assertEqual(payload["state"], "available")
            self.assertEqual(payload["target_version"], "v9.9.0")
            self.assertTrue(payload["show_card"])

            # 2. Snooze & Ignore
            r_snz = self.client.post("/system/api/self-update/dismiss", data={"csrf": csrf, "action": "snooze", "hours": "4"})
            self.assertEqual(r_snz.status_code, 200)
            self.assertFalse(r_snz.get_json()["show_card"])

            r_ign = self.client.post("/system/api/self-update/dismiss", data={"csrf": csrf, "action": "ignore", "version": "v9.9.0"})
            self.assertEqual(r_ign.status_code, 200)
            self.assertEqual(r_ign.get_json()["dismissed_version"], "v9.9.0")

            # 3. Settings update
            r_set = self.client.post("/system/api/self-update/settings", data={
                "csrf": csrf, "auto_check": "1", "auto_prepare": "1", "channel": "stable",
            })
            self.assertEqual(r_set.status_code, 200)
            self.assertTrue(r_set.get_json()["auto_prepare"])

            # 4. Prepare pulls image in background and reaches ready state with rollback tag
            r_prep = self.client.post("/system/api/self-update/prepare", data={"csrf": csrf, "target_version": "v9.9.0"})
            self.assertEqual(r_prep.status_code, 200)
            if self_update._pull_thread:
                self_update._pull_thread.join(timeout=5)
            st = self_update.load_state(dm_app.data)
            self.assertEqual(st["state"], "ready")
            self.assertEqual(st["progress"], 100)
            self.assertTrue(st["rollback_tag"].startswith("lydeck-rollback/panel:"))

            # 5. Apply spawns detached auto-removing helper container
            r_apply = self.client.post("/system/api/self-update/apply", data={"csrf": csrf})
            self.assertEqual(r_apply.status_code, 200)
            ap = r_apply.get_json()
            self.assertTrue(ap["ok"])
            self.assertEqual(ap["state"], "applying")
            fake_engine.containers.run.assert_called_once()
            run_kwargs = fake_engine.containers.run.call_args.kwargs
            self.assertTrue(run_kwargs["detach"])
            self.assertTrue(run_kwargs["auto_remove"])
            self.assertEqual(run_kwargs["environment"]["LYDECK_OLD_ID"], "abcdef1234567890")
            self.assertEqual(run_kwargs["environment"]["LYDECK_TARGET_IMAGE"], "ghcr.io/edcv593/lydeck:v9.9.0")

            # 6. Post-upgrade reconciliation resets state when new version boots
            reconciled = self_update._reconcile_post_upgrade(dm_app.data, "v9.9.0")
            self.assertEqual(reconciled["state"], "idle")
            self.assertEqual(reconciled["just_upgraded_to"], "v9.9.0")

            # Legacy image_repo auto-migrates to ghcr.io/edcv593/lydeck
            (dm_app.data / "self-update-state.json").write_text('{"image_repo":"ghcr.io/edcv593/docker-manger"}', encoding="utf-8")
            self.assertEqual(self_update.load_state(dm_app.data)["image_repo"], "ghcr.io/edcv593/lydeck")

        # 7. UI hooks present in sidebar and self_update.js
        root = Path(__file__).resolve().parents[1]
        sidebar = (root / "templates" / "_sidebar.html").read_text(encoding="utf-8")
        self.assertIn("self_update.js", sidebar)
        self.assertIn('id="rail-self-update"', sidebar)
        su_js = (root / "static" / "self_update.js").read_text(encoding="utf-8")
        for label in ("主程序更新包已准备完成", "立即重启", "稍后重启", "忽略", "SYSTEM"):
            self.assertIn(label, su_js)

    def test_volume_delete_and_prune_unused(self):
        from unittest.mock import MagicMock
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        anon_name = "0" * 64
        used_vol = MagicMock(name="used_vol", attrs={"Name": "pg_data", "Driver": "local"})
        used_vol.name = "pg_data"
        named_idle = MagicMock(name="named_idle", attrs={"Name": "old_cache", "Driver": "local"})
        named_idle.name = "old_cache"
        anon_idle = MagicMock(name="anon_idle", attrs={"Name": anon_name, "Driver": "local"})
        anon_idle.name = anon_name
        vol_map = {"pg_data": used_vol, "old_cache": named_idle, anon_name: anon_idle}

        fake_client = MagicMock()
        fake_client.api.containers.return_value = [
            {"Id": "c1", "State": "exited", "Mounts": [{"Type": "volume", "Name": "pg_data"}]}
        ]
        fake_client.volumes.list.return_value = [used_vol, named_idle, anon_idle]
        fake_client.volumes.get.side_effect = lambda n: vol_map[n]

        with patch("console_views.docker.from_env", return_value=fake_client):
            # 1. Delete skips referenced volume (even when container is stopped) and deletes unused one
            r_del = self.client.post("/docker/volumes/delete", data={"csrf": csrf, "name": ["pg_data", "old_cache"]})
            self.assertEqual(r_del.status_code, 200)
            d_del = r_del.get_json()
            self.assertTrue(d_del["ok"])
            self.assertEqual(d_del["deleted"], ["old_cache"])
            self.assertEqual(len(d_del["skipped"]), 1)
            self.assertEqual(d_del["skipped"][0]["name"], "pg_data")
            used_vol.remove.assert_not_called()
            named_idle.remove.assert_called_once_with(force=False)

            # 2. Prune dry_run counts anonymous vs named unused volumes
            r_prev = self.client.post("/docker/volumes/prune-unused", data={"csrf": csrf, "dry_run": "1"})
            self.assertEqual(r_prev.status_code, 200)
            d_prev = r_prev.get_json()
            self.assertEqual(d_prev["total_unused"], 2)
            self.assertEqual(d_prev["anonymous_count"], 1)
            self.assertEqual(d_prev["named_count"], 1)

            # 3. Prune with anonymous_only=1 deletes only 64-hex anonymous volume
            named_idle.remove.reset_mock()
            r_anon = self.client.post("/docker/volumes/prune-unused", data={"csrf": csrf, "anonymous_only": "1"})
            self.assertEqual(r_anon.status_code, 200)
            d_anon = r_anon.get_json()
            self.assertEqual(d_anon["deleted"], [anon_name])
            anon_idle.remove.assert_called_once_with(force=False)
            named_idle.remove.assert_not_called()

        vol_tpl = (Path(__file__).resolve().parents[1] / "templates" / "_volumes.html").read_text(encoding="utf-8")
        self.assertIn('id="vol-prune-open"', vol_tpl)
        self.assertIn('id="vol-select-all"', vol_tpl)
        self.assertIn('id="vol-batch-delete"', vol_tpl)

    def test_ntfy_channel_and_ui_polishes(self):
        import delivery
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        # 1. Notification page renders native ntfy channel
        page = self.client.get("/notifications")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('id="editor-ntfy"', html)
        self.assertIn('name="topic"', html)

        # 2. Save ntfy with full topic URL auto-split + Bearer token
        r_save = self.client.post("/notifications/ntfy", data={
            "csrf": csrf,
            "action": "save",
            "server": "https://ntfy.sh/lydeck-ops",
            "topic": "",
            "token": "tk_secret123",
            "priority": "auto",
            "tags": "whale,bell",
            "click_url": "https://panel.example.com",
            "events": ["failure", "complete"],
        })
        self.assertEqual(r_save.status_code, 200)
        cfg = delivery.settings(dm_app, "ntfy")
        self.assertEqual(cfg["server"], "https://ntfy.sh")
        self.assertEqual(cfg["topic"], "lydeck-ops")
        self.assertEqual(cfg["token"], "tk_secret123")

        # 3. Emit ntfy sends native JSON payload + Bearer header + click URL + auto priority=4 for alerts
        fake_resp = MagicMock(status_code=200, content=b'{"id":"msg1","event":"message","topic":"lydeck-ops"}')
        fake_resp.json.return_value = {"id": "msg1", "event": "message", "topic": "lydeck-ops"}
        with patch("delivery.requests.post", return_value=fake_resp) as mock_post:
            ok = delivery.emit(dm_app, "ntfy", "https://ntfy.sh/lydeck-ops", "LyDeck · 操作失败\n容器异常退出", config=cfg, event="failure")
            self.assertTrue(ok)
            mock_post.assert_called_once()
            url_arg = mock_post.call_args.args[0]
            kw = mock_post.call_args.kwargs
            self.assertEqual(url_arg, "https://ntfy.sh/")
            self.assertEqual(kw["json"]["topic"], "lydeck-ops")
            self.assertEqual(kw["json"]["priority"], 4)
            self.assertEqual(kw["json"]["tags"], ["whale", "bell"])
            self.assertEqual(kw["json"]["click"], "https://panel.example.com/update-center")
            self.assertEqual(kw["headers"]["Authorization"], "Bearer tk_secret123")

        # 4. Basic Auth token format user:pass
        basic_cfg = {**cfg, "token": "alice:s3cr3t"}
        with patch("delivery.requests.post", return_value=fake_resp) as mock_post2:
            self.assertTrue(delivery.emit(dm_app, "ntfy", "https://ntfy.sh/lydeck-ops", "LyDeck · 更新成功\n完成", config=basic_cfg, event="complete"))
            auth_hdr = mock_post2.call_args.kwargs["headers"]["Authorization"]
            self.assertTrue(auth_hdr.startswith("Basic "))
            self.assertEqual(mock_post2.call_args.kwargs["json"]["priority"], 3)

        # 5. Cleanup progress floating bottom-right & update-center header banner
        root = Path(__file__).resolve().parents[1]
        storage_tpl = (root / "templates" / "_storage.html").read_text(encoding="utf-8")
        self.assertIn("#space #sp-job{position:fixed;right:22px;bottom:22px;", storage_tpl)
        updates_css = (root / "static" / "updates.css").read_text(encoding="utf-8")
        self.assertIn(".ops > header {", updates_css)
        self.assertIn("height: 36px;", updates_css)

    def test_multi_node_onboarding_deploy_kit_tls_and_signed_installer(self):
        import multi_host
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        # 1. Public HTTP rejected even with allow_http=1; private/Tailscale HTTP allowed only when allow_http=1
        r_pub = self.client.post("/nodes/api", data={
            "csrf": csrf, "name": "BadPublic", "endpoint": "http://8.8.8.8:18443", "allow_http": "1",
        })
        self.assertEqual(r_pub.status_code, 400)

        r_lan = self.client.post("/nodes/api", data={
            "csrf": csrf, "name": "Tailscale NAS", "endpoint": "http://100.64.1.20:18443", "allow_http": "1", "tags": "nas,ts",
        })
        self.assertEqual(r_lan.status_code, 200)
        d_lan = r_lan.get_json()
        self.assertTrue(d_lan["node"]["allow_http"])
        self.assertTrue(d_lan["generated_token"])
        self.assertIn("deploy_kit", d_lan)
        self.assertIn("docker run -d --name lydeck-agent", d_lan["deploy_kit"]["docker_cmd"])

        # 2. Self-signed HTTPS node + pre-save endpoint test passes verify=False
        r_tls = self.client.post("/nodes/api", data={
            "csrf": csrf, "name": "Osaka Edge", "endpoint": "https://192.168.1.99:18443", "insecure_tls": "1",
        })
        self.assertEqual(r_tls.status_code, 200)
        d_tls = r_tls.get_json()
        nid = d_tls["node"]["id"]
        self.assertTrue(d_tls["node"]["insecure_tls"])
        install_url = d_tls["deploy_kit"]["install_url"]
        install_path = install_url.split("localhost", 1)[-1] if "localhost" in install_url else "/" + install_url.split("/", 3)[-1]

        fake_ok = MagicMock(status_code=200, content=b'{"containers_total":4,"containers_running":3,"arch":"aarch64","agent_version":"1.4"}')
        fake_ok.json.return_value = {"containers_total": 4, "containers_running": 3, "arch": "aarch64", "agent_version": "1.4"}
        with patch.object(multi_host.requests, "get", return_value=fake_ok) as m_get:
            r_test = self.client.post("/nodes/api/test-endpoint", data={
                "csrf": csrf, "id": nid, "endpoint": "https://192.168.1.99:18443", "insecure_tls": "1",
            })
            self.assertEqual(r_test.status_code, 200)
            self.assertTrue(r_test.get_json()["ok"])
            self.assertIs(m_get.call_args.kwargs.get("verify"), False)

        # 3. Zero-auth signed installer works without session cookies; invalid/missing token gets 403
        anon = dm_app.app.test_client()
        self.assertEqual(anon.get("/nodes/agent/install").status_code, 403)
        self.assertEqual(anon.get("/nodes/agent/install?t=invalid-token").status_code, 403)
        r_inst = anon.get(install_path)
        self.assertEqual(r_inst.status_code, 200)
        sh = r_inst.get_data(as_text=True)
        self.assertIn("lydeck-agent.service", sh)
        self.assertIn("DM_AGENT_SELF_SIGNED=1", sh)

        # 4. Token rotation updates fingerprint & returns refreshed deploy kit
        old_fp = d_tls["node"]["token_fingerprint"]
        r_rot = self.client.post(f"/nodes/api/{nid}/rotate-token", data={"csrf": csrf})
        self.assertEqual(r_rot.status_code, 200)
        d_rot = r_rot.get_json()
        self.assertTrue(d_rot["ok"])
        self.assertNotEqual(d_rot["node"]["token_fingerprint"], old_fp)
        self.assertIn("one_line_cmd", d_rot["deploy_kit"])

        # 5. Agent script compiles cleanly with self-signed TLS support
        script = multi_host.agent_script()
        compile(script, "dm_agent.py", "exec")
        self.assertIn("DM_AGENT_SELF_SIGNED", script)

    def test_nav_auto_discovery_caddy_nginx_npm_frp_cloudflared_labels_env(self):
        import nav_discovery
        from unittest.mock import MagicMock

        # 1. Caddyfile parsing
        caddy_routes = nav_discovery.parse_caddyfile("""
        {
            email ops@myhomelab.io
        }
        mp.myhomelab.io {
            encode gzip
            reverse_proxy 127.0.0.1:3000
        }
        https://pdf.myhomelab.io {
            reverse_proxy stirling-pdf:8080
        }
        """)
        self.assertEqual(len(caddy_routes), 2)
        self.assertEqual(caddy_routes[0]["url"], "https://mp.myhomelab.io")
        self.assertEqual(caddy_routes[0]["upstream_port"], 3000)
        self.assertEqual(caddy_routes[1]["url"], "https://pdf.myhomelab.io")
        self.assertEqual(caddy_routes[1]["upstream_host"], "stirling-pdf")

        # 2. Nginx & Nginx Proxy Manager parsing
        nginx_routes = nav_discovery.parse_nginx_conf("""
        server {
            listen 443 ssl;
            server_name komari.myhomelab.io;
            location / {
                proxy_pass http://127.0.0.1:25774;
            }
        }
        server {
            listen 443 ssl;
            server_name apprise.myhomelab.io;
            set $server "apprise";
            set $port 8000;
        }
        """)
        self.assertEqual(len(nginx_routes), 2)
        self.assertEqual(nginx_routes[0]["url"], "https://komari.myhomelab.io")
        self.assertEqual(nginx_routes[0]["upstream_port"], 25774)
        self.assertEqual(nginx_routes[1]["url"], "https://apprise.myhomelab.io")
        self.assertEqual(nginx_routes[1]["upstream_host"], "apprise")

        # 3. FRP TOML & INI + Cloudflared parsing
        frp_toml = nav_discovery.parse_frp_conf("""
        [[proxies]]
        name = "web-demo"
        type = "http"
        localIP = "127.0.0.1"
        localPort = 8123
        customDomains = ["home.myhomelab.io"]
        """)
        self.assertEqual(frp_toml[0]["url"], "https://home.myhomelab.io")
        self.assertEqual(frp_toml[0]["upstream_port"], 8123)

        frp_ini = nav_discovery.parse_frp_conf("[vault]\ntype = https\nlocal_port = 8222\ncustom_domains = bw.myhomelab.io\n")
        self.assertEqual(frp_ini[0]["url"], "https://bw.myhomelab.io")
        self.assertEqual(frp_ini[0]["upstream_port"], 8222)

        cf_routes = nav_discovery.parse_cloudflared_conf("""
        ingress:
          - hostname: deck.myhomelab.io
            service: http://127.0.0.1:18090
          - service: http_status:404
        """)
        self.assertEqual(len(cf_routes), 1)
        self.assertEqual(cf_routes[0]["url"], "https://deck.myhomelab.io")
        self.assertEqual(cf_routes[0]["upstream_port"], 18090)

        # 4. Container WAN & host-network LAN matching
        all_routes = caddy_routes + nginx_routes + frp_toml
        c_port = MagicMock()
        c_port.name = "moviepilot"
        c_port.labels = {"com.docker.compose.project": "moviepilot", "com.docker.compose.service": "moviepilot"}
        c_port.attrs = {"Config": {"Env": [], "Labels": c_port.labels}, "HostConfig": {"NetworkMode": "bridge"}}
        self.assertEqual(
            nav_discovery.guess_container_wan_url(c_port, proxy_routes=all_routes, published_ports=[("0.0.0.0", 3000, 3000)]),
            "https://mp.myhomelab.io",
        )

        c_alias = MagicMock()
        c_alias.name = "stirling-pdf"
        c_alias.labels = {"com.docker.compose.project": "stirling-pdf", "com.docker.compose.service": "stirling-pdf"}
        c_alias.attrs = {"Config": {"Env": [], "Labels": c_alias.labels}, "HostConfig": {"NetworkMode": "bridge"}}
        self.assertEqual(nav_discovery.guess_container_wan_url(c_alias, proxy_routes=all_routes), "https://pdf.myhomelab.io")

        c_env = MagicMock()
        c_env.name = "vaultwarden"
        c_env.labels = {}
        c_env.attrs = {"Config": {"Env": ["DOMAIN=https://vault.myhomelab.io"], "Labels": {}}, "HostConfig": {"NetworkMode": "bridge"}}
        self.assertEqual(nav_discovery.guess_container_wan_url(c_env, proxy_routes=[]), "https://vault.myhomelab.io")

        c_traefik = MagicMock()
        c_traefik.name = "ntfy"
        c_traefik.labels = {"traefik.http.routers.ntfy.rule": "Host(`push.myhomelab.io`)"}
        c_traefik.attrs = {"Config": {"Env": [], "Labels": c_traefik.labels}, "HostConfig": {"NetworkMode": "bridge"}}
        self.assertEqual(nav_discovery.guess_container_wan_url(c_traefik, proxy_routes=[]), "https://push.myhomelab.io")

        c_host = MagicMock()
        c_host.name = "komari"
        c_host.labels = {}
        c_host.attrs = {
            "Config": {"ExposedPorts": {"25774/tcp": {}}, "Env": [], "Labels": {}},
            "HostConfig": {"NetworkMode": "host"},
        }
        self.assertEqual(nav_discovery.guess_host_network_lan_url(c_host, "192.168.1.10"), "http://192.168.1.10:25774")
        self.assertEqual(nav_discovery.guess_container_wan_url(c_host, proxy_routes=all_routes), "https://komari.myhomelab.io")

    def test_panel_inbox_notifications_and_dashboard_bell(self):
        import delivery

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        # Clean slate
        r_clr = self.client.post("/notifications/inbox/clear", data={"csrf": csrf, "all": "1"})
        self.assertEqual(r_clr.status_code, 200)

        # 1. Real system event automatically lands in built-in panel inbox (no external channel required)
        delivery.send(dm_app, "available", "发现新版镜像 demo:2.0")
        r_in = self.client.get("/notifications/inbox")
        self.assertEqual(r_in.status_code, 200)
        d_in = r_in.get_json()
        self.assertTrue(d_in["ok"])
        self.assertEqual(d_in["unread"], 1)
        self.assertEqual(d_in["items"][0]["event"], "available")
        self.assertEqual(d_in["items"][0]["link"], "/update-center")
        first_id = d_in["items"][0]["id"]

        # 2. Sending test notification via /notifications/panel adds to inbox
        r_test = self.client.post("/notifications/panel", data={"csrf": csrf, "action": "test"})
        self.assertEqual(r_test.status_code, 200)
        self.assertEqual(r_test.get_json()["unread"], 2)

        # 3. Mark single read, then mark all read, then clear read
        r_one = self.client.post("/notifications/inbox/read", data={"csrf": csrf, "id": str(first_id)})
        self.assertEqual(r_one.get_json()["unread"], 1)
        r_all = self.client.post("/notifications/inbox/read", data={"csrf": csrf})
        self.assertEqual(r_all.get_json()["unread"], 0)
        r_rm = self.client.post("/notifications/inbox/clear", data={"csrf": csrf})
        self.assertEqual(r_rm.status_code, 200)
        self.assertEqual(len(self.client.get("/notifications/inbox").get_json()["items"]), 0)

        # 4. Disabling built-in panel inbox pauses recording until re-enabled
        r_off = self.client.post("/notifications/panel", data={"csrf": csrf, "action": "save", "events": ["failure"]})
        self.assertEqual(r_off.status_code, 200)
        self.assertFalse(r_off.get_json()["config"]["enabled"])
        delivery.send(dm_app, "failure", "should not record while disabled")
        self.assertEqual(self.client.get("/notifications/inbox").get_json()["unread"], 0)
        r_on = self.client.post("/notifications/panel", data={"csrf": csrf, "action": "save", "enabled": "1", "events": ["failure"]})
        self.assertTrue(r_on.get_json()["config"]["enabled"])
        delivery.send(dm_app, "failure", "recorded after re-enable")
        self.assertEqual(self.client.get("/notifications/inbox").get_json()["unread"], 1)

        # 5. Templates expose dashboard card, bell toggles, sidebar inbox.js, and built-in channel separation
        root = Path(__file__).resolve().parents[1]
        self.assertIn('id="dash-inbox-card"', (root / "templates" / "_dashboard.html").read_text(encoding="utf-8"))
        self.assertIn("data-inbox-toggle", (root / "templates" / "docker.html").read_text(encoding="utf-8"))
        self.assertIn("data-inbox-toggle", (root / "templates" / "index.html").read_text(encoding="utf-8"))
        self.assertIn("inbox.js", (root / "templates" / "_sidebar.html").read_text(encoding="utf-8"))
        notif_html = (root / "templates" / "notifications.html").read_text(encoding="utf-8")
        self.assertIn("站内系统通知", notif_html)
        self.assertIn("外部第三方 HTTP 回调通道", notif_html)

    def test_2fa_qr_per_user_and_admin_subuser_management(self):
        import qrcode_svg

        # 1. Pure-Python offline QR code SVG generator produces valid SVG + Data URI
        sample_uri = system_admin.otpauth_uri("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", account="edcv593")
        svg = qrcode_svg.render_svg(sample_uri)
        self.assertTrue(svg.startswith("<svg ") and "</svg>" in svg)
        self.assertTrue(qrcode_svg.render_data_uri(sample_uri).startswith("data:image/svg+xml;base64,"))

        # 2. Create an RBAC admin subuser and log in as them
        system_admin.upsert_user(dm_app.data, "subadmin", "admin", "SubAdminPass123!", enabled=True)
        sub = dm_app.app.test_client()
        self.assertEqual(self._login(sub, "subadmin", "SubAdminPass123!").status_code, 303)
        sub_csrf = self._csrf(sub)

        # Sub-admin CAN access /account password form (no longer locked out)
        acct_html = sub.get("/account").get_data(as_text=True)
        self.assertIn("subadmin", acct_html)
        self.assertIn('name="current"', acct_html)

        # 3. Sub-admin enables their own per-user 2FA with QR SVG returned
        setup = sub.post("/system/api/2fa/setup", data={"csrf": sub_csrf}).get_json()
        self.assertTrue(setup["ok"])
        self.assertEqual(setup["account"], "subadmin")
        self.assertTrue(setup["qr_data_uri"].startswith("data:image/svg+xml;base64,"))
        code = system_admin.totp_code(setup["secret"])
        en = sub.post("/system/api/2fa/enable", data={"csrf": sub_csrf, "code": code}).get_json()
        self.assertTrue(en["ok"] and en["enabled"])

        # Sub-admin next login requires their OTP; built-in admin without 2FA can still log in without OTP
        sub2 = dm_app.app.test_client()
        self.assertEqual(self._login(sub2, "subadmin", "SubAdminPass123!").status_code, 401)
        g2 = sub2.get("/login")
        c2 = re.search(r'name="csrf" value="([^"]+)"', g2.get_data(as_text=True)).group(1)
        ok_login = sub2.post("/login", data={"csrf": c2, "username": "subadmin", "password": "SubAdminPass123!", "otp": code})
        self.assertEqual(ok_login.status_code, 303)

        # 4. Sub-admin can toggle built-in admin disabled/enabled (blocked only when no other admin exists)
        tog_off = sub.post("/system/api/users/admin/toggle", data={"csrf": sub_csrf, "enabled": "0"}).get_json()
        self.assertTrue(tog_off["ok"] and not tog_off["enabled"])
        adm_try = dm_app.app.test_client()
        self.assertEqual(self._login(adm_try, "admin", "test-only").status_code, 401)
        tog_on = sub.post("/system/api/users/admin/toggle", data={"csrf": sub_csrf, "enabled": "1"}).get_json()
        self.assertTrue(tog_on["ok"] and tog_on["enabled"])

        # 5. Sub-admin cannot delete or disable themselves
        self.assertEqual(sub.post("/system/api/users/subadmin/delete", data={"csrf": sub_csrf}).status_code, 400)
        self.assertEqual(sub.post("/system/api/users", data={"csrf": sub_csrf, "username": "subadmin", "role": "viewer", "enabled": "1"}).status_code, 400)

        # 6. Sub-admin can change their own password via /account and clean up 2FA
        r_pw = sub.post("/account", data={
            "csrf": sub_csrf, "current": "SubAdminPass123!", "new": "SubAdminNew999!", "confirm": "SubAdminNew999!",
        })
        self.assertEqual(r_pw.status_code, 303)
        self.assertIsNotNone(system_admin.authenticate_subuser(dm_app.data, "subadmin", "SubAdminNew999!"))

        # Clean up subadmin 2FA so subsequent tests stay clean
        system_admin.save_totp_state(dm_app.data, {"enabled": False, "secret": "", "pending_secret": "", "updated_at": 0}, username="subadmin")
        system_admin.delete_user(dm_app.data, "subadmin")

    def test_self_update_detects_cgroupv2_mountinfo_and_host_network_container(self):
        import self_update
        from unittest.mock import MagicMock

        # 1. Helper script compiles cleanly and handles network_mode: host without Hostname/PortBindings conflicts
        compile(self_update._HELPER_SCRIPT, "self_update_helper.py", "exec")
        self.assertIn('net_mode in ("host", "none")', self_update._HELPER_SCRIPT)
        self.assertIn('cfg.pop("Hostname", None)', self_update._HELPER_SCRIPT)

        # 2. Detect container via /proc/self/mountinfo on cgroup v2 + host network (hostname is host machine name)
        cid64 = "a" * 64
        host_me = MagicMock()
        host_me.id = cid64
        host_me.name = "lydeck"
        host_me.status = "running"
        host_me.labels = {"com.docker.compose.project": "lydeck"}
        host_me.attrs = {
            "Config": {"Image": "ghcr.io/edcv593/docker-manger:v2.2.0", "Hostname": "always-free-grab"},
            "HostConfig": {"NetworkMode": "host"},
            "Mounts": [{"Destination": "/var/run/docker.sock", "Type": "bind"}],
        }
        eng1 = MagicMock()
        eng1.containers.get.side_effect = lambda k: host_me if k == cid64 else (_ for _ in ()).throw(KeyError(k))
        with patch.object(self_update.socket, "gethostname", return_value="always-free-grab"), \
             patch.object(self_update, "_parse_self_mountinfo_ids", return_value=[cid64]), \
             patch.object(self_update, "_parse_self_cgroup_ids", return_value=[]):
            found = self_update.find_self_container(eng1)
            self.assertIs(found, host_me)

        # 3. Fallback detection when mountinfo/cgroup are empty (e.g. non-standard runtime) via docker.sock + image fingerprint
        eng2 = MagicMock()
        eng2.containers.get.side_effect = Exception("not found")
        eng2.containers.list.return_value = [host_me]
        with patch.object(self_update.socket, "gethostname", return_value="always-free-grab"), \
             patch.object(self_update, "_parse_self_mountinfo_ids", return_value=[]), \
             patch.object(self_update, "_parse_self_cgroup_ids", return_value=[]):
            found2 = self_update.find_self_container(eng2)
            self.assertIs(found2, host_me)

        # 4. Self-update modal footer close button uses data-su-close instead of icon-only .dm-su-close
        su_js = (Path(__file__).resolve().parents[1] / "static" / "self_update.js").read_text(encoding="utf-8")
        self.assertIn('class="ghost" data-su-close>关闭</button>', su_js)

    def test_nav_search_bar_wan_discovery_v2_and_su_button_contrast(self):
        import json
        import nav_discovery
        from unittest.mock import MagicMock

        # 1. Caddy wildcard + @matcher host + handle block
        wc_routes = nav_discovery.parse_caddyfile("""
        *.myhomelab.io {
            @mp host mp.myhomelab.io
            handle @mp {
                reverse_proxy 127.0.0.1:3000
            }
            @pdf host stirlingpdf.myhomelab.io
            handle @pdf {
                reverse_proxy 172.22.0.9:8080
            }
        }
        """)
        self.assertEqual(len(wc_routes), 2)
        self.assertEqual(wc_routes[0]["url"], "https://mp.myhomelab.io")
        self.assertEqual(wc_routes[0]["upstream_port"], 3000)

        # 2. Caddy v2 autosave.json parsing
        cj = nav_discovery.parse_caddy_json(json.dumps({
            "apps": {"http": {"servers": {"srv0": {"routes": [{
                "match": [{"host": ["ntfy.myhomelab.io"]}],
                "handle": [{"handler": "subroute", "routes": [{
                    "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "ntfy:80"}]}]
                }]}],
            }]}}}}
        }))
        self.assertEqual(len(cj), 1)
        self.assertEqual(cj[0]["url"], "https://ntfy.myhomelab.io")
        self.assertEqual(cj[0]["upstream_host"], "ntfy")

        # 3. Nginx upstream block resolution
        ng = nav_discovery.parse_nginx_conf("""
        upstream komari_pool {
            server 127.0.0.1:25774;
        }
        server {
            listen 443 ssl;
            server_name status.myhomelab.io;
            location / {
                proxy_pass http://komari_pool;
            }
        }
        """)
        self.assertEqual(len(ng), 1)
        self.assertEqual(ng[0]["upstream_port"], 25774)

        # 4. Container bridge IP match, subdomain match, and safe env suffix scan
        c_ip = MagicMock()
        c_ip.name = "pdf-worker"
        c_ip.labels = {}
        c_ip.attrs = {
            "Config": {"ExposedPorts": {"8080/tcp": {}}, "Env": ["HTTP_PROXY=https://proxy.myhomelab.io"], "Labels": {}},
            "HostConfig": {"NetworkMode": "bridge"},
            "NetworkSettings": {"Networks": {"appnet": {"IPAddress": "172.22.0.9"}}},
        }
        self.assertEqual(nav_discovery.guess_container_wan_url(c_ip, proxy_routes=wc_routes), "https://stirlingpdf.myhomelab.io")

        c_sub = MagicMock()
        c_sub.name = "stirling-pdf"
        c_sub.labels = {"com.docker.compose.project": "stirling-pdf"}
        c_sub.attrs = {"Config": {"Env": [], "Labels": c_sub.labels}, "HostConfig": {"NetworkMode": "bridge"}, "NetworkSettings": {}}
        self.assertEqual(nav_discovery.guess_container_wan_url(c_sub, proxy_routes=wc_routes), "https://stirlingpdf.myhomelab.io")

        c_env = MagicMock()
        c_env.name = "komari"
        c_env.labels = {}
        c_env.attrs = {"Config": {"Env": ["HTTP_PROXY=https://proxy.myhomelab.io", "KOMARI_PUBLIC_URL=https://km.myhomelab.io"], "Labels": {}}, "HostConfig": {}}
        self.assertEqual(nav_discovery.guess_container_wan_url(c_env, proxy_routes=[]), "https://km.myhomelab.io")

        # 5. /nav/discovery API saves custom proxy_paths and rejects traversal
        self._login(self.client)
        csrf = self._csrf(self.client)
        self.assertEqual(self.client.post("/nav/discovery", data={"csrf": csrf, "proxy_paths": "/etc/../secret"}).status_code, 400)
        with patch("app.docker.from_env") as mock_d:
            mock_d.return_value.containers.list.return_value = []
            r_save = self.client.post("/nav/discovery", data={"csrf": csrf, "proxy_paths": "/etc/caddy/Caddyfile\n/host-nginx/conf.d"})
            self.assertEqual(r_save.status_code, 200)
            self.assertEqual(r_save.get_json()["proxy_paths"], ["/etc/caddy/Caddyfile", "/host-nginx/conf.d"])
            # Reset custom paths after test
            self.client.post("/nav/discovery", data={"csrf": csrf, "proxy_paths": ""})

        # 6. UI assertions: search bar + self-update primary button white text lock
        root = Path(__file__).resolve().parents[1]
        idx_html = (root / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="nav-web-search"', idx_html)
        self.assertIn('id="nav-engine-dialog"', idx_html)
        self.assertIn('id="nav-proxy-paths"', idx_html)
        polish_css = (root / "static" / "console-polish.css").read_text(encoding="utf-8")
        self.assertIn("#dm-self-update-card .dm-su-btn.primary span", polish_css)
        self.assertIn("color: #ffffff !important;", polish_css)

    def test_multi_node_zero_endpoint_one_line_auto_register(self):
        import multi_host
        from unittest.mock import MagicMock

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. Create remote node with ONLY name (empty endpoint!)
        r = self.client.post("/nodes/api", data={
            "csrf": csrf, "name": "大阪自动注册", "endpoint": "", "insecure_tls": "1",
        })
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        nid = d["node"]["id"]
        tok = d["generated_token"]
        self.assertEqual(d["node"]["endpoint"], "")
        self.assertEqual(d["node"]["status"], "pending")
        self.assertIn("curl -fsSL", d["deploy_kit"]["one_line_cmd"])
        reg_url = d["deploy_kit"]["register_url"]
        reg_path = "/" + reg_url.split("/", 3)[-1]
        inst_url = d["deploy_kit"]["install_url"]
        inst_path = "/" + inst_url.split("/", 3)[-1]

        # 2. Probing before registration reports clean pending status
        ok_pre, pre_res = multi_host.probe_node(dm_app.data, nid)
        self.assertFalse(ok_pre)
        self.assertEqual(pre_res["status"], "pending")

        # 3. Anonymous installer script embeds auto-register callback
        anon = dm_app.app.test_client()
        sh = anon.get(inst_path).get_data(as_text=True)
        self.assertIn("/nodes/agent/register?t=", sh)
        self.assertIn("lydeck-agent.service", sh)

        # 4. Auto-register callback rejects wrong token (401), accepts valid signed+bearer token
        bad = anon.post(reg_path, json={"endpoint": "https://161.33.15.27:18443"}, headers={"Authorization": "Bearer wrong"})
        self.assertEqual(bad.status_code, 401)

        fake_ok = MagicMock(status_code=200, content=b'{"containers_total":5,"containers_running":5,"arch":"aarch64","agent_version":"1.4"}')
        fake_ok.json.return_value = {"containers_total": 5, "containers_running": 5, "arch": "aarch64", "agent_version": "1.4"}
        with patch.object(multi_host.requests, "get", return_value=fake_ok):
            good = anon.post(
                reg_path,
                json={"endpoint": "https://161.33.15.27:18443", "arch": "aarch64", "agent_version": "1.4"},
                headers={"Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(good.status_code, 200)
            gd = good.get_json()
            self.assertTrue(gd["ok"] and gd["probed"])
            self.assertEqual(gd["node"]["endpoint"], "https://161.33.15.27:18443")

        # 5. UI no longer requires endpoint field
        nodes_html = (Path(__file__).resolve().parents[1] / "templates" / "nodes.html").read_text(encoding="utf-8")
        self.assertNotIn('name="endpoint" required', nodes_html)
        self.assertIn("生成一键安装命令", nodes_html)

        # Clean up created node
        multi_host.delete_node(dm_app.data, nid)

    def test_rich_notification_templates_and_ntfy_icon_dedup(self):
        import delivery
        from unittest.mock import MagicMock

        # 1. Contextual headlines across modules
        t_img = delivery.format_message(
            "available",
            "docker.stirlingpdf.com/stirlingtools/stirling-pdf:latest 有新版本，请查看是否需要更新",
        )
        self.assertTrue(t_img.startswith("🐳 镜像更新 docker.stirlingpdf.com/stirlingtools/stirling-pdf:latest\n"))

        t_clean = delivery.format_message("cleanup", "后台空间清理已完成（处理 12 / 12 项），共释放磁盘空间 486.20 MiB")
        self.assertTrue(t_clean.startswith("🧹 空间清理 已释放 486.20 MiB\n"))

        t_cpu = delivery.format_message("cpu", "主机 CPU 使用率持续高于阈值 90%（当前 94.2%），请关注高负载容器")
        self.assertTrue(t_cpu.startswith("🔥 CPU 告警 当前 94.2%\n"))

        t_done = delivery.format_message("complete", "项目 moviepilot 已完成更新（#28 · 耗时 32 秒）")
        self.assertTrue(t_done.startswith("✅ 更新完成 moviepilot\n"))

        t_c = delivery.format_message("container", "vaultwarden 健康检查失败，请前往「容器实例」查看实时日志")
        self.assertTrue(t_c.startswith("🚨 容器异常 vaultwarden\n"))

        # 2. ntfy auto-tags strips duplicate leading emoji from title for crisp single-icon rendering
        fake_resp = MagicMock(status_code=200, content=b'{"id":"n1","event":"message","topic":"lydeck-test"}')
        fake_resp.json.return_value = {"id": "n1", "event": "message", "topic": "lydeck-test"}
        ntfy_cfg = {"server": "https://ntfy.sh", "topic": "lydeck-test", "priority": "auto", "tags": ""}
        with patch("delivery.requests.post", return_value=fake_resp) as m_post:
            self.assertTrue(delivery.emit(dm_app, "ntfy", "https://ntfy.sh/lydeck-test", t_img, config=ntfy_cfg, event="available"))
            sent_json = m_post.call_args.kwargs["json"]
            self.assertEqual(sent_json["tags"], ["whale"])
            self.assertEqual(sent_json["title"], "镜像更新 docker.stirlingpdf.com/stirlingtools/stirling-pdf:latest")

        # 3. Legacy custom template placeholders continue to work
        legacy = delivery.format_message("backup", "项目 demo 备份失败", policy={"template": "[{title}] {message}"})
        self.assertEqual(legacy, "[备份异常] 项目 demo 备份失败")

    def test_ai_triage_github_issue_and_autofix_agent_safety(self):
        import importlib.util
        import yaml
        import ai_assistant
        from unittest.mock import MagicMock

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. Triage redacts sensitive tokens & returns structured draft + manual URL
        r_tr = self.client.post("/ai/api/triage", data={
            "csrf": csrf,
            "page": "导航页",
            "symptom": "点击刷新失败 Authorization: Bearer sk-super-secret-token-99999",
            "include_context": "1",
        })
        self.assertEqual(r_tr.status_code, 200)
        d_tr = r_tr.get_json()
        self.assertTrue(d_tr["ok"])
        self.assertNotIn("sk-super-secret-token-99999", d_tr["body"])
        self.assertTrue(d_tr["manual_issue_url"].startswith("https://github.com/"))

        # 2. GitHub config validates repo & stores token write-only
        self.assertEqual(self.client.post("/ai/api/github/config", data={"csrf": csrf, "repo": "bad repo!!"}).status_code, 400)
        r_cfg = self.client.post("/ai/api/github/config", data={
            "csrf": csrf, "repo": "edcv593/docker-manger", "token": "ghp_testSecretToken123456789", "auto_fix_default": "1",
        })
        self.assertEqual(r_cfg.status_code, 200)
        d_cfg = r_cfg.get_json()
        self.assertTrue(d_cfg["has_token"])
        self.assertNotIn("testSecretToken123456789", d_cfg["token_masked"])

        # 3. Submit GitHub issue via API adds auto-fix label & tracks issue locally
        fake_gh = MagicMock(status_code=201)
        fake_gh.json.return_value = {
            "number": 42,
            "title": "[Bug] 测试自动修复闭环",
            "html_url": "https://github.com/edcv593/docker-manger/issues/42",
            "state": "open",
        }
        with patch.object(ai_assistant.requests, "post", return_value=fake_gh) as m_post:
            r_sub = self.client.post("/ai/api/github/issue", data={
                "csrf": csrf, "title": "[Bug] 测试自动修复闭环", "body": "详细诊断内容", "auto_fix": "1",
            })
            self.assertEqual(r_sub.status_code, 200)
            d_sub = r_sub.get_json()
            self.assertEqual(d_sub["mode"], "api")
            self.assertEqual(d_sub["issue"]["number"], 42)
            self.assertIn("auto-fix", m_post.call_args.kwargs["json"]["labels"])

        r_list = self.client.get("/ai/api/github/issues").get_json()
        self.assertTrue(any(x["number"] == 42 for x in r_list["issues"]))

        # Clear token after test
        self.client.post("/ai/api/github/config", data={"csrf": csrf, "repo": "edcv593/docker-manger", "clear_token": "1"})

        # 4. Auto-Fix Agent script enforces path safety & workflow YAMLs are valid
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("ai_autofix_agent", root / "scripts" / "ai_autofix_agent.py")
        agent_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(agent_mod)
        self.assertFalse(agent_mod._is_safe_edit_path(".github/workflows/image.yml")[0])
        self.assertFalse(agent_mod._is_safe_edit_path("../outside.py")[0])
        self.assertFalse(agent_mod._is_safe_edit_path("Dockerfile")[0])
        self.assertFalse(agent_mod._is_safe_edit_path("scripts/ai_autofix_agent.py")[0])
        self.assertTrue(agent_mod._is_safe_edit_path("backend/app.py")[0])

        for wf in (".github/workflows/ai-issue-autofix.yml", ".github/workflows/auto-release-on-autofix.yml"):
            parsed = yaml.safe_load((root / wf).read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)
            self.assertIn("jobs", parsed)

    def test_nav_discovery_caddy_admin_api_multi_upstream_and_ipv6_loopback(self):
        import io
        import json
        import nav_discovery
        from unittest.mock import MagicMock

        # 1. Multi reverse_proxy in one Caddyfile site (e.g., MoviePilot /api -> 3001 and / -> 3000) + :443 normalization
        mp_caddy = nav_discovery.parse_caddyfile("""
        mp.myhomelab.io:443 {
            handle /api/* {
                reverse_proxy [::1]:3001
            }
            handle {
                reverse_proxy [::1]:3000
            }
        }
        """)
        ports_found = {r["upstream_port"] for r in mp_caddy}
        self.assertEqual(ports_found, {3000, 3001})
        self.assertEqual(mp_caddy[0]["url"], "https://mp.myhomelab.io")

        c_mp = MagicMock()
        c_mp.name = "moviepilot"
        c_mp.labels = {}
        c_mp.attrs = {"Config": {"Env": [], "Labels": {}}, "HostConfig": {"NetworkMode": "bridge"}, "NetworkSettings": {}}
        self.assertEqual(
            nav_discovery.guess_container_wan_url(c_mp, proxy_routes=mp_caddy, published_ports=[("127.0.0.1", 3000, 3000)]),
            "https://mp.myhomelab.io",
        )

        # 2. Multi proxy_pass in one Nginx server block
        mp_ng = nav_discovery.parse_nginx_conf("""
        server {
            listen 443 ssl;
            server_name mp2.myhomelab.io;
            location /api { proxy_pass http://127.0.0.1:3001; }
            location / { proxy_pass http://127.0.0.1:3000; }
        }
        """)
        self.assertEqual({r["upstream_port"] for r in mp_ng}, {3000, 3001})

        # 3. Caddy Admin API (127.0.0.1:2019/config/) passive discovery without host mounts
        fake_json = json.dumps({
            "apps": {"http": {"servers": {"srv0": {"routes": [{
                "match": [{"host": ["mp-live.myhomelab.io"]}],
                "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:3000"}]}],
            }]}}}}
        }).encode("utf-8")

        class _FakeResp(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with patch.object(nav_discovery.urllib.request, "urlopen", return_value=_FakeResp(fake_json)):
            api_routes, src = nav_discovery._fetch_caddy_admin_api_routes()
            self.assertEqual(len(api_routes), 1)
            self.assertEqual(api_routes[0]["url"], "https://mp-live.myhomelab.io")
            self.assertIn("caddy-api:", src)

    def test_deploy_kit_https_origin_and_offline_systemd_installer(self):
        import base64
        import re

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. X-Forwarded-Proto / X-Forwarded-Host behind Caddy/Nginx generates https:// install & callback URLs
        r1 = self.client.post(
            "/nodes/api",
            data={"csrf": csrf, "name": "osaka-proxy", "endpoint": "", "insecure_tls": "1"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "docker.625426.xyz"},
        )
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()
        self.assertIn("deploy_kit", d1)
        kit1 = d1["deploy_kit"]
        self.assertTrue(kit1["install_url"].startswith("https://docker.625426.xyz/nodes/agent/install?t="))
        self.assertTrue(kit1["register_url"].startswith("https://docker.625426.xyz/nodes/agent/register?t="))
        self.assertIn("https://docker.625426.xyz/nodes/agent/install?t=", kit1["one_line_cmd"])

        # 2. Browser Origin header fallback when reverse proxy does not forward X-Forwarded-Proto
        node_id = d1["node"]["id"]
        r2 = self.client.get(
            f"/nodes/api/{node_id}/deploy-kit",
            headers={"Origin": "https://panel.example.com"},
        )
        self.assertEqual(r2.status_code, 200)
        kit2 = r2.get_json()
        self.assertTrue(kit2["install_url"].startswith("https://panel.example.com/nodes/agent/install?t="))

        # 3. 100% offline self-contained systemd installer decodes cleanly and avoids panel 401
        offline_cmd = kit1["offline_systemd_cmd"]
        m = re.search(r"echo '([A-Za-z0-9+/=]+)' \| base64 -d \| sudo bash", offline_cmd)
        self.assertIsNotNone(m)
        decoded = base64.b64decode(m.group(1)).decode("utf-8")
        self.assertIn("lydeck-agent.service", decoded)
        self.assertIn("DM_AGENT_SELF_SIGNED=1", decoded)
        self.assertIn("https://docker.625426.xyz/nodes/agent/register?t=", decoded)

        # 4. UI exposes offline systemd tab in both wizard and existing-node modal
        nodes_tpl = (Path(__file__).resolve().parents[1] / "templates" / "nodes.html").read_text(encoding="utf-8")
        self.assertIn('data-cmd-mode="offline"', nodes_tpl)
        self.assertIn('data-dk="offline"', nodes_tpl)

    def test_nav_custom_bookmarks_portal_crud_import_and_safety(self):
        import json

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. Reject unsafe javascript: protocol
        r_bad = self.client.post("/nav/bookmarks", data={
            "csrf": csrf, "title": "XSS", "url": "javascript:alert(1)"
        })
        self.assertEqual(r_bad.status_code, 400)

        # 2. Create custom bookmark with auto-scheme + dual LAN/WAN URL
        r_add = self.client.post("/nav/bookmarks", data={
            "csrf": csrf,
            "title": "家庭路由器",
            "url": "router.example.com",
            "lan_url": "192.168.1.1",
            "group_name": "网络设备",
            "icon": "📡",
            "description": "主路由管理后台",
            "favorite": "1",
        })
        self.assertEqual(r_add.status_code, 200)
        d_add = r_add.get_json()
        self.assertTrue(d_add["ok"])
        bm = d_add["bookmark"]
        self.assertEqual(bm["url"], "https://router.example.com")
        self.assertEqual(bm["lan_url"], "http://192.168.1.1")
        self.assertTrue(bm["favorite"])
        bid = bm["id"]

        # 3. Toggle favorite & edit bookmark
        r_fav = self.client.post(f"/nav/bookmarks/{bid}/favorite", data={"csrf": csrf})
        self.assertEqual(r_fav.status_code, 200)
        self.assertFalse(r_fav.get_json()["favorite"])

        r_edit = self.client.post("/nav/bookmarks", data={
            "csrf": csrf, "id": str(bid), "title": "OpenWrt 主路由", "url": "https://router.example.com", "group_name": "网络设备",
        })
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.get_json()["bookmark"]["title"], "OpenWrt 主路由")

        # 4. Batch JSON import skips duplicates and unsafe links
        payload = json.dumps([
            {"title": "OpenWrt 主路由", "url": "https://router.example.com", "group_name": "网络设备"},
            {"title": "Cloudflare", "url": "https://dash.cloudflare.com", "group_name": "云与运维", "icon": "☁️"},
            {"title": "Bad", "url": "javascript:void(0)"},
        ])
        r_imp = self.client.post("/nav/bookmarks/import", data={"csrf": csrf, "payload": payload})
        self.assertEqual(r_imp.status_code, 200)
        d_imp = r_imp.get_json()
        self.assertEqual(d_imp["added"], 1)
        self.assertEqual(d_imp["skipped"], 2)

        # 5. Delete bookmark & check navigation page SSR elements
        r_del = self.client.post(f"/nav/bookmarks/{bid}/delete", data={"csrf": csrf})
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(len(r_del.get_json()["bookmarks"]), 1)

        idx_tpl = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="nav-live-clock"', idx_tpl)
        self.assertIn('id="nav-bookmarks-section"', idx_tpl)
        self.assertIn('id="nav-bookmark-dialog"', idx_tpl)
        self.assertIn('data-scope="bookmarks"', idx_tpl)

        # 6. Transient self-update helper and pre-upgrade containers are hidden from navigation page
        from unittest.mock import MagicMock
        c_live = MagicMock()
        c_live.id = "111111111111"
        c_live.short_id = "111111111111"
        c_live.name = "lydeck"
        c_live.status = "running"
        c_live.labels = {"com.docker.compose.project": "lydeck", "com.docker.compose.service": "center"}
        c_live.attrs = {"Config": {"Image": "ghcr.io/edcv593/docker-manger:v2.7.1"}, "NetworkSettings": {"Ports": {}}, "State": {}}

        c_helper = MagicMock()
        c_helper.id = "222222222222"
        c_helper.short_id = "222222222222"
        c_helper.name = "lydeck-self-updater-92664"
        c_helper.status = "running"
        c_helper.labels = {}
        c_helper.attrs = {"Config": {"Image": "ghcr.io/edcv593/docker-manger:v2.7.1"}, "NetworkSettings": {"Ports": {}}, "State": {}}

        c_backup = MagicMock()
        c_backup.id = "333333333333"
        c_backup.short_id = "333333333333"
        c_backup.name = "lydeck-pre-upgrade-1797592664"
        c_backup.status = "exited"
        c_backup.labels = {"com.docker.compose.project": "lydeck", "com.docker.compose.service": "center"}
        c_backup.attrs = {"Config": {"Image": "ghcr.io/edcv593/docker-manger:v2.7.0"}, "NetworkSettings": {"Ports": {}}, "State": {}}

        with patch("app.docker.from_env") as mock_docker:
            mock_docker.return_value.containers.list.return_value = [c_live, c_helper, c_backup]
            home_resp = self.client.get("/")
            self.assertEqual(home_resp.status_code, 200)
            html = home_resp.get_data(as_text=True)
            self.assertNotIn("lydeck-self-updater-92664", html)
            self.assertNotIn("lydeck-pre-upgrade-1797592664", html)
            self.assertNotIn("部分运行", html)

    def test_adopted_container_update_notification_name_and_utf8_webhook(self):
        import hashlib
        import hmac
        import delivery
        import update_center as hub
        from unittest.mock import MagicMock

        # 1. Adopted container resolves internal adopt-* project ID to real container name
        with dm_app.status_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO adopted(project, cid, name, ref) VALUES(?,?,?,?)",
                ("adopt-47d079b35bad3b169d48", "cid-mp-1", "moviepilot", "jxxghp/moviepilot-v3:latest"),
            )
            kind, display = hub._display_target(conn, "adopt-47d079b35bad3b169d48")
            self.assertEqual((kind, display), ("容器", "moviepilot"))
            self.assertEqual(hub._display_target(conn, "my-stack"), ("项目", "my-stack"))

        rendered = delivery.format_message("complete", "容器 moviepilot 已完成更新（#7 · 耗时 18 秒）")
        self.assertTrue(rendered.startswith("✅ 更新完成 moviepilot\n"))
        self.assertNotIn("adopt-", rendered)

        # 2. Webhook sends raw UTF-8 JSON (ensure_ascii=False, no \uXXXX) and signs exact wire bytes
        fake_resp = MagicMock(status_code=200, content=b"ok")
        wh_cfg = {"url": "https://hooks.example.com/notify", "secret": "wh-secret-utf8"}
        with patch("delivery.requests.post", return_value=fake_resp) as m_post:
            ok = delivery.emit(dm_app, "webhook", wh_cfg["url"], rendered, config=wh_cfg, event="complete")
            self.assertTrue(ok)
            sent_data = m_post.call_args.kwargs["data"]
            sent_headers = m_post.call_args.kwargs["headers"]
            self.assertIsInstance(sent_data, bytes)
            decoded = sent_data.decode("utf-8")
            self.assertIn("✅ 更新完成 moviepilot", decoded)
            self.assertNotIn("\\u66f4", decoded)
            self.assertEqual(sent_headers["Content-Type"], "application/json; charset=utf-8")
            expected_sig = "sha256=" + hmac.new(b"wh-secret-utf8", sent_data, hashlib.sha256).hexdigest()
            self.assertEqual(sent_headers["X-DM-Signature-256"], expected_sig)

    def test_cloud_relay_and_network_acceleration(self):
        import base64
        import importlib.util
        import tempfile
        import net_accel
        import registries
        import updates
        from unittest.mock import MagicMock

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. Save Cloud Relay + scoped mirrors via /system/api/settings and verify key redaction
        r_save = self.client.post("/system/api/settings", data={
            "csrf": csrf,
            "http_proxy": "http://192.168.1.2:7890",
            "https_proxy": "http://192.168.1.2:7890",
            "registry_mirrors": "https://docker.m.daocloud.io\nghcr.io=https://ghcr.mirror.example.com",
            "cloud_relay_enabled": "1",
            "cloud_relay_url": "https://relay.625426.xyz",
            "cloud_relay_key": "LYD-PRO-1111-2222-3333",
            "cloud_relay_scopes": "inspect,store,pull",
        })
        self.assertEqual(r_save.status_code, 200)
        sd = r_save.get_json()["settings"]
        self.assertTrue(sd["cloud_relay_enabled"])
        self.assertEqual(sd["cloud_relay_key"], "")
        self.assertTrue(sd["cloud_relay_key_configured"])
        self.assertIn("LYD-", sd["cloud_relay_key_mask"])

        # Export must also redact license key
        r_exp = self.client.get("/system/api/export")
        self.assertEqual(r_exp.status_code, 200)
        self.assertNotIn("LYD-PRO-1111-2222-3333", r_exp.get_data(as_text=True))

        # 2. Verify pull candidate rewriting for docker.io and ghcr.io
        cands_hub = net_accel.pull_candidates("iyuucn/iyuuplus-dev:latest")
        self.assertEqual(cands_hub[0][0], "relay.625426.xyz/docker.io/iyuucn/iyuuplus-dev:latest")
        self.assertEqual(cands_hub[0][1]["password"], "LYD-PRO-1111-2222-3333")
        self.assertEqual(cands_hub[1][0], "docker.m.daocloud.io/iyuucn/iyuuplus-dev:latest")

        cands_ghcr = net_accel.pull_candidates("ghcr.io/edcv593/docker-manger:v2.8.0")
        self.assertEqual(cands_ghcr[0][0], "relay.625426.xyz/ghcr.io/edcv593/docker-manger:v2.8.0")
        self.assertEqual(cands_ghcr[1][0], "ghcr.mirror.example.com/edcv593/docker-manger:v2.8.0")

        # 3. Verify updates.cli_config_digest & registries.registry_tags route through Cloud Relay
        fake_digest = "sha256:" + "a" * 64
        with patch("net_accel.relay_inspect", return_value={"ok": True, "config_digest": fake_digest, "tags": ["v2.7.2", "v2.8.0"]}):
            self.assertEqual(updates.cli_config_digest("ghcr.io/edcv593/docker-manger:latest", {"Os": "linux", "Architecture": "amd64"}), fake_digest)
            self.assertEqual(registries.registry_tags("ghcr.io", "edcv593/docker-manger"), ["v2.7.2", "v2.8.0"])

        # Reset relay settings so other tests remain clean
        self.client.post("/system/api/settings", data={
            "csrf": csrf, "http_proxy": "", "https_proxy": "", "registry_mirrors": "",
            "cloud_relay_enabled": "0", "clear_cloud_relay_key": "1",
        })

        root = Path(__file__).resolve().parents[1]
        # 5. Cloud Relay session bypasses container proxy env (trust_env=False) so socks5/ALL_PROXY cannot cause InvalidSchema
        sess = net_accel._relay_session()
        try:
            self.assertFalse(sess.trust_env)
        finally:
            sess.close()

        # 6. UI contains Pro Cloud Relay & Update Center quick link
        reg_tpl = (root / "templates" / "registries.html").read_text(encoding="utf-8")
        self.assertIn('id="form-cloud-relay"', reg_tpl)
        self.assertIn('id="btn-probe-net"', reg_tpl)
        upd_tpl = (root / "templates" / "updates.html").read_text(encoding="utf-8")
        self.assertIn("/registries#network", upd_tpl)

    def test_rebind_adopted_by_confirmed_old_id(self):
        from unittest.mock import MagicMock
        from docker.errors import NotFound
        self._login(self.client)
        csrf = self._csrf(self.client)
        old, new = "a"*64, "b"*64
        c = MagicMock()
        c.id, c.name, c.status, c.labels = new, "mdc", "running", {}
        c.attrs = {"State":{}, "Config":{"Image":"mdcng/mdc:latest"}, "HostConfig":{}, "NetworkSettings":{"Networks":{}}}
        with dm_app.status_db() as db:
            db.execute("INSERT INTO adopted(project,cid,name,ref,pin) VALUES(?,?,?,?,?)",
                       ("adopt-original",old,"mdc","old","old-point"))
        with patch("app.docker.from_env") as docker, patch("update_center.threading.Thread") as th:
            def submit(replace_id):
                result = self.client.post("/update-center/adopt-queue",data=dict(csrf=csrf,id=new,name="mdc",replace_id=replace_id))
                self.assertEqual(result.status_code,202)
                th.call_args.kwargs["target"]()
                return self.client.get("/update-center/history").json["jobs"][0]
            docker.return_value.containers.get.return_value=c
            self.assertTrue(submit("")["retry"]["adopt"])
            self.assertIn("仍存在",submit(old)["message"])
            def get(key):
                if key==old:
                    raise NotFound("gone")
                return c
            docker.return_value.containers.get.side_effect=get
            self.assertEqual(submit("f"*64)["status"],"失败")
            self.assertEqual(submit(old)["status"],"成功")
            self.assertIn("跳过",submit("")["message"])
            with dm_app.status_db() as db:
                self.assertEqual(tuple(db.execute("SELECT project,cid,pin FROM adopted WHERE name='mdc'").fetchone()),
                                 ("adopt-original",new,None))

    def test_runtime_equivalence_and_real_differences(self):
        import copy
        import takeover
        ports = {key:[{"HostIp":ip,"HostPort":port} for ip in ("0.0.0.0","::")]
                 for key,port in (("6060/tcp","23468"),("6086/tcp","23586"))}
        a = {"Image":"img","HostConfig":{"NetworkMode":"bridge","RestartPolicy":{"Name":"always"}},
             "NetworkSettings":{"Ports":ports,"Networks":{"bridge":{}}},
             "Mounts":[{"Type":"bind","Source":"/private","Destination":"/config","RW":True}]}
        b=copy.deepcopy(a)
        b["HostConfig"]["NetworkMode"]="default"
        values=b["NetworkSettings"]["Ports"]["6060/tcp"]
        values[1]["HostIp"]="0:0:0:0:0:0:0:0"
        values.append(values[0])
        takeover.verify_runtime(a,b,"img")
        values.pop(1)
        b["Mounts"][0]["RW"]=False
        with self.assertRaisesRegex(takeover.ConfigMismatch,"挂载.*端口映射"):
            takeover.verify_runtime(a,b,"img")

    def test_queue_adoption_independent_results(self):
        from unittest.mock import MagicMock
        import update_center as hub
        self._login(self.client)
        csrf = self._csrf(self.client)
        ids = [x*64 for x in "abcdef"]
        names = ["decotv", "privileged", "paused", "locked", "renamed", "cancel-me"]
        def lookup(cid):
            i = ids.index(cid)
            c = MagicMock()
            c.id, c.name, c.status, c.labels = cid, names[i] if i != 4 else "other", "running", {}
            c.attrs = {"State":{"Paused":i==2}, "Config":{"Image":"example/app:latest"},
                       "HostConfig":{"Privileged":i==1},"NetworkSettings":{"Networks":{}}}
            return c
        def enqueue(keys, labels):
            return self.client.post("/update-center/adopt-queue",data=dict(csrf=csrf,id=keys,name=labels))
        self.assertEqual(enqueue(["bad"],["bad"]).status_code,400)
        self.assertEqual(enqueue(ids*17,names*17).status_code,400)
        with patch("update_center.threading.Thread") as th, patch("app.docker.from_env") as docker, \
             patch("update_center.update_policy.load_policy", return_value={"locked_containers":{"locked":True}}):
            docker.return_value.containers.get.side_effect=lookup
            first = enqueue(ids+[ids[0]],names+[names[0]])
            self.assertEqual(first.status_code,202)
            self.assertEqual(first.json["queued"],6)
            self.assertEqual(first.json["skipped"],1)
            self.assertEqual(enqueue(ids,names).status_code,409)
            docker.assert_not_called()
            self.client.post("/update-center/cancel",data=dict(csrf=csrf,id=first.json["jobs"][ids[-1]]))
            th.call_args.kwargs["target"]()
            self.assertFalse(hub.busy.locked())
            history=self.client.get("/update-center/history").json
            results={j["changes"]:j["status"] for j in history["jobs"]}
            self.assertEqual(results,dict(zip(names,["成功","失败","失败","失败","失败","已取消"])))
            self.assertEqual(history["adopted"],{ids[0]:"adopt-"+ids[0][:20]})
            self.assertEqual(docker.return_value.containers.get.call_count,5)

    def test_background_update_queue_append_and_nonblocking_adopt(self):
        import threading
        import update_center as hub
        from hashlib import sha256
        from unittest.mock import MagicMock

        self._login(self.client)
        csrf = self._csrf(self.client)

        # 1. Adopt must NOT deadlock even when global app.operations lock is held by an active image pull
        c_ext = MagicMock()
        c_ext.id = "deadbeef1234567890abcdef1234567890abcdef1234567890abcdef12345678"
        c_ext.name = "gameservermanager"
        c_ext.status = "running"
        c_ext.labels = {}
        c_ext.attrs = {
            "State": {"Paused": False},
            "Config": {"Image": "xiaozhu674/gameservermanager:latest", "Env": []},
            "HostConfig": {"Privileged": False, "NetworkMode": "bridge", "RestartPolicy": {"Name": "unless-stopped"}},
            "NetworkSettings": {"Networks": {"bridge": {}}, "Ports": {}},
            "Mounts": [],
        }
        with dm_app.operations:
            with patch("app.docker.from_env") as mock_docker:
                mock_docker.return_value.containers.get.return_value = c_ext
                r_adopt = self.client.post("/update-center/adopt", data={"csrf": csrf, "id": c_ext.id})
                self.assertEqual(r_adopt.status_code, 200)
                self.assertEqual(r_adopt.get_json()["project"], "adopt-" + c_ext.id[:20])

        # 2. Submit appends to live background queue (returns 202 appended=True) while worker is busy, and blocks exact duplicate
        spec_a = "services:\n  app:\n    image: nginx:1.25\n"
        spec_b = "services:\n  app:\n    image: redis:7.0\n"
        with dm_app.status_db() as conn:
            conn.execute("INSERT OR REPLACE INTO managed(project,port,spec) VALUES(?,?,?)", ("proj-q-a", 18801, spec_a))
            conn.execute("INSERT OR REPLACE INTO managed(project,port,spec) VALUES(?,?,?)", ("proj-q-b", 18802, spec_b))
        ser = dm_app.preview_serializer()
        plan_a = ser.dumps({"project": "proj-q-a", "csrf": csrf, "base": sha256(spec_a.encode()).hexdigest(), "tags": {"app": "1.26"}, "digests": {"app": "sha256:" + "1" * 64}})
        plan_b = ser.dumps({"project": "proj-q-b", "csrf": csrf, "base": sha256(spec_b.encode()).hexdigest(), "tags": {"app": "7.2"}, "digests": {"app": "sha256:" + "2" * 64}})

        ran_projects = []
        with patch("update_center.threading.Thread") as mock_th, \
             patch("app.docker.from_env", return_value=MagicMock()), \
             patch("app.stack_action", side_effect=lambda conn, eng, proj, act, plan=None: (ran_projects.append(proj), "更新完成")[1]), \
             patch("delivery.send", return_value={}):
            # First submit starts worker (captured but not run yet so worker stays busy)
            r1 = self.client.post("/update-center/submit", data={"csrf": csrf, "plan": plan_a})
            self.assertEqual(r1.status_code, 202)
            self.assertFalse(r1.get_json()["appended"])
            self.assertTrue(hub.busy.locked())

            # Duplicate project while queued returns 409
            r_dup = self.client.post("/update-center/submit", data={"csrf": csrf, "plan": plan_a})
            self.assertEqual(r_dup.status_code, 409)

            # Different project appends cleanly to live background queue with 202!
            r2 = self.client.post("/update-center/submit", data={"csrf": csrf, "plan": plan_b})
            self.assertEqual(r2.status_code, 202)
            self.assertTrue(r2.get_json()["appended"])

            # Now execute the captured background worker; it should drain BOTH proj-q-a and proj-q-b
            mock_th.call_args.kwargs["target"](*mock_th.call_args.kwargs["args"])
            self.assertEqual(ran_projects, ["proj-q-a", "proj-q-b"])
            self.assertFalse(hub.busy.locked())

        # 3. Frontend row-level update button & retry/rollback must not silently return on busy, and one-click batch update is wired
        upd_js = (Path(__file__).resolve().parents[1] / "static" / "updates.js").read_text(encoding="utf-8")
        upd_html = (Path(__file__).resolve().parents[1] / "templates" / "updates.html").read_text(encoding="utf-8")
        self.assertNotIn("if(waiting||busy||r.dataset.locked", upd_js)
        self.assertIn("if(waiting||r.dataset.locked", upd_js)
        self.assertIn('id="batch-update-all"', upd_html)
        self.assertIn('id="select-updatable"', upd_html)
        self.assertIn("runBatchUpdateAll", upd_js)

    def test_dockerhub_version_tags_via_cloud_relay(self):
        import json
        import dockerhub
        import net_accel
        import updates
        import importlib.util
        import tempfile
        from unittest.mock import MagicMock

        # Enable Cloud Relay in panel settings
        old_accel_dir = net_accel._data_dir
        net_accel.configure_data_dir(dm_app.data)
        self.addCleanup(lambda: net_accel.configure_data_dir(old_accel_dir))
        (dm_app.data / "global-settings.json").write_text(
            json.dumps({
                "cloud_relay_enabled": True,
                "cloud_relay_url": "https://relay.example.com",
                "cloud_relay_key": "lydk_test_tags_key",
                "cloud_relay_scopes": ["inspect"],
            }),
            encoding="utf-8",
        )
        net_accel.invalidate_cache()
        dockerhub.clear()
        plat = {"Os": "linux", "Architecture": "amd64"}

        # 1. dockerhub.read() routes hub.docker.com tags through Cloud Relay without direct requests.get
        relay_payload = {
            "results": [
                {"name": "10.11", "images": [{"os": "linux", "architecture": "amd64"}]},
                {"name": "10.12", "images": [{"os": "linux", "architecture": "amd64"}]},
                {"name": "11.4", "images": [{"os": "linux", "architecture": "amd64"}]},
            ],
            "next": None,
        }
        with patch("net_accel.relay_fetch_json", return_value=relay_payload) as mock_rf, \
             patch("dockerhub.requests.get", side_effect=AssertionError("must not hit hub.docker.com directly")):
            tags, note = updates.version_tags("mariadb:10.11", plat)
            self.assertEqual(tags, ["11.4", "10.12"])
            self.assertEqual(note, "")
            mock_rf.assert_called_once()

        # 2. If hub.docker.com fetch fails, version_tags falls back to relay_inspect(need_tags=True)
        dockerhub.clear()
        with patch("dockerhub.read", side_effect=RuntimeError("Docker Hub HTTP 429")), \
             patch("net_accel.relay_inspect", return_value={"ok": True, "tags": ["5.0.0", "5.1.0", "5.1.2"]}) as mock_ri:
            tags2, note2 = updates.version_tags("linuxserver/qbittorrent:5.1.0", plat)
            self.assertEqual(tags2, ["5.1.2"])
            self.assertEqual(note2, "")
            mock_ri.assert_called_once()

    def test_host_network_backup_helper_and_bark_diagnostics(self):
        import project_backups
        import update_center as hub
        import delivery
        from unittest.mock import MagicMock

        # 1. Host-network NAS where socket.gethostname() is NOT a container ID falls back to find_self_container
        fake_engine = MagicMock()
        fake_engine.containers.get.side_effect = RuntimeError('404 Client Error: Not Found ("No such container: ZSpace-NAS")')
        panel_c = MagicMock()
        panel_c.image.id = "sha256:" + "a" * 64
        with patch.object(project_backups.socket, "gethostname", return_value="ZSpace-NAS"), \
             patch("self_update.find_self_container", return_value=panel_c):
            args = project_backups.helper_args(fake_engine, {"type": "bind", "source": "/vol1/data"}, "dump")
            self.assertIn("sha256:" + "a" * 64, args)
            capped_args = project_backups.helper_args(fake_engine, {"type": "bind", "source": "/vol1/media"}, "dump", max_bytes=256 * 1024 * 1024)
            self.assertEqual(capped_args[-1], str(256 * 1024 * 1024))

        # 1b. Pre-update snapshot cleanly skips oversized media mounts (exit code 42) while keeping small config mounts
        snap_root = dm_app.data / "snap-test-large"
        snap_root.mkdir(parents=True, exist_ok=True)
        call_n = {"i": 0}
        def fake_run(cmd, **kw):
            call_n["i"] += 1
            if call_n["i"] == 1:
                kw["stdout"].write(b"fake-tar-gz-bytes")
                return MagicMock(returncode=0)
            return MagicMock(returncode=42)
        with patch.object(project_backups.socket, "gethostname", return_value="ZSpace-NAS"), \
             patch("self_update.find_self_container", return_value=panel_c), \
             patch("project_backups.subprocess.run", side_effect=fake_run):
            snap_key = project_backups.write_snapshot(
                fake_engine,
                snap_root,
                [{"type": "bind", "source": "/vol1/docker/mdc/config"}, {"type": "bind", "source": "/vol1/media/movies"}],
                None,
                "",
                allow_empty=True,
            )
            import json
            manifest = json.loads((snap_root / snap_key / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["mounts"]), 1)
            self.assertEqual(manifest["mounts"][0]["source"], "/vol1/docker/mdc/config")
            self.assertEqual(len(manifest["skipped_mounts"]), 1)
            self.assertEqual(manifest["skipped_mounts"][0]["source"], "/vol1/media/movies")
            self.assertFalse((snap_root / snap_key / "mount-1.tar.gz").exists())

        # 2. update_center.reason distinguishes No such container from missing image/tag
        msg = hub.reason(RuntimeError('404 Client Error: Not Found ("No such container: ZSpace-NAS")'))
        self.assertIn("容器", msg)
        self.assertNotIn("镜像或标签不存在", msg)

        # 3. Bark channel auto-splits pasted full URL & surfaces JSON error message on HTTP 400
        self._login(self.client)
        csrf = self._csrf(self.client)
        r_save = self.client.post("/notifications/bark", data={
            "csrf": csrf,
            "action": "save",
            "server": "https://api.day.app",
            "device_key": "https://bark.example.com/AbCdEf1234567890GhIjKl",
            "group": "LyDeck",
            "events": ["complete"],
        })
        self.assertEqual(r_save.status_code, 200)
        cfg = delivery.settings(dm_app, "bark")
        self.assertEqual(cfg.get("server"), "https://bark.example.com")
        self.assertEqual(cfg.get("device_key"), "AbCdEf1234567890GhIjKl")

        bad_resp = MagicMock(status_code=400)
        bad_resp.json.return_value = {"code": 400, "message": "failed to get device token"}
        with patch("delivery.requests.post", return_value=bad_resp):
            r_test = self.client.post("/notifications/bark", data={"csrf": csrf, "action": "test"})
            self.assertEqual(r_test.status_code, 409)
            self.assertIn("failed to get device token", r_test.get_data(as_text=True))

    def test_github_bind_free_tier_and_afdian_auto_licensing(self):
        import importlib.util
        import json
        import tempfile
        import net_accel
        from unittest.mock import MagicMock

        root = Path(__file__).resolve().parents[1]
        # 2. LyDeck client endpoints: free claim, afdian redeem, and GitHub GHCR one-click bind
        old_accel_dir = net_accel._data_dir
        net_accel.configure_data_dir(dm_app.data)
        self.addCleanup(lambda: net_accel.configure_data_dir(old_accel_dir))
        self._login(self.client)
        csrf = self._csrf(self.client)

        with patch("net_accel.relay_claim_free", return_value={
            "ok": True, "license_key": "LYD-FRE-1111-2222-3333", "key_mask": "LYD-FRE-••••3333",
            "plan": "free", "daily_inspect_limit": 3, "message": "免费授权已自动签发",
        }):
            r_cf = self.client.post("/system/api/network/relay-claim-free", data={"csrf": csrf, "cloud_relay_url": "https://relay.625426.xyz"})
            self.assertEqual(r_cf.status_code, 200)
            self.assertTrue(r_cf.get_json()["settings"]["cloud_relay_enabled"])

        with patch("net_accel.relay_redeem_afdian", return_value={
            "ok": True, "license_key": "LYD-MON-AAAA-BBBB-CCCC", "key_mask": "LYD-MON-••••CCCC",
            "plan": "monthly", "plan_label": "月度会员（1个月）", "expires_iso": "2027-01-18", "message": "爱发电验单成功",
        }):
            r_ar = self.client.post("/system/api/network/relay-afdian-redeem", data={
                "csrf": csrf, "cloud_relay_url": "https://relay.625426.xyz", "out_trade_no": "2026121900010001",
            })
            self.assertEqual(r_ar.status_code, 200)
            self.assertEqual(r_ar.get_json()["plan"], "monthly")

        with patch("net_accel.verify_github_token", return_value={"ok": True, "login": "edcv593", "has_read_packages": True}), \
             patch.object(dm_app, "cli", return_value="Login Succeeded") as mock_cli:
            r_gh = self.client.post("/system/api/github/bind", data={"csrf": csrf, "token": "ghp_testtoken1234567890"})
            self.assertEqual(r_gh.status_code, 200)
            self.assertEqual(r_gh.get_json()["username"], "edcv593")
            mock_cli.assert_called_once()
            with dm_app.status_db() as conn:
                row = conn.execute("SELECT host, has_login FROM registry_settings WHERE host='ghcr.io'").fetchone()
                self.assertEqual(tuple(row), ("ghcr.io", 1))

        reg_html = (root / "templates" / "registries.html").read_text(encoding="utf-8")
        for marker in ('id="form-github-bind"', 'id="btn-claim-free"', 'id="btn-redeem-afdian"', 'id="afdian-order-no"'):
            self.assertIn(marker, reg_html)

    def test_ntfy_event_dispatch_and_host_network_takeover_config(self):
        import delivery
        import takeover
        from unittest.mock import MagicMock

        # 1. ntfy configured with server+topic (no url/device_key/host) MUST be dispatched by delivery.send()
        self._login(self.client)
        csrf = self._csrf(self.client)
        r_save = self.client.post("/notifications/ntfy", data={
            "csrf": csrf,
            "action": "save",
            "server": "https://ntfy.example.com",
            "topic": "lydeck-alerts",
            "events": ["complete", "failure"],
        })
        self.assertEqual(r_save.status_code, 200)
        ok_resp = MagicMock(status_code=200, content=b'{"id":"m1","event":"message","topic":"lydeck-alerts"}')
        ok_resp.json.return_value = {"id": "m1", "event": "message", "topic": "lydeck-alerts"}
        with patch("delivery.requests.post", return_value=ok_resp) as mock_post:
            res = delivery.send(dm_app, "complete", "容器 komari-agent 已完成更新")
            self.assertIn("ntfy", res)
            self.assertTrue(res["ntfy"])
            mock_post.assert_called_once()

        # 2. takeover.config strips Hostname/Domainname/MacAddress/PortBindings/EndpointsConfig for network_mode=host (e.g. komari-agent)
        host_attrs = {
            "Id": "b" * 64,
            "State": {"Running": True},
            "Config": {"Image": "ghcr.io/komari-monitor/komari-agent:latest", "Hostname": "ZSpace-NAS", "Domainname": "local", "MacAddress": "02:42:ac:11:00:02", "Env": ["A=1"]},
            "HostConfig": {"NetworkMode": "host", "RestartPolicy": {"Name": "always"}, "PortBindings": {"80/tcp": []}},
            "Mounts": [],
            "NetworkSettings": {"Ports": None, "Networks": {"host": {}}},
        }
        cfg = takeover.config(host_attrs, "ghcr.io/komari-monitor/komari-agent:latest")
        self.assertNotIn("Hostname", cfg)
        self.assertNotIn("Domainname", cfg)
        self.assertNotIn("MacAddress", cfg)
        self.assertNotIn("PortBindings", cfg["HostConfig"])
        self.assertEqual(cfg["NetworkingConfig"], {})
        sig = takeover.signature(host_attrs)
        self.assertEqual(sig[1], {})

        # 2b. update_center.reason surfaces sanitized Docker API explanation instead of opaque fallback
        import update_center as hub
        fake_api_err = RuntimeError("docker error")
        fake_api_err.explanation = "cannot start container: token=abc123 invalid cgroup"
        r_msg = hub.reason(fake_api_err)
        self.assertIn("invalid cgroup", r_msg)
        self.assertNotIn("abc123", r_msg)

        # 3. updates.check routes OCI index @sha256 local digest inspect through cli_config_digest (Cloud Relay)
        from types import SimpleNamespace
        import updates
        fake_digest = "sha256:" + "9" * 64
        idx_digest = "sha256:" + "8" * 64
        fake_img = SimpleNamespace(
            id=idx_digest,
            attrs={
                "Os": "linux",
                "Architecture": "amd64",
                "Descriptor": {"digest": idx_digest, "mediaType": "application/vnd.oci.image.index.v1+json"},
            },
        )
        with patch("updates.dockerhub.compare", return_value=None), \
             patch("updates.cli_config_digest", return_value=fake_digest) as mock_cd, \
             patch("updates.cli", side_effect=AssertionError("must not invoke raw docker manifest inspect")):
            st, dig = updates.check(SimpleNamespace(image=fake_img), "ghcr.io/komari-monitor/komari-agent:latest")
            self.assertEqual(st, "已是当前版本")
            self.assertEqual(dig, fake_digest)
            self.assertEqual(mock_cd.call_count, 2)
            self.assertIn("@" + idx_digest, mock_cd.call_args_list[1].args[0])

    def test_v2174_rebind_label_and_private_relay_fallback(self):
        """v2.17.4: stale-adoption badge displays 接管已失效 and private-image relay fallback gives actionable hint."""
        import subprocess
        import net_accel
        import updates

        # 1. Template renders 接管已失效 + 重新绑定 for stale adoptions, keeping 未托管 + 一键接管 for new containers
        tpl = (Path(__file__).resolve().parents[1] / "templates" / "updates.html").read_text(encoding="utf-8")
        self.assertIn('{{"接管已失效" if r.replace_id else "未托管"}}', tpl)
        self.assertIn('{{"重新绑定" if r.replace_id else "一键接管"}}', tpl)

        # 2. Upstream 401/403 from Cloud Relay + local Docker CLI timeout -> clear private-image timeout hint & trace
        def _fake_relay_401(*_a, **_kw):
            net_accel.trace_route("云中继")
            raise RuntimeError("上游镜像查询失败: Upstream registry returned HTTP 401")

        @net_accel.tracked_check
        def _run_private_timeout():
            try:
                updates.cli_config_digest("ghcr.io/edcv593/avdb-mdc-listener:latest", {"Os": "linux", "Architecture": "amd64"})
            except Exception as exc:
                code, label, hint, retryable = updates.classify_error(exc)
                return dict(code=code, label=label, hint=hint, retryable=retryable)
            return {}

        with patch("net_accel.relay_config", return_value=("https://relay.example", "key")), \
             patch("net_accel.relay_inspect", side_effect=_fake_relay_401), \
             patch("updates.cli", side_effect=subprocess.TimeoutExpired(["docker"], 20)):
            res = _run_private_timeout()
        self.assertEqual(res["code"], "timeout")
        self.assertEqual(res["label"], "私有镜像直连检测超时")
        self.assertIn("私有镜像无法通过云中继匿名检测", res["hint"])
        self.assertTrue(res["retryable"])
        self.assertEqual(res["inspect_routes"], ["云中继", "需鉴权回退", "Docker CLI"])

        # 3. Upstream 401/403 + local Docker CLI auth_failed -> preserves auth_failed classification
        with patch("net_accel.relay_config", return_value=("https://relay.example", "key")), \
             patch("net_accel.relay_inspect", side_effect=_fake_relay_401), \
             patch("updates.cli", side_effect=RuntimeError("denied: unauthorized")):
            with self.assertRaises(RuntimeError) as ctx:
                updates.cli_config_digest("ghcr.io/edcv593/avdb-mdc-listener:latest", {"Os": "linux", "Architecture": "amd64"})
        self.assertEqual(updates.classify_error(ctx.exception)[0], "auth_failed")

        # 4. Relay membership key 401 must NOT be misclassified as private upstream image
        self.assertFalse(updates._is_relay_upstream_auth_error(RuntimeError("云加速会员授权 Key 无效或已失效")))
        self.assertTrue(updates._is_relay_upstream_auth_error(RuntimeError("上游镜像查询失败: Upstream auth failed (HTTP 403)")))

    def test_v2175_relay_private_auth_inspect_and_pull(self):
        """v2.17.5: Cloud Relay supports HTTPS on-demand pass-through auth for private GHCR/Docker Hub inspect & pull."""
        import importlib.util
        import json as _json
        import os as _os
        import tempfile
        import net_accel
        from types import SimpleNamespace

        # 1. Client relay_inspect retries over HTTPS with X-Upstream-Authorization when anonymous check gets upstream 401
        net_accel._private_relay_repos.clear()
        calls = []

        class _FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.content = _json.dumps(payload).encode("utf-8")

            def json(self):
                return self._payload

        class _FakeSess:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, json=None, headers=None, **_kw):
                calls.append((url, dict(headers or {}), dict(json or {})))
                if "X-Upstream-Authorization" not in (headers or {}):
                    return _FakeResp(502, {"ok": False, "message": "上游镜像查询失败: Upstream registry returned HTTP 401"})
                return _FakeResp(200, {"ok": True, "config_digest": "sha256:" + "a" * 64, "manifest_digest": "sha256:" + "b" * 64})

        @net_accel.tracked_check
        def _do_inspect():
            return net_accel.relay_inspect("ghcr.io/edcv593/avdb-mdc-listener:latest", platform={"Os": "linux", "Architecture": "amd64"})

        with patch("net_accel.relay_config", return_value=("https://relay.example", "rkey")), \
             patch("net_accel._relay_session", return_value=_FakeSess()), \
             patch("net_accel.local_registry_basic_auth", return_value="Basic dXNlcjpwYXQ="):
            res = _do_inspect()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("X-Upstream-Authorization", calls[0][1])
        self.assertEqual(calls[1][1].get("X-Upstream-Authorization"), "Basic dXNlcjpwYXQ=")
        self.assertEqual(res["config_digest"], "sha256:" + "a" * 64)
        self.assertEqual(res["inspect_routes"], ["云中继", "私有鉴权"])
        self.assertIn(("ghcr.io", "edcv593/avdb-mdc-listener"), net_accel._private_relay_repos)

        # 2. Client NEVER sends X-Upstream-Authorization over plaintext HTTP relay
        http_calls = []

        class _FakeHttpSess(_FakeSess):
            def post(self, url, json=None, headers=None, **_kw):
                http_calls.append(dict(headers or {}))
                return _FakeResp(502, {"ok": False, "message": "上游镜像查询失败: Upstream registry returned HTTP 401"})

        with patch("net_accel.relay_config", return_value=("http://relay.insecure", "rkey")), \
             patch("net_accel._relay_session", return_value=_FakeHttpSess()), \
             patch("net_accel.local_registry_basic_auth", return_value="Basic dXNlcjpwYXQ="):
            with self.assertRaises(RuntimeError):
                net_accel.relay_inspect("ghcr.io/edcv593/avdb-mdc-listener:latest")
        self.assertEqual(len(http_calls), 1)
        self.assertNotIn("X-Upstream-Authorization", http_calls[0])

        net_accel._private_relay_repos.clear()

    def test_v2182_active_update_row_state(self):
        """v2.18.2: rows with in-progress or queued jobs replace '⬆ 更新' with live status pill and lock controls."""
        root = Path(__file__).resolve().parents[1]
        js = (root / "static" / "updates.js").read_text(encoding="utf-8")
        css = (root / "static" / "updates.css").read_text(encoding="utf-8")
        self.assertIn("function syncActiveJobs(data)", js)
        self.assertIn("syncActiveJobs(data);", js)
        self.assertIn("`⏳ ${act}中…`", js)
        self.assertIn("`🕒 排队${act}中`", js)
        self.assertIn("!r.dataset.updating", js)
        self.assertIn("if(r.dataset.updating){$(\"history\")?.scrollIntoView", js)
        self.assertIn(".row-update-btn.is-running", css)
        self.assertIn(".row-update-btn.is-queued", css)
        self.assertIn(".line.item.is-updating", css)

    def test_v2274_markdown_compose_yaml_editor(self):
        """v2.27.4: project Compose editor uses inline Markdown-style syntax highlighting + live YAML lint."""
        root = Path(__file__).resolve().parents[1]
        tpl = (root / "templates" / "project.html").read_text(encoding="utf-8")
        js = (root / "static" / "project.js").read_text(encoding="utf-8")
        sidebar_css = (root / "static" / "sidebar.css").read_text(encoding="utf-8")
        theme_css = (root / "static" / "theme.css").read_text(encoding="utf-8")

        for token in (
            'class="yaml-editor-frame"',
            'class="yaml-lang-badge"',
            'class="yaml-stage"',
            'id="compose-highlight"',
            'id="yaml-lint"',
            'id="editor-copy"',
            'id="editor-format"',
        ):
            self.assertIn(token, tpl)

        self.assertNotIn("语法高亮预览", js)
        for token in (
            "function analyzeAndHighlight(text)",
            "function renderLintStatus()",
            "function jumpToLineCol(",
            "function replaceTextPreserveUndo(",
            "键名重复（与第",
            "会被 YAML 当作注释",
            "包含 Tab 缩进",
            "/workbench/yaml-validate",
        ):
            self.assertIn(token, js)

        for token in ("#compose-highlight .yk-top", "#compose-highlight .ys", "#compose-highlight .yerr", "#compose-highlight .ywarn"):
            self.assertIn(token, sidebar_css)
        self.assertIn("-webkit-text-fill-color: transparent", theme_css)
        self.assertIn("#panel-compose #compose-highlight", theme_css)

    def test_v2275_backup_socket_skip_and_auto_update_upgrades(self):
        """v2.27.5: backup skips docker.sock/device mounts; policies restore last schedule + run-now + managed auto-update."""
        import json
        import tempfile
        import project_backups
        import runtime_logs
        import update_policy
        from unittest.mock import MagicMock

        # 1) backup_targets excludes docker.sock, /dev/dri, /proc, /sys while keeping real data binds/volumes
        fake_c = MagicMock()
        fake_c.attrs = {
            "Mounts": [
                {"Type": "bind", "Source": "/var/run/docker.sock", "RW": True},
                {"Type": "bind", "Source": "/run/docker.sock", "RW": True},
                {"Type": "bind", "Source": "/dev/dri", "RW": True},
                {"Type": "bind", "Source": "/srv/docker/app/data", "RW": True},
                {"Type": "volume", "Name": "app_cfg", "RW": True},
            ]
        }
        with patch("project_backups.service_containers", return_value={"agent": fake_c}):
            _, _, targets = project_backups.backup_targets(
                MagicMock(), "center-nas-agent", "services:\n  agent:\n    image: lydeck:latest\n", "", ""
            )
        self.assertEqual(
            targets,
            [
                {"type": "bind", "source": "/srv/docker/app/data"},
                {"type": "volume", "source": "app_cfg"},
            ],
        )

        # 2) write_snapshot gracefully skips exit-44 special files on pre-update backup (allow_empty=True)
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            with patch("project_backups.helper_args", return_value=["run", project_backups.ARCHIVE]), \
                 patch("project_backups.transfer", side_effect=project_backups._SpecialMountSkipped()):
                key = project_backups.write_snapshot(
                    MagicMock(), root_dir, [{"type": "bind", "source": "/run/custom/bus"}], None, "", allow_empty=True
                )
            manifest = json.loads((root_dir / key / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["mounts"], [])
            self.assertEqual(manifest["skipped_mounts"][0]["reason"], "special_file_skipped")
            with patch("project_backups.helper_args", return_value=["run", project_backups.ARCHIVE]), \
                 patch("project_backups.transfer", side_effect=project_backups._SpecialMountSkipped()):
                with self.assertRaises(project_backups.MountError):
                    project_backups.write_snapshot(
                        MagicMock(), root_dir, [{"type": "bind", "source": "/run/custom/bus"}], None, "", allow_empty=False
                    )

        # 3) GET /update-center/policies restores last schedule from runtime-logs after restart & returns scope
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)
        runtime_logs.record_schedule(dm_app.data, "scheduled", 1798570800, 0, "自动更新完成：更新 1 项，失败 0 项，跳过 2 项")
        old_status = dict(dm_app.schedule_status)
        try:
            dm_app.schedule_status.clear()
            dm_app.schedule_status.update({"last": "", "result": "等待首次检查"})
            r = self.client.get("/update-center/policies")
            self.assertEqual(r.status_code, 200)
            payload = r.get_json()
            self.assertIn("scope", payload)
            self.assertTrue(payload["scheduler"]["last"])
            self.assertIn("自动更新完成：更新 1 项", payload["scheduler"]["result"])

            db = MagicMock()
            db.name = "demo-db"
            db.id = "c"*64
            db.status = "running"
            db.labels = {"com.docker.compose.project": "demo", "com.docker.compose.service": "db"}
            db.attrs = {"Config": {"Image": "registry.example:5000/team/postgres:16"}}
            with patch("app.docker.from_env") as engine, patch.object(dm_app, "managed_project", return_value=("demo", 0, "services: {db: {}}")), patch.object(update_policy, "save_policy") as save:
                engine.return_value.containers.list.return_value = [db]
                form = {"csrf": csrf, "auto_update_enabled": "1", "maintenance_enabled": "0"}
                preview = self.client.post("/update-center/policies/preview", data=form)
                self.assertEqual(preview.status_code, 200)
                self.assertIn("数据库保护", preview.get_json()["rows"][0]["reason"])
                form["protect_databases"] = "0"
                preview = self.client.post("/update-center/policies/preview", data=form)
                self.assertEqual(preview.get_json()["rows"][0]["reason"], "")
                form.update(protect_databases="1", database_images="registry.example:5000/team/custom")
                db.attrs["Config"]["Image"] = "registry.example:5000/team/custom:dev"
                db.attrs["HostConfig"] = {}
                extra = MagicMock(id="d"*64, labels={}, attrs={"Config":{"Image":"other:dev"}})
                extra.name = "other"
                engine.return_value.containers.list.return_value = [db, extra]
                with patch.object(dm_app, "managed_project", side_effect=[("demo",0,"services: {db: {}}"), None]):
                    rows = self.client.post("/update-center/policies/preview", data=form).get_json()["rows"]
                self.assertIn("数据库保护", rows[0]["reason"])
                self.assertIn("未接管", rows[1]["reason"])
                self.assertFalse(update_policy.database_image("another/custom", [form["database_images"]]))
                self.assertTrue(update_policy.database_image("team/redis:7"))
                save.assert_not_called()
                engine.return_value.images.pull.assert_not_called()

            # 4) POST /update-center/policies/run-now rejects when disabled, accepts when enabled
            r_off = self.client.post("/update-center/policies/run-now", data={"csrf": csrf})
            self.assertEqual(r_off.status_code, 400)

            r_save = self.client.post("/update-center/policies", data={
                "csrf": csrf, "auto_update_enabled": "1", "auto_managed": "1", "auto_adopted": "1", "schedule_cron": "0 */6 * * *"
            })
            self.assertEqual(r_save.status_code, 200)
            with patch.object(dm_app, "run_scheduled_cycle") as mock_run:
                r_on = self.client.post("/update-center/policies/run-now", data={"csrf": csrf})
                self.assertEqual(r_on.status_code, 202)
                self.assertTrue(r_on.get_json()["ok"])
        finally:
            dm_app.schedule_status.clear()
            dm_app.schedule_status.update(old_status)

        # 5) Managed single-service container with default mode (manual) auto-updates when global auto_update_enabled=True
        c_managed = MagicMock()
        c_managed.id = "b" * 64
        c_managed.name = "komari-wecom-bot"
        c_managed.status = "running"
        c_managed.labels = {"com.docker.compose.project": "center-komari-wecom-bot", "com.docker.compose.service": "bot"}
        c_managed.attrs = {"Config": {"Image": "ghcr.io/edcv593/komari-wecom-bot:latest"}, "HostConfig": {"Privileged": False}}
        with dm_app.status_db() as conn:
            conn.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", (
                "center-komari-wecom-bot", 8092, "services:\n  bot:\n    image: ghcr.io/edcv593/komari-wecom-bot:latest\n"
            ))
            with patch.object(dm_app, "check", return_value=("有更新", "sha256:newdigest")), \
                 patch.object(dm_app, "stack_action", return_value="更新完成") as mock_stack, \
                 patch.object(dm_app, "notify", return_value=True), \
                 patch.object(dm_app.docker, "from_env", return_value=MagicMock()), \
                 patch.object(dm_app.update_policy, "load_policy", return_value=update_policy.normalize_policy({"auto_update_enabled": True})):
                outcome = dm_app.inspect_one(conn, c_managed, "scheduled")
            self.assertEqual(outcome, "更新完成")
            mock_stack.assert_called_once()

        # 6) UI hooks present in updates.html & updates.js
        root = Path(__file__).resolve().parents[1]
        tpl = (root / "templates" / "updates.html").read_text(encoding="utf-8")
        js = (root / "static" / "updates.js").read_text(encoding="utf-8")
        for token in ('id="pol-scope-state"', 'id="pol-run-now"', 'data-cron="0 */6 * * *"'):
            self.assertIn(token, tpl)
        for token in ("policies/run-now", "pollPolicyRun", "renderPolicyStatus"):
            self.assertIn(token, js)

    def test_v2277_remote_update_scan_and_lydeck_upgrade(self):
        """v2.27.7: remote update scan filters to real updates only and supports remote LyDeck panel upgrade."""
        import multi_host
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        node, _ = multi_host.upsert_node(dm_app.data, "Osaka", "https://osaka-agent.example.test", token="tok-osaka")
        nid = node["id"]
        probe = MagicMock(status_code=200)
        probe.json.return_value = {
            "containers_total": 5, "containers_running": 5, "cpu_percent": 5.0, "memory_percent": 20.0,
            "arch": "aarch64", "agent_version": "1.4",
            "capabilities": {"containers": True, "images_pull": True, "remote_update": True, "image_id": True, "target_image": True, "bound_panel_update": True},
        }
        with patch("multi_host.requests.get", return_value=probe):
            self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": csrf})

        # Mock remote /containers with: 1 outdated LyDeck pinned tag, 1 outdated app, 1 up-to-date app, 1 raw hex image, 1 agent
        remote_list = MagicMock(status_code=200, content=b"{}")
        remote_list.json.return_value = {
            "containers": [
                {"id": "111111111111", "full_id": "1" * 64, "name": "docker-manger-osaka-test-center-1", "image": "ghcr.io/edcv593/lydeck:v2.25.1", "image_id": "sha256:" + "1" * 64, "state": "running"},
                {"id": "222222222222", "name": "avdb-wecom-bot", "image": "ghcr.io/edcv593/avdb-wecom-bot:latest", "image_id": "sha256:" + "2" * 64, "state": "running"},
                {"id": "333333333333", "name": "ntfy", "image": "binwiederhier/ntfy:latest", "image_id": "sha256:" + "3" * 64, "state": "running"},
                {"id": "444444444444", "name": "avdbbridge22-web-1", "image": "f35253bf7e43", "image_id": "sha256:" + "4" * 64, "state": "running"},
                {"id": "555555555555", "name": "lydeck-agent", "image": "ghcr.io/edcv593/lydeck:latest", "image_id": "sha256:" + "5" * 64, "is_agent": True, "state": "running"},
            ]
        }

        def _fake_digest(ref, _plat):
            if "avdb-wecom-bot" in ref:
                return "sha256:" + "9" * 64  # changed!
            if "ntfy" in ref:
                return "sha256:" + "3" * 64  # up to date!
            return "sha256:" + "0" * 64

        with patch("multi_host.requests.get", return_value=remote_list), \
             patch("updates.remote_config_digest", side_effect=_fake_digest):
            r_scan = self.client.post(f"/nodes/api/{nid}/update/scan", data={"csrf": csrf})
        self.assertEqual(r_scan.status_code, 200)
        body = r_scan.get_json()
        self.assertTrue(body["supports_fast_scan"])
        self.assertEqual(sorted(x["name"] for x in body["updatable"]), ["avdb-wecom-bot", "docker-manger-osaka-test-center-1"])
        self.assertEqual([x["name"] for x in body["up_to_date"]], ["ntfy"])
        self.assertEqual(sorted(x["name"] for x in body["skipped"]), ["avdbbridge22-web-1", "lydeck-agent"])
        self.assertTrue(body["lydeck_panel"]["found"])
        self.assertTrue(body["lydeck_panel"]["has_update"])
        import release_hardening
        self.assertEqual(body["lydeck_panel"]["target_image"], f"ghcr.io/edcv593/lydeck:{release_hardening.PANEL_VERSION}")

        # Remote LyDeck one-click update sends target_images + allow_lydeck_caps
        ok_post = MagicMock(status_code=200, content=b"{}")
        ok_post.json.return_value = {"ok": True, "status": "succeeded", "message": "已完成 1 个容器更新"}
        with patch("multi_host.requests.get", return_value=remote_list), \
             patch("multi_host.requests.post", return_value=ok_post) as m_post:
            r_ly = self.client.post(f"/nodes/api/{nid}/update/lydeck", data={"csrf": csrf, "target_tag": "v2.27.7", **{k: body["lydeck_panel"][k] for k in ("container_id", "name", "current_image", "image_id")}})
        self.assertEqual(r_ly.status_code, 200)
        sent = m_post.call_args.kwargs["json"]
        self.assertEqual(sent["targets"], ["111111111111"])
        self.assertEqual(sent["expected_panel"]["container_id"], "1" * 64)
        self.assertEqual(sent["target_images"], {"111111111111": "ghcr.io/edcv593/lydeck:v2.27.7"})
        self.assertTrue(sent["allow_lydeck_caps"])

        # A previously opened page may still submit the old unbound batch request.
        with patch("multi_host.requests.post") as no_post:
            for form in (
                {"allow_lydeck_caps": "1"},
                {"target_images": '{"docker-manger-osaka-test-center-1":"ghcr.io/edcv593/lydeck:v2.27.7"}'},
            ):
                result = self.client.post(f"/nodes/api/{nid}/update", data={
                    "csrf": csrf, "targets": "docker-manger-osaka-test-center-1", **form
                })
                self.assertEqual(result.status_code, 409)
                no_post.assert_not_called()

        # Fresh listing must match the complete identity; no update POST on mismatch.
        binding = {k: body["lydeck_panel"][k] for k in ("container_id", "name", "current_image", "image_id")}
        base_form = {"csrf": csrf, "target_tag": "v2.27.7", **binding}
        for field, value in (("container_id", "0" * 64), ("name", "other-panel"),
                             ("image_id", "sha256:" + "0" * 64), ("current_image", "ghcr.io/edcv593/lydeck:v2.25.0")):
            with self.subTest(field=field), patch("multi_host.requests.get", return_value=remote_list), \
                 patch("multi_host.requests.post") as no_post:
                bad = self.client.post(f"/nodes/api/{nid}/update/lydeck", data={**base_form, field: value})
                self.assertEqual(bad.status_code, 409)
                no_post.assert_not_called()
        with patch("multi_host.requests.get", return_value=remote_list), patch("multi_host.requests.post") as no_post:
            missing = self.client.post(f"/nodes/api/{nid}/update/lydeck", data={"csrf": csrf, "target_tag": "v2.27.7"})
            self.assertEqual(missing.status_code, 409)
            no_post.assert_not_called()

        original_items = remote_list.json.return_value["containers"]
        another_panel = {**original_items[0], "id": "666666666666", "full_id": "6" * 64,
                         "name": "lydeck-production", "image_id": "sha256:" + "6" * 64}
        for items in ([another_panel, *original_items], [*original_items, another_panel]):
            remote_list.json.return_value = {"containers": items}
            with patch("multi_host.requests.get", return_value=remote_list), \
                 patch("updates.remote_config_digest", side_effect=_fake_digest), patch("multi_host.requests.post") as no_post:
                r = self.client.post(f"/nodes/api/{nid}/update/scan", data={"csrf": csrf}).get_json()
                self.assertTrue(r["lydeck_panel"]["ambiguous"])
                self.assertFalse(r["lydeck_panel"]["found"])
                self.assertEqual(len(r["lydeck_panel"]["names"]), 2)
                reject = self.client.post(f"/nodes/api/{nid}/update/lydeck", data=base_form)
                self.assertEqual(reject.status_code, 409)
                no_post.assert_not_called()
        remote_list.json.return_value = {"containers": original_items}
        # An older Agent must not silently ignore the identity guard.
        probe.json.return_value["capabilities"].pop("bound_panel_update")
        with patch("multi_host.requests.get", return_value=probe):
            self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": csrf})
        with patch("multi_host.requests.get", return_value=remote_list), \
             patch("updates.remote_config_digest", side_effect=_fake_digest), patch("multi_host.requests.post") as no_post:
            r = self.client.post(f"/nodes/api/{nid}/update/scan", data={"csrf": csrf}).get_json()
            self.assertFalse(r["lydeck_panel"]["can_update"])
            self.assertEqual(self.client.post(f"/nodes/api/{nid}/update/lydeck", data=base_form).status_code, 501)
            no_post.assert_not_called()

        # Agent script allows cross-tag LyDeck + DAC_READ_SEARCH, blocks cross-repo hijack
        script = multi_host.agent_script()
        ns = {}
        with patch.dict(os.environ, {"DM_AGENT_TOKEN": "agent-secret"}):
            exec(compile(script, "dm_agent.py", "exec"), ns)
        from tests.test_r112_recovery import Trial
        t = Trial(ns, None)
        t.ns["_match_targets"] = lambda targets: [(t.old[:12], "sample", "ghcr.io/edcv593/lydeck:v2.25.1", "")]
        t.items[t.old]["HostConfig"]["CapAdd"] = ["DAC_READ_SEARCH"]
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), \
             patch.object(t.ns["subprocess"], "run", side_effect=t.run):
            code_bad, _ = t.ns["_execute_updates"](["sample"], target_images={"sample": "evil/hijack:latest"})
            self.assertEqual(code_bad, 400)
            code_ok, res_ok = t.ns["_execute_updates"](
                ["sample"], target_images={"sample": "ghcr.io/edcv593/lydeck:v2.27.7"}, allow_lydeck_caps=True
            )
            self.assertEqual(code_ok, 200)
            self.assertEqual(res_ok["results"][0]["image"], "ghcr.io/edcv593/lydeck:v2.27.7")
        create_cmd = next(c for c in t.calls if c[1] == "create")
        self.assertIn("--cap-add", create_cmd)
        self.assertIn("DAC_READ_SEARCH", create_cmd)
        self.assertIn("ghcr.io/edcv593/lydeck:v2.27.7", create_cmd)

        # Nodes template & extracted nodes.js hooks present
        root = Path(__file__).resolve().parents[1]
        nodes_bundle = (root / "templates" / "nodes.html").read_text(encoding="utf-8") + "\n" + (root / "static" / "nodes.js").read_text(encoding="utf-8")
        for token in ("update-lydeck-node", 'id="nd-upd-lydeck"', 'id="nd-upd-other-wrap"', "/update/scan", "/update/lydeck"):
            self.assertIn(token, nodes_bundle)

    def test_remote_lydeck_agent_rejects_changed_identity_before_mutation(self):
        import multi_host
        from tests.test_r112_recovery import Trial
        image = "ghcr.io/edcv593/lydeck:v2.25.1"
        target = "ghcr.io/edcv593/lydeck:v2.27.7"
        for scenario in ("valid", "different_full_id", "different_digest", "ambiguous", "different_name", "different_image"):
            with self.subTest(scenario=scenario):
                ns = {}
                with patch.dict(os.environ, {"DM_AGENT_TOKEN": "agent-secret"}):
                    exec(compile(multi_host.agent_script(), "agent.py", "exec"), ns)
                t = Trial(ns, None)
                t.items[t.old]["Image"] = "sha256:" + "1" * 64
                row = (t.old[:12], "sample", image, "")
                matched = [row]
                binding = {"container_id": t.old, "name": "sample", "current_image": image,
                           "image_id": t.items[t.old]["Image"]}
                if scenario == "different_full_id":
                    binding["container_id"] = t.old[:12] + "c" * 52
                if scenario == "different_digest":
                    binding["image_id"] = "sha256:" + "2" * 64
                if scenario == "ambiguous":
                    matched.append(("c" * 12, "other-panel", image, ""))
                if scenario == "different_name":
                    binding["name"] = "changed-panel"
                if scenario == "different_image":
                    binding["current_image"] = "ghcr.io/edcv593/lydeck:v2.26.0"
                ns["_match_targets"] = lambda targets: matched
                with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), \
                        patch.object(ns["subprocess"], "run", side_effect=t.run):
                    code, _ = ns["_execute_updates"]([t.old[:12]], target_images={t.old[:12]: target},
                                                      expected_panel=binding)
                if scenario == "valid":
                    self.assertEqual(code, 200)
                    self.assertIn(target, next(c for c in t.calls if c[1] == "create"))
                else:
                    self.assertEqual(code, 409)
                    self.assertEqual(t.calls, [])
                    self.assertTrue(t.original_running())

    def test_v2279_project_single_container_updates_jump(self):
        """v2.27.9: single-container project updates tab links directly to /update-center?q=<container>&autoselect=1."""
        tpl = (Path(__file__).resolve().parents[1] / "templates" / "project.html").read_text(encoding="utf-8")
        self.assertNotIn("单容器的镜像检查和更新在工作台的容器管理中操作", tpl)
        self.assertIn('id="project-open-update-center"', tpl)
        self.assertIn('/update-center?q={{single_target|urlencode}}&autoselect=1', tpl)
        self.assertIn('/docker/containers?project={{project|urlencode}}', tpl)

    def test_v22710_host_folder_search_copy_and_project_picker(self):
        """v2.27.10: host folder deep search (O_NOFOLLOW), copy path, and Compose editor folder picker."""
        import json
        import host_folders
        from unittest.mock import MagicMock

        # 1) SEARCH helper script preserves strict O_NOFOLLOW baseline
        self.assertIn("os.O_NOFOLLOW", host_folders.SEARCH)
        self.assertIn("follow_symlinks=False", host_folders.SEARCH)

        # 2) host_folders.search validates query and deduplicates nested storage roots
        engine = MagicMock()
        engine.api.containers.return_value = [
            {
                "Mounts": [
                    {"Type": "bind", "Source": "/tmp/zfsv3/nvme17/1000/data/Docker/avdb", "Propagation": "rslave"},
                ]
            }
        ]
        fake_panel = MagicMock()
        fake_panel.attrs = {"Image": "ghcr.io/edcv593/lydeck:latest"}
        helper_calls = []

        def _fake_run(_eng, _img, cmd, root_arg, read_only=True):
            helper_calls.append((root_arg, read_only, cmd))
            return json.dumps({"results": ["Docker/avdb-mdc-listener", "Docker/QMeidaSync/media/AV"], "truncated": False}).encode()

        with patch("self_update.find_self_container", return_value=fake_panel), \
             patch.object(host_folders, "_run_helper", side_effect=_fake_run):
            res = host_folders.search(engine, "", "", "avdb")
        self.assertTrue(res["ok"])
        # Nested /data/Docker is deduplicated under /data so only 1 root is scanned
        self.assertEqual(len(helper_calls), 1)
        self.assertEqual(helper_calls[0][0], "/tmp/zfsv3/nvme17/1000/data")
        self.assertTrue(helper_calls[0][1])
        self.assertEqual(res["results"][0]["path"], "/tmp/zfsv3/nvme17/1000/data/Docker/avdb-mdc-listener")

        with self.assertRaises(ValueError):
            host_folders.search(engine, "", "", "../etc")

        # 3) Route /store/host-folders/search enforces admin-only RBAC
        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)
        with patch.object(dm_app.docker, "from_env", return_value=engine), \
             patch("host_folders.search", return_value={"ok": True, "query": "avdb", "results": [], "truncated": False}):
            r_ok = self.client.post("/store/host-folders/search", data={"csrf": csrf, "q": "avdb"})
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.get_json()["ok"])

        with self.client.session_transaction() as s:
            s["role"] = "operator"
        r_forbid = self.client.post("/store/host-folders/search", data={"csrf": csrf, "q": "avdb"})
        self.assertEqual(r_forbid.status_code, 403)

        # 4) UI assets expose picker in project.html, index.html, project.js, host-folders.js
        root = Path(__file__).resolve().parents[1]
        proj_html = (root / "templates" / "project.html").read_text(encoding="utf-8")
        self.assertIn("host-folders.js", proj_html)
        self.assertIn('id="editor-pick-dir"', proj_html)
        idx_html = (root / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="compose-yaml-pick-dir"', idx_html)
        hf_js = (root / "static" / "host-folders.js").read_text(encoding="utf-8")
        for token in ("window.dmOpenHostFolderPicker", "/store/host-folders/search", 'data-role="copy-cur"', 'data-role="deep-search"'):
            self.assertIn(token, hf_js)
        proj_js = (root / "static" / "project.js").read_text(encoding="utf-8")
        self.assertIn("dmOpenHostFolderPicker", proj_js)

    def test_v22711_compose_deploy_live_progress(self):
        """v2.27.11: Compose save-and-redeploy reports live staged progress via /compose-progress and AJAX JSON."""
        import hashlib
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        proj = "center-demo-progress"
        spec1 = "services:\n  app:\n    image: alpine:latest\n"
        spec2 = "services:\n  app:\n    image: alpine:3.20\n"
        base_hash = hashlib.sha256(spec1.encode()).hexdigest()

        with dm_app.status_db() as conn:
            conn.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", (proj, 0, spec1))
            conn.commit()

        # Idle progress endpoint
        r_idle = self.client.get(f"/workbench/project/{proj}/compose-progress")
        self.assertEqual(r_idle.status_code, 200)
        self.assertFalse(r_idle.get_json()["active"])

        # AJAX save-and-apply returns JSON + records 100% done progress
        with patch.object(dm_app, "cli", return_value=""), \
             patch.object(dm_app.docker, "from_env", return_value=MagicMock()), \
             patch.object(dm_app, "service_containers", return_value={}), \
             patch.object(dm_app, "pin_snapshot", return_value=spec1), \
             patch.object(dm_app, "make_backup", return_value="bk123"), \
             patch.object(dm_app, "deploy", return_value=None):
            r_post = self.client.post(
                f"/workbench/project/{proj}",
                data={
                    "csrf": csrf,
                    "compose": spec2,
                    "revision": "0",
                    "base": base_hash,
                    "apply_now": "1",
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
        self.assertEqual(r_post.status_code, 200)
        body = r_post.get_json()
        self.assertTrue(body["ok"])
        self.assertIn(f"/workbench/project/{proj}", body["redirect_url"])

        r_done = self.client.get(f"/workbench/project/{proj}/compose-progress")
        done_body = r_done.get_json()
        self.assertEqual(done_body["state"], "done")
        self.assertEqual(done_body["percent"], 100)

        # UI hooks present in project.html & project.js
        root = Path(__file__).resolve().parents[1]
        proj_html = (root / "templates" / "project.html").read_text(encoding="utf-8")
        proj_js = (root / "static" / "project.js").read_text(encoding="utf-8")
        for token in ('id="compose-progress-box"', 'id="compose-progress-bar"', 'data-progress-url='):
            self.assertIn(token, proj_html)
        for token in ("progressUrl", "compose-progress-bar", "renderProgress"):
            self.assertIn(token, proj_js)

    def test_v2281_remote_agent_smart_pull_auth_relay_and_error_hints(self):
        """v2.28.1: Agent supports Cloud Relay + private GHCR auth, clear pull error hints, and modal reset UX."""
        import base64
        import json
        from types import SimpleNamespace
        import multi_host
        from tests.test_r112_recovery import Trial

        script = multi_host.agent_script()
        ns = {}
        with patch.dict(os.environ, {"DM_AGENT_TOKEN": "agent-secret"}):
            exec(compile(script, "dm_agent.py", "exec"), ns)

        self.assertTrue(ns["CAPABILITIES"].get("smart_pull"))

        # 1) Clear, secret-safe pull error hints
        self.assertIn("镜像仓库未授权", ns["_pull_error_hint"]("Error response from daemon: Head https://ghcr.io/v2/x: denied"))
        self.assertIn("连接仓库超时", ns["_pull_error_hint"]("net/http: TLS handshake timeout"))
        self.assertIn("镜像或标签不存在", ns["_pull_error_hint"]("manifest unknown"))
        scrubbed = ns["_pull_error_hint"]("error with Bearer supersecret123 and https://alice:pass99@example.com/a")
        self.assertNotIn("supersecret123", scrubbed)
        self.assertNotIn("pass99", scrubbed)

        # 2) Failed pull surfaces real cause in _execute_updates while keeping original container untouched
        t_fail = Trial(ns, None)

        def _run_denied(cmd, **kw):
            t_fail.calls.append(cmd)
            if cmd[1] == "pull":
                return SimpleNamespace(returncode=1, stdout="", stderr="Error response from daemon: unauthorized: authentication required")
            return t_fail.run(cmd, **kw)

        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), \
             patch.dict(os.environ, {"DM_AGENT_LYDECK_DATA": tmp, "DOCKER_CONFIG": ""}, clear=False), \
             patch.object(ns["subprocess"], "run", side_effect=_run_denied):
            code, res = ns["_execute_updates"](["sample"])
        self.assertEqual(code, 409)
        self.assertIn("镜像仓库未授权", res["message"])
        self.assertIn("原容器未停止", res["message"])
        self.assertTrue(t_fail.original_running())

        # 3) Local /lydeck-data provides Cloud Relay + private GHCR auth -> upgrades to lydeck-priv pull-session over HTTPS
        with tempfile.TemporaryDirectory() as ldata:
            p = Path(ldata)
            (p / "global-settings.json").write_text(json.dumps({
                "cloud_relay_enabled": True,
                "cloud_relay_url": "https://relay.example.com",
                "cloud_relay_key": "rkey-xyz",
                "cloud_relay_scopes": ["pull"],
            }), encoding="utf-8")
            (p / "registry-auth").mkdir()
            b64_cred = base64.b64encode(b"edcv593:ghp_secret").decode("ascii")
            (p / "registry-auth" / "config.json").write_text(json.dumps({
                "auths": {"ghcr.io": {"auth": b64_cred}}
            }), encoding="utf-8")

            pull_seen = []
            auth_configs_seen = []

            def _fake_docker_run(cmd, **kw):
                pull_seen.append(cmd)
                if cmd[1] == "pull":
                    cfg_dir = (kw.get("env") or {}).get("DOCKER_CONFIG", "")
                    if cfg_dir and Path(cfg_dir, "config.json").is_file():
                        doc = json.loads(Path(cfg_dir, "config.json").read_text(encoding="utf-8"))
                        auth_configs_seen.append(doc)
                        raw_a = doc.get("auths", {}).get("relay.example.com", {}).get("auth", "")
                        decoded = base64.b64decode(raw_a).decode("utf-8") if raw_a else ""
                        if decoded.startswith("lydeck:"):
                            return SimpleNamespace(returncode=1, stdout="", stderr="unauthorized: upstream 401")
                        if decoded == "lydeck-priv:ptok-999:rkey-xyz":
                            return SimpleNamespace(returncode=0, stdout="pulled", stderr="")
                    return SimpleNamespace(returncode=1, stdout="", stderr="unauthorized")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            session_calls = []

            class _FakeHttpResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, _n=-1):
                    return b'{"pull_token":"ptok-999"}'

            def _fake_urlopen(req, timeout=15):
                session_calls.append((req.full_url, dict(req.header_items())))
                return _FakeHttpResp()

            with patch.dict(os.environ, {"DM_AGENT_LYDECK_DATA": ldata, "DOCKER_CONFIG": ""}, clear=False), \
                 patch.object(ns["subprocess"], "run", side_effect=_fake_docker_run), \
                 patch.dict(ns, {"_urlopen": _fake_urlopen}):
                ns["_pull_image"]("ghcr.io/edcv593/avdb-mdc-listener:latest")

            self.assertEqual(len(session_calls), 1)
            self.assertEqual(session_calls[0][0], "https://relay.example.com/relay/v1/pull-session")
            hdrs_low = {k.lower(): v for k, v in session_calls[0][1].items()}
            self.assertEqual(hdrs_low.get("x-upstream-authorization"), "Basic " + b64_cred)
            self.assertTrue(any(c[:3] == ["docker", "tag", "relay.example.com/ghcr.io/edcv593/avdb-mdc-listener:latest"] for c in pull_seen))

        # 4) Plaintext HTTP relay never sends X-Upstream-Authorization
        self.assertEqual(ns["_relay_pull_session"]("http://relay.insecure", "k", "ghcr.io", "a/b", "Basic dXNlcjpw"), "")

        # 5) Frontend modal resets apply button text & prompts rescan on failure
        nodes_js = (Path(__file__).resolve().parents[1] / "static" / "nodes.js").read_text(encoding="utf-8")
        self.assertIn('updApplyBtn.textContent = "确认备份并更新";', nodes_js)
        self.assertIn('请点击「重新检测」后重试', nodes_js)

    def test_v2302_compose_port_diagnose_runtime_diff_and_aggregated_logs(self):
        """v2.30.2: Compose live port conflict/NAS advisory + runtime diff + multi-container aggregated logs."""
        from unittest.mock import MagicMock

        resp = self._login(self.client)
        self.assertEqual(resp.status_code, 303)
        csrf = self._csrf(self.client)

        class _FakeLogStream:
            def __init__(self, chunks):
                self._chunks = chunks
            def __iter__(self):
                return iter(self._chunks)
            def close(self):
                pass

        c_web = MagicMock()
        c_web.name = "stack-web-1"
        c_web.labels = {"com.docker.compose.project": "demo-stack", "com.docker.compose.service": "web"}
        c_web.attrs = {
            "Name": "/stack-web-1",
            "Config": {"Image": "nginx:1.25", "Env": ["TZ=Asia/Shanghai"], "Labels": c_web.labels},
            "HostConfig": {"PortBindings": {"80/tcp": [{"HostPort": "18080"}]}},
            "Mounts": [{"Type": "bind", "Source": "/srv/web", "Destination": "/usr/share/nginx/html", "RW": True}],
        }
        c_web.logs.return_value = _FakeLogStream([b"2026-12-31T10:00:02Z web ready\n"])

        c_db = MagicMock()
        c_db.name = "stack-db-1"
        c_db.labels = {"com.docker.compose.project": "demo-stack", "com.docker.compose.service": "db"}
        c_db.attrs = {
            "Name": "/stack-db-1",
            "Config": {"Image": "postgres:16-alpine", "Env": ["POSTGRES_DB=app"], "Labels": c_db.labels},
            "HostConfig": {"PortBindings": {}},
            "Mounts": [],
        }
        c_db.logs.return_value = _FakeLogStream([b"2026-12-31T10:00:01Z db init\n"])

        c_other = MagicMock()
        c_other.name = "other-app"
        c_other.labels = {"com.docker.compose.project": "other", "com.docker.compose.service": "app"}
        c_other.attrs = {
            "Name": "/other-app",
            "Config": {"Image": "busybox:latest", "Labels": c_other.labels},
            "HostConfig": {"PortBindings": {"8080/tcp": [{"HostPort": "19090"}]}},
            "Mounts": [],
        }

        fake_client = MagicMock()
        fake_client.containers.list.return_value = [c_web, c_db, c_other]

        edited_yaml = (
            "services:\n"
            "  web:\n"
            "    image: nginx:1.27\n"
            "    ports:\n"
            "      - '19090:80'\n"
            "      - '5055:443'\n"
            "    environment:\n"
            "      TZ: Asia/Shanghai\n"
            "      NEW_FLAG: secret_should_not_leak\n"
            "    volumes:\n"
            "      - /srv/web:/usr/share/nginx/html\n"
            "      - /srv/extra:/extra\n"
        )
        with patch.object(dm_app.docker, "from_env", return_value=fake_client):
            r_diag = self.client.post(
                "/workbench/project/demo-stack/compose-diagnose",
                data={"csrf": csrf, "compose": edited_yaml},
            )
        self.assertEqual(r_diag.status_code, 200)
        d = r_diag.get_json()
        self.assertTrue(d["ok"])
        by_port = {p["host_port"]: p for p in d["ports"]}
        self.assertEqual(by_port[19090]["level"], "error")
        self.assertIn("other-app", by_port[19090]["reason"])
        self.assertEqual(by_port[19090]["line"], 5)
        self.assertIsInstance(by_port[19090]["suggested_port"], int)
        self.assertEqual(by_port[5055]["level"], "warn")
        self.assertIn("极空间", by_port[5055]["reason"])

        diff_fields = {(x["service"], x["field"], x["action"]) for x in d["runtime_diff"]}
        self.assertIn(("web", "镜像", "变更"), diff_fields)
        self.assertIn(("web", "端口", "变更"), diff_fields)
        self.assertIn(("web", "挂载", "变更"), diff_fields)
        self.assertIn(("web", "环境变量", "新增键"), diff_fields)
        self.assertIn(("db", "服务", "移除"), diff_fields)
        self.assertNotIn("secret_should_not_leak", str(d))

        # Aggregated project logs merge chronologically with [service] prefixes
        with patch.object(dm_app.docker, "from_env", return_value=fake_client):
            r_logs = self.client.get("/workbench/project/demo-stack/logs?tail=50")
        self.assertEqual(r_logs.status_code, 200)
        lines = r_logs.get_data(as_text=True).strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("[db] db init", lines[0])
        self.assertIn("[web] web ready", lines[1])

        root = Path(__file__).resolve().parents[1]
        proj_html = (root / "templates" / "project.html").read_text(encoding="utf-8")
        proj_js = (root / "static" / "project.js").read_text(encoding="utf-8")
        for token in ('id="editor-diagnose"', 'id="compose-diag-box"', 'id="log-regex"', 'id="log-tail"', "project_logs"):
            self.assertIn(token, proj_html)
        for token in ("replacePortOnLine", "renderDiagResult", "log-svc-tag"):
            self.assertIn(token, proj_js)

    def test_v2310_modular_architecture_and_smoke_gate(self):
        """v2.31.0: nodes.js and agent_template.py extracted cleanly; live UI smoke gate wired into CI."""
        import agent_template
        import multi_host

        root = Path(__file__).resolve().parents[1]
        nodes_html = (root / "templates" / "nodes.html").read_text(encoding="utf-8")
        nodes_js = (root / "static" / "nodes.js").read_text(encoding="utf-8")
        self.assertIn('/static/nodes.js?v={{panel_revision}}', nodes_html)
        self.assertNotIn("<script>\n", nodes_html)
        self.assertLess(len(nodes_html.splitlines()), 500)
        self.assertIn("scanRemoteNode", nodes_js)

        self.assertIs(multi_host.agent_script, agent_template.agent_script)
        script = agent_template.agent_script()
        compile(script, "dm_agent.py", "exec")
        self.assertIn("bound_panel_update", script)
        self.assertIn("smart_pull", script)

        smoke_src = (root / "scripts" / "check_ui_smoke.py").read_text(encoding="utf-8")
        compile(smoke_src, "check_ui_smoke.py", "exec")
        browser_src = (root / "scripts" / "test_remote_update_browser.py").read_text(encoding="utf-8")
        compile(browser_src, "test_remote_update_browser.py", "exec")
        self.assertIn("/static/", browser_src)

        wf = (root / ".github" / "workflows" / "image.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/check_ui_smoke.py", wf)


if __name__ == "__main__":
    unittest.main()
