import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import delivery


class MonitorDelivery(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.m = SimpleNamespace(data=Path(folder.name))
        self.cfg = dict(url="https://example.test", events=["cpu", "container", "recovered"])
        mocked = patch("delivery.emit", return_value=True)
        self.emit = mocked.start()
        self.addCleanup(mocked.stop)

    def scan(self, current):
        delivery.reconcile(self.m, "feishu", self.cfg, current)

    def test_lifecycle(self):
        snapshot = dict(now=50, time=50, percent=[95, None, 91], alerts=["CPU使用率达到 90%", "数据分区使用率达到 90%"])
        self.scan(delivery.observations(snapshot, None))
        snapshot["percent"][0] = 99
        self.scan(delivery.observations(snapshot, None))
        snapshot.update(now=100, percent=[10, None, None])
        self.scan(delivery.observations(snapshot, None))
        self.assertEqual(self.emit.call_count, 1)
        snapshot.update(time=100, alerts=[])
        for _ in range(2):
            self.scan(delivery.observations(snapshot, None))
        self.assertEqual(self.emit.call_count, 2)
        self.assertIn("异常恢复", self.emit.call_args.args[-1])

    def test_container_failure_and_retry(self):
        issue = delivery.observations(None, [dict(Id="abc", State="restarting", Names=["/web"])])
        self.emit.side_effect = [False, True, True]
        self.scan(issue)
        self.scan(issue)
        self.scan(issue)
        self.scan(delivery.observations(None, None))
        self.scan(delivery.observations(None, []))
        self.assertEqual(self.emit.call_count, 3)
        self.assertIn("web", self.emit.call_args.args[-1])

    def test_opt_in(self):
        self.assertFalse(set(delivery.DEFAULT_EVENTS).intersection(delivery.ALERTS))
        self.cfg["events"] = ["cpu"]
        self.scan({"cpu":{"cpu":"high"}})
        self.scan({"cpu":{}})
        self.assertEqual(self.emit.call_count, 1)

    def test_independent_delivery(self):
        self.emit.side_effect = [True, TimeoutError(), True]
        current = {"container":{"a":"first", "b":"second"}}
        self.scan(current)
        self.scan(current)
        self.assertEqual(self.emit.call_count, 3)
        self.assertIn("second", self.emit.call_args.args[-1])
