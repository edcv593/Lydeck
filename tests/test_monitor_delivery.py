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

    def test_history_redaction_and_retention(self):
        import requests
        from urllib.error import HTTPError
        self.emit.side_effect = [True]*100 + [requests.Timeout("private-token"),
                                             HTTPError("private-url",429,"private-message",{},None)]
        for _ in range(102):
            delivery.attempt(self.m,"telegram","private-address","test","private-body")
        rows = delivery.recent(self.m)
        self.assertEqual(len(rows),100)
        self.assertIn("限流",rows[0]["reason"])
        self.assertIn("超时",rows[1]["reason"])
        self.assertTrue(rows[2]["ok"])
        self.assertNotIn(b"private-", (self.m.data/"delivery.sqlite").read_bytes())

    def test_history_write_failure_does_not_retry_success(self):
        (self.m.data/"delivery.sqlite").mkdir()
        for _ in range(2):
            self.scan({"cpu":{"cpu":"high"}})
        self.emit.assert_called_once()

    def test_history_auth_and_subscription(self):
        from tests.test_web import center
        center.worker_started=True
        client=center.app.test_client()
        self.assertEqual(client.get("/notifications/history").status_code,401)
        with patch.object(center,"data",self.m.data), patch("delivery.endpoint",return_value="test"), patch("delivery.settings",return_value={"events":["cpu"]}):
            self.assertEqual(delivery.send(center,"memory","hidden"),{})
            self.assertEqual(delivery.recent(center),[])
            delivery.send(center,"cpu","hidden")
            response=client.get("/notifications/history",auth=("admin","test-only"))
            self.assertCountEqual([row["channel"] for row in response.json["records"]], delivery.ALL_CHANNELS.keys())
            self.assertNotIn("hidden",response.text)

    def test_backoff_and_suppression(self):
        issue = {"cpu": {"cpu": "CPU使用率达到 90% · 当前 95.0%"}}
        self.emit.side_effect = [TimeoutError(), TimeoutError(), True]
        delivery.reconcile(self.m, "feishu", self.cfg, issue, now=1000)
        delivery.reconcile(self.m, "feishu", self.cfg, issue, now=1030)
        self.assertEqual(self.emit.call_count, 2)
        # During 60s cooldown (1030 + 60 = 1090), retries are suppressed and counted
        delivery.reconcile(self.m, "feishu", self.cfg, issue, now=1060)
        self.assertEqual(self.emit.call_count, 2)
        summary = delivery.failure_summary(self.m, now=1060)
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["consecutive_failures"], 2)
        self.assertEqual(summary[0]["suppressed"], 1)
        self.assertEqual(summary[0]["next_retry_in"], 30)
        # After cooldown expires, retry succeeds and clears backoff
        delivery.reconcile(self.m, "feishu", self.cfg, issue, now=1090)
        self.assertEqual(self.emit.call_count, 3)
        after = delivery.failure_summary(self.m, now=1090)
        self.assertEqual(after[0]["consecutive_failures"], 0)
        self.assertEqual(after[0]["next_retry_in"], 0)

    def test_history_includes_aggregated_summary(self):
        from tests.test_web import center
        center.worker_started = True
        client = center.app.test_client()
        self.emit.side_effect = [TimeoutError("secret-url"), TimeoutError("secret-url")]
        issue = {"cpu": {"cpu": "CPU high"}}
        with patch.object(center, "data", self.m.data):
            delivery.reconcile(center, "feishu", self.cfg, issue, now=2000)
            delivery.reconcile(center, "feishu", self.cfg, issue, now=2030)
            response = client.get("/notifications/history", auth=("admin", "test-only"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json["records"]), 2)
            self.assertEqual(len(response.json["summary"]), 1)
            self.assertEqual(response.json["summary"][0]["channel"], "feishu")
            self.assertEqual(response.json["summary"][0]["consecutive_failures"], 2)
            self.assertNotIn("secret-url", response.text)
