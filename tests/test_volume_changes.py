import copy
import unittest
from types import SimpleNamespace

import takeover


class VolumeChanges(unittest.TestCase):
    def setUp(self):
        def image(*paths):
            return SimpleNamespace(attrs={"Config":{"Volumes":dict.fromkeys(paths,{})}})
        self.old = image("/config","/logo","/media")
        self.new = image("/config","/data","/logs","/media")
        self.attrs = {"HostConfig":{}, "Mounts":[
            dict(Type="bind",Source="/srv/config",Destination=dest,RW=True,Propagation="rprivate")
            for dest in ("/config","/logo")]}
        self.c = SimpleNamespace(attrs=self.attrs,image=self.old)
        self.after = copy.deepcopy(self.attrs)
        self.after["Mounts"].extend(dict(Type="volume",Name=key*64,Destination=dest,RW=True,Driver="local")
                                    for key,dest in (("a","/data"),("b","/logs")))

    def test_allow_only_new_declared_volumes(self):
        self.assertEqual(takeover.volume_changes(self.c,self.new),
                         dict(added=["/data","/logs"],removed=["/logo"],pending=["/data","/logs"]))
        allowed = takeover.prepare_volumes(self.c,self.new,{}, {})
        self.assertFalse(takeover.mount_changes(self.attrs,self.after,allowed))
        self.after["Mounts"][-1]["Name"]="a"*64
        self.assertIn("/logs",takeover.mount_changes(self.attrs,self.after,allowed))
        self.assertIn("意外新增",takeover.mount_changes(self.attrs,self.after))

    def test_directory_diagnostics(self):
        for field,value,label in (("Source","/srv/other","来源"),("RW",False,"读写权限"),
                                  ("Propagation","rshared","传播模式")):
            changed=copy.deepcopy(self.attrs)
            changed["Mounts"][1][field]=value
            message=takeover.mount_changes(self.attrs,changed)
            self.assertIn("/logo",message)
            self.assertIn(label,message)
            self.assertNotIn("/srv",message)

    def test_protected_paths(self):
        for paths in ({"/config":"/srv/config"},{"/data":"/etc"},{"/logs":"/var/run/docker.sock"}):
            with self.assertRaises(ValueError):
                takeover.prepare_volumes(self.c,self.new,{"HostConfig":{}},paths)
        self.new.attrs["Config"]["Volumes"]["/config/hidden"]={}
        with self.assertRaises(ValueError):
            takeover.prepare_volumes(self.c,self.new,{},{})

    def test_host_binding(self):
        cfg={"HostConfig":{}}
        allowed=takeover.prepare_volumes(self.c,self.new,cfg,{"/data":"/srv/data"})
        self.assertEqual(cfg["HostConfig"]["Mounts"][0]["Target"],"/data")
        self.assertIn("/data",takeover.mount_changes(self.attrs,self.after,allowed))
        self.after["Mounts"][2]=dict(Type="bind",Destination="/data",Source="/srv/data",
                                    Propagation="rprivate",RW=True)
        self.assertFalse(takeover.mount_changes(self.attrs,self.after,allowed))
