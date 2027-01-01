import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
import business_health as b


class BusinessTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c=NS(name="web",id="a"*64,status="running",labels={},restart=Mock(),attrs={
            "Config":{"Image":"demo/web:1"},"HostConfig":{},"State":{"Running":True,"Health":{"Status":"unhealthy"}},
            "NetworkSettings":{"Networks":{},"Ports":{"80/tcp":[{}]}}})
        self.m=NS(data=Path(tmp.name),operations=threading.Lock(),docker=Mock())
        self.engine=self.m.docker.from_env.return_value
        self.engine.containers.get.return_value=self.c
        self.engine.containers.list.return_value=[self.c]

    def grant(self):
        with closing(b.connect(self.m)) as db,db:
            db.execute("INSERT INTO grants VALUES(?,?)",(self.c.id,self.c.name))

    @patch("delivery.send")
    def test_recovery_and_circuit(self,send):
        self.grant()
        for i in range(6):
            b.scan(self.m)
        self.c.restart.assert_called_once()
        self.c.attrs["State"]["Health"]["Status"]="healthy"
        b.scan(self.m)
        self.assertEqual(send.call_count,1)
        b.scan(self.m)
        self.assertEqual(send.call_args.args[1],"recovered")
        self.c.attrs["State"]["Health"]["Status"]="unhealthy"
        for i in range(3):
            b.scan(self.m)
        self.c.restart.assert_called_once()

    @patch("delivery.send")
    def test_no_grant_and_replacement(self,send):
        for i in range(4):
            b.scan(self.m)
        self.grant()
        self.c.id="b"*64
        for i in range(4):
            b.scan(self.m)
        self.c.restart.assert_not_called()
        with closing(b.connect(self.m)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM grants").fetchone()[0],0)

    def test_sensitive(self):
        self.c.attrs["Config"]["Image"]="postgres:16"
        self.assertFalse(b.eligible(self.c,[]))
        self.c.attrs["Config"]["Image"]="demo/web:1"
        self.c.attrs["HostConfig"]["Privileged"]=True
        self.assertFalse(b.eligible(self.c,[]))

    @patch("update_recovery.probe")
    def test_auto_template_and_fallback(self,probe):
        self.c.attrs["State"]={}
        self.c.attrs["Config"]["Image"]="binwiederhier/ntfy:latest"
        probe.side_effect=b.recovery.Failure("timeout")
        self.assertIsNone(b.detect(self.c,{}, {},[])["ok"])
        probe.side_effect=None
        self.assertEqual(b.detect(self.c,{}, {},[])["method"],"HTTP 80")
        self.c.attrs["Config"]["Image"]="app:latest"
        self.assertEqual(b.detect(self.c,{}, {},[])["method"],"TCP 80")

    @patch("delivery.send")
    @patch("update_recovery.probe",side_effect=b.recovery.Failure("timeout"))
    def test_network_never_restarts(self,probe,send):
        self.grant()
        self.c.attrs["State"]["Health"]["Status"]="healthy"
        b.recovery.save(self.m.data,dict(seconds=0,quarantine_hours=24,probes="web tcp 80"))
        for i in range(4):
            b.scan(self.m)
        self.c.restart.assert_not_called()
        send.assert_called_once()

    @patch("delivery.send")
    def test_shared_incident_and_dependency(self, send):
        import copy
        self.grant()
        other = copy.deepcopy(self.c)
        other.id, other.name = "b"*64, "db"
        for c in (self.c, other):
            c.labels = {"com.docker.compose.project":"demo", "com.docker.compose.service":c.name}
        other.labels["com.docker.compose.depends_on"] = "web:service_healthy:false"
        self.engine.containers.list.return_value.append(other)
        for _ in range(4):
            b.scan(self.m)
        self.c.restart.assert_not_called()
        self.assertIn("疑似依赖故障", str(send.call_args_list))
        self.assertIn("暂缓重启", str(send.call_args_list))

    @patch("delivery.send")
    def test_timeout_not_credited_after_late_recovery(self, send):
        self.grant()
        with patch("business_health.time.time", return_value=100000) as clock:
            for _ in range(3):
                b.scan(self.m)
            clock.return_value += 4000
            b.scan(self.m)
            self.c.attrs["State"]["Health"]["Status"] = "healthy"
            for _ in range(2):
                b.scan(self.m)
        self.c.restart.assert_called_once()
        with closing(b.connect(self.m)) as db:
            self.assertEqual(b.history(db,104000)[0]["results"], {"timeout":1})
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE action='verified'").fetchone())

    @patch("delivery.send")
    def test_failed_restart_and_windows(self, send):
        self.grant()
        self.c.restart.side_effect = TimeoutError
        for _ in range(5):
            b.scan(self.m)
        self.c.restart.assert_called_once()
        with closing(b.connect(self.m)) as db:
            now = int(b.time.time())
            db.execute("INSERT INTO samples VALUES(?,1)",(now-86400*8,))
            windows = b.history(db, now)
            self.assertEqual([w["samples"] for w in windows],[5,5,6])
            self.assertEqual(windows[0]["results"], {"error":1})

    @patch("delivery.send")
    def test_replaced_during_verification(self, send):
        self.grant()
        for _ in range(3):
            b.scan(self.m)
        self.c.id = "b"*64
        b.scan(self.m)
        with closing(b.connect(self.m)) as db:
            self.assertEqual(db.execute("SELECT result FROM attempts").fetchone()[0],"replaced")

    @patch("business_probe.time.sleep")
    def test_helper_cleanup_retry(self, sleep):
        worker = Mock()
        worker.remove.side_effect = [TimeoutError, None]
        b.probes.cleanup(worker)
        self.assertEqual(worker.remove.call_count, 2)

    @patch("delivery.send")
    def test_external_restart_resets_streak(self, send):
        self.grant()
        b.scan(self.m)
        b.scan(self.m)
        self.c.attrs["State"]["StartedAt"] = "new"
        b.scan(self.m)
        self.c.restart.assert_not_called()
        b.scan(self.m)
        b.scan(self.m)
        self.c.restart.assert_called_once()

    def test_simulation_uses_guard_without_mutation(self):
        row=dict(name="web",allowed=True,can=True,good=3,ok=True)
        before=row.copy()
        sim=b.preview(row,b.DEFAULT,100000)
        self.assertIn("满足策略",sim["single"])
        self.assertIn("连续失败",sim["network"])
        self.assertIn("暂缓",sim["shared"])
        self.assertIn("已尝试",sim["repeat"])
        self.assertEqual(row,before)
        self.assertIn("人工",b.recommend(dict(row,name="vaultwarden",allowed=False)))
        self.assertIn("未授权",b.preview(dict(row,allowed=False),b.DEFAULT,100000)["single"])
        self.engine.containers.list.assert_not_called()

    def test_grant_reserves_target_from_global(self):
        self.grant()
        b.ops.save_recovery_policy(self.m.data,{"enabled":True})
        outcome=b.ops.evaluate_and_recover(self.engine,self.m.data)
        self.assertIn("独占",outcome["findings"][0]["action"])
        self.c.restart.assert_not_called()
        self.assertEqual(b.ops.query_audit(self.m.data,"recovery")[0]["status"],"warn")

    def test_usage_missing_and_retention(self):
        with closing(b.connect(self.m)) as db:
            b.usage(db,1,[])
            b.usage(db,3000000,[(120,450),None,(80,500)])
            self.assertEqual(tuple(db.execute("select * from helper_usage").fetchone()),(3000000,3,2,200,500))
            b.usage(db,3000001,[None])
            self.assertEqual(db.execute("select count(*) from helper_usage").fetchone()[0],2)
            self.assertIsNone(db.execute("select cpu_us from helper_usage where stamp=3000001").fetchone()[0])

    def test_meter_does_not_block_cleanup(self):
        ctx=(None,None,None,[])
        worker=Mock()
        worker.logs.return_value=b"usage 400 2048"
        b.probes.finish(ctx,worker)
        worker.logs.side_effect=OSError
        b.probes.finish(ctx,worker)
        self.assertEqual(ctx[3],[(400,2048),None])
        self.assertEqual(worker.remove.call_count,2)

    def test_center_permissions_and_preservation(self):
        from flask import Flask
        self.m.app=Flask(__name__)
        self.m.app.secret_key="only-for-test"
        b.register(self.m)
        client=self.m.app.test_client()
        path="/health/business"
        self.assertEqual(client.post(path,data=dict(scope="global",enabled="1")).status_code,403)
        with client.session_transaction() as sess:
            sess["role"]="admin"
        b.recovery.save(self.m.data,dict(seconds=0,quarantine_hours=24,probes="web tcp 80",notify="1"))
        res=client.post(path,data=dict(scope="update",seconds=60,quarantine_hours=12))
        self.assertEqual(res.status_code,200)
        self.assertEqual(res.json["update"]["seconds"],60)
        self.assertTrue(res.json["update"]["notify"])
        self.assertEqual(b.recovery.settings(self.m.data)["probes"],"web tcp 80")
        self.assertNotIn("probes",res.json["update"])
        self.assertFalse(res.json["policy"]["enabled"])
        self.assertTrue(res.json["audit"])
        self.assertEqual(len(res.json["totals"]),3)
        self.assertTrue(client.post(path,data=dict(scope="global",enabled="1")).json["policy"]["enabled"])
        self.c.restart.assert_not_called()
