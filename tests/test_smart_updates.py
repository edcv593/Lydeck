import sqlite3
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, MagicMock

import smart_updates as s
import update_policy as policy


def container(name="web", deps=""):
    return NS(name=name, id="id-"+name, attrs={}, labels={
        "com.docker.compose.project":"demo","com.docker.compose.service":name,
        "com.docker.compose.depends_on":deps})


class SmartUpdates(unittest.TestCase):
    def test_versions(self):
        for tag, expected in [("1.2.4","补丁"),("1.3.0","小版本"),("2.0.0","大版本"),
                              ("2.0.0-rc1","测试版"),("1.2.4-alpine","需核对"),("latest","需核对")]:
            self.assertEqual(s.classify("1.2.3",tag),expected)

    def test_observation(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        c = container()
        p = dict(min_free_mb=0,observe_hours=24)
        def gate():
            return s.gate(p,c,".",s.evidence(db,c,"app"))
        self.assertTrue(gate())
        with patch.object(s.time,"time",return_value=10):
            s.observe(db,c,"app","有更新","a")
            self.assertTrue(gate())
        with patch.object(s.time,"time",return_value=86410):
            s.observe(db,c,"app","有更新","a")
            self.assertFalse(gate())
            s.observe(db,c,"app","有更新","b")
            self.assertTrue(gate())
            c.id = "changed"
            self.assertIsNone(s.evidence(db,c,"app"))

    def test_risk(self):
        c = container()
        for host in [{"NetworkMode":"host"},{"CapAdd":["SYS_ADMIN"]},{"Privileged":True}]:
            c.attrs = {"HostConfig":host}
            self.assertTrue(s.gate({},c,".",None))
        c.attrs = {"Mounts":[{"Source":"/var/run/docker.sock","RW":False}]}
        self.assertTrue(s.gate({},c,".",None))
        c.attrs = {}
        with patch.object(s.shutil,"disk_usage",return_value=NS(free=1)):
            self.assertIn("空间",s.gate({},c,".",None))

    def test_queue(self):
        self.assertEqual([c.name for c in s.ordered([container("web","db:service_healthy:true"),
                         container("db","cache"),container("cache")])],["cache","db","web"])
        self.assertEqual(policy.normalize_policy(dict(scan_workers=100))["scan_workers"],6)

    def test_batch(self):
        token = s.batch.set({})
        self.addCleanup(s.batch.reset,token)
        engine = MagicMock()
        engine.images.get.return_value = NS(id="1")
        s.remember("ref","digest",NS(id="1"))
        self.assertTrue(s.reusable(engine,"ref","digest"))
        self.assertFalse(s.reusable(engine,"ref","new"))
        engine.images.get.return_value = NS(id="2")
        self.assertFalse(s.reusable(engine,"ref","digest"))

    def test_preview_read_only(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("PRAGMA query_only=ON")
        cached = ("app:1.0.0",111,dict(state="有更新",tags=["1.1.0","2.0.0"]))
        result = s.describe(db,container(),dict(observe_hours=24,min_free_mb=0),".",cached[0],cached)
        self.assertEqual(len(result["candidates"]),2)
        self.assertTrue(result["hold"])
