from contextlib import closing
import json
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
        self.module = SimpleNamespace(app=app, data=self.data, panel_revision="test", APP_VERSION="v2.36.0-dev")
        logs.register(self.module)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(role="admin", csrf="test")

    def test_admin_page_and_access(self):
        page = self.client.get("/runtime-logs")
        self.assertIn("导出脱敏 JSON", page.get_data(as_text=True))
        with self.client.session_transaction() as session:
            session["role"] = "viewer"
        for path in ("/runtime-logs", "/runtime-logs/entries", "/runtime-logs/export"):
            self.assertEqual(403, self.client.get(path).status_code)
        self.assertEqual(403, self.client.post("/runtime-logs/cleanup").status_code)

    def test_merges_all_sources_and_redacts_before_storage(self):
        handler = logs._JournalHandler(self.module)
        handler.emit(logging.LogRecord(self.module.app.logger.name, logging.ERROR, "test.py", 9,
                                       "failed password=%s", ("MY_PRIVATE",), None))
        self.assertNotIn(b"MY_PRIVATE", (self.data / logs.JOURNAL).read_bytes())
        automation_ops.record_audit(self.data, "admin", "system", "check", detail="https://example.org/MY_PRIVATE")
        with closing(sqlite3.connect(self.data / "update-jobs.sqlite")) as db, db:
            db.execute("CREATE TABLE jobs (started,action,project,status,message,id)")
            db.execute("INSERT INTO jobs VALUES(1,'更新','app','失败','已回滚 · 拉取路径 云加速·成功',1)")
            db.execute("INSERT INTO jobs VALUES(2,'检查','web','成功','无需更新',2)")
        with closing(sqlite3.connect(self.data / "delivery.sqlite")) as db, db:
            db.execute("CREATE TABLE attempts (stamp,channel,event,ok,reason,id)")
            db.execute("INSERT INTO attempts VALUES(3,'ntfy','complete',NULL,'token=MY_PRIVATE',1)")
        with closing(sqlite3.connect(self.data / "business_health.sqlite")) as db, db:
            db.execute("CREATE TABLE events (stamp,name,detail,action)")
            db.execute("INSERT INTO events VALUES(4,'api','HTTP 服务端 500','failure')")
            db.execute("CREATE TABLE current (cid,name,stamp,payload)")
            db.execute("INSERT INTO current VALUES('cid1','api',5,?)",
                       (json.dumps({"ok": False, "running": False, "unhealthy": True, "note": "OOMKilled"}),))
        with closing(sqlite3.connect(self.data / "update_recovery.sqlite")) as db, db:
            db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, stamp, name, reason, result, digest)")
            db.execute("INSERT INTO events VALUES(1,6,'api','内存不足 OOM','已回滚','sha256:abc')")
        with closing(sqlite3.connect(self.data / "center.sqlite")) as db, db:
            db.execute("CREATE TABLE adoption_history (id INTEGER PRIMARY KEY, project, name, cid, ref, details, stamp)")
            db.execute("INSERT INTO adoption_history VALUES(1,'p','api','cid1','app:1',?,7)",
                       (json.dumps([{"field": "image", "changed": True}]),))
        logs.record_relay(self.data, "inspect", status_code=429, message="rate limit retry-after: 30s", ok=False)
        logs.record_schedule(self.data, "scheduled", int(time.time())-3, 0, "完成")
        self.assertEqual("scheduled", logs.latest_schedule(self.data)["action"])

        response = self.client.get("/runtime-logs/entries")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("MY_PRIVATE", response.get_data(as_text=True))
        payload = response.json
        by_source = {}
        for row in payload["rows"]:
            by_source.setdefault(row["source"], []).append(row)
        self.assertEqual(set(logs.SOURCES), set(by_source))
        self.assertEqual("ok", by_source["pull"][0]["level"])
        self.assertEqual("error", by_source["docker"][0]["level"])
        self.assertEqual("warn", by_source["delivery"][0]["level"])
        self.assertEqual("http_rate_limit", by_source["relay"][0]["diag_code"])
        container_diags = {r["diag_code"] for r in by_source["container"]}
        self.assertEqual({"oom", "adoption_drift"}, container_diags)
        self.assertEqual("v2.36.0-dev", payload["current_version"])
        self.assertGreater(len(payload["diagnostics"]), 0)

    def test_legacy_journal_schema_and_version_scopes(self):
        with closing(sqlite3.connect(self.data / logs.JOURNAL)) as db, db:
            db.execute("""CREATE TABLE entries(
                id INTEGER PRIMARY KEY, stamp INTEGER, source TEXT, level TEXT,
                title TEXT, detail TEXT, started INTEGER, action TEXT, failures INTEGER)""")
            db.execute("INSERT INTO entries VALUES(1,100,'system','warn','legacy','old row',0,'',0)")
        rows, unavailable = logs.collect(self.data, app_version="v2.36.0-dev")
        self.assertFalse(unavailable)
        self.assertEqual("untracked", rows[0]["version_scope"])

        logs._record(self.data, "system", "ok", "oldver", "from 2.35", app_version="v2.35.1")
        logs._record(self.data, "system", "ok", "curver", "from 2.36", app_version="v2.36.0-dev")
        cur_res = self.client.get("/runtime-logs/entries?version=current").json
        hist_res = self.client.get("/runtime-logs/entries?version=history").json
        self.assertEqual(["curver"], [r["title"] for r in cur_res["rows"]])
        self.assertEqual(["oldver"], [r["title"] for r in hist_res["rows"]])
        self.assertEqual(1, cur_res["version_counts"]["current"])

    def test_filters_safe_regex_and_exports(self):
        logs.record_scan(self.data, "nginx", "失败", "HTTP 401 unauthorized token=SECRET_VAL", failures=1)
        logs.record_relay(self.data, "inspect", 429, "retry-after: 120s", ok=False)
        logs.record_container_issue(self.data, "=cmd|' /C calc'!A0", "OOMKilled")
        logs.record_recovery(self.data, "redis", "恢复验证通过", "ok", level="ok")

        res_diag = self.client.get("/runtime-logs/entries?diag=http_auth").json
        self.assertEqual(1, len(res_diag["rows"]))
        self.assertNotIn("SECRET_VAL", res_diag["rows"][0]["detail"])
        self.assertEqual("http_auth", res_diag["rows"][0]["diag_code"])

        res_rx = self.client.get("/runtime-logs/entries?regex=1&q=(?:nginx|redis)").json
        self.assertEqual(2, len(res_rx["rows"]))

        self.assertEqual(400, self.client.get("/runtime-logs/entries?regex=1&q=(a%2B)%2B$").status_code)
        self.assertEqual(400, self.client.get("/runtime-logs/entries?regex=1&q=[unclosed").status_code)
        self.assertEqual(400, self.client.get("/runtime-logs/entries?days=bad").status_code)

        res_cat = self.client.get("/runtime-logs/entries?category=network").json
        self.assertEqual(["relay"], [r["source"] for r in res_cat["rows"]])

        csv_resp = self.client.get("/runtime-logs/export?format=csv&source=container")
        self.assertEqual(200, csv_resp.status_code)
        self.assertIn("text/csv", csv_resp.content_type)
        csv_text = csv_resp.get_data(as_text=True)
        self.assertNotIn("SECRET_VAL", csv_text)
        # Ensure CSV formula characters are prefixed if at cell start
        self.assertIn("'=cmd", logs._csv_cell("=cmd|' /C calc'!A0"))

        ndjson_resp = self.client.get("/runtime-logs/export?format=ndjson&limit=2")
        self.assertEqual(200, ndjson_resp.status_code)
        self.assertEqual(2, len(ndjson_resp.get_data(as_text=True).strip().splitlines()))
        self.assertEqual(400, self.client.get("/runtime-logs/export?format=xml").status_code)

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
