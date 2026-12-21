import copy
import unittest
from types import SimpleNamespace
import takeover


class NativeUpdateTests(unittest.TestCase):
    def setUp(self):
        self.attrs = dict(Id="a"*64, State={}, Config={"Image":"demo:1","Env":["A=$B=a"]},
            HostConfig={"NetworkMode":"custom","RestartPolicy":{"Name":"always"},
                        "Mounts":[{"Type":"volume","Target":"/other"}]},
            Mounts=[{"Type":"volume","Name":"anon","Destination":"/data","RW":True},
                    {"Type":"volume","Name":"named","Destination":"/other","RW":False}],
            NetworkSettings={"Ports":{"80/tcp":[{"HostIp":"127.0.0.1","HostPort":"34567"}]},
                             "Networks":{"custom":{"Aliases":["alias","a"*12],
                             "IPAMConfig":{"IPv4Address":"172.28.1.5"}},"other":{}}})

    def test_keep_mount_identity_and_addresses(self):
        original = copy.deepcopy(self.attrs)
        cfg = takeover.config(self.attrs,"demo:2")
        self.assertEqual(self.attrs,original)
        self.assertEqual(cfg["Env"],["A=$B=a"])
        self.assertEqual(cfg["HostConfig"]["Binds"],["anon:/data:rw"])
        self.assertEqual(cfg["HostConfig"]["Mounts"][0]["Source"],"named")
        self.assertEqual(cfg["HostConfig"]["PortBindings"],original["NetworkSettings"]["Ports"])
        eps = cfg["NetworkingConfig"]["EndpointsConfig"]
        self.assertEqual(set(eps),{"custom","other"})
        self.assertEqual(eps["custom"]["Aliases"],["alias"])
        self.assertEqual(eps["custom"]["IPAMConfig"]["IPv4Address"],"172.28.1.5")

    def test_disallow_auto_remove_and_detect_drift(self):
        c = SimpleNamespace(attrs=self.attrs,id="a"*64,name="example",labels={},status="running")
        before = takeover.fingerprint(c)
        c.attrs["Config"]["Env"]=["A=changed"]
        self.assertNotEqual(before,takeover.fingerprint(c))
        self.assertFalse(takeover.blocked(c))
        c.attrs["HostConfig"]["AutoRemove"]=True
        self.assertTrue(takeover.blocked(c))

