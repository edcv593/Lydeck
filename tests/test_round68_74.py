import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-123")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

import app as panel_app
import automation_ops
import delivery


class TestRound68To74(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_data = panel_app.data
        panel_app.data = Path(self.tmp.name)
        self.addCleanup(setattr, panel_app, "data", self.old_data)
        delivery._merge_cache.clear()

    def _client(self):
        panel_app.app.config["TESTING"] = True
        client = panel_app.app.test_client()
        with client.session_transaction() as sess:
            sess["csrf"] = "test-csrf"
        client.post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": "test-csrf"})
        with client.session_transaction() as sess:
            self.csrf = sess.get("csrf", "test-csrf")
        return client

    def test_r68_cron_and_task_center(self):
        self.assertTrue(automation_ops.cron_matches("0 3 * * *", datetime(2026, 12, 14, 3, 0)))
        self.assertFalse(automation_ops.cron_matches("0 3 * * *", datetime(2026, 12, 14, 4, 0)))
        self.assertTrue(automation_ops.cron_matches("*/15 * * * *", datetime(2026, 12, 14, 10, 30)))
        self.assertIn("03:00", automation_ops.cron_describe("0 3 * * *"))
        with self.assertRaises(ValueError):
            automation_ops.validate_cron("bad cron")

        client = self._client()
        resp = client.post("/automation/tasks", data={
            "csrf": self.csrf,
            "name": "每日镜像巡检",
            "type": "image_scan",
            "cron": "0 3 * * *",
            "enabled": "1",
        })
        self.assertEqual(resp.status_code, 200)
        tid = resp.get_json()["task"]["id"]

        run_resp = client.post(f"/automation/tasks/{tid}/run", data={"csrf": self.csrf})
        self.assertEqual(run_resp.status_code, 200)
        self.assertEqual(run_resp.get_json()["task"]["last_status"], "成功")

        tog_resp = client.post(f"/automation/tasks/{tid}/toggle", data={"csrf": self.csrf})
        self.assertFalse(tog_resp.get_json()["task"]["enabled"])

        del_resp = client.post(f"/automation/tasks/{tid}/delete", data={"csrf": self.csrf})
        self.assertEqual(del_resp.status_code, 200)

    def test_r69_anomaly_detection_and_auto_recovery_guards(self):
        automation_ops.save_recovery_policy(panel_app.data, {
            "enabled": True,
            "cooldown_seconds": 300,
            "max_retries_per_hour": 2,
            "exclude": ["zabbix-server"],
        })
        c_unhealthy = MagicMock(id="aaaa11112222", status="running")
        c_unhealthy.name = "demo-web"
        c_unhealthy.attrs = {"State": {"Health": {"Status": "unhealthy"}, "ExitCode": 0}}

        c_excluded = MagicMock(id="bbbb11112222", status="exited")
        c_excluded.name = "zabbix-server"
        c_excluded.attrs = {"State": {"ExitCode": 137}}

        engine = MagicMock()
        engine.containers.list.return_value = [c_unhealthy, c_excluded]

        res1 = automation_ops.evaluate_and_recover(engine, panel_app.data, now=1000)
        self.assertEqual(res1["recovered"], ["demo-web"])
        c_unhealthy.restart.assert_called_once()
        c_excluded.restart.assert_not_called()

        # Cooldown prevents immediate second restart
        res2 = automation_ops.evaluate_and_recover(engine, panel_app.data, now=1100)
        self.assertEqual(res2["recovered"], [])
        self.assertIn("冷却", res2["findings"][0]["action"])

    def test_r70_r71_unified_and_remote_backups(self):
        bdir = panel_app.data / "backups" / "blog"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "db.sql.gz").write_bytes(b"sql-dump")
        (bdir / "data.tar.gz").write_bytes(b"vol-archive")
        inv = automation_ops.unified_backup_inventory(panel_app.data)
        self.assertEqual(len(inv), 2)
        self.assertEqual({x["kind"] for x in inv}, {"数据库", "数据卷/目录"})

        # Reject non-HTTPS endpoint
        with self.assertRaises(ValueError):
            automation_ops.save_remote_target(panel_app.data, {
                "name": "bad", "type": "webdav", "endpoint": "http://insecure.local/dav",
            })

        saved = automation_ops.save_remote_target(panel_app.data, {
            "name": "R2 Archive",
            "type": "s3",
            "endpoint": "https://r2.example.com",
            "bucket": "dm-backups",
            "region": "auto",
            "username": "AKIA_TEST",
            "secret": "SUPER_SECRET_KEY",
        })
        self.assertTrue(saved["has_secret"])
        self.assertNotIn("secret", saved)

        fake_resp = MagicMock(status_code=200)
        with patch("automation_ops.requests.head", return_value=fake_resp) as head_mock:
            ok, msg = automation_ops.test_remote_target(panel_app.data, saved["id"])
        self.assertTrue(ok)
        self.assertIn("AWS4-HMAC-SHA256", head_mock.call_args.kwargs["headers"]["Authorization"])

        with patch("automation_ops.requests.put", return_value=fake_resp) as put_mock:
            url = automation_ops.upload_to_remote(panel_app.data, saved["id"], "data.tar.gz", b"hello")
        self.assertIn("dm-backups/docker-manger/data.tar.gz", url)
        put_mock.assert_called_once()

    def test_r72_r73_bark_template_quiet_hours_merge_and_retry(self):
        client = self._client()
        # Save Bark channel
        resp = client.post("/notifications/bark", data={
            "csrf": self.csrf,
            "action": "save",
            "url": "https://api.day.app/demo-device-key",
            "events": ["available", "failure"],
        })
        self.assertEqual(resp.status_code, 200)

        # Configure custom template, quiet hours (23:00-07:00 UTC+8), and merge window
        pol_resp = client.post("/notifications/policy", data={
            "csrf": self.csrf,
            "template": "[DM] {title}: {message}",
            "quiet_enabled": "1",
            "quiet_start": "23:00",
            "quiet_end": "07:00",
            "allow_critical_in_quiet": "1",
            "merge_window_seconds": "120",
        })
        self.assertEqual(pol_resp.status_code, 200)

        # 02:00 UTC+8 -> 2026-12-13 18:00 UTC
        quiet_ts = int(datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc).timestamp())
        day_ts = int(datetime(2026, 12, 14, 4, 0, tzinfo=timezone.utc).timestamp())  # 12:00 UTC+8

        fake_ok = MagicMock(status_code=200)
        fake_ok.json.return_value = {"code": 200}
        with patch("delivery.requests.post", return_value=fake_ok) as post_mock:
            # Non-critical event suppressed during quiet hours
            r_quiet = delivery.send(panel_app, "available", "new tag 1.2", now_ts=quiet_ts)
            self.assertEqual(r_quiet, {})
            # Critical event allowed during quiet hours with custom template
            r_crit = delivery.send(panel_app, "failure", "disk full", now_ts=quiet_ts)
            self.assertTrue(r_crit.get("bark"))
            sent_json = post_mock.call_args.kwargs["json"]
            self.assertEqual(sent_json["title"], "[DM] 操作失败: disk full")

            # Merge window deduplicates identical message within 120s
            r_day1 = delivery.send(panel_app, "available", "tag 2.0", now_ts=day_ts)
            r_day2 = delivery.send(panel_app, "available", "tag 2.0", now_ts=day_ts + 30)
            self.assertTrue(r_day1.get("bark"))
            self.assertEqual(r_day2, {})

            # Manual retry endpoint
            retry_resp = client.post("/notifications/retry", data={"csrf": self.csrf, "channel": "bark"})
            self.assertEqual(retry_resp.status_code, 200)

    def test_r74_audit_log_and_automation_page(self):
        automation_ops.record_audit(panel_app.data, "admin", "backup", "执行备份", "actual-budget", "ok", "241 MiB")
        automation_ops.record_audit(panel_app.data, "system", "recovery", "自动重启容器", "demo-web", "error", "exit 137")
        client = self._client()
        resp = client.get("/automation/audit?status=error&q=demo-web")
        self.assertEqual(resp.status_code, 200)
        events = resp.get_json()["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["target"], "demo-web")

        page = client.get("/automation")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("定时任务中心", html)
        self.assertIn("异常监测与自动恢复", html)
        self.assertIn("WebDAV / S3", html)
        self.assertIn("操作审计与系统事件", html)


if __name__ == "__main__":
    unittest.main()
