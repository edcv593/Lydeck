import unittest
from types import SimpleNamespace
import discovery
import takeover
import updates
from update_center import reason


class ImageDefaults(unittest.TestCase):
    old = dict(Entrypoint=["python", "/opt/avdb/launcher/avdb_launcher.py"], Cmd=["uvicorn"])
    new = dict(Entrypoint=["/app/avdb-launcher"], Cmd=None)

    def test_update_and_reverse(self):
        cfg = self.old.copy()
        takeover.inherit_startup(cfg, self.old, self.new)
        self.assertEqual(cfg, self.new)
        takeover.inherit_startup(cfg, self.new, self.old)
        self.assertEqual(cfg, self.old)

    def test_avdb_probe_upgrade_and_rollback(self):
        old = dict(self.old, Healthcheck=dict(Test=["CMD", "python", "-m", "app.healthcheck"],
                                              Interval=5000000000, Retries=6, Timeout=8000000000))
        new = dict(self.new, Healthcheck=dict(Test=["CMD", "/app/avdb", "-healthcheck", "127.0.0.1:8000"],
                                              Interval=30000000000, Retries=3, Timeout=5000000000))
        cfg = old.copy()
        takeover.inherit_startup(cfg, old, new)
        self.assertEqual(cfg, new)
        takeover.inherit_startup(cfg, new, old)
        self.assertEqual(cfg, old)

    def test_preserve_probe_overrides(self):
        old = {"Healthcheck": dict(Test=["CMD", "old"], Retries=6)}
        new = {"Healthcheck": dict(Test=["CMD", "new"], Retries=3)}
        for test in (["NONE"], ["CMD-SHELL", "custom"]):
            cfg = {"Healthcheck": dict(Test=test, Retries=8)}
            takeover.inherit_healthcheck(cfg, old, new)
            self.assertEqual(cfg["Healthcheck"], dict(Test=test, Retries=8))
        cfg = {"Healthcheck": dict(old["Healthcheck"], Retries=8)}
        takeover.inherit_healthcheck(cfg, old, new)
        self.assertEqual(cfg["Healthcheck"], dict(Test=["CMD", "new"], Retries=8))
        self.assertEqual(new["Healthcheck"]["Retries"], 3)

    def test_added_removed_probe(self):
        cfg = {}
        image = {"Healthcheck": dict(Test=["CMD", "probe"])}
        takeover.inherit_healthcheck(cfg, {}, image)
        self.assertEqual(cfg, image)
        takeover.inherit_healthcheck(cfg, image, {})
        self.assertNotIn("Healthcheck", cfg)

    def test_custom(self):
        cfg = dict(self.old, Cmd=["custom"])
        takeover.inherit_startup(cfg, self.old, self.new)
        self.assertEqual(cfg, dict(self.new, Cmd=["custom"]))
        cfg = dict(Entrypoint=["custom"], Cmd=None)
        takeover.inherit_startup(cfg, self.new, self.old)
        self.assertEqual(cfg, dict(Entrypoint=["custom"], Cmd=None))
        with self.assertRaises(ValueError):
            takeover.inherit_startup(self.old.copy(), self.old, {})

    def test_local(self):
        labels = {"com.docker.compose.project":"lydeck-relay", "com.docker.compose.service":"relay"}
        c = SimpleNamespace(attrs={"Config":{"Labels":labels}},
                            image=SimpleNamespace(attrs={"Config":{"Labels":labels.copy()}, "RepoDigests":["local@sha256:abc"]}))
        ref = "lydeck-relay-relay"
        self.assertEqual(updates.check(c, ref)[0], "本地镜像")
        self.assertFalse(discovery.resolve(None, c, ref, {})["failed"])
        self.assertFalse(updates.local_build(c, "org/" + ref))
        c.image.attrs["Config"]["Labels"].clear()
        self.assertFalse(updates.local_build(c, ref))

    def test_error(self):
        self.assertIn("启动程序", reason('exec: "python": executable file not found in $PATH'))
        self.assertIn("镜像或标签", reason("manifest unknown"))
