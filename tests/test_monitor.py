import tempfile
from contextlib import closing
import sqlite3
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tests.test_web import center
from monitor import Monitor, cpu_percent, fleet


class MonitorTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        self.point={"memory":[91,100],"disk":[4,100]}
        self.m=Monitor(self.path,lambda:dict(self.point))

    def test_cpu_reset_and_missing(self):
        self.assertEqual(cpu_percent([100,20],[200,100]),20)
        self.assertIsNone(cpu_percent([200,40],[100,20]))
        self.assertIsNone(cpu_percent(None,[200,80]))
        self.assertIsNone(cpu_percent([1,1],[1,1]))

    def test_thresholds_and_gap(self):
        for i in range(12):
            self.point["cpu"]=[i*100,i*5]
            self.m.sample(600+i*5)
        self.assertEqual(len(self.m.snapshot("live",655)["alerts"]),1)
        self.point["cpu"]=[1200,60]
        self.m.sample(660)
        self.assertEqual(len(self.m.snapshot("live",660)["alerts"]),2)
        self.point["cpu"]=[1400,65]
        self.m.sample(665)
        self.point["memory"]=[20,100]
        self.point["disk"]=[95,100]
        self.m.sample(700)
        data=self.m.snapshot("live",700)
        self.assertIsNone(data["percent"][0])
        self.assertEqual(len(data["alerts"]),1)
        self.assertIn("数据分区",data["alerts"][0])
        self.assertFalse(self.m.snapshot("live",740)["alerts"])

    def test_rollup_persistence_retention(self):
        self.m.sample(600)
        self.point["memory"]=[51,100]
        self.m.sample(605)
        self.m.sample(661)
        fresh=Monitor(self.path,lambda:dict(self.point))
        data=fresh.snapshot("1h",670)
        self.assertEqual(data["points"][0][2],71)
        self.assertEqual(data["points"][0][5],91)
        self.assertEqual(data["points"][1][2],51)
        fresh.sample(610000)
        with closing(sqlite3.connect(fresh.path)) as db:
            self.assertEqual(db.execute("select count(*) from samples").fetchone()[0],0)

    def test_fleet(self):
        cs=[dict(Id=str(i),State=state,Status=label,Labels={"private":"secret"})
            for i,(state,label) in enumerate([("running","Up (unhealthy)"),("dead",""),("restarting",""),("exited","")])]
        status=fleet(cs)
        self.assertEqual(status["counts"],[4,1,2])
        self.assertEqual(len(status["alerts"]),3)
        self.assertNotIn("secret",str(status))

    def test_access_and_failures(self):
        center.worker_started=True
        web=center.app.test_client()
        auth=("admin","test-only")
        self.assertEqual(web.get("/docker/dashboard/fleet").status_code,401)
        self.assertEqual(web.get("/docker/resources?window=bad",auth=auth).status_code,400)
        for window in ("live","1h","24h","7d"):
            self.assertIn("points",web.get("/docker/resources?window="+window,auth=auth).json)
        with patch("console_views.docker.from_env") as engine:
            engine.return_value.api.containers.return_value=[]
            self.assertEqual(web.get("/docker/dashboard/fleet",auth=auth).json["counts"],[0,0,0])
            engine.return_value.close.assert_called_once()
        self.m.sample(600)
        with patch("monitor.sqlite3.connect",side_effect=sqlite3.OperationalError()):
            self.m.sample(661)
            self.assertTrue(self.m.snapshot("live",661)["history_error"])

