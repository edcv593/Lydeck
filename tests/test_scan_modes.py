"""Registry scan modes are independent of update lock and approval state."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("ADMIN_PASSWORD","test-only")
os.environ.setdefault("SESSION_SECRET","test-secret-123")
os.environ.setdefault("DATA_DIR",tempfile.mkdtemp())
import app as panel
import discovery
import updates


class ScanModes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(setattr, panel, "data", panel.data)
        panel.data = Path(temp.name)
        self.c = SimpleNamespace(name="demo",id="abcd"*16,labels={},status="running",
                                 attrs={"Config":{"Image":"library/sample:1.0"},"State":{},"HostConfig":{}},
                                 image=SimpleNamespace(id="sha256:xyz",attrs={}))
        self.ref = self.c.attrs["Config"]["Image"]

    def test_local_tag_detection_is_scoped(self):
        self.assertTrue(updates.local_build(self.c, "avdb-custom-deps:local"))
        self.assertFalse(updates.local_build(self.c, "example.org/team/build:local"))
        self.c.image.attrs["RepoDigests"] = ["build@sha256:abc"]
        self.assertFalse(updates.local_build(self.c, "build:local"))

    def test_mode_scope_and_inflight_request(self):
        with panel.status_db() as conn:
            discovery.set_mode(conn, self.c, "paused", self.ref)
            self.assertEqual(discovery.skipped(conn,self.c),"已暂停检测")
        discovery.save(panel, self.c, self.ref, {"state":"有更新","tags":["1.1"]})
        with panel.status_db() as conn:
            self.assertFalse(discovery.cache(conn)[self.c.id][2]["tags"])
            self.c.attrs["Config"]["Image"] = "other:latest"
            self.assertEqual(discovery.scan_mode(conn,self.c),"auto")

    def test_cache_mirrors_success_failure_and_backoff(self):
        discovery.save(panel, self.c, self.ref, {"state":"已是当前版本","tags":[]})
        with panel.status_db() as conn:
            self.assertEqual(conn.execute("SELECT state FROM checks").fetchone()[0],"已是当前版本")
            discovery.reflect(conn,self.c,"检查失败","查询镜像仓库超时")
            self.assertTrue(discovery.backing_off(conn,self.c))
            result = discovery.cache(conn)[self.c.id][2]
            self.assertEqual(result["last_good"]["state"],"已是当前版本")
            self.assertEqual(result["error_code"],"timeout")
            discovery.reflect(conn,self.c,"有更新","")
            self.assertFalse(discovery.backing_off(conn,self.c))
            self.assertEqual(discovery.cache(conn)[self.c.id][2]["kind"],"same")

    def test_endpoints_skip_all_remote_queries_and_guard_replacement(self):
        client = panel.app.test_client()
        with client.session_transaction() as sess:
            sess["csrf"]="csrf"
        client.post("/login",data={"username":"admin","password":os.environ["ADMIN_PASSWORD"],"csrf":"csrf"})
        with client.session_transaction() as sess:
            fields = dict(csrf=sess["csrf"],id=self.c.id,name=self.c.name,ref=self.ref)
        engine=Mock()
        engine.containers.get.return_value=self.c
        with patch.object(panel.docker,"from_env",return_value=engine), patch("discovery.resolve") as resolve, \
             patch("updates.dockerhub.read") as remote:
            for mode,state in (("paused","已暂停检测"),("local","本地镜像")):
                posted=client.post("/update-center/scan-mode", data=dict(fields,mode=mode))
                self.assertEqual(posted.status_code,200)
                checked=client.post("/update-center/check",data=fields)
                self.assertEqual(checked.get_json()["state"],state)
                info=client.get("/update-center/details",query_string={"id":self.c.id})
                self.assertEqual(info.status_code,200)
            resolve.assert_not_called()
            remote.assert_not_called()
            stale=client.post("/update-center/scan-mode",data=dict(fields,id="retired",mode="auto"))
            self.assertEqual(stale.status_code,409)
            self.assertEqual(client.post("/update-center/scan-mode",data=dict(fields,mode="auto")).status_code,200)
            with panel.status_db() as conn:
                self.assertFalse(discovery.skipped(conn,self.c))
                self.assertNotIn(self.c.id,discovery.cache(conn))
