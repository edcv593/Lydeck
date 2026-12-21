"""Tests for Multi-Provider AI Ops Assistant (OpenAI, DeepSeek, Gemini, Anthropic, Ollama & custom APIs)."""
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-ai-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-key-for-ai-assistant")

import app as dm_app
import ai_assistant


class AIAssistantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data = dm_app.data
        dm_app.data = Path(self.tmp.name)
        dm_app.app.config["TESTING"] = True
        self.client = dm_app.app.test_client()
        self.csrf = self._login()

    def tearDown(self):
        dm_app.data = self.old_data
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
        ai_page = self.client.get("/ai")
        self.assertEqual(ai_page.status_code, 200)
        m2 = re.search(r'data-csrf="([^"]+)"', ai_page.get_data(as_text=True))
        return m2.group(1)

    def test_provider_validation_masking_and_local_ollama(self):
        # Reject insecure public HTTP API
        bad = self.client.post(
            "/ai/api/providers",
            data={"name": "Bad", "base_url": "http://api.openai.com/v1", "model": "gpt-4o", "csrf": self.csrf},
        )
        self.assertEqual(bad.status_code, 400)

        # Allow local Ollama over HTTP
        oll = self.client.post(
            "/ai/api/providers",
            data={
                "preset": "ollama",
                "name": "Local Ollama",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:7b",
                "csrf": self.csrf,
            },
        )
        self.assertEqual(oll.status_code, 200)
        self.assertTrue(oll.get_json()["ok"])

        # Add DeepSeek with API key -> never echoed in plaintext
        ds = self.client.post(
            "/ai/api/providers",
            data={
                "preset": "deepseek",
                "name": "DeepSeek Prod",
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": "sk-secret-deepseek-9999",
                "set_active": "1",
                "csrf": self.csrf,
            },
        )
        self.assertEqual(ds.status_code, 200)
        p = ds.get_json()["provider"]
        self.assertTrue(p["has_key"])
        self.assertNotIn("sk-secret-deepseek-9999", json.dumps(p))
        self.assertEqual(p["key_masked"], "sk-s****9999")

    def test_openai_and_anthropic_chat_and_secret_scrubbing(self):
        # 1. OpenAI-compatible provider chat
        res = self.client.post(
            "/ai/api/providers",
            data={
                "preset": "openai",
                "name": "OpenAI",
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-openai-12345678",
                "set_active": "1",
                "csrf": self.csrf,
            },
        )
        pid = res.get_json()["provider"]["id"]

        fake_oai = MagicMock(status_code=200)
        fake_oai.json.return_value = {
            "model": "gpt-4o-mini",
            "choices": [{"message": {"content": "请先检查 docker logs --tail 50。"}}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 18},
        }
        with patch("ai_assistant.requests.post", return_value=fake_oai) as mock_post:
            chat = self.client.post(
                "/ai/api/chat",
                data={"message": "容器报错 Bearer raw-secret-token 怎么排查？", "include_context": "1", "csrf": self.csrf},
            )
            self.assertEqual(chat.status_code, 200)
            payload = chat.get_json()
            self.assertTrue(payload["ok"])
            self.assertIn("docker logs", payload["reply"])
            # Verify raw secret was scrubbed before hitting external LLM
            sent_json = json.dumps(mock_post.call_args.kwargs["json"])
            self.assertNotIn("raw-secret-token", sent_json)

        # 2. Anthropic Claude provider test
        cl = self.client.post(
            "/ai/api/providers",
            data={
                "preset": "anthropic",
                "name": "Claude",
                "protocol": "anthropic",
                "base_url": "https://api.anthropic.com/v1",
                "model": "claude-3-5-sonnet-latest",
                "api_key": "sk-ant-12345678",
                "csrf": self.csrf,
            },
        )
        cid = cl.get_json()["provider"]["id"]
        fake_ant = MagicMock(status_code=200)
        fake_ant.json.return_value = {
            "model": "claude-3-5-sonnet-latest",
            "content": [{"type": "text", "text": "OK"}],
            "usage": {"input_tokens": 5, "output_tokens": 1},
        }
        with patch("ai_assistant.requests.post", return_value=fake_ant):
            tst = self.client.post(f"/ai/api/providers/{cid}/test", data={"csrf": self.csrf})
            self.assertEqual(tst.status_code, 200)
            self.assertTrue(tst.get_json()["ok"])

        # Clear history & delete provider
        self.assertEqual(self.client.post("/ai/api/history/clear", data={"csrf": self.csrf}).status_code, 200)
        self.assertEqual(self.client.post(f"/ai/api/providers/{pid}/delete", data={"csrf": self.csrf}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
