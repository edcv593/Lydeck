from unittest import TestCase
from unittest.mock import MagicMock, patch
from tests.test_web import center


class Round33CleanupSortTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_cleanup_page_includes_sort_controls_and_size_attrs(self):
        fake_space = {
            "estimate": "120.0 MiB",
            "eligible": 1,
            "cards": [
                {"title": "镜像层", "count": 1, "used": "200.0 MiB", "recover": "120.0 MiB"},
                {"title": "构建缓存", "count": 1, "used": "50.0 MiB", "recover": "0 B"},
                {"title": "容器可写层", "count": 1, "used": "10.0 MiB", "recover": "0 B"},
                {"title": "数据卷", "count": 1, "used": "30.0 MiB", "recover": "0 B"},
            ],
            "rows": [
                {
                    "kind": "image",
                    "id": "sha256:" + "a" * 64,
                    "name": "aaaaaaaaaaaa",
                    "size": "200.0 MiB",
                    "estimate": "120.0 MiB",
                    "detail": "共享层 80.0 MiB",
                    "reason": "",
                    "raw_size": 209715200,
                    "recover": 125829120,
                },
                {
                    "kind": "cache",
                    "id": "cache1234567890",
                    "name": "cache1234567890",
                    "size": "50.0 MiB",
                    "estimate": "0 B",
                    "detail": "最近使用或创建 2026-12-13 10:00",
                    "reason": "近期使用或时间未知",
                    "raw_size": 52428800,
                    "recover": 0,
                },
            ],
        }
        fake_docker = MagicMock()
        with patch("console_views.docker.from_env", return_value=fake_docker), \
             patch("console_views.storage.inspect_space", return_value=fake_space):
            res = self.client.get("/docker/cleanup", auth=("admin", "test-only"))
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="space-sort"', html)
        self.assertIn('id="space-clear"', html)
        self.assertIn('data-size="209715200"', html)
        self.assertIn('data-recover="125829120"', html)
        self.assertIn('data-size="52428800"', html)
