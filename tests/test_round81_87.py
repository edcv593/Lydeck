"""Regression tests for Rounds 81–87 (v1.0.0 Performance, Security Audit, NAS/Arch Compat, Self-Heal)."""
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unittest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r81-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-v1-0-0-hardening")

import app as dm_app
import release_hardening


class Round81To87Tests(unittest.TestCase):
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
        diag = self.client.get("/diagnostics")
        m2 = re.search(r'data-csrf="([^"]+)"', diag.get_data(as_text=True))
        return m2.group(1)

    def test_r81_r82_ttl_cache_and_gzip_headers(self):
        cache = release_hardening.TTLCache(maxsize=2)
        self.assertIsNone(cache.get("a"))
        cache.set("a", {"v": 1}, ttl=5.0)
        self.assertEqual(cache.get("a"), {"v": 1})
        cache.set("b", 2, ttl=5.0)
        cache.set("c", 3, ttl=5.0)  # evicts oldest
        st = cache.stats()
        self.assertEqual(st["hits"], 1)
        self.assertEqual(st["evictions"], 1)
        cache.invalidate("b")
        self.assertIsNone(cache.get("b"))

        # Gzip compression & security headers on /diagnostics
        resp = self.client.get("/diagnostics", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("Permissions-Policy", resp.headers)
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        body = gzip.decompress(resp.data).decode("utf-8")
        self.assertIn("系统诊断与安全审计", body)

        # Versioned static asset gets immutable Cache-Control
        st_resp = self.client.get("/static/theme.css?v=1.0.0")
        self.assertEqual(st_resp.status_code, 200)
        self.assertIn("immutable", st_resp.headers.get("Cache-Control", ""))

    def test_r83_security_audit_and_secret_redaction(self):
        scrubbed = release_hardening.redact_secrets(
            'Authorization: Bearer abc123.xyz {"secret":"s3cr3t","token":"tok99"} https://x/?token=rawtok'
        )
        self.assertNotIn("abc123.xyz", scrubbed)
        self.assertNotIn("s3cr3t", scrubbed)
        self.assertNotIn("tok99", scrubbed)
        self.assertNotIn("rawtok", scrubbed)

        # Insecure HTTP node triggers audit failure
        (dm_app.data / "nodes.json").write_text(
            json.dumps([{"id": "n1", "endpoint": "http://bad.local"}]), encoding="utf-8"
        )
        audit = release_hardening.run_security_audit(dm_app.data, app=dm_app.app)
        nodes_chk = next(c for c in audit["checks"] if c["id"] == "nodes_https")
        self.assertFalse(nodes_chk["passed"])

    def test_r84_platform_and_nas_compatibility(self):
        resp = self.client.get("/system/api/diagnostics")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["version"], release_hardening.PANEL_VERSION)
        compat = data["compatibility"]
        self.assertTrue(compat["supported_arch"])
        self.assertTrue(compat["data_dir_writable"])
        self.assertGreater(compat["data_dir_free_gb"], 0)

    def test_r85_corrupted_config_quarantine_and_self_heal(self):
        # Corrupt nodes.json & global-settings.json (simulating abrupt power loss)
        (dm_app.data / "nodes.json").write_text("{broken json", encoding="utf-8")
        (dm_app.data / "global-settings.json").write_text("[]", encoding="utf-8")  # wrong root type

        res = self.client.post("/system/api/self-heal", data={"csrf": self.csrf})
        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertTrue(payload["ok"])
        repaired_files = {r["file"] for r in payload["repaired"]}
        self.assertEqual(repaired_files, {"nodes.json", "global-settings.json"})

        # Restored files are valid JSON with expected root types, originals quarantined
        self.assertEqual(json.loads((dm_app.data / "nodes.json").read_text(encoding="utf-8")), [])
        self.assertIsInstance(json.loads((dm_app.data / "global-settings.json").read_text(encoding="utf-8")), dict)
        qfiles = list((dm_app.data / "quarantine").iterdir())
        self.assertEqual(len(qfiles), 2)


if __name__ == "__main__":
    unittest.main()
