"""Release acceptance: real Flask routes, scheduling state, snapshots, and login."""
import hashlib
import io
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-rc-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")

import app as panel
import automation_ops as automation
import system_admin


class CandidateAcceptance(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(panel, "data", Path(root)))
        self.enterContext(patch.object(panel, "worker_started", True))
        self.browser = panel.app.test_client()
        response = self.login(self.browser)
        self.assertEqual(response.status_code, 303)

    def login(self, client, **extra):
        page = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
        return client.post("/login", data={
            "csrf": csrf, "username": "admin", "password": os.environ["ADMIN_PASSWORD"], **extra,
        })

    def post(self, path, **data):
        with self.browser.session_transaction() as session:
            csrf = session["csrf"]
        return self.browser.post(path, data={"csrf": csrf, **data})

    def test_previous_tasks_need_explicit_enable_and_new_cron_runs_once(self):
        automation.save_tasks(panel.data, [{
            "id": "old", "name": "旧任务", "type": "cleanup_scan", "cron": "* * * * *", "enabled": True,
        }])
        r = self.post("/automation/tasks", name="release scan", type="cleanup_scan", cron="* * * * *", enabled="1")
        self.assertEqual(r.status_code, 200)
        task_id = r.json["task"]["id"]
        now = int(datetime(2026, 12, 14, 4, tzinfo=timezone.utc).timestamp())
        self.assertEqual([x["id"] for x in automation.run_due_tasks(panel, now)], [task_id])
        self.assertEqual(automation.run_due_tasks(panel, now + 15), [])
        self.assertEqual([x["id"] for x in automation.run_due_tasks(panel, now + 60)], [task_id])
        result = self.browser.get("/automation/tasks").json["tasks"]
        self.assertEqual(result[-1]["last_status"], "成功")
        self.assertIn("未删除", result[-1]["last_message"])
        self.assertEqual(self.post("/automation/tasks/old/toggle").status_code, 200)
        self.assertIn("old", [x["id"] for x in automation.run_due_tasks(panel, now + 120)])

    def test_cron_rejects_invalid_list_and_matches_standard_weekday(self):
        with self.assertRaises(ValueError):
            automation.validate_cron("1,99 * * * *")
        self.assertTrue(automation.cron_matches("0 3 1 * 7", datetime(2026, 12, 13, 3, 0)))
        self.assertFalse(automation.cron_matches("0 3 1 * 7", datetime(2026, 12, 14, 3, 0)))

    def test_manual_backup_creates_snapshot_and_uploads_signed_restorable_bundle(self):
        with panel.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)", ("demo", 1234, "services: {web: {image: example:1}}"))
        remote = automation.save_remote_target(panel.data, {
            "name": "fixture", "type": "s3", "endpoint": "https://fixture.invalid",
            "bucket": "bucket", "username": "fixture", "secret": "fixture",
        })
        r = self.post("/automation/tasks", name="backup fixture", type="backup_run",
                      cron="* * * * *", target="demo", remote_target=remote["id"])
        self.assertEqual(r.status_code, 200)
        tid = r.json["task"]["id"]
        captured = []

        def put(url, data, headers, **_kwargs):
            payload = data.read()
            self.assertEqual(headers["x-amz-content-sha256"], hashlib.sha256(payload).hexdigest())
            captured.append((url, payload))
            return MagicMock(status_code=201)

        def copy_fixture(_cmd, target, _write):
            target.write_bytes(b"fixture backup bytes")

        with patch("app.docker.from_env", return_value=MagicMock()), \
                patch("app.backup_targets", return_value=({}, None, [{"type": "volume", "source": "fixture"}])), \
                patch("project_backups.helper_args", return_value=[]), \
                patch("project_backups.transfer", side_effect=copy_fixture), \
                patch("automation_ops.requests.put", side_effect=put):
            r = self.post(f"/automation/tasks/{tid}/run")
        self.assertEqual(r.status_code, 200, r.json)
        snapshot, = list((panel.data / "backups" / "demo").glob("*/manifest.json"))
        self.assertEqual((snapshot.parent / "mount-0.tar.gz").read_bytes(), b"fixture backup bytes")
        url, archive = captured.pop()
        self.assertTrue(url.endswith(".tar"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "demo"
            root.mkdir()
            key = panel.stage_bundle(root, "demo", panel.bundle_secret(), io.BytesIO(archive), 1024**2)
            self.assertEqual((root / key / "mount-0.tar.gz").read_bytes(), b"fixture backup bytes")

    def test_setup_totp_requires_code_on_next_admin_login(self):
        setup = self.post("/system/api/2fa/setup").json
        code = system_admin.totp_code(setup["secret"])
        self.assertEqual(self.post("/system/api/2fa/enable", code=code).status_code, 200)
        client = panel.app.test_client()
        self.assertIn('name="otp"', client.get("/login").text)
        self.assertEqual(self.login(client).status_code, 401)
        self.assertEqual(self.login(client, otp=code).status_code, 303)
        self.assertEqual(client.get("/system").status_code, 200)

    def test_version_endpoints_report_same_build(self):
        diag = self.browser.get("/system/api/diagnostics").json
        update = self.browser.get("/update-center/panel-version").json
        self.assertEqual(diag["version"], update["current_version"])
        self.assertEqual(diag["version"], panel.APP_VERSION)

    def test_http_compression_respects_zero_quality(self):
        refused = self.browser.get("/diagnostics", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(refused.status_code, 200)
        self.assertNotIn("Content-Encoding", refused.headers)
        self.assertIn("Accept-Encoding", refused.vary)
        accepted = self.browser.get("/diagnostics", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(accepted.headers.get("Content-Encoding"), "gzip")
