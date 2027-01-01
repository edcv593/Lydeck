from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch,Mock
import business_ports as p


def service(name,ref,mode="host",ports=None,args=None):
    return NS(name=name,id=name[0]*64,status="running",labels={},attrs={
        "HostConfig":{"NetworkMode":mode},"State":{},"Config":{"Image":ref},
        "Args":args or [],"NetworkSettings":{"Ports":ports or {}}})


class ListenerTests(unittest.TestCase):
    @patch("business_ports.read",return_value={"tcp/7000","tcp/21116","udp/21116","tcp/21117"})
    def test_one_helper_for_host(self,read):
        cs=[service("frps","fatedier/frps:v0.73"), service("a-hbbs-1","rustdesk/rustdesk-server:latest"),
            service("b-hbbr-1","rustdesk/rustdesk-server:latest")]
        result=p.inspect_ports(None,cs,{})
        self.assertEqual(len(result),3)
        self.assertTrue(all(r["ok"] and not r["can"] for r in result.values()))
        read.assert_called_once()
        self.assertEqual(read.call_args.args[1],"host")
        read.return_value={"tcp/21116"}
        self.assertFalse(p.inspect_ports(None,cs,{})[cs[1].id]["ok"])

    def test_port_overrides_and_fallback(self):
        self.assertEqual(p.plan(service("frps","fatedier/frps",args=["--bind-port=7451"]))[1],["tcp/7451"])
        self.assertEqual(p.plan(service("demo","rustdesk/rustdesk-server",args=["hbbs","-p","5001"]))[1],
                         ["tcp/5001","udp/5001"])
        c=service("app","my/service","bridge",{"8090/tcp":[{}],"53/udp":[{}],"80/tcp":None})
        self.assertEqual(p.plan(c)[1],["tcp/8090","udp/53"])
        with patch.object(p,"read",return_value=None) as read:
            self.assertFalse(p.inspect_ports(None,[c],{"app":("http",8090,"/")}))
            self.assertIsNone(p.inspect_ports(None,[c],{})[c.id]["ok"])
            self.assertEqual(read.call_args.args[1],"container:"+c.id)

    def test_bounded_nonprivileged_cleanup(self):
        engine=Mock()
        worker=engine.containers.create.return_value
        worker.wait.return_value={"StatusCode":0}
        worker.logs.return_value=b'["tcp/10","udp/20"]'
        self.assertEqual(p.read((engine,"img",set()),"host",{"tcp/10"}),{"tcp/10"})
        self.assertGreater(worker.logs.call_args.kwargs["tail"],1)
        options=engine.containers.create.call_args.kwargs
        self.assertEqual(options["cap_drop"],["ALL"])
        self.assertNotIn("volumes",options)
        self.assertTrue(options["read_only"])
        worker.remove.assert_called_once()
        worker.wait.side_effect=TimeoutError
        self.assertIsNone(p.read((engine,"img",set()),"host",{"tcp/10"}))
        self.assertEqual(worker.remove.call_count,2)
