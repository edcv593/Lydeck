"""R95-R96 verification: Notification quiet-hours/dedup/retry and Config migration/path-mapping/rollback."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
import os
from unittest.mock import patch

import delivery
import system_admin


class _MockWebhookHandler(BaseHTTPRequestHandler):
    received = []
    status_code = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        type(self).received.append({"path": self.path, "body": body})
        self.send_response(type(self).status_code)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return


def _cst_ts(hour, minute):
    dt = datetime(2026, 12, 15, hour, minute, tzinfo=timezone(timedelta(hours=8)))
    return dt.timestamp()


class R95NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = types.SimpleNamespace(data=Path(self.tmp.name), app=None, telegram_config=lambda: None)
        delivery._merge_cache.clear()
        _MockWebhookHandler.received = []
        _MockWebhookHandler.status_code = 200
        self.enterContext(patch.dict(os.environ, {"no_proxy": "127.0.0.1,localhost"}))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockWebhookHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        # Configure local mock webhook channel only (never external)
        (self.m.data / "push-webhook.json").write_text(
            json.dumps({
                "url": f"http://127.0.0.1:{self.port}/hook",
                "events": ["upgrade", "failure", "backup", "container", "recovered"],
            }),
            encoding="utf-8",
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        delivery._merge_cache.clear()
        self.tmp.cleanup()

    def test_cross_midnight_quiet_hours_and_critical_bypass(self):
        delivery.save_policy(self.m, {
            "quiet_enabled": True,
            "quiet_start": "23:00",
            "quiet_end": "07:00",
            "allow_critical_in_quiet": True,
            "merge_window_seconds": 0,
        })
        # 23:30 CST -> normal event blocked, critical allowed
        self.assertEqual(delivery.send(self.m, "upgrade", "normal update", now_ts=_cst_ts(23, 30)), {})
        self.assertEqual(len(_MockWebhookHandler.received), 0)

        res_crit = delivery.send(self.m, "failure", "critical disk error", now_ts=_cst_ts(2, 15))
        self.assertTrue(res_crit.get("webhook"))
        self.assertEqual(len(_MockWebhookHandler.received), 1)

        # Disable critical bypass -> critical blocked at 02:20 CST
        delivery.save_policy(self.m, {"allow_critical_in_quiet": False})
        self.assertEqual(delivery.send(self.m, "failure", "another critical", now_ts=_cst_ts(2, 20)), {})
        self.assertEqual(len(_MockWebhookHandler.received), 1)

        # 08:30 CST -> outside quiet hours, normal event delivered
        res_day = delivery.send(self.m, "upgrade", "daytime update", now_ts=_cst_ts(8, 30))
        self.assertTrue(res_day.get("webhook"))
        self.assertEqual(len(_MockWebhookHandler.received), 2)

    def test_merge_and_post_restart_deduplication(self):
        delivery.save_policy(self.m, {
            "quiet_enabled": False,
            "merge_window_seconds": 120,
        })
        t0 = _cst_ts(10, 0)
        first = delivery.send(self.m, "failure", "container api crashed", now_ts=t0)
        self.assertTrue(first.get("webhook"))
        self.assertEqual(len(_MockWebhookHandler.received), 1)

        # Simulate process restart by clearing in-memory _merge_cache
        delivery._merge_cache.clear()
        second = delivery.send(self.m, "failure", "container api crashed", now_ts=t0 + 45)
        self.assertEqual(second, {})
        self.assertEqual(len(_MockWebhookHandler.received), 1)

        # After merge window expires, delivery resumes
        third = delivery.send(self.m, "failure", "container api crashed", now_ts=t0 + 125)
        self.assertTrue(third.get("webhook"))
        self.assertEqual(len(_MockWebhookHandler.received), 2)

    def test_exponential_backoff_retry_and_recovery(self):
        cfg = {
            "url": f"http://127.0.0.1:{self.port}/hook",
            "events": ["container", "recovered"],
        }
        _MockWebhookHandler.status_code = 500
        t0 = 1765760000
        delivery.reconcile(self.m, "webhook", cfg, {"container": {"c1": "web · exited"}}, now=t0)
        state0 = delivery._read_alert_state(self.m, "webhook")
        self.assertEqual(state0["_backoff"]["failures"], 1)
        self.assertEqual(state0["_backoff"]["next_retry"], 0)
        delivery.reconcile(self.m, "webhook", cfg, {"container": {"c1": "web · exited"}}, now=t0 + 1)
        state1 = delivery._read_alert_state(self.m, "webhook")
        self.assertEqual(state1["_backoff"]["failures"], 2)
        next_retry = state1["_backoff"]["next_retry"]
        self.assertGreater(next_retry, t0 + 1)

        # During cooling window, suppressed increments without hitting mock server
        before_hits = len(_MockWebhookHandler.received)
        delivery.reconcile(self.m, "webhook", cfg, {"container": {"c1": "web · exited"}}, now=t0 + 5)
        state2 = delivery._read_alert_state(self.m, "webhook")
        self.assertEqual(state2["_backoff"]["suppressed"], 1)
        self.assertEqual(len(_MockWebhookHandler.received), before_hits)

        # Once cooling expires and mock returns 200, backoff clears
        _MockWebhookHandler.status_code = 200
        delivery.reconcile(self.m, "webhook", cfg, {"container": {"c1": "web · exited"}}, now=next_retry + 1)
        state3 = delivery._read_alert_state(self.m, "webhook")
        self.assertNotIn("_backoff", state3)
        self.assertIn("c1", state3.get("container", {}))


class R96MigrationTests(unittest.TestCase):
    def setUp(self):
        self.src_tmp = tempfile.TemporaryDirectory()
        self.dst_tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.src_tmp.name)
        self.dst = Path(self.dst_tmp.name)

    def tearDown(self):
        self.src_tmp.cleanup()
        self.dst_tmp.cleanup()

    def test_path_mapping_conflict_preview_secret_preservation_and_atomic_rollback(self):
        # Seed source instance
        system_admin.save_global_settings(self.src, {"theme": "dark", "default_data_dir": "/srv/old-data"})
        (self.src / "automation-tasks.json").write_text(json.dumps([
            {"id": "t1", "name": "nightly-backup", "target": "/srv/old-data/backups", "cron": "0 2 * * *"}
        ]), encoding="utf-8")
        (self.src / "nodes.json").write_text(json.dumps([
            {"id": "n1", "name": "SG Node", "endpoint": "https://sg.example.com", "token": "src-secret-tok"}
        ]), encoding="utf-8")
        (self.src / "remote-backups.json").write_text(json.dumps([
            {"id": "r1", "name": "S3", "type": "s3", "endpoint": "https://s3.example.com", "prefix": "/srv/old-data/s3", "secret_key": "src-s3-secret"}
        ]), encoding="utf-8")
        (self.src / "users.json").write_text(json.dumps([
            {"username": "ops", "role": "operator", "enabled": True, "password_hash": "pbkdf2:src-hash"}
        ]), encoding="utf-8")

        bundle = system_admin.export_system_bundle(self.src)
        dumped = json.dumps(bundle)
        self.assertTrue(bundle["secrets_redacted"])
        self.assertNotIn("src-secret-tok", dumped)
        self.assertNotIn("src-s3-secret", dumped)
        self.assertNotIn("pbkdf2:src-hash", dumped)

        # Seed target instance with existing secrets & conflicting IDs
        system_admin.save_global_settings(self.dst, {"theme": "light", "default_data_dir": "/var/lib/dm"})
        (self.dst / "nodes.json").write_text(json.dumps([
            {"id": "n1", "name": "Old SG", "endpoint": "https://sg.example.com", "token": "dst-keep-tok"}
        ]), encoding="utf-8")
        (self.dst / "remote-backups.json").write_text(json.dumps([
            {"id": "r1", "name": "Old S3", "type": "s3", "endpoint": "https://s3.example.com", "secret_key": "dst-keep-s3"}
        ]), encoding="utf-8")
        (self.dst / "users.json").write_text(json.dumps([
            {"username": "ops", "role": "viewer", "enabled": True, "password_hash": "pbkdf2:dst-keep-hash"}
        ]), encoding="utf-8")

        pmap = {"/srv/old-data": "/mnt/nas/docker-data"}
        preview = system_admin.preview_import_bundle(self.dst, bundle, path_map=pmap)
        self.assertTrue(preview["valid"])
        conflict_sections = {c["section"] for c in preview["conflicts"]}
        self.assertTrue({"global_settings", "nodes", "remote_backups", "users"}.issubset(conflict_sections))
        self.assertEqual(len(preview["path_mappings"]), 3)

        # Apply migration with path mapping
        res = system_admin.apply_import_bundle(self.dst, bundle, path_map=pmap)
        self.assertIn("remote_backups", res["applied"])
        self.assertIn("users", res["applied"])
        self.assertEqual(system_admin.load_global_settings(self.dst)["default_data_dir"], "/mnt/nas/docker-data")
        dst_tasks = json.loads((self.dst / "automation-tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(dst_tasks[0]["target"], "/mnt/nas/docker-data/backups")
        dst_nodes = json.loads((self.dst / "nodes.json").read_text(encoding="utf-8"))
        self.assertEqual(dst_nodes[0]["token"], "dst-keep-tok")
        dst_remotes = json.loads((self.dst / "remote-backups.json").read_text(encoding="utf-8"))
        self.assertEqual(dst_remotes[0]["secret_key"], "dst-keep-s3")
        self.assertEqual(dst_remotes[0]["prefix"], "/mnt/nas/docker-data/s3")
        dst_users = json.loads((self.dst / "users.json").read_text(encoding="utf-8"))
        self.assertEqual(dst_users[0]["password_hash"], "pbkdf2:dst-keep-hash")

        # Source instance remains completely intact
        self.assertEqual(system_admin.load_global_settings(self.src)["default_data_dir"], "/srv/old-data")
        self.assertEqual(json.loads((self.src / "nodes.json").read_text(encoding="utf-8"))[0]["token"], "src-secret-tok")

        # Atomic rollback on mid-import failure
        bad_bundle = json.loads(json.dumps(bundle))
        bad_bundle["sections"]["global_settings"]["default_data_dir"] = "/tmp/should-rollback"
        bad_bundle["sections"]["users"] = ["corrupted-user-entry"]
        bad_bundle["checksum"] = system_admin._canonical_checksum(bad_bundle["sections"])
        with self.assertRaises(ValueError):
            system_admin.apply_import_bundle(self.dst, bad_bundle)
        # Target global_settings must have rolled back to /mnt/nas/docker-data
        self.assertEqual(system_admin.load_global_settings(self.dst)["default_data_dir"], "/mnt/nas/docker-data")

        # Explicit snapshot rollback restores pre-import state
        rb = system_admin.rollback_import_snapshot(self.dst, res["snapshot"])
        self.assertIn("global_settings", rb["applied"])
        self.assertEqual(system_admin.load_global_settings(self.dst)["default_data_dir"], "/var/lib/dm")


if __name__ == "__main__":
    unittest.main()
