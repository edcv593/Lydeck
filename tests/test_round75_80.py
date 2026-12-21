"""Regression tests for Rounds 75–80 (Multi-Host, Lightweight Agent, RBAC/2FA, Global Settings, Migration)."""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r75-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-rounds-75-80")

import app as dm_app
import multi_host
import system_admin


class Round75To80Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = dm_app.data
        dm_app.data = Path(self.tmp.name)
        dm_app.app.config["TESTING"] = True
        self.client = dm_app.app.test_client()
        self.csrf = self._login()

    def tearDown(self):
        dm_app.data = self.old_data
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

    # --- R75 & R76 & R77: Multi-Host, Agent, Fleet Aggregation & Remote Update ---

    def test_r75_r76_r77_nodes_crud_probe_fleet_and_update(self):
        # Agent script is downloadable and valid Python
        script_resp = self.client.get("/nodes/agent/script")
        self.assertEqual(script_resp.status_code, 200)
        code = script_resp.get_data(as_text=True)
        self.assertIn("DM_AGENT_TOKEN", code)
        compile(code, "dm_agent.py", "exec")

        # Reject insecure HTTP endpoint
        bad = self.client.post(
            "/nodes/api",
            data={"name": "Insecure", "endpoint": "http://10.0.0.2:18443", "csrf": self.csrf},
        )
        self.assertEqual(bad.status_code, 400)

        # Create valid HTTPS remote node with auto-generated token
        ok = self.client.post(
            "/nodes/api",
            data={"name": "Osaka ARM64", "endpoint": "https://agent-osaka.example.com", "tags": "arm64,prod", "csrf": self.csrf},
        )
        self.assertEqual(ok.status_code, 200)
        payload = ok.get_json()
        nid = payload["node"]["id"]
        self.assertTrue(payload["generated_token"])
        self.assertNotIn("token", payload["node"])

        # Switch active node
        sw = self.client.post(f"/nodes/api/{nid}/switch", data={"csrf": self.csrf})
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(sw.get_json()["active_node"], nid)

        # Probe remote node (mocked 200 summary)
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "containers_total": 12,
            "containers_running": 11,
            "cpu_percent": 22.5,
            "memory_percent": 48.0,
            "arch": "aarch64",
            "agent_version": "1.0",
        }
        with patch("multi_host.requests.get", return_value=mock_resp):
            pr = self.client.post(f"/nodes/api/{nid}/probe", data={"csrf": self.csrf})
        self.assertEqual(pr.status_code, 200)
        self.assertEqual(pr.get_json()["status"], "online")

        # Fleet aggregation includes remote node stats
        fleet_resp = self.client.get("/nodes/api/fleet")
        self.assertEqual(fleet_resp.status_code, 200)
        fleet = fleet_resp.get_json()
        self.assertEqual(fleet["totals"]["nodes"], 2)
        self.assertEqual(fleet["totals"]["online_nodes"], 2)
        self.assertGreaterEqual(fleet["totals"]["containers"], 12)

        # Trigger remote update
        mock_upd = MagicMock(status_code=202, content=b'{"message":"accepted"}')
        mock_upd.json.return_value = {"message": "accepted"}
        with patch("multi_host.requests.post", return_value=mock_upd):
            up = self.client.post(f"/nodes/api/{nid}/update", data={"csrf": self.csrf})
        self.assertEqual(up.status_code, 200)
        self.assertTrue(up.get_json()["ok"])

        # Delete remote node resets active_node back to local
        dl = self.client.post(f"/nodes/api/{nid}/delete", data={"csrf": self.csrf})
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(len(multi_host.list_nodes(dm_app.data)), 1)

    # --- R78: Multi-User RBAC & RFC 6238 TOTP 2FA ---

    def test_r78_rbac_and_totp_2fa(self):
        # Create viewer user & verify password auth
        res = self.client.post(
            "/system/api/users",
            data={"username": "audit-bob", "role": "viewer", "password": "StrongPassword123!", "csrf": self.csrf},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get_json()["ok"])
        auth = system_admin.authenticate_subuser(dm_app.data, "audit-bob", "StrongPassword123!")
        self.assertEqual(auth, {"username": "audit-bob", "role": "viewer"})

        # Viewer role is blocked from POST mutations (403)
        with self.client.session_transaction() as sess:
            sess["role"] = "viewer"
        blocked = self.client.post(
            "/system/api/settings",
            data={"theme": "dark", "csrf": self.csrf},
        )
        self.assertEqual(blocked.status_code, 403)

        # Restore admin role
        with self.client.session_transaction() as sess:
            sess["role"] = "admin"

        # 2FA setup -> verify -> enable -> verify active -> disable
        setup = self.client.post("/system/api/2fa/setup", data={"csrf": self.csrf}).get_json()
        secret = setup["secret"]
        self.assertTrue(setup["otpauth_uri"].startswith("otpauth://totp/"))

        bad_en = self.client.post("/system/api/2fa/enable", data={"code": "000000", "csrf": self.csrf})
        self.assertEqual(bad_en.status_code, 400)

        code = system_admin.totp_code(secret)
        en = self.client.post("/system/api/2fa/enable", data={"code": code, "csrf": self.csrf})
        self.assertEqual(en.status_code, 200)
        self.assertTrue(en.get_json()["enabled"])

        ver = self.client.post("/system/api/2fa/verify", data={"code": code, "csrf": self.csrf})
        self.assertEqual(ver.status_code, 200)
        self.assertTrue(ver.get_json()["verified"])

        dis = self.client.post("/system/api/2fa/disable", data={"code": code, "csrf": self.csrf})
        self.assertEqual(dis.status_code, 200)
        self.assertFalse(dis.get_json()["enabled"])

    # --- R79: Global Settings ---

    def test_r79_global_settings(self):
        # Reject non-HTTPS registry mirror
        bad = self.client.post(
            "/system/api/settings",
            data={"registry_mirrors": "http://mirror.insecure.local", "csrf": self.csrf},
        )
        self.assertEqual(bad.status_code, 400)

        # Save valid settings
        ok = self.client.post(
            "/system/api/settings",
            data={
                "theme": "dark",
                "language": "zh-CN",
                "default_data_dir": "/srv/docker-data",
                "http_proxy": "http://127.0.0.1:7890",
                "https_proxy": "http://127.0.0.1:7890",
                "no_proxy": "localhost,127.0.0.1",
                "registry_mirrors": "https://mirror-a.example.com\nhttps://mirror-b.example.com",
                "timezone": "Asia/Tokyo",
                "csrf": self.csrf,
            },
        )
        self.assertEqual(ok.status_code, 200)
        saved = self.client.get("/system/api/settings").get_json()["settings"]
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(saved["timezone"], "Asia/Tokyo")
        self.assertEqual(len(saved["registry_mirrors"]), 2)

    # --- R80: Config Export, Checksum Validation & Migration Import ---

    def test_r80_export_and_migration_wizard(self):
        # Seed a node with secret token + global setting
        multi_host.upsert_node(dm_app.data, "Tokyo Node", "https://tokyo.example.com", token="super-secret-token")
        system_admin.save_global_settings(dm_app.data, {"theme": "dark", "timezone": "Asia/Tokyo"})

        # Export bundle: must redact tokens and include valid checksum
        exp = self.client.get("/system/api/export").get_json()
        self.assertEqual(exp["schema"], "docker-manger-config/v1")
        self.assertTrue(exp["secrets_redacted"])
        self.assertNotIn("super-secret-token", json.dumps(exp))

        # Tampered bundle is rejected
        tampered = json.loads(json.dumps(exp))
        tampered["sections"]["global_settings"]["theme"] = "light"
        bad_prev = self.client.post(
            "/system/api/import/preview",
            data={"bundle": json.dumps(tampered), "csrf": self.csrf},
        )
        self.assertEqual(bad_prev.status_code, 400)

        # Valid preview succeeds
        prev = self.client.post(
            "/system/api/import/preview",
            data={"bundle": json.dumps(exp), "csrf": self.csrf},
        )
        self.assertEqual(prev.status_code, 200)
        self.assertTrue(prev.get_json()["valid"])

        # Change local setting, then import bundle -> restores & creates rollback snapshot & keeps existing token
        system_admin.save_global_settings(dm_app.data, {"theme": "light"})
        imp = self.client.post(
            "/system/api/import/apply",
            data={"bundle": json.dumps(exp), "csrf": self.csrf},
        )
        self.assertEqual(imp.status_code, 200)
        res = imp.get_json()
        self.assertIn("global_settings", res["applied"])
        self.assertTrue((dm_app.data / "migration-snapshots" / res["snapshot"]).is_file())
        self.assertEqual(system_admin.load_global_settings(dm_app.data)["theme"], "dark")
        # Existing node token preserved across redacted import
        raw_nodes = multi_host._load_nodes_raw(dm_app.data)
        self.assertEqual(raw_nodes[0]["token"], "super-secret-token")

    def test_pages_render(self):
        self.assertEqual(self.client.get("/nodes").status_code, 200)
        self.assertEqual(self.client.get("/system").status_code, 200)


if __name__ == "__main__":
    unittest.main()
