import unittest
from unittest.mock import patch,Mock
from types import SimpleNamespace
import business_probe as p


class TestProbes(unittest.TestCase):
    def setUp(self):
        self.c=SimpleNamespace(id="a"*64,attrs={
            "HostConfig":{"NetworkMode":"private"},
            "NetworkSettings":{"Networks":{"private":{"IPAddress":"172.20.0.7"}},
                               "Ports":{"18095/tcp":[{"HostPort":"12345"}]}}})
        self.tpl=("http",8080,"/health")

    def test_ports(self):
        self.assertEqual(p.candidates(self.c,self.tpl,None)[0],("http",18095,"/health"))
        self.assertEqual(p.candidates(self.c,None,None),[("tcp",18095,"/")])
        self.c.attrs["NetworkSettings"]["Ports"]["8080/tcp"]=[{}]
        self.assertFalse(p.candidates(self.c,None,None))

    @patch("update_recovery.probe")
    def test_failure_and_cache(self,probe):
        probe.side_effect=p.recovery.Failure("timeout")
        first=p.check(self.c,{}, {},self.tpl,None,None)
        probe.reset_mock()
        p.check(self.c,{},first,self.tpl,None,None)
        probe.assert_not_called()
        self.c.id="b"*64
        p.check(self.c,{},first,self.tpl,None,None)
        self.assertTrue(probe.called)

    @patch("update_recovery.probe")
    def test_degraded_does_not_hide_outage(self,probe):
        probe.side_effect=[p.recovery.Failure("404"),None]
        row=p.check(self.c,{}, {},self.tpl,None,None)
        self.assertIn("TCP",row["method"])
        probe.side_effect=None
        row=p.check(self.c,{},row,self.tpl,None,None)
        self.assertTrue(row["verified"])
        probe.side_effect=p.recovery.Failure("timeout")
        self.assertFalse(p.check(self.c,{},row,self.tpl,None,None)["ok"])

    def test_helper_scope_and_cleanup(self):
        engine=Mock()
        worker=engine.containers.create.return_value
        worker.wait.return_value={"StatusCode":0}
        ctx=(engine,"sha256:"+"c"*64,{"other"})
        self.assertTrue(p.check(self.c,{}, {},self.tpl,None,ctx)["ok"])
        options=engine.containers.create.call_args.kwargs
        self.assertEqual(options["network_mode"],"container:"+self.c.id)
        self.assertTrue(options["read_only"])
        self.assertEqual(options["cap_drop"],["ALL"])
        worker.remove.assert_called_once()
        worker.wait.side_effect=TimeoutError
        self.assertIsNone(p.helper(ctx,self.c,[self.tpl]))
        self.assertEqual(worker.remove.call_count,2)
        self.c.attrs["HostConfig"]["NetworkMode"]="host"
        self.assertIsNone(p.helper(ctx,self.c,[self.tpl]))
        self.assertEqual(engine.containers.create.call_count,2)
