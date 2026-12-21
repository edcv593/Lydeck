import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
import monitor
from tests.test_web import center


class Round37DashboardUpgradeTests(TestCase):
    def test_net_rate_calculation_and_reset_guard(self):
        self.assertEqual(monitor.net_rate([1000, 2000], [6000, 4500], 5), [1000.0, 500.0])
        self.assertIsNone(monitor.net_rate([6000, 2000], [1000, 4500], 5))
        self.assertIsNone(monitor.net_rate([1000, 2000], [6000, 4500], 20))
        self.assertIsNone(monitor.net_rate(None, [6000, 4500], 5))

    def test_monitor_snapshot_exposes_net_rate(self):
        with tempfile.TemporaryDirectory() as folder:
            readings = iter([
                {"cpu": (100, 50), "memory": (50, 100), "disk": (40, 100), "net": [10000, 5000]},
                {"cpu": (200, 100), "memory": (50, 100), "disk": (40, 100), "net": [35000, 15000]},
            ])
            m = monitor.Monitor(Path(folder), lambda: next(readings))
            m.sample(now=100)
            self.assertIsNone(m.snapshot("live", now=101)["net_rate"])
            m.sample(now=105)
            snap = m.snapshot("live", now=106)
            self.assertEqual(snap["net_rate"], [5000.0, 2000.0])

    def test_dashboard_page_renders_net_io_and_capacity_bars(self):
        center.worker_started = True
        client = center.app.test_client()
        fake_docker = MagicMock()
        fake_docker.api.info.return_value = {
            "OperatingSystem": "Linux", "Architecture": "aarch64",
            "KernelVersion": "6.8", "Driver": "overlay2",
            "Name": "osaka", "ServerVersion": "27.0", "NCPU": 4,
        }
        fake_docker.api.containers.return_value = []
        fake_docker.api.images.return_value = []
        fake_docker.api.volumes.return_value = {"Volumes": []}
        fake_docker.api.networks.return_value = []
        fake_docker.events.return_value = MagicMock(__iter__=lambda s: iter([]))
        with patch("console_views.docker.from_env", return_value=fake_docker):
            res = client.get("/docker/dashboard", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="net-io"', html)
        self.assertEqual(html.count('class="meter-bar"'), 3)
        self.assertEqual(html.count('class="meter-fill"'), 3)
