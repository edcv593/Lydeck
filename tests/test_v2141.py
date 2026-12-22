from datetime import datetime
from io import BytesIO
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import store_compose
import update_policy


class ReleaseTests(unittest.TestCase):
    def test_schedule(self):
        now = datetime(2026, 12, 22, 3)
        self.assertTrue(update_policy.cron_due("0 3 * * *", now))
        self.assertEqual(update_policy.next_run("0 3 * * *", now), "2026-12-23T03:00")
        self.assertFalse(update_policy.normalize_policy({"auto_update_enabled":True})["auto_adopted"])
        with self.assertRaises(ValueError):
            update_policy.cron_due("61 3 * * *", now)

    def test_repo_root_fallback(self):
        missing = HTTPError("", 404, "missing", {}, None)
        spec = BytesIO(b"services:\n  web:\n    image: nginx:latest\n")
        with patch.object(store_compose, "urlopen", side_effect=[missing, spec]):
            result = store_compose.fetch_github_compose("https://github.com/example/demo")
            self.assertEqual(result["path"], "compose.yaml")

    def test_explicit_file_never_substituted(self):
        with patch.object(store_compose, "urlopen", side_effect=HTTPError("",404,"",{},None)) as fetch:
            with self.assertRaisesRegex(ValueError, "404"):
                store_compose.fetch_github_compose("https://github.com/example/demo/blob/main/custom.yml")
            self.assertEqual(fetch.call_count, 1)
