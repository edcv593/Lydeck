from unittest import TestCase
from unittest.mock import Mock, patch
from tests.test_network_inventory import fixture
from tests.test_web import center
from host_listeners import parse
import network_inventory as ni
import ports


class NetworkOps(TestCase):
    def setUp(self):
        self.api=fixture()
        self.net=dict(Name="demo",Id="a"*64,Driver="bridge")
        self.api.inspect_network.return_value=self.net
        self.c=self.api.containers.return_value[0]
        self.fields=dict(name="demo",network=self.net["Id"],container=self.c["Id"])

    def test_ipam(self):
        ni.create(self.api,dict(name="demo",subnet="10.90.0.0/24",gateway="10.90.0.1",internal="1"))
        args=self.api.create_network.call_args.kwargs
        self.assertTrue(args["internal"])
        self.assertEqual(args["ipam"]["Config"][0]["Gateway"],"10.90.0.1")
        for fields in [dict(name="host"),dict(driver="custom"),dict(subnet="172.17.1.0/24"),
                       dict(subnet="10.0.0.0/24",gateway="10.1.0.1"),dict(driver="macvlan")]:
            with self.assertRaises(ValueError):
                ni.create(self.api,{"name":"example",**fields})
        self.api.create_network.assert_called_once()

    def test_membership(self):
        ni.change(self.api,"connect",self.fields)
        self.api.connect_container_to_network.assert_called_once_with(self.c["Id"],self.net["Id"])
        self.c["NetworkSettings"]["Networks"]["demo"]=dict(NetworkID=self.net["Id"])
        self.net["Containers"]={self.c["Id"]:{}}
        ni.change(self.api,"disconnect",self.fields)
        self.api.disconnect_container_from_network.assert_called_once_with(self.c["Id"],self.net["Id"],force=False)
        del self.c["NetworkSettings"]["Networks"]["bridge"]
        with self.assertRaises(ValueError):
            ni.change(self.api,"disconnect",self.fields)
        self.c["State"]="exited"
        self.net["Containers"]={}
        with self.assertRaises(ValueError):
            ni.change(self.api,"delete",self.fields)
        self.api.remove_network.assert_not_called()
        self.c["NetworkSettings"]["Networks"].clear()
        ni.change(self.api,"delete",self.fields)
        self.api.remove_network.assert_called_once_with(self.net["Id"])

    def test_guard(self):
        for props in [dict(Name="bridge"),dict(Scope="swarm"),dict(Id="c"*64),
                      dict(Labels={"com.docker.compose.project":"demo"})]:
            self.api.inspect_network.return_value={**self.net,**props}
            with self.assertRaises(ValueError):
                ni.change(self.api,"delete",self.fields)
        self.api.remove_network.assert_not_called()

    def test_listeners(self):
        data=parse('tcp LISTEN 0 128 0.0.0.0:8080 0.0.0.0:* users:(("python",pid=71,fd=8))\nudp UNCONN 0 0 0.0.0.0:8080 0.0.0.0:*',lambda pid:"monitor")
        rows,_=ni.ports(self.api,data)
        tcp,udp=sorted((r for r in rows if r["kind"]=="host"),key=lambda r:r["proto"])
        self.assertEqual(tcp["name"],"monitor")
        self.assertIn("71",tcp["process"])
        self.assertIn("archive-web",tcp["peers"])
        self.assertFalse(udp["peers"])
        with patch("ports.listeners",return_value=data):
            db=Mock()
            db.execute.return_value=[]
            engine=Mock()
            engine.containers.list.return_value=[]
            used=ports.reserved(engine,db)
            with self.assertRaises(ValueError):
                ports.assign({"port":"8080"},1,used)

    def test_proxy_is_not_conflict(self):
        self.api.containers.return_value=[self.c]
        records=parse('tcp LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("docker-proxy",pid=14,fd=8))',lambda pid:"")
        rows,_=ni.ports(self.api,records)
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]["proxy"])
        self.assertFalse(rows[0]["peers"])

    def test_route(self):
        center.worker_started=True
        w=center.app.test_client()
        auth=("admin","test-only")
        with patch("console_views.docker.from_env") as engine,patch("ports.listeners",side_effect=RuntimeError("offline")):
            engine.return_value.api=self.api
            page=w.get("/docker/ports",auth=auth).text
            self.assertIn("offline",page)
            self.assertIn("主机监听<strong>—</strong>",page)
            with patch("ports.listeners",return_value=[]):
                self.assertIn("主机监听<strong>0</strong>",w.get("/docker/ports",auth=auth).text)
            self.assertIn("已接入的网络",w.get("/docker/networks",auth=auth).text)
            self.assertIn("net-map",w.get("/docker/networks",auth=auth).text)
            with w.session_transaction() as session:
                csrf=session["csrf"]
            self.assertEqual(w.post("/docker/networks/create",auth=auth,data={"name":"demo"}).status_code,403)
            self.assertEqual(w.post("/docker/networks/create",auth=auth,data={"name":"demo","csrf":csrf}).status_code,303)
            self.api.create_network.assert_called_once()
