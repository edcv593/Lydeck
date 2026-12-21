import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import multi_host


class Trial:
    old, new = "a" * 64, "b" * 64

    def __init__(self, ns, fault):
        self.ns, self.fault = ns, fault
        self.removed = []
        self.calls = []
        self.items = {self.old: dict(Id=self.old, Name="/sample", State={"Running": True},
                                     HostConfig={}, Image="sha256:orig")}
        ns["_match_targets"] = lambda targets: [(self.old[:12], "sample", "demo:1", "")]
        ns["_inspect_container"] = lambda cid: self.items[self.old if cid == self.old[:12] else cid]

    def original_running(self):
        return self.items[self.old]["Name"] == "/sample" and self.items[self.old]["State"]["Running"]

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        op, key = cmd[1:3]
        result = SimpleNamespace(returncode=0, stdout="")
        if self.fault == op or (op == "start" and self.fault == "restore"):
            result.returncode = 1
        elif op == "create":
            result.stdout = self.new
            self.items[self.new] = dict(Id=self.new, Name="/" + cmd[3], State={"Running": False})
            if self.fault == "mount":
                self.items[self.new]["Mounts"] = [dict(Type="volume", Source="other", Destination="/data", RW=True)]
        elif op == "rm":
            self.removed.append(cmd[-1])
            del self.items[cmd[-1]]
        elif op == "rename":
            self.items[key]["Name"] = "/" + cmd[-1]
            if self.fault == "timeout" and cmd[-1] != "sample":
                raise self.ns["subprocess"].TimeoutExpired(cmd, 15)
        elif op in ("stop", "start"):
            self.items[key]["State"]["Running"] = op == "start"
            if self.fault == "unhealthy" and key == self.new:
                self.items[key]["State"]["Health"] = {"Status": "unhealthy"}
        return result

    def execute(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tempfile, "tempdir", tmp), patch.object(
                self.ns["subprocess"], "run", side_effect=self.run):
            return self.ns["_execute_updates"](["sample"])


class Recovery(unittest.TestCase):
    def trial(self, fault):
        ns = {}
        with patch.dict(os.environ, {"DM_AGENT_TOKEN": "test"}):
            exec(multi_host.agent_script(), ns)
        return Trial(ns, fault)

    def test_faults_never_remove_original(self):
        for fault in ("pull", "create", "stop", "rename", "timeout", "unhealthy", "mount"):
            with self.subTest(fault=fault):
                t = self.trial(fault)
                code, status = t.execute()
                self.assertEqual(code, 409)
                self.assertTrue(t.original_running())
                self.assertTrue(set(t.removed) <= {t.new})
                self.assertEqual(status["rolled_back"], fault in ("stop", "rename", "timeout", "unhealthy"))
                if fault in ("pull", "create", "mount"):
                    self.assertFalse(any(c[1] == "stop" for c in t.calls))

    def test_restore_failure_visible(self):
        t = self.trial("restore")
        code, status = t.execute()
        self.assertEqual(code, 409)
        self.assertFalse(status["rolled_back"])
        self.assertIn(t.old, t.items)

    def test_success(self):
        t = self.trial(None)
        self.assertEqual(t.execute()[0], 200)
        self.assertEqual(t.removed, [t.old])
        self.assertEqual(t.items[t.new]["Name"], "/sample")

    def test_auto_remove_blocked(self):
        t = self.trial(None)
        t.items[t.old]["HostConfig"]["AutoRemove"] = True
        self.assertEqual(t.execute()[0], 409)
        self.assertFalse(t.calls)

    def test_busy(self):
        t = self.trial(None)
        with t.ns["_update_lock"]:
            self.assertEqual(t.execute()[1]["status"], "busy")
        self.assertFalse(t.calls)
