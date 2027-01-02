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

    def test_post_deploy_rollback_and_quarantine(self):
        import update_recovery as rc
        rc.save(panel.data, dict(seconds=5, quarantine_hours=24))
        spec = "services: {web: {image: 'team/web:1'}, api: {image: 'team/api:1'}}"
        def service(key):
            return SimpleNamespace(name=key, id=key*10, labels={}, status="running", reload=Mock(),
                attrs={"Config":{"Image":"team/"+key+":1"},"State":{"Running":True},"HostConfig":{}})
        old = {key:service(key) for key in ("web","api")}
        broken = dict(old, web=service("web"))
        broken["web"].attrs["State"]["OOMKilled"] = True
        with (panel.status_db() as conn, patch.object(panel,"service_containers",side_effect=[old,broken,old]),
              patch.object(panel,"inspect_project_images",return_value=[("web","有更新","abc"),("api","已是当前版本","xyz")]),
              patch.object(panel,"pin_snapshot",return_value="pinned"), patch.object(panel,"make_backup"),
              patch.object(panel,"deploy") as deploy, patch.object(panel,"stack_notice"),
              patch.object(panel.update_policy,"load_policy",return_value={"auto_update_enabled":True}),
              patch.object(rc.time,"monotonic",side_effect=[0,1,12])):
            conn.execute("INSERT INTO managed VALUES(?,?,?)",("example",8080,spec))
            result = panel.perform_stack_action(conn,self.engine,"example","scheduled")
            self.assertIn("已自动恢复",result)
            self.assertEqual(deploy.call_count,2)
            self.assertEqual(deploy.call_args.args[2],"pinned")
            old["web"].reload.assert_called()
            info=rc.ledger(panel.data)
            self.assertEqual([r["digest"] for r in info["blocks"]],["abc"])
            self.assertTrue(any(r["result"]=="恢复验证通过" and "OOM" in r["reason"] for r in info["events"]))

    def test_business_api(self):
        url="/health/business"
        self.assertTrue(self.client.get(url).get_json()["config"]["enabled"])
        self.assertEqual(self.client.post(url,data=dict(self.form,cid="missing",allow="1")).status_code,409)
        args=dict(self.form,enabled="0",interval=180,fail=3,recover=2,cooldown=30)
        self.assertFalse(self.client.post(url,data=args).get_json()["config"]["enabled"])
        self.assertEqual(self.client.post(url,data=dict(args,fail=0)).status_code,400)

    def test_recovery_settings_and_release(self):
        import update_recovery as rc
        path = "/health/recovery"
        self.assertEqual(self.client.get(path).get_json()["settings"]["seconds"],0)
        form = dict(self.form, seconds="30", quarantine_hours="24", probes="demo http 80 /health")
        self.assertEqual(self.client.post(path, data=dict(form,seconds="500")).status_code,400)
        self.assertEqual(self.client.post(path, data=form).get_json()["settings"]["seconds"],30)
        rc.record(panel,"demo","app","abc","退出","恢复验证通过")
        row = self.client.get(path).get_json()["blocks"][0]
        self.assertEqual(self.client.post(path,data=dict(self.form,release=row["id"],digest="abc",name="demo",
                         expires=row["expires"])).get_json()["blocks"],[])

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

    def test_registry_failure_does_not_mask_original_result(self):
        self.c.attrs["Config"]["Image"]="team/web:latest"
        with panel.status_db() as conn, patch.object(panel,"check",side_effect=TimeoutError("token=hidden")):
            discovery.set_mode(conn,self.c,"remote","team/web:latest")
            self.assertEqual(panel.inspect_one(conn,self.c,"scheduled",self.engine),"检查失败")
            state,detail=conn.execute("SELECT state,detail FROM checks WHERE name='foo'").fetchone()
            self.assertEqual(state,"检查失败")
            self.assertNotIn("token=hidden",detail)

    def test_temporary_helpers_not_scanned(self):
        helper=SimpleNamespace(labels={"io.lydeck.health-helper":"1"})
        self.engine.containers.list.return_value=[self.c,helper]
        self.assertEqual(discovery.scan_targets(self.engine),[self.c])
        self.engine.containers.list.assert_called_once_with(all=True,ignore_removed=True)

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
        for route in ["/health", "/health/business", "/health/report", "/health/recovery", "/health/schedule", "/runtime-logs", "/runtime-logs/entries"]:
            self.assertEqual(self.client.get(route).status_code, 403)
        self.assertEqual(self.client.post("/health/cache/cleanup", data=self.form).status_code, 403)
        self.assertEqual(self.client.post("/health/schedule", data=self.form).status_code, 403)

    def test_v2290_scheduled_health_cooldown_recovery_history_and_nodes(self):
        import multi_host
        import system_health

        # 1) Save schedule & validate bounds
        r_bad = self.client.post("/health/schedule", data={**self.form, "interval_hours": "5"})
        self.assertEqual(r_bad.status_code, 400)
        r_ok = self.client.post("/health/schedule", data={
            **self.form, "enabled": "1", "interval_hours": "6", "cooldown_hours": "24", "notify": "1", "run_now": "1"
        })
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["config"]["interval_hours"], 6)
        self.assertEqual(len(body["history"]), 1)
        self.assertEqual(body["history"][0]["trigger"], "manual")

        # 2) Offline remote node + unhealthy container -> notifies once, cools down 24h, recovers cleanly
        node, _ = multi_host.upsert_node(panel.data, "EdgeNAS", "https://edge.example.test", token="tok")
        multi_host._mark_node_status(panel.data, node["id"], "offline")
        self.c.status = "restarting"

        sent = []
        import time as _time
        t0 = int(_time.time()) + 60
        with patch("system_health.delivery.send", side_effect=lambda _m, ev, msg: sent.append((ev, msg))):
            # T0: first anomaly -> emits failure
            r1 = system_health.run_scheduled_check(panel, trigger="scheduled", now=t0)
            self.assertIn("containers", r1["issues"])
            self.assertIn("nodes", r1["issues"])
            self.assertEqual(r1["notified"], ["failure"])
            self.assertEqual(len(sent), 1)

            # T0 + 6h: still abnormal, within 24h cooldown -> NO duplicate alert
            r2 = system_health.run_scheduled_check(panel, trigger="scheduled", now=t0 + 6 * 3600)
            self.assertEqual(r2["due_alerts"], [])
            self.assertEqual(r2["notified"], [])
            self.assertEqual(len(sent), 1)

            # T0 + 25h: cooldown expired -> re-notifies
            r3 = system_health.run_scheduled_check(panel, trigger="scheduled", now=t0 + 25 * 3600)
            self.assertEqual(r3["notified"], ["failure"])
            self.assertEqual(len(sent), 2)

            # T0 + 31h: recovered -> emits recovery alert & clears active state
            self.c.status = "running"
            multi_host._mark_node_status(panel.data, node["id"], "online")
            r4 = system_health.run_scheduled_check(panel, trigger="scheduled", now=t0 + 31 * 3600)
            self.assertEqual(r4["issues"], {})
            self.assertEqual(r4["notified"], ["recovered"])
            self.assertEqual(sent[-1][0], "recovered")

            # T0 + 40 days: 30-day retention prunes old entries
            system_health.run_scheduled_check(panel, trigger="scheduled", now=t0 + 40 * 86400)
            hist = system_health.load_history(panel.data, limit=50)
            self.assertEqual(len(hist), 1)

    def test_v2290_container_oom_crash_alerts_and_sanitized_log_tail(self):
        import delivery
        import monitor

        containers = [
            {"Id": "c1", "Names": ["/worker-oom"], "State": "exited", "Status": "Exited (137) 3 minutes ago"},
            {"Id": "c2", "Names": ["/app-crash"], "State": "exited", "Status": "Exited (1) 45 seconds ago"},
            {"Id": "c3", "Names": ["/stopped-ok"], "State": "exited", "Status": "Exited (0) 2 minutes ago"},
            {"Id": "c4", "Names": ["/stopped-term"], "State": "exited", "Status": "Exited (143) 2 minutes ago"},
            {"Id": "c5", "Names": ["/ancient-job"], "State": "exited", "Status": "Exited (1) 2 weeks ago"},
        ]
        res = monitor.fleet(containers)
        by_name = {a["name"]: a["reason"] for a in res["alerts"]}
        self.assertIn("worker-oom", by_name)
        self.assertIn("OOM", by_name["worker-oom"])
        self.assertIn("app-crash", by_name)
        self.assertIn("退出码 1", by_name["app-crash"])
        self.assertNotIn("stopped-ok", by_name)
        self.assertNotIn("stopped-term", by_name)
        self.assertNotIn("ancient-job", by_name)

        fake_client = Mock()
        fake_client.api.logs.return_value = b"boot ok\nERROR: database connection refused\n"
        tail = delivery._container_error_tail(fake_client, "c2")
        self.assertIn("database connection refused", tail)

        fake_client.api.logs.return_value = b"ERROR: Bearer ghp_1234567890abcdef1234567890\n"
        self.assertEqual(delivery._container_error_tail(fake_client, "c2"), "")

        obs = delivery.observations(None, containers, data_dir=panel.data, log_tails={"c2": tail})
        self.assertIn("最近日志：ERROR: database connection refused", obs["container"]["c2"])
