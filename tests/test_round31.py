import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import delivery
import monitor
from tests.test_web import center


class Round31ThresholdTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)

    def test_reject_fractional_or_malformed_thresholds(self):
        for value in ([80], dict(cpu=80.5, memory=80, disk=90)):
            with self.assertRaises(ValueError):
                monitor.save_thresholds(self.data, value)
        self.assertFalse((self.data/"monitor-thresholds.json").exists())

    def test_load_save_and_validation(self):
        self.assertEqual(monitor.load_thresholds(self.data), {"cpu": 90, "memory": 90, "disk": 90})
        saved = monitor.save_thresholds(self.data, {"cpu": "75", "memory": 80, "disk": 85})
        self.assertEqual(saved, {"cpu": 75, "memory": 80, "disk": 85})
        self.assertEqual(monitor.load_thresholds(self.data), saved)
        with self.assertRaises(ValueError):
            monitor.save_thresholds(self.data, {"cpu": 40, "memory": 80, "disk": 85})
        with self.assertRaises(ValueError):
            monitor.save_thresholds(self.data, {"cpu": 75, "memory": 100, "disk": 85})

    def test_snapshot_and_delivery_use_custom_thresholds(self):
        monitor.save_thresholds(self.data, {"cpu": 70, "memory": 75, "disk": 80})
        readings = iter([{"cpu": (100, 0), "memory": (80, 100), "disk": (82, 100)}])
        m = monitor.Monitor(self.data, lambda: next(readings, {"cpu": (200, 20), "memory": (80, 100), "disk": (82, 100)}))
        m.sample(now=100)
        snap = m.snapshot("live", now=105)
        self.assertEqual(snap["thresholds"], {"cpu": 70, "memory": 75, "disk": 80})
        self.assertTrue(any("数据分区使用率达到 80%" in line for line in snap["alerts"]))
        obs = delivery.observations(snap, None)
        self.assertIn("80%", obs["disk"]["disk"])

    def test_threshold_endpoint_auth_and_update(self):
        center.worker_started = True
        client = center.app.test_client()
        self.assertEqual(client.post("/docker/monitor-thresholds", data={"cpu": 80, "memory": 80, "disk": 85}).status_code, 401)
        client.get("/login")
        with client.session_transaction() as sess:
            login_csrf = sess["csrf"]
        login_res = client.post("/login", data={"username": "admin", "password": "test-only", "csrf": login_csrf})
        self.assertEqual(login_res.status_code, 303)
        with client.session_transaction() as sess:
            token = sess["csrf"]
        sampler = center.app.extensions["monitor"]
        with patch.object(sampler, "data", self.data):
            no_csrf = client.post("/docker/monitor-thresholds", data={"cpu": 78, "memory": 82, "disk": 88})
            self.assertEqual(no_csrf.status_code, 403)
            bad = client.post("/docker/monitor-thresholds", data={"cpu": 10, "memory": 80, "disk": 85, "csrf": token})
            self.assertEqual(bad.status_code, 400)
            ok = client.post("/docker/monitor-thresholds", data={"cpu": 78, "memory": 82, "disk": 88, "csrf": token})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json["thresholds"], {"cpu": 78, "memory": 82, "disk": 88})
            self.assertEqual(monitor.load_thresholds(self.data), {"cpu": 78, "memory": 82, "disk": 88})
