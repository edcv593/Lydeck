"""R105 verification: tag_locks (major/minor/patch/regex), per-registry rate-limit backoff, and image size delta."""
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import discovery
import update_policy
import updates


class R105PolicyBackoffSizeTests(unittest.TestCase):
    def test_tag_locks_normalization_and_matching(self):
        norm = update_policy.normalize_policy({
            "auto_update_enabled": True,
            "tag_locks": {
                "nginx": {"mode": "minor"},
                "redis": {"mode": "major"},
                "api": {"mode": "regex", "pattern": r"^1\.\d+-alpine$"},
                "bad": {"mode": "regex", "pattern": "[unclosed"},
            },
        })
        self.assertIn("nginx", norm["tag_locks"])
        self.assertIn("redis", norm["tag_locks"])
        self.assertIn("api", norm["tag_locks"])
        self.assertNotIn("bad", norm["tag_locks"])

        ok1, _ = update_policy.can_auto_update(
            norm, None, "nginx", current_ref="nginx:1.25.1", target_tag="1.25.4", update_kind="upgrade"
        )
        ok2, reason2 = update_policy.can_auto_update(
            norm, None, "nginx", current_ref="nginx:1.25.1", target_tag="1.26.0", update_kind="upgrade"
        )
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("1.25.x", reason2)

        ok3, reason3 = update_policy.can_auto_update(
            norm, None, "api", current_ref="my/api:1.0-alpine", target_tag="1.2-debian", update_kind="upgrade"
        )
        self.assertFalse(ok3)
        self.assertIn("正则", reason3)

    def test_per_registry_rate_limit_backoff_isolation(self):
        with discovery._cooldown_lock:
            discovery._registry_cooldowns.clear()
        now = int(time.time())
        until = discovery.record_registry_backoff("ghcr.io", {"error_code": "rate_limited", "attempt": 2})
        self.assertGreaterEqual(until, now + 115)
        self.assertGreater(discovery.registry_cooldown("ghcr.io"), time.time())
        self.assertEqual(discovery.registry_cooldown("quay.io"), 0.0)
        cds = discovery.active_registry_cooldowns()
        self.assertIn("ghcr.io", cds)
        self.assertNotIn("quay.io", cds)

        # Success clears cooldown for that registry only
        discovery.record_registry_backoff("ghcr.io", {"failed": False})
        self.assertEqual(discovery.registry_cooldown("ghcr.io"), 0.0)

    def test_image_details_calculates_size_delta(self):
        fake_img = SimpleNamespace(
            id="sha256:local123",
            attrs={
                "Os": "linux",
                "Architecture": "arm64",
                "Size": 100 * 1024 * 1024,
                "Config": {"Labels": {}},
                "Descriptor": {"digest": "sha256:local123"},
            },
        )
        fake_c = SimpleNamespace(image=fake_img)
        fake_tag_data = {
            "last_updated": "2026-12-15T10:00:00Z",
            "images": [{"os": "linux", "architecture": "arm64", "digest": "sha256:remote456", "size": 110 * 1024 * 1024}],
        }
        with patch.object(updates.dockerhub, "read", return_value=fake_tag_data):
            info = updates.image_details(fake_c, "library/nginx:1.25", target_tag="1.26")
        self.assertEqual(info["size_delta"], 10 * 1024 * 1024)
        self.assertEqual(info["size_delta_pct"], 10.0)


if __name__ == "__main__":
    unittest.main()
