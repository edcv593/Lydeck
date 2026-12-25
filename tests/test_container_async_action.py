"""Unit tests for background async container lifecycle actions (/docker/containers/batch/*)."""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))


class TestContainerAsyncBatchAction(unittest.TestCase):
    def test_async_restart_runs_in_background_and_updates_global_tasks(self):
        from tests.test_web import center

        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}

        self.assertEqual(client.get("/docker/tasks/status", headers=auth).status_code, 200)
        with client.session_transaction() as sess:
            csrf = sess["csrf"]

        fake_container = MagicMock()
        fake_container.id = "abc1234567890"
        fake_container.short_id = "abc123456789"
        fake_container.name = "moviepilot"
        fake_container.status = "running"
        fake_container.labels = {"com.docker.compose.project": "media"}

        fake_client = MagicMock()
        fake_client.containers.get.return_value = fake_container

        with patch("console_views.docker.from_env", return_value=fake_client):
            res = client.post(
                "/docker/containers/batch/restart",
                headers=auth,
                data={
                    "csrf": csrf,
                    "items": json.dumps([{"id": "abc1234567890", "name": "moviepilot", "state": "running"}]),
                },
            )
            self.assertEqual(res.status_code, 202)
            job = res.get_json()
            self.assertEqual(job["action"], "restart")
            self.assertEqual(job["total"], 1)

            # Wait briefly for daemon worker thread to finish
            deadline = time.time() + 5
            snap = {}
            while time.time() < deadline:
                snap = client.get("/docker/containers/batch/status", headers=auth).get_json()
                if snap.get("state") in ("done", "error"):
                    break
                time.sleep(0.05)

            self.assertEqual(snap.get("state"), "done")
            self.assertEqual(snap.get("ok"), 1)
            self.assertEqual(snap.get("failed"), 0)
            self.assertEqual(snap["items"][0]["status"], "ok")
            fake_container.restart.assert_called_once_with(timeout=15)

            gt = client.get("/docker/tasks/status", headers=auth).get_json()
            self.assertIn("container_action", gt)
            self.assertEqual(gt["container_action"]["id"], job["id"])


if __name__ == "__main__":
    unittest.main()
