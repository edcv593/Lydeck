from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest

from flask import Flask

import automation_ops
import runtime_logs as logs


class RuntimeLogsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        app = Flask(__name__, root_path=str(Path(__file__).resolve().parents[1]))
        app.config.update(TESTING=True, SECRET_KEY="test-only")
        self.module = SimpleNamespace(app=app, data=self.data, panel_revision="test")
        logs.register(self.module)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(role="admin", csrf="test")

    def test_admin_page_and_access(self):
        page = self.client.get("/runtime-logs")
        self.assertIn("导出脱敏 JSON", page.get_data(as_text=True))
        with self.client.session_transaction() as session:
            session["role"] = "viewer"
        for path in ("/runtime-logs", "/runtime-logs/entries"):
            self.assertEqual(403, self.client.get(path).status_code)
        self.assertEqual(403, self.client.post("/runtime-logs/cleanup").status_code)

    def test_merges_sources_and_redacts_before_storage(self):
        handler = logs._JournalHandler(self.module)
        handler.emit(logging.LogRecord(self.module.app.logger.name, logging.ERROR, "test.py", 9,
                                       "failed password=%s", ("MY_PRIVATE",), None))
        self.assertNotIn(b"MY_PRIVATE", (self.data / logs.JOURNAL).read_bytes())
        automation_ops.record_audit(self.data, "admin", "system", "check", detail="https://example.org/MY_PRIVATE")
        with closing(sqlite3.connect(self.data / "update-jobs.sqlite")) as db, db:
            db.execute("CREATE TABLE jobs (started,action,project,status,message,id)")
            db.execute("INSERT INTO jobs VALUES(1,'更新','app','失败','已回滚 · 拉取路径 云加速·成功',1)")
        with closing(sqlite3.connect(self.data / "delivery.sqlite")) as db, db:
            db.execute("CREATE TABLE attempts (stamp,channel,event,ok,reason,id)")
            db.execute("INSERT INTO attempts VALUES(2,'ntfy','complete',NULL,'token=MY_PRIVATE',1)")
        logs.record_schedule(self.data, "scheduled", int(time.time())-3, 0, "完成")
        self.assertEqual("scheduled", logs.latest_schedule(self.data)["action"])
        response = self.client.get("/runtime-logs/entries")
        self.assertNotIn("MY_PRIVATE", response.get_data(as_text=True))
        by_source = {row["source"]:row for row in response.json["rows"]}
        self.assertEqual(set(logs.SOURCES), set(by_source))
        self.assertEqual("ok", by_source["pull"]["level"])
        self.assertEqual("error", by_source["docker"]["level"])
        self.assertEqual("warn", by_source["delivery"]["level"])

    def test_cleanup_confirmed_only_for_old_runtime_rows(self):
        logs._record(self.data, "system", "warn", "old", "")
        with closing(sqlite3.connect(self.data / logs.JOURNAL)) as db, db:
            db.execute("UPDATE entries SET stamp=0")
        logs._record(self.data, "docker", "ok", "new", "")
        automation_ops.record_audit(self.data, "admin", "system", "keep")
        with closing(sqlite3.connect(self.data / "audit.sqlite")) as db, db:
            db.execute("UPDATE audit_events SET stamp=0")
        path = "/runtime-logs/cleanup"
        self.assertEqual(400, self.client.post(path, data={"days":"7"}).status_code)
        self.assertEqual(400, self.client.post(path, data={"days":"0","confirm":"cleanup"}).status_code)
        result = self.client.post(path, data={"days":"7","confirm":"cleanup"})
        self.assertEqual(1, result.json["removed"])
        rows, errors = logs.collect(self.data)
        self.assertFalse(errors)
        titles = {row["title"] for row in rows}
        self.assertTrue({"keep", "new"} <= titles)
        self.assertNotIn("old", titles)

    def test_bad_source_does_not_block_schedule(self):
        (self.data / "audit.sqlite").write_bytes(b"not sqlite")
        logs.record_schedule(self.data, "check", time.time(), 2, "失败")
        rows, errors = logs.collect(self.data)
        self.assertIn("操作审计", errors)
        self.assertEqual("error", rows[0]["level"])

    def test_docker_404_records_route_without_request_payload(self):
        self.module.app.testing = False
        self.client.post("/docker/images/MY_PRIVATE?secret=MY_PRIVATE", data={"image":"MY_PRIVATE"})
        rows, _ = logs.collect(self.data)
        self.assertEqual("HTTP 404", rows[0]["detail"])
        self.assertEqual("error", rows[0]["level"])
        self.assertNotIn("MY_PRIVATE", repr(rows))
