"""R102-R103 verification: alert alias enrichment and per-node/project/container channel mute routing."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import types
import unittest
import os
from unittest.mock import patch

import container_meta
import delivery


class _MockReceiver(BaseHTTPRequestHandler):
    hits = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        type(self).hits.append({"path": self.path, "body": body})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return


class R102R103Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = types.SimpleNamespace(data=Path(self.tmp.name), app=None, telegram_config=lambda: None)
        delivery._merge_cache.clear()
        _MockReceiver.hits = []
        self.enterContext(patch.dict(os.environ, {"no_proxy": "127.0.0.1,localhost"}))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _MockReceiver)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        delivery._merge_cache.clear()
        self.tmp.cleanup()

    def test_r102_observations_enriches_container_alerts_with_alias_and_note(self):
        container_meta.save_meta(self.m.data, "danmu-api-danmu-api-1", alias="弹幕 API", note="Emby 接口")
        fake_c = {
            "Id": "cid1234567890",
            "Names": ["/danmu-api-danmu-api-1"],
            "State": "restarting",
            "Status": "Restarting (1) 5 seconds ago",
        }
        obs = delivery.observations(None, [fake_c], data_dir=self.m.data)
        self.assertIn("cid1234567890", obs.get("container", {}))
        detail = obs["container"]["cid1234567890"]
        self.assertIn("弹幕 API（danmu-api-danmu-api-1）", detail)
        self.assertIn("Emby 接口", detail)

    def test_r103_mute_rules_channel_specific_and_wildcard(self):
        saved = delivery.save_policy(self.m, {
            "mute_rules": "smtp: 新加坡\n*: smoke-test\ninvalid_ch: ignored\n",
        })
        self.assertEqual(len(saved["mute_rules"]), 2)
        self.assertTrue(delivery.is_muted_for_channel(saved, "smtp", "新加坡节点磁盘高占用"))
        self.assertFalse(delivery.is_muted_for_channel(saved, "webhook", "新加坡节点磁盘高占用"))
        self.assertTrue(delivery.is_muted_for_channel(saved, "webhook", "center-smoke-test exited"))
        self.assertTrue(delivery.is_muted_for_channel(saved, "smtp", "center-smoke-test exited"))

    def test_r103_send_and_reconcile_respect_channel_mute_rules(self):
        (self.m.data / "push-webhook.json").write_text(
            json.dumps({"url": f"http://127.0.0.1:{self.port}/hook", "events": ["failure", "container"]}),
            encoding="utf-8",
        )
        (self.m.data / "push-smtp.json").write_text(
            json.dumps({
                "host": "smtp.example.com", "port": 465, "tls": "ssl",
                "username": "bot@example.com", "password": "secret", "to": "ops@example.com",
                "events": ["failure", "container"],
            }),
            encoding="utf-8",
        )
        delivery.save_policy(self.m, {"mute_rules": [{"channel": "smtp", "target": "新加坡"}]})

        smtp_calls = []
        with patch.object(delivery, "_send_smtp", side_effect=lambda cfg, text: smtp_calls.append(text) or True):
            res = delivery.send(self.m, "failure", "新加坡节点 容器异常")
        # SMTP muted, webhook still delivered
        self.assertNotIn("smtp", res)
        self.assertTrue(res.get("webhook"))
        self.assertEqual(len(smtp_calls), 0)
        self.assertEqual(len(_MockReceiver.hits), 1)

        # reconcile() also skips muted channel without triggering backoff
        cfg_smtp = delivery.settings(self.m, "smtp")
        with patch.object(delivery, "_send_smtp", side_effect=AssertionError("SMTP should be muted")):
            delivery.reconcile(self.m, "smtp", cfg_smtp, {"container": {"c1": "新加坡-api · exited"}}, now=1765760000)
        st = delivery._read_alert_state(self.m, "smtp")
        self.assertNotIn("_backoff", st)


if __name__ == "__main__":
    unittest.main()
