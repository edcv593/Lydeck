import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import update_recovery as rc


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.m = NS(data=Path(folder.name))
        self.c = NS(name="demo", status="running", reload=Mock(), attrs={
            "Config":{"Image":"team/web:latest"}, "State":{"Running":True},
            "NetworkSettings":{"Networks":{"demo":{"IPAddress":"172.18.0.12"}}}})

    def test_defaults_and_sensitive(self):
        self.assertIsNone(rc.prepare(self.m.data, {"web":self.c}))
        rc.save(self.m.data, {"seconds":"5","quarantine_hours":"2"})
        self.assertIsNotNone(rc.prepare(self.m.data, {"web":self.c}))
        self.c.attrs["Config"]["Image"]="postgres:16"
        self.assertIsNone(rc.prepare(self.m.data, {"web":self.c}))
        self.c.attrs["Config"]["Image"]="team/web:latest"
        self.c.attrs["HostConfig"]={"Privileged":True}
        self.assertIsNone(rc.prepare(self.m.data, {"web":self.c}))

    def test_probes(self):
        for invalid in ("demo http 8080 http://outside","demo tcp 0","web http 80 //else","a tcp 12 /x"):
            with self.assertRaises(ValueError):
                rc.rules(invalid)
        with patch("update_recovery.http.client.HTTPConnection") as http:
            http.return_value.getresponse.return_value.status = 503
            with self.assertRaises(rc.Failure):
                rc.probe(self.c,rc.rules("demo http 8080 /health")["demo"])
            http.assert_called_once_with("172.18.0.12",8080,timeout=2)
        with patch("update_recovery.socket.create_connection") as tcp:
            rc.probe(self.c,("tcp",1234,"/"))
            tcp.assert_called_once_with(("172.18.0.12",1234),timeout=2)

    def test_delayed_failure_and_restore(self):
        def crash():
            if self.c.reload.call_count == 2:
                self.c.attrs["State"]["OOMKilled"]=True
        self.c.reload.side_effect=crash
        with patch("update_recovery.time.sleep"), self.assertRaisesRegex(rc.Failure,"OOM"):
            rc.observe({"app":self.c},(5,{"app":None}))
        self.c.attrs["State"]={"Running":True}
        self.c.attrs["RestartCount"]=3
        self.assertIn("重启循环",rc.diagnose(self.c,0))
        rc.observe({"app":self.c},(0,{"app":None}),restored=True)

    def test_scoped_block_and_expiry(self):
        with patch("delivery.send") as send:
            rc.record(self.m,"demo","app:1","abc","退出","恢复验证通过")
            self.assertEqual(send.call_args.args[1],"recovered")
        self.assertTrue(rc.blocked(self.m.data,"demo","app:1","abc"))
        self.assertFalse(rc.blocked(self.m.data,"demo","app:1","def"))
        self.assertFalse(rc.blocked(self.m.data,"other","app:1","abc"))
        row=rc.ledger(self.m.data)["blocks"][0]
        with patch("update_recovery.time.time",return_value=row["expires"]+1):
            self.assertFalse(rc.blocked(self.m.data,"demo","app:1","abc"))
