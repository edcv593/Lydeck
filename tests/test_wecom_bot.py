"""Unit tests for LyDeck native WeCom callback crypto & interactive bot."""

import base64
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import wecom_bot
import wecom_crypto


def _pure_aes256_encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    """Minimal FIPS-197 AES-256 block encryption used solely to generate test ciphertexts."""
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for rnd in range(1, 14):
        s = [wecom_crypto._SBOX[b] for b in s]
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        ns = [0] * 16
        for c in range(4):
            o = c * 4
            a0, a1, a2, a3 = s[o], s[o + 1], s[o + 2], s[o + 3]
            ns[o] = wecom_crypto._gmul(a0, 2) ^ wecom_crypto._gmul(a1, 3) ^ a2 ^ a3
            ns[o + 1] = a0 ^ wecom_crypto._gmul(a1, 2) ^ wecom_crypto._gmul(a2, 3) ^ a3
            ns[o + 2] = a0 ^ a1 ^ wecom_crypto._gmul(a2, 2) ^ wecom_crypto._gmul(a3, 3)
            ns[o + 3] = wecom_crypto._gmul(a0, 3) ^ a1 ^ a2 ^ wecom_crypto._gmul(a3, 2)
        rk = round_keys[rnd]
        s = [ns[i] ^ rk[i] for i in range(16)]
    s = [wecom_crypto._SBOX[b] for b in s]
    s = [
        s[0], s[5], s[10], s[15],
        s[4], s[9], s[14], s[3],
        s[8], s[13], s[2], s[7],
        s[12], s[1], s[6], s[11],
    ]
    rk14 = round_keys[14]
    return bytes(s[i] ^ rk14[i] for i in range(16))


def _encrypt_wecom_payload(aes_key_43: str, corpid: str, plaintext: bytes) -> str:
    key = wecom_crypto._decode_aes_key(aes_key_43)
    iv = key[:16]
    raw = b"0123456789abcdef" + struct.pack("!I", len(plaintext)) + plaintext + corpid.encode("utf-8")
    pad_len = 32 - (len(raw) % 32)
    padded = raw + bytes([pad_len]) * pad_len
    rks = wecom_crypto._expand_key_256(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(padded), 16):
        xored = bytes(padded[offset + i] ^ prev[i] for i in range(16))
        blk = _pure_aes256_encrypt_block(xored, rks)
        out.extend(blk)
        prev = blk
    return base64.b64encode(bytes(out)).decode("ascii")


class TestWeComCrypto(unittest.TestCase):
    def setUp(self):
        self.token = "TestToken123456"
        self.corpid = "wwf1c54f35db536490"
        self.aes_key = base64.b64encode(bytes(range(32))).decode("ascii").rstrip("=")

    def test_verify_url_roundtrip(self):
        echostr = _encrypt_wecom_payload(self.aes_key, self.corpid, b"echo-hello-123")
        sig = wecom_crypto.compute_signature(self.token, "1700000000", "nonce1", echostr)
        plain = wecom_crypto.verify_url(
            self.token, self.aes_key, self.corpid, sig, "1700000000", "nonce1", echostr
        )
        self.assertEqual(plain, "echo-hello-123")

    def test_decrypt_message_roundtrip(self):
        inner = (
            "<xml><ToUserName><![CDATA[ww]]></ToUserName>"
            "<FromUserName><![CDATA[ZhangSan]]></FromUserName>"
            "<MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[更新 1]]></Content>"
            "<MsgId>99887766</MsgId></xml>"
        ).encode("utf-8")
        enc = _encrypt_wecom_payload(self.aes_key, self.corpid, inner)
        sig = wecom_crypto.compute_signature(self.token, "1700000001", "nonce2", enc)
        outer = f"<xml><Encrypt><![CDATA[{enc}]]></Encrypt></xml>".encode("utf-8")
        parsed = wecom_crypto.decrypt_message(
            self.token, self.aes_key, self.corpid, sig, "1700000001", "nonce2", outer
        )
        self.assertEqual(parsed["FromUserName"], "ZhangSan")
        self.assertEqual(parsed["Content"], "更新 1")
        self.assertEqual(parsed["MsgId"], "99887766")

    def test_reject_bad_signature_and_corpid(self):
        echostr = _encrypt_wecom_payload(self.aes_key, self.corpid, b"secret")
        with self.assertRaises(ValueError):
            wecom_crypto.verify_url(
                self.token, self.aes_key, self.corpid, "bad-sig", "1", "2", echostr
            )
        sig = wecom_crypto.compute_signature(self.token, "1", "2", echostr)
        with self.assertRaises(ValueError):
            wecom_crypto.verify_url(
                self.token, self.aes_key, "wrong-corpid", sig, "1", "2", echostr
            )


class TestWeComBotLogic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = SimpleNamespace(data=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_enrich_available_and_container_notifications(self):
        cfg = {"interactive_enabled": True}
        out_upd = wecom_bot.enrich_wecom_notification(
            self.m,
            cfg,
            "available",
            "ghcr.io/foo/bar:v2.0 有新版本，请查看是否需要更新（容器 my-app · LyDeck 镜像监测）",
            "🐳 镜像更新\n...",
        )
        self.assertIn("📌 编号 #1（my-app）", out_upd)
        self.assertIn("更新", out_upd)
        self.assertNotIn("━━━━", out_upd)

        out_alert = wecom_bot.enrich_wecom_notification(
            self.m,
            cfg,
            "container",
            "下载器（qbittorrent） 容器已退出，请前往「容器实例」查看实时日志",
            "🚨 容器异常\n...",
        )
        self.assertIn("📌 编号 #2（qbittorrent）", out_alert)
        self.assertIn("重启2", out_alert)

        entry, target = wecom_bot._resolve_target(self.m, "1")
        self.assertEqual(target, "my-app")
        self.assertEqual(entry["tag"], "v2.0")

    def test_allowlist_and_confirm_flow(self):
        self.assertTrue(wecom_bot._is_user_allowed({"allowed_users": "Alice|Bob"}, "Bob"))
        self.assertFalse(wecom_bot._is_user_allowed({"allowed_users": "Alice|Bob"}, "Eve"))
        self.assertTrue(wecom_bot._is_user_allowed({"touser": "Alice"}, "Alice"))
        self.assertFalse(wecom_bot._is_user_allowed({"touser": "Alice"}, "Bob"))

        wecom_bot._register_pending_item(self.m, kind="update", target="demo-stack")
        reply = wecom_bot._cmd_rollback(self.m, "Alice", "1", confirmed=False)
        self.assertIsInstance(reply, wecom_bot.CardReply)
        self.assertIn("确认", reply.to_plain_text())
        self.assertIsNotNone(reply.to_card_description())
        self.assertNotIn("━━━━", reply.to_plain_text())
        cancel = wecom_bot.handle_text_command(self.m, "Alice", "取消")
        self.assertIn("已取消", cancel.to_plain_text())

        menu = wecom_bot.build_wecom_menu_payload()
        self.assertEqual(len(menu["button"]), 3)
        for btn in menu["button"]:
            self.assertLessEqual(len(btn["name"].encode("utf-8")), 16)

    def test_multi_node_routing_prefix_sticky_and_cross_node_numbers(self):
        from unittest.mock import patch
        import multi_host

        multi_host.upsert_node(
            self.m.data,
            name="大阪节点",
            endpoint="https://osaka-agent.example.com",
            token="tok-osaka",
            tags=["osaka", "jp"],
            node_id="node-osaka",
        )
        multi_host.upsert_node(
            self.m.data,
            name="极空间 Z4Pro",
            endpoint="https://zspace-agent.example.com",
            token="tok-zspace",
            tags=["nas"],
            node_id="node-zspace",
        )

        fake_summary = {
            "containers_total": 12,
            "containers_running": 11,
            "cpu_percent": 6.5,
            "memory_percent": 42.0,
            "arch": "amd64",
            "agent_version": "1.3",
        }
        fake_containers = {
            "node_id": "node-osaka",
            "node_name": "大阪节点",
            "is_local": False,
            "containers": [
                {"id": "aaa111222333", "name": "nginx", "display_name": "nginx", "image": "nginx:1.27", "state": "running"},
                {"id": "bbb444555666", "name": "worker", "display_name": "worker", "image": "demo/worker:v2", "state": "exited"},
            ],
        }

        with patch.object(multi_host, "probe_node", return_value=(True, {"status": "online", "summary": fake_summary, "message": "ok"})) as m_probe, \
             patch.object(multi_host, "fetch_node_containers", return_value=fake_containers), \
             patch.object(multi_host, "control_node_container", return_value=(True, "远程容器已执行")) as m_ctrl, \
             patch.object(multi_host, "fetch_node_container_logs", return_value={"ok": True, "lines": "line1\nline2"}) as m_logs, \
             patch.object(multi_host, "preview_remote_update", return_value={"node_id": "node-osaka", "node_name": "大阪节点", "plan_token": "pt-123", "targets": ["nginx"], "items": [{"name": "nginx", "image": "nginx:1.27"}], "message": "1 项可更新"}) as m_prev, \
             patch.object(multi_host, "trigger_remote_update", return_value=(True, "已更新 nginx", "succeeded")) as m_upd:

            # 1. Fleet overview command `节点`
            r_nodes = wecom_bot.handle_text_command(self.m, "Alice", "节点")
            self.assertIsInstance(r_nodes, wecom_bot.CardReply)
            txt = r_nodes.to_plain_text()
            self.assertIn("大阪节点", txt)
            self.assertIn("极空间 Z4Pro", txt)
            self.assertGreaterEqual(m_probe.call_count, 2)

            # 2. One-shot `@大阪 状态` (including full-width `＠`)
            r_st = wecom_bot.handle_text_command(self.m, "Alice", "＠大阪 状态")
            self.assertIn("【大阪节点】", r_st.title)
            self.assertIn("CPU 6.5%", r_st.to_plain_text())

            # 3. `@大阪 容器` registers cross-node numbered entries; replying `重启 1` routes to Osaka without prefix!
            r_list = wecom_bot.handle_text_command(self.m, "Alice", "@大阪 容器")
            self.assertIn("【大阪节点】", r_list.title)
            self.assertIn("[1] 🔴 worker", r_list.to_plain_text())
            self.assertIn("[2] 🟢 nginx", r_list.to_plain_text())

            r_restart = wecom_bot.handle_text_command(self.m, "Alice", "重启 1")
            self.assertIn("【大阪节点】已重启：worker", r_restart.title)
            m_ctrl.assert_called_once_with(None, self.m.data, "node-osaka", "bbb444555666", "restart")

            r_log = wecom_bot.handle_text_command(self.m, "Alice", "日志 2 25")
            self.assertIsInstance(r_log, str)
            self.assertIn("【大阪节点】nginx", r_log)
            self.assertIn("line2", r_log)
            m_logs.assert_called_once_with(None, self.m.data, "node-osaka", "aaa111222333", tail=25)

            # 4. Sticky switch `切 大阪`, then two-step `停止 nginx` -> `确认`
            r_sw = wecom_bot.handle_text_command(self.m, "Alice", "切 大阪")
            self.assertIn("已切换默认节点：大阪节点", r_sw.title)
            self.assertEqual(wecom_bot._get_active_node_id(self.m, "Alice"), "node-osaka")

            m_ctrl.reset_mock()
            r_stop_ask = wecom_bot.handle_text_command(self.m, "Alice", "停止 nginx")
            self.assertIn("确认停止", r_stop_ask.title)
            m_ctrl.assert_not_called()

            r_stop_ok = wecom_bot.handle_text_command(self.m, "Alice", "确认")
            self.assertIn("已停止：nginx", r_stop_ok.title)
            m_ctrl.assert_called_once_with(None, self.m.data, "node-osaka", "aaa111222333", "stop")

            # 5. Remote update two-step confirm flow while sticky on Osaka
            r_upd_ask = wecom_bot.handle_text_command(self.m, "Alice", "更新 nginx")
            self.assertIn("确认更新 【大阪节点】nginx", r_upd_ask.title)
            m_prev.assert_called_once_with(self.m.data, "node-osaka", targets=["nginx"])
            m_upd.assert_not_called()

            r_upd_ok = wecom_bot.handle_text_command(self.m, "Alice", "确认")
            self.assertIn("【大阪节点】远程更新已执行", r_upd_ok.title)
            m_upd.assert_called_once_with(self.m.data, "node-osaka", targets=["nginx"], plan_token="pt-123")

            # 5b. No-space `@大阪镜像更新` & targeted `@大阪 检查 nginx`
            m_prev.reset_mock()
            r_nospace = wecom_bot.handle_text_command(self.m, "Alice", "@大阪镜像更新")
            self.assertIn("请选择要检查/更新的容器", r_nospace.title)
            self.assertIn("nginx", r_nospace.to_plain_text())

            m_prev.return_value = {
                "node_id": "node-osaka",
                "node_name": "大阪节点",
                "plan_token": "pt-456",
                "targets": ["nginx"],
                "items": [{"name": "nginx", "target_image": "nginx:1.27", "current_digest": "sha256:111", "target_digest": "sha256:222", "has_update": True}],
                "message": "已检查 1 个目标容器",
            }
            r_chk = wecom_bot.handle_text_command(self.m, "Alice", "@大阪检查 nginx")
            self.assertIn("发现新版本：nginx", r_chk.title)
            m_prev.assert_called_once_with(self.m.data, "node-osaka", targets=["nginx"])

            # 6. Switch back to local hub & unknown node error handling
            r_back = wecom_bot.handle_text_command(self.m, "Alice", "回本机")
            self.assertIn("已切回", r_back.title)
            self.assertEqual(wecom_bot._get_active_node_id(self.m, "Alice"), multi_host.LOCAL_NODE_ID)

            r_miss = wecom_bot.handle_text_command(self.m, "Alice", "@不存在节点 状态")
            self.assertIn("未找到节点", r_miss.title)
            self.assertIn("节点2 · 大阪节点", r_miss.to_plain_text())

    def test_v2278_reverse_number_verb_and_auto_complete_classification(self):
        from unittest.mock import patch
        import multi_host

        # 1) Auto-update completion text must NOT be enriched with a pending update number
        cfg = {"interactive_enabled": True}
        raw_done = "容器 moviepilot（jxxghp/moviepilot-v3:latest）已完成自动更新并正常运行"
        base_txt = "✅ 更新完成\n" + raw_done
        enriched = wecom_bot.enrich_wecom_notification(self.m, cfg, "available", raw_done, base_txt)
        self.assertEqual(enriched, base_txt)

        # 2) Container name extraction stops cleanly before Chinese/ASCII parens
        cname, _, _ = wecom_bot._extract_target_from_message("available", "容器 moviepilot（jxxghp/moviepilot-v3:latest）有新版本")
        self.assertEqual(cname, "moviepilot")

        # 3) Reverse syntax `<num> <verb>` (e.g. `10 更新`, `10更新`, `10 忽略`, `10 回滚`) works cleanly
        seq = wecom_bot._register_pending_item(self.m, kind="update", target="frps", image_ref="fatedier/frps:v0.72.1", tag="v0.73.0")
        with patch.object(wecom_bot, "_cmd_upgrade", return_value=wecom_bot.CardReply(title="ok-upd")) as m_up, \
             patch.object(wecom_bot, "_cmd_ignore", return_value=wecom_bot.CardReply(title="ok-ign")) as m_ig, \
             patch.object(wecom_bot, "_cmd_rollback", return_value=wecom_bot.CardReply(title="ok-rb")) as m_rb:
            r1 = wecom_bot.handle_text_command(self.m, "Alice", f"{seq} 更新")
            self.assertEqual(r1.title, "ok-upd")
            m_up.assert_called_once_with(self.m, "Alice", str(seq), confirmed=False)

            r2 = wecom_bot.handle_text_command(self.m, "Alice", f"{seq}更新 确认")
            self.assertEqual(r2.title, "ok-upd")
            self.assertEqual(m_up.call_count, 2)
            self.assertTrue(m_up.call_args.kwargs["confirmed"])

            r3 = wecom_bot.handle_text_command(self.m, "Alice", f"{seq} 忽略")
            self.assertEqual(r3.title, "ok-ign")
            m_ig.assert_called_once_with(self.m, "Alice", str(seq))

            r4 = wecom_bot.handle_text_command(self.m, "Alice", f"{seq} 回滚")
            self.assertEqual(r4.title, "ok-rb")
            m_rb.assert_called_once_with(self.m, "Alice", str(seq), confirmed=False)

        # 4) sha-* pinned panel tags are never flagged as outdated releases
        self.assertFalse(multi_host._is_newer_panel_tag("sha-0b5b86b", "v2.27.8"))
        self.assertTrue(multi_host._is_newer_panel_tag("v2.25.1", "v2.27.8"))


if __name__ == "__main__":
    unittest.main()
