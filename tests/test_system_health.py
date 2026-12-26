import os
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("ADMIN_PASSWORD","test-only")
os.environ.setdefault("SESSION_SECRET","test-secret-123")
os.environ.setdefault("DATA_DIR",mkdtemp())
import app as panel
import discovery
import runtime_logs


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr, panel, "data", panel.data)
        self.addCleanup(setattr, panel.app, "testing", panel.app.testing)
        panel.app.testing = True
        panel.data = Path(tmp.name)
        self.client = panel.app.test_client()
        with self.client.session_transaction() as s:
            s["csrf"] = "test"
        self.client.post("/login",data={"username":"admin","password":os.environ["ADMIN_PASSWORD"],"csrf":"test"})
        with self.client.session_transaction() as s:
            self.form = {"csrf":s["csrf"]}
        self.c = SimpleNamespace(name="foo", id="f"*64, status="running", labels={},
            attrs={"Config":{"Image":"app:local"},"State":{}},image=SimpleNamespace(attrs={}))
        self.engine = Mock()
        self.engine.containers.list.return_value = [self.c]
        docker = patch.object(panel.docker,"from_env",return_value=self.engine)
        self.addCleanup(docker.stop)
        docker.start()

    def test_local_snapshot(self):
        runtime_logs.record_schedule(panel.data, "check", 123, 0, "检查完成")
        self.assertIn("系统体检",self.client.get("/health").get_data(as_text=True))
        with patch.object(panel, "check") as remote:
            data = self.client.get("/health/report").get_json()
            self.assertEqual(data["errors"], [])
            self.assertEqual(data["images"]["local"], 1)
            self.assertEqual(data["schedule"]["latest"]["started"], 123)
            self.assertEqual(data["containers"]["running"], 1)
            self.assertFalse(data["adoptions"])
            remote.assert_not_called()
        self.engine.containers.list.assert_called_once_with(all=True)

    def test_partial_when_docker_down(self):
        self.engine.containers.list.side_effect = panel.docker.errors.DockerException("token=confidential")
        data = self.client.get("/health/report").get_json()
        self.assertIn("containers",data["errors"])
        self.assertIn("storage",data)
        self.assertNotIn("confidential",str(data))

    def test_empty_engine_is_not_authority_to_delete(self):
        with panel.status_db() as conn:
            discovery.cache(conn)
            for cid in ["orphan",self.c.id]:
                conn.execute("INSERT INTO version_cache VALUES(?, 'app:local', 1, '{}','')",(cid,))
            conn.execute("INSERT INTO checks VALUES('foo','ok','',1,'')")
        url = "/health/cache/cleanup"
        self.assertEqual(self.client.post(url).status_code,403)
        self.engine.containers.list.return_value = []
        self.assertEqual(self.client.post(url,data=self.form).status_code,409)
        with panel.status_db() as conn:
            self.assertEqual(len(discovery.cache(conn)),2)
        self.engine.containers.list.return_value = [self.c]
        self.assertEqual(self.client.post(url,data=self.form).status_code,200)
        with panel.status_db() as conn:
            self.assertEqual(list(discovery.cache(conn)),[self.c.id])
            self.assertEqual(conn.execute("SELECT name FROM checks").fetchone()[0],"foo")

    def test_schedule_skips_paused(self):
        self.c.attrs["Config"]["Image"]="foo:latest"
        with panel.status_db() as conn, patch.object(panel,"check") as remote:
            discovery.set_mode(conn,self.c,"paused","foo:latest")
            self.assertEqual(panel.inspect_one(conn,self.c,"scheduled",self.engine),"已暂停检测")
            results = panel.inspect_project_images(conn,"demo",{"a":self.c},{"a":{"image":"foo:latest"}},scheduled=True)
            self.assertEqual(results[0][1],"已暂停检测")
            remote.assert_not_called()


    def test_scheduler_records_completed_cycle_and_releases_client(self):
        policy = {"auto_update_enabled":True, "schedule_cron":"* * * * *"}
        with patch.object(panel.update_policy, "load_policy", return_value=policy), \
             patch.object(panel.time, "sleep", side_effect=[None, StopIteration]), \
             patch.object(panel, "check") as remote:
            with self.assertRaises(StopIteration):
                panel.schedule()
            remote.assert_not_called()
        latest = runtime_logs.latest_schedule(panel.data)
        self.assertEqual(latest["action"], "scheduled")
        self.assertEqual(latest["failures"], 0)
        self.assertIn("跳过 1 项", latest["result"])
        self.engine.close.assert_called_once()

    def test_only_admin_may_access_health(self):
        with self.client.session_transaction() as s:
            s["role"] = "operator"
        for route in ["/health", "/health/report", "/runtime-logs", "/runtime-logs/entries"]:
            self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.post("/health/cache/cleanup", data=self.form).status_code, 403)
