"""Tests for upgraded multi-channel notifications (WeCom App/Webhook, Feishu/DingTalk signing, Bark fields, SMTP, Webhook HMAC, inline test & test-all)."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-notif-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-notifications-upgrade")

import app as dm_app
import delivery


class NotificationChannelsUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = dm_app.data
        dm_app.data = Path(self.tmp.name)
        dm_app.app.config["TESTING"] = True
        delivery._wecom_token_cache.clear()
        self.client = dm_app.app.test_client()
        self.csrf = self._login()

    def tearDown(self):
        dm_app.data = self.old_data
        delivery._wecom_token_cache.clear()
        self.tmp.cleanup()

    def _login(self):
        page = self.client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        token = m.group(1)
        resp = self.client.post(
            "/login",
            data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": token},
            follow_redirects=False,
        )
        self.assertIn(resp.status_code, (302, 303))
        np = self.client.get("/notifications")
        self.assertEqual(np.status_code, 200)
        m2 = re.search(r'data-csrf="([^"]+)"', np.get_data(as_text=True))
        return m2.group(1)

    def test_ntfy_automatic_delivery_and_pause(self):
        def post(action, **fields):
            return self.client.post("/notifications/ntfy", data=dict(
                csrf=self.csrf, action=action, **fields))

        self.assertEqual(post("save", server="https://ntfy.example.org", topic="demo",
                              token="tk_private", events=["complete", "failure", "cpu"]).status_code, 200)
        saved = delivery.settings(dm_app, "ntfy")
        with patch.object(delivery, "attempt", return_value=True) as attempt:
            self.assertTrue(delivery.send(dm_app, "complete", "updated")["ntfy"])
            self.assertEqual(attempt.call_args.args[2], "https://ntfy.example.org/demo")
            self.assertNotIn("ntfy", delivery.send(dm_app, "available", "new"))
            self.assertEqual(post("pause", topic="ignored").status_code, 200)
            paused = delivery.settings(dm_app, "ntfy")
            self.assertEqual(paused, dict(saved, enabled=False))
            self.assertNotIn("ntfy", delivery.send(dm_app, "failure", "failed"))
            page = self.client.get("/notifications").get_data(as_text=True)
            self.assertIn('value="resume"', page)
            self.assertNotIn("tk_private", page)
            with patch.object(delivery, "attempt_detail", return_value=(True, "")) as detail:
                self.client.post("/notifications/test-all", data={"csrf": self.csrf})
                delivery.reconcile(dm_app, "ntfy", paused, {"cpu": {"host": "high"}})
                self.assertFalse(any(c.args[1] == "ntfy" for c in detail.call_args_list))
                self.assertEqual(post("test").status_code, 200)
                self.assertEqual(detail.call_args.args[1], "ntfy")
            self.assertEqual(post("resume").status_code, 200)
            self.assertEqual(delivery.settings(dm_app, "ntfy"), dict(saved, enabled=True))
            self.assertTrue(delivery.send(dm_app, "failure", "failed")["ntfy"])

    def test_wecom_self_built_app_channel(self):
        # Verify /notifications renders WeCom app fields & preview sample
        page = self.client.get("/notifications").get_data(as_text=True)
        for field in ('name="corpid"', 'name="corpsecret"', 'name="agentid"', 'name="proxy_url"', 'name="touser"', "example/web:1.2.0"):
            self.assertIn(field, page)

        # Save WeCom Self-Built App config
        r = self.client.post(
            "/notifications/wecom",
            data={
                "csrf": self.csrf,
                "action": "save",
                "mode": "app",
                "corpid": "ww1234567890abcdef",
                "corpsecret": "sec-wecom-secret-xyz",
                "agentid": "1000002",
                "proxy_url": "https://qyapi.example.com/",
                "touser": "AliceUser",
                "events": ["failure", "backup"],
            },
        )
        self.assertEqual(r.status_code, 200)

        tok_resp = MagicMock(status_code=200)
        tok_resp.json.return_value = {"errcode": 0, "access_token": "tok-abc-999", "expires_in": 7200}
        send_resp = MagicMock(status_code=200)
        send_resp.json.return_value = {"errcode": 0, "errmsg": "ok"}

        with patch("delivery.requests.get", return_value=tok_resp) as mock_get, \
             patch("delivery.requests.post", return_value=send_resp) as mock_post:
            # First test: fetches token then sends message
            t1 = self.client.post("/notifications/wecom", data={"csrf": self.csrf, "action": "test"})
            self.assertEqual(t1.status_code, 200)
            mock_get.assert_called_once()
            self.assertEqual(mock_get.call_args.args[0], "https://qyapi.example.com/cgi-bin/gettoken")
            self.assertEqual(
                mock_get.call_args.kwargs["params"],
                {"corpid": "ww1234567890abcdef", "corpsecret": "sec-wecom-secret-xyz"},
            )
            mock_post.assert_called_once()
            self.assertEqual(mock_post.call_args.args[0], "https://qyapi.example.com/cgi-bin/message/send")
            self.assertEqual(mock_post.call_args.kwargs["params"], {"access_token": "tok-abc-999"})
            payload = mock_post.call_args.kwargs["json"]
            self.assertEqual(payload["touser"], "AliceUser")
            self.assertEqual(payload["msgtype"], "text")
            self.assertEqual(payload["agentid"], 1000002)
            self.assertIn("测试", payload["text"]["content"])

            # Second test: reuses cached token (gettoken still called only once)
            t2 = self.client.post("/notifications/wecom", data={"csrf": self.csrf, "action": "test"})
            self.assertEqual(t2.status_code, 200)
            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(mock_post.call_count, 2)

    def test_feishu_dingtalk_bark_webhook_and_inline_test(self):
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"code": 0, "errcode": 0}

        # 1. Test Feishu BEFORE saving (inline form values with HMAC secret)
        with patch("delivery.requests.post", return_value=ok_resp) as mock_post:
            r = self.client.post(
                "/notifications/feishu",
                data={
                    "csrf": self.csrf,
                    "action": "test",
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-key",
                    "secret": "feishu-sec-123",
                },
            )
            self.assertEqual(r.status_code, 200)
            sent = mock_post.call_args.kwargs["json"]
            self.assertIn("timestamp", sent)
            self.assertIn("sign", sent)

        # 2. Save DingTalk with secret & @all
        r = self.client.post(
            "/notifications/dingtalk",
            data={
                "csrf": self.csrf,
                "action": "save",
                "url": "https://oapi.dingtalk.com/robot/send?access_token=abc",
                "secret": "SEC123456",
                "at_mobiles": "@all",
                "events": ["failure"],
            },
        )
        self.assertEqual(r.status_code, 200)

        # 3. Save Bark with server + device_key + sound + level
        r = self.client.post(
            "/notifications/bark",
            data={
                "csrf": self.csrf,
                "action": "save",
                "server": "https://api.day.app",
                "device_key": "MYBARKKEY123",
                "group": "OsakaNAS",
                "sound": "bell",
                "level": "timeSensitive",
                "events": ["failure"],
            },
        )
        self.assertEqual(r.status_code, 200)

        # 4. Save Webhook with Authorization header & HMAC secret
        r = self.client.post(
            "/notifications/webhook",
            data={
                "csrf": self.csrf,
                "action": "save",
                "url": "https://hooks.example.com/dm",
                "auth_header": "Bearer tok-xyz",
                "secret": "wh-sec-999",
                "events": ["failure"],
            },
        )
        self.assertEqual(r.status_code, 200)

        # 5. Test-all dispatches to all 3 saved channels (DingTalk, Bark, Webhook)
        with patch("delivery.requests.post", return_value=ok_resp) as mock_post:
            res = self.client.post("/notifications/test-all", data={"csrf": self.csrf})
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["results"]), 3)
            # Check dingtalk signed URL & webhook signature header were sent
            urls = [c.args[0] for c in mock_post.call_args_list]
            self.assertTrue(any("timestamp=" in u and "sign=" in u for u in urls))
            headers_list = [c.kwargs.get("headers") or {} for c in mock_post.call_args_list]
            self.assertTrue(any("X-DM-Signature-256" in h and h.get("Authorization") == "Bearer tok-xyz" for h in headers_list))

    def test_smtp_email_channel(self):
        # Save SMTP config
        r = self.client.post(
            "/notifications/smtp",
            data={
                "csrf": self.csrf,
                "action": "save",
                "host": "smtp.example.com",
                "port": "465",
                "tls": "ssl",
                "username": "bot@example.com",
                "password": "app-password-123",
                "to": "ops@example.com",
                "events": ["failure", "backup"],
            },
        )
        self.assertEqual(r.status_code, 200)

        # Test SMTP delivery via mocked SMTP_SSL
        mock_srv = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_srv
        with patch("delivery.smtplib.SMTP_SSL", return_value=mock_ctx) as mock_ssl:
            t = self.client.post("/notifications/smtp", data={"csrf": self.csrf, "action": "test"})
            self.assertEqual(t.status_code, 200)
            mock_ssl.assert_called_once_with("smtp.example.com", 465, timeout=10)
            mock_srv.login.assert_called_once_with("bot@example.com", "app-password-123")
            mock_srv.send_message.assert_called_once()


    def test_wecom_app_textcard_and_deep_link(self):
        r = self.client.post(
            "/notifications/wecom",
            data={
                "csrf": self.csrf,
                "action": "save",
                "mode": "app",
                "corpid": "wwcard123456",
                "corpsecret": "sec-card-xyz",
                "agentid": "1000009",
                "proxy_url": "https://qyapi.example.com",
                "touser": "OpsUser",
                "msgtype": "textcard",
                "panel_url": "https://panel.example.com/",
                "events": ["backup", "container", "failure"],
            },
        )
        self.assertEqual(r.status_code, 200)

        tok_resp = MagicMock(status_code=200)
        tok_resp.json.return_value = {"errcode": 0, "access_token": "tok-card-1", "expires_in": 7200}
        send_resp = MagicMock(status_code=200)
        send_resp.json.return_value = {"errcode": 0, "errmsg": "ok"}

        with patch("delivery.requests.get", return_value=tok_resp),              patch("delivery.requests.post", return_value=send_resp) as mock_post:
            t = self.client.post("/notifications/wecom", data={"csrf": self.csrf, "action": "test"})
            self.assertEqual(t.status_code, 200)
            payload = mock_post.call_args.kwargs["json"]
            self.assertEqual(payload["msgtype"], "textcard")
            self.assertEqual(payload["textcard"]["url"], "https://panel.example.com/notifications")
            self.assertEqual(payload["textcard"]["btntxt"], "打开面板")
            self.assertIn("class=\"normal\"", payload["textcard"]["description"])

            # Verify event-specific deep link routing
            cfg = delivery.settings(dm_app, "wecom")
            delivery.emit(dm_app, "wecom", "wecom-app://wwcard123456/1000009", "Docker Manger · 备份失败\n<db> 归档异常\n2026-12-14 10:00", config=cfg, event="backup")
            p2 = mock_post.call_args.kwargs["json"]
            self.assertEqual(p2["textcard"]["url"], "https://panel.example.com/docker/protection")
            self.assertIn("&lt;db&gt;", p2["textcard"]["description"])

            delivery.emit(dm_app, "wecom", "wecom-app://wwcard123456/1000009", "Docker Manger · 容器异常\nnginx exited\n2026-12-14 10:01", config=cfg, event="container")
            p3 = mock_post.call_args.kwargs["json"]
            self.assertEqual(p3["textcard"]["url"], "https://panel.example.com/docker/containers")

    def test_wecom_60020_ip_whitelist_error_message(self):
        self.client.post(
            "/notifications/wecom",
            data={
                "csrf": self.csrf,
                "action": "save",
                "mode": "app",
                "corpid": "wwip123456",
                "corpsecret": "sec-ip-xyz",
                "agentid": "1000002",
                "proxy_url": "https://qyapi.weixin.qq.com",
                "touser": "@all",
            },
        )
        tok_resp = MagicMock(status_code=200)
        tok_resp.json.return_value = {"errcode": 0, "access_token": "tok-ip-1", "expires_in": 7200}
        send_resp = MagicMock(status_code=200)
        send_resp.json.return_value = {
            "errcode": 60020,
            "errmsg": "not allow to access from your ip, hint: [17341], from ip: 161.33.15.27",
        }
        with patch("delivery.requests.get", return_value=tok_resp),              patch("delivery.requests.post", return_value=send_resp):
            r = self.client.post("/notifications/wecom", data={"csrf": self.csrf, "action": "test"})
            self.assertEqual(r.status_code, 409)
            body = r.get_data(as_text=True)
            self.assertIn("60020", body)
            self.assertIn("161.33.15.27", body)
            self.assertIn("企业可信IP", body)
            self.assertNotIn("sec-ip-xyz", body)

if __name__ == "__main__":
    unittest.main()
