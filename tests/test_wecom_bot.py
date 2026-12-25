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


if __name__ == "__main__":
    unittest.main()
