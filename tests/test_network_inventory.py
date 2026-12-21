from unittest import TestCase
from unittest.mock import Mock
import docker
from network_inventory import networks, ports


def fixture():
    api = Mock()
    def container(name, ip="", proto="tcp", state="running", mode="bridge"):
        return dict(Id=name, Names=["/"+name], State=state, HostConfig=dict(NetworkMode=mode),
            Ports=[dict(IP=ip,PublicPort=8080,PrivatePort=80,Type=proto)],
            NetworkSettings=dict(Networks={mode:dict(NetworkID=mode+"-id",IPAddress=ip)}),
            Labels={"private":"do-not-display"})
    api.containers.return_value = [
        container("zabbix-web","127.0.0.1"), container("demo-api","127.0.0.2"),
        container("dns-demo","127.0.0.1","udp"), container("test-v6","::"),
        container("archive-web",state="exited"),container("monitor",mode="host")]
    api.inspect_container.return_value = dict(HostConfig=dict(PortBindings={
        "8081/tcp":[dict(HostIp="127.0.0.1",HostPort="8080")],
        "8082/tcp":[dict(HostIp="",HostPort="")]}))
    api.networks.return_value = [
        dict(Name="bridge",Id="bridge-id",Driver="bridge",IPAM=dict(Config=[
            dict(Subnet="172.17.0.0/16",Gateway="172.17.0.1"),dict(Subnet="fd00::/64")])),
        dict(Name="host",Id="host-id",Driver="host"),
        dict(Name="app-internal",Driver="bridge",Internal=True)]
    return api


class Inventory(TestCase):
    def test_mapping(self):
        api=fixture()
        rows, partial=ports(api)
        self.assertFalse(partial)
        api.inspect_container.assert_called_once_with("archive-web")
        self.assertEqual([r["name"] for r in rows if r["peers"]],["archive-web","zabbix-web"])
        self.assertEqual(len([r for r in rows if r["kind"]=="shared"]),1)
        self.assertNotIn("do-not-display",str(rows))
        api.containers.return_value[0]["Ports"][0]["IP"]="0.0.0.0"
        self.assertEqual(next(r for r in ports(api)[0] if r["name"]=="zabbix-web")["peers"],
                         {"demo-api","archive-web"})

    def test_partial(self):
        api=fixture()
        api.inspect_container.side_effect=docker.errors.NotFound("gone")
        rows, partial=ports(api)
        self.assertTrue(partial)
        self.assertFalse(any(r["kind"]=="saved" for r in rows))

    def test_networks(self):
        api=fixture()
        rows=networks(api)
        api.containers.assert_called_once_with(all=True)
        self.assertEqual(len(rows[0]["links"]),5)
        self.assertEqual(rows[0]["subnets"][1],("fd00::/64",None))
        self.assertTrue(rows[-1]["internal"])
        self.assertNotIn("do-not-display",str(rows))
