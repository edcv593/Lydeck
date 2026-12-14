import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("ADMIN_PASSWORD", "test-pass-123")
os.environ.setdefault("SESSION_SECRET", "test-secret-123")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import app as panel_app
import discovery
import registries
import update_policy
import updates


class TestRound52To59(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_data = panel_app.data
        panel_app.data = __import__("pathlib").Path(self.tmp.name)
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

    def test_r52_error_classification_and_no_false_latest(self):
        cases = [
            (RuntimeError("Docker Hub HTTP 429"), "rate_limited", False),
            (RuntimeError("401 Unauthorized"), "auth_failed", False),
            (TimeoutError("timed out"), "timeout", True),
            (ValueError("仓库未返回唯一匹配平台的镜像"), "arch_mismatch", False),
            (RuntimeError("manifest unknown: 404"), "not_found", False),
        ]
        for err, expected_code, expected_retry in cases:
            code, label, hint, retryable = updates.classify_error(err)
            self.assertEqual(code, expected_code)
            self.assertEqual(retryable, expected_retry)
            self.assertTrue(label and hint)

        fake_c = SimpleNamespace(
            id="cid-429",
            name="demo",
            attrs={"Config": {"Image": "nginx:1.25"}, "Image": "sha256:111"},
            image=SimpleNamespace(attrs={"Os": "linux", "Architecture": "amd64"}, id="sha256:111"),
        )
        m = SimpleNamespace(
            check=MagicMock(side_effect=RuntimeError("Docker Hub HTTP 429")),
            version_tags=MagicMock(return_value=([], "")),
            classify_error=updates.classify_error,
            check_error=updates.check_error,
        )
        res = discovery.query(m, fake_c, "nginx:1.25", {})
        self.assertTrue(res["failed"])
        self.assertEqual(res["error_code"], "rate_limited")
        self.assertNotEqual(res["state"], "已是当前版本")
        # 429 must NOT retry
        self.assertEqual(m.check.call_count, 1)

        # Transient timeout DOES retry once
        m.check = MagicMock(side_effect=[TimeoutError("timed out"), ("有更新", "sha256:222")])
        res2 = discovery.query(m, fake_c, "nginx:1.25", {})
        self.assertFalse(res2["failed"])
        self.assertEqual(res2["state"], "有更新")
        self.assertEqual(m.check.call_count, 2)

    def test_r53_registry_host_type(self):
        self.assertEqual(registries.registry_host_type("nginx:latest"), ("docker.io", "dockerhub"))
        self.assertEqual(registries.registry_host_type("ghcr.io/edcv593/docker-manger:v0.30.0"), ("ghcr.io", "ghcr"))
        self.assertEqual(registries.registry_host_type("registry.internal:5000/app:1.0"), ("registry.internal:5000", "private"))

    def test_r54_prerelease_classification(self):
        self.assertTrue(update_policy.is_prerelease("v0.30.0-beta.1"))
        self.assertTrue(update_policy.is_prerelease("7.4.10-rc1"))
        self.assertFalse(update_policy.is_prerelease("3.2.8"))
        classified = update_policy.classify_tags(["3.2.8", "3.2.9-rc1"])
        self.assertEqual(classified, [
            {"tag": "3.2.8", "channel": "stable"},
            {"tag": "3.2.9-rc1", "channel": "prerelease"},
        ])

    def test_r55_details_endpoint(self):
        fake_c = SimpleNamespace(
            id="abc123456789",
            name="moviepilot",
            attrs={"Config": {"Image": "jxxghp/moviepilot:v3.2.6"}, "Os": "linux", "Architecture": "arm64"},
            image=SimpleNamespace(
                id="sha256:local123",
                attrs={
                    "Os": "linux",
                    "Architecture": "arm64",
                    "Size": 524288000,
                    "Descriptor": {"digest": "sha256:local123"},
                    "Config": {"Labels": {"org.opencontainers.image.source": "https://github.com/jxxghp/MoviePilot"}},
                },
            ),
        )
        fake_engine = MagicMock()
        fake_engine.containers.get.return_value = fake_c
        hub_payload = {
            "tag_last_pushed": "2026-12-10T10:00:00Z",
            "images": [{"os": "linux", "architecture": "arm64", "digest": "sha256:remote999", "size": 534773760}],
        }
        client = self._client()
        with patch.object(panel_app.docker, "from_env", return_value=fake_engine), \
             patch("updates.dockerhub.read", return_value=hub_payload):
            resp = client.get("/update-center/details?id=abc123456789&ref=jxxghp/moviepilot:v3.2.6&target=v3.2.8")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["update_type"], "跨版本升级")
        self.assertEqual(data["local_size"], 524288000)
        self.assertEqual(data["remote_size"], 534773760)
        self.assertEqual(data["last_updated"], "2026-12-10T10:00:00Z")
        self.assertIn("MoviePilot", data["changelog_url"])

    def test_cron_schedule(self):
        from datetime import datetime
        moment=datetime(2026,12,13,23,15)
        self.assertTrue(update_policy.cron_due("*/15 22-23 * * 0",moment))
        self.assertFalse(update_policy.cron_due("0 3 * * *",moment))
        with self.assertRaises(ValueError):
            update_policy.cron_due("60 3 * * *",moment)

    def test_r56_queue_cancel(self):
        from contextlib import closing
        import sqlite3
        import update_center
        client = self._client()
        with closing(sqlite3.connect(panel_app.data / "update-jobs.sqlite")) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                id INTEGER PRIMARY KEY,batch TEXT,project TEXT,action TEXT,changes TEXT,
                started INTEGER,status TEXT,message TEXT,point TEXT DEFAULT '',delivery TEXT DEFAULT '')""")
            db.execute("INSERT INTO jobs(batch,project,action,changes,started,status,message) VALUES('b1','demo','更新','c1',100,'等待','已排队')")
            jid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        resp = client.post("/update-center/cancel", data={"id": str(jid), "csrf": self.csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["cancelled"], 1)
        with closing(sqlite3.connect(panel_app.data / "update-jobs.sqlite")) as db, db:
            status = db.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0]
        self.assertEqual(status, "已取消")
        update_center.cancelled_jobs.discard(jid)

    def test_r57_policy_lock_window_and_allow_block(self):
        client = self._client()
        resp = client.post("/update-center/policies", data={
            "csrf": self.csrf,
            "auto_update_enabled": "1",
            "schedule_cron": "0 3 * * *",
            "maintenance_enabled": "1",
            "maintenance_start": "23:00",
            "maintenance_end": "04:00",
            "allow_prerelease": "0",
            "allowlist": "nginx, qbittorrent",
            "blocklist": "zabbix-server",
        })
        self.assertEqual(resp.status_code, 200)
        pol = update_policy.load_policy(panel_app.data)
        self.assertTrue(pol["auto_update_enabled"])
        self.assertTrue(update_policy.in_maintenance_window(pol, datetime(2026, 12, 13, 2, 30)))
        self.assertFalse(update_policy.in_maintenance_window(pol, datetime(2026, 12, 13, 14, 0)))

        # Lock qbittorrent and verify cross-version auto-update is strictly blocked
        resp_lock = client.post("/update-center/lock", data={"name": "qbittorrent", "locked": "1", "ref": "qb:5.1.0", "csrf": self.csrf})
        self.assertTrue(resp_lock.get_json()["locked"])
        pol = update_policy.load_policy(panel_app.data)
        with panel_app.status_db() as conn:
            allowed, reason = update_policy.can_auto_update(
                pol, conn, "qbittorrent", target_tag="5.1.4", update_kind="upgrade", now_dt=datetime(2026, 12, 13, 2, 30)
            )
            self.assertFalse(allowed)
            self.assertIn("锁定", reason)

            # Unlocked nginx with stable tag in window IS allowed
            allowed2, _ = update_policy.can_auto_update(
                pol, conn, "nginx", target_tag="1.27.3", update_kind="same", now_dt=datetime(2026, 12, 13, 2, 30)
            )
            self.assertTrue(allowed2)

            # Prerelease tag blocked when allow_prerelease=False
            allowed3, reason3 = update_policy.can_auto_update(
                pol, conn, "nginx", target_tag="1.28.0-rc1", update_kind="upgrade", now_dt=datetime(2026, 12, 13, 2, 30)
            )
            self.assertFalse(allowed3)
            self.assertIn("测试版", reason3)

    def test_r58_health_verification_triggers_failure(self):
        c = MagicMock()
        c.status = "running"
        c.attrs = {"RestartCount": 0, "State": {"Health": {"Status": "unhealthy"}}}
        with self.assertRaisesRegex(RuntimeError, "unhealthy"):
            update_policy.verify_container_health(c, timeout=2, poll_interval=0.05)

    def test_r59_panel_version_and_ui_render(self):
        client = self._client()
        resp = client.get("/update-center/panel-version")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("docker compose pull center", data["safe_upgrade_cmd"])
        self.assertIn("docker compose up -d center", data["rollback_cmd"])

        fake_engine = MagicMock()
        fake_engine.containers.list.return_value = []
        with patch.object(panel_app.docker, "from_env", return_value=fake_engine):
            page = client.get("/update-center")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("detail-modal", html)
        self.assertIn("policy-modal", html)
        self.assertIn("panel-modal", html)


if __name__ == "__main__":
    unittest.main()
