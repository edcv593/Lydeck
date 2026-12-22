import unittest
from unittest.mock import Mock, patch

import dockerhub
import net_accel


class RelayQuotaTests(unittest.TestCase):
    url = "https://hub.docker.com/v2/namespaces/caronc/repositories/apprise/tags/latest"

    def setUp(self):
        self.enterContext(patch.dict(net_accel._quota_until, clear=True))
        self.enterContext(patch.dict(dockerhub.cache, clear=True))
        self.enterContext(patch.object(dockerhub, "cooldown", 0))
        self.enterContext(patch.object(dockerhub, "last_request", 0))
        self.config = self.enterContext(patch.object(net_accel, "relay_config",
                                                    return_value=("https://relay.example", "test")))
        self.session = self.enterContext(patch.object(net_accel, "_relay_session")).return_value.__enter__.return_value
        self.response = Mock(status_code=429)
        self.response.json.return_value = {"ok": False, "message": "今日云端检测配额已达上限 (3)"}
        self.session.get.return_value = self.session.post.return_value = self.response

    def test_local_fallback(self):
        with (patch.object(dockerhub, "bearer", return_value=""),
              patch.object(net_accel, "proxy_map", return_value={}),
              patch.object(dockerhub.requests, "get") as get):
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"images": []}
            self.assertEqual(dockerhub.read(self.url), {"images": []})
            get.assert_called_once()
        self.assertEqual(dockerhub.cooldown, 0)
        self.assertIsNone(net_accel.relay_inspect("caronc/apprise"))
        self.session.post.assert_not_called()

    def test_reset_and_key_change(self):
        with patch.object(net_accel.time, "time", return_value=86399) as clock:
            self.assertIsNone(net_accel.relay_inspect("caronc/apprise"))
            self.assertIsNone(net_accel.relay_fetch_json(self.url))
            self.session.get.assert_not_called()
            self.session.get.return_value = Mock(status_code=200)
            self.session.get.return_value.json.return_value = {"ok": True}
            self.config.return_value = ("https://relay.example", "other")
            self.assertTrue(net_accel.relay_fetch_json(self.url)["ok"])
            self.config.return_value = ("https://relay.example", "test")
            clock.return_value = 86400
            self.assertTrue(net_accel.relay_fetch_json(self.url)["ok"])

    def test_structured_limit_and_routes(self):
        self.response.json.return_value = {"ok": False, "code": "inspect_quota_exhausted"}

        @net_accel.tracked_check
        def check():
            net_accel.relay_inspect("caronc/apprise")
            return {}

        self.assertEqual(check()["inspect_routes"], ["云中继", "中继额度用完"])
        self.assertEqual(check()["inspect_routes"], ["中继额度用完"])
        self.assertIsNone(net_accel._inspect_routes.get())

    def test_retry_window(self):
        import discovery
        failed = dict(failed=True, attempt=6, error_code="rate_limited")
        self.assertEqual(discovery.ttl(failed, 86400), 3600)
        failed["limit_until"] = 7500
        with patch.object(discovery, "registry_cooldown", return_value=0):
            self.assertEqual(discovery.retry_at("caronc/apprise", 1, failed), 7500)
        with patch.object(discovery, "registry_cooldown", return_value=8000):
            self.assertEqual(discovery.retry_at("caronc/apprise", 1, failed), 8000)

    def test_upstream_limit(self):
        self.response.json.return_value = {"message": "Too Many Requests"}
        with self.assertRaisesRegex(RuntimeError, "Docker Hub HTTP 429"):
            net_accel.relay_fetch_json(self.url)
        self.assertFalse(net_accel._quota_until)
