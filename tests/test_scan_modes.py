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

    def test_source_signals_and_force_remote(self):
        self.c.attrs["Config"]["Image"] = ref = "avdb-custom-deps:local"
        self.c.image.attrs["RepoDigests"] = ["mirror.invalid/example@sha256:abc"]
        self.assertTrue(updates.local_build(self.c,ref))
        self.c.image.attrs["RepoDigests"] = ["avdb-custom-deps@sha256:abc"]
        self.assertEqual(updates.image_origin(self.c,ref)[0],"来源待确认")
        self.c.attrs["Config"]["Labels"] = {"com.docker.compose.project":"app","com.docker.compose.service":"web"}
        self.assertTrue(updates.local_build(self.c,ref))
        self.assertFalse(updates.local_build(self.c,"ghcr.io/org/avdb-custom-deps:local"))
        self.assertEqual(updates.image_origin(self.c,"app-web")[0],"来源待确认")
        self.assertEqual(updates.image_origin(Mock(),"nginx:latest")[0],"")
        with patch.object(updates.dockerhub,"compare",return_value=("已是当前版本","digest")) as compare:
            self.assertEqual(updates.check(self.c)[0],"本地镜像")
            compare.assert_not_called()
            self.assertEqual(updates.check(self.c, force_remote=True)[0],"已是当前版本")
            self.assertEqual(updates.check(SimpleNamespace(image=self.c.image),ref)[1],"digest")
            self.assertEqual(compare.call_count,2)

    def test_repository_binding_and_old_schema(self):
        with panel.status_db() as conn:
            discovery.scan_mode(conn,self.c)
            conn.execute("INSERT INTO image_scan_modes VALUES(?,?,?)",(self.c.name,"reg:5100/team/app:1.0","remote"))
            self.c.attrs["Config"]["Image"]="reg:5100/team/app:1.1"
            self.c.id="b"*64
            self.assertEqual(discovery.scan_mode(conn,self.c),"remote")
            self.c.attrs["Config"]["Image"]="reg:5200/team/app:1.1"
            info=discovery.scan_info(conn,self.c)
            self.assertTrue(info["changed"])
            self.assertEqual(info["mode"],"auto")
            self.assertEqual(info["skip"],"来源待确认")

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
            for mode,state in (("paused","已暂停检测"),("local","仅本地管理")):
                posted=client.post("/update-center/scan-mode", data=dict(fields,mode=mode))
                self.assertEqual(posted.status_code,200)
                checked=client.post("/update-center/check",data=fields)
                self.assertEqual(checked.get_json()["state"],state)
                info=client.get("/update-center/details",query_string={"id":self.c.id})
                self.assertEqual(info.status_code,200)
            resolve.assert_not_called()
            remote.assert_not_called()
            self.c.attrs["Config"]["Image"] = fields["ref"] = "custom:local"
            blocked=client.post("/update-center/scan-mode",data=dict(fields,mode="remote"))
            self.assertEqual(blocked.status_code,409)
            posted=client.post("/update-center/scan-mode",data=dict(fields,mode="remote",confirm_ref=fields["ref"]))
            self.assertEqual(posted.status_code,200)
            resolve.return_value={"state":"已是当前版本","tags":[]}
            client.post("/update-center/check",data=fields)
            self.assertTrue(resolve.call_args.kwargs["force_remote"])
            self.c.attrs["Config"]["Image"] = fields["ref"] = self.ref
            fields["confirm_ref"] = self.ref
            stale=client.post("/update-center/scan-mode",data=dict(fields,id="retired",mode="auto"))
            self.assertEqual(stale.status_code,409)
            self.assertEqual(client.post("/update-center/scan-mode",data=dict(fields,mode="auto")).status_code,200)
            with panel.status_db() as conn:
                self.assertFalse(discovery.skipped(conn,self.c))
                self.assertNotIn(self.c.id,discovery.cache(conn))

    def test_same_tag_update_notifies_once_and_syncs_checks_dedup(self):
        ref = "shenxianmq/auto_symlink:latest"
        self.c.attrs["Config"]["Image"] = ref
        sent_calls = []

        def fake_send(_m, event, msg):
            sent_calls.append((event, msg))
            return {"ntfy": True}

        with patch("discovery.delivery.send", side_effect=fake_send):
            # 1. Same-tag update with empty tags[] MUST send one notification
            discovery.save(
                panel, self.c, ref,
                {"state": "有更新", "digest": "sha256:aaa111", "tags": [], "failed": False},
                notify=True,
            )
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0], "available")
            self.assertIn(ref, sent_calls[0][1])
            self.assertIn(self.c.name, sent_calls[0][1])

            # 2. Repeated sweep with same digest must NOT duplicate
            discovery.save(
                panel, self.c, ref,
                {"state": "有更新", "digest": "sha256:aaa111", "tags": [], "failed": False},
                notify=True,
            )
            self.assertEqual(len(sent_calls), 1)

            # checks.notified is also synced to prevent duplicate notify from inspect_one()
            with panel.status_db() as conn:
                chk_notified = conn.execute("SELECT notified FROM checks WHERE name=?", (self.c.name,)).fetchone()[0]
            self.assertEqual(chk_notified, "有更新sha256:aaa111")

            # 3. Newer upstream digest triggers exactly one fresh notification
            discovery.save(
                panel, self.c, ref,
                {"state": "有更新", "digest": "sha256:bbb222", "tags": [], "failed": False},
                notify=True,
            )
            self.assertEqual(len(sent_calls), 2)

            # 4. Locked container must NOT send notifications
            with panel.status_db() as conn:
                conn.execute("INSERT OR REPLACE INTO policies VALUES(?,?)", (self.c.name, "locked"))
            discovery.save(
                panel, self.c, ref,
                {"state": "有更新", "digest": "sha256:ccc333", "tags": [], "failed": False},
                notify=True,
            )
            self.assertEqual(len(sent_calls), 2)
