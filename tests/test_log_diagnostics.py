from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import log_diagnostics as ld
import net_accel
import runtime_logs


class LogDiagnosticsTests(unittest.TestCase):
    def test_classifies_all_ten_anomaly_types(self):
        cases = [
            ("http_auth", "pull", "HTTP 401 unauthorized from registry", ""),
            ("http_rate_limit", "relay", "HTTP 429 Too Many Requests", "retry-after: 120s"),
            ("tls_timeout", "pull", "TLS handshake timeout", ""),
            ("digest_mismatch", "docker", "update failed", "镜像摘要不一致 digest mismatch"),
            ("oom", "container", "api", "OOMKilled exit code 137"),
            ("adoption_drift", "container", "接管基线 · api", "检测到接管身份漂移"),
            ("mount_failure", "docker", "start failed", "error mounting bind source path does not exist"),
            ("python_exception", "system", "scheduler", "定时检查未完成 · ValueError"),
            ("db_locked", "system", "runtime", "sqlite3.OperationalError: database is locked"),
            ("delivery_failure", "delivery", "ntfy · 异常告警", "通知投递失败"),
        ]
        seen = set()
        for expected, source, title, detail in cases:
            hit = ld.classify(title, detail, source=source, level="error", stamp=1700000000)
            self.assertIsNotNone(hit, msg=f"Expected {expected} for {title} / {detail}")
            self.assertEqual(expected, hit["code"])
            self.assertTrue(hit["root_cause"])
            self.assertTrue(hit["suggestions"])
            self.assertTrue(all(a["href"].startswith("/") for a in hit["actions"]))
            seen.add(hit["code"])
        self.assertEqual(set(ld.DIAGNOSTIC_CODES), seen)
        self.assertEqual(10, len(seen))

    def test_delivery_source_error_fallback_and_ok_suppression(self):
        hit = ld.classify("Bark · 测试通知", "connection refused", source="delivery", level="error")
        self.assertEqual("delivery_failure", hit["code"])
        self.assertIsNone(ld.classify("HTTP 429", "recovered", level="ok"))

    def test_rate_limit_backoff_estimation(self):
        res_explicit = ld.classify("Cloud Relay", "HTTP 429 retry-after: 2 分钟", stamp=1700000000)
        self.assertEqual(120, res_explicit["retry_after_seconds"])
        self.assertEqual(1700000120, res_explicit["estimated_recovery_at"])
        self.assertIn("2 分钟", res_explicit["estimated_recovery_text"])

        res_quota = ld.classify("Cloud Relay", "今日云端检测配额已达上限", stamp=1700000000)
        self.assertEqual(900, res_quota["retry_after_seconds"])

        res_brief = ld.classify("pull", "云中继 · 短暂退避", stamp=1700000000)
        self.assertEqual(45, res_brief["retry_after_seconds"])

        res_default = ld.classify("hub", "HTTP 429", stamp=0)
        self.assertEqual(60, res_default["retry_after_seconds"])
        self.assertEqual(0, res_default["estimated_recovery_at"])

    def test_no_secret_echo_and_stable_fingerprint(self):
        hit1 = ld.classify("#12 更新 · app", "HTTP 401 token=TOP_SECRET_VALUE", level="error")
        hit2 = ld.classify("#99 更新 · app", "HTTP 401 forbidden", level="error")
        self.assertNotIn("TOP_SECRET_VALUE", repr(hit1))
        self.assertEqual(hit1["fingerprint"], hit2["fingerprint"])

    def test_summarize_issues_groups_and_sorts(self):
        rows = [
            {
                "stamp": 100,
                "source": "docker",
                "title": "#1 更新 · app",
                "diagnostic": ld.classify("#1 更新 · app", "OOMKilled", level="error", stamp=100),
            },
            {
                "stamp": 200,
                "source": "container",
                "title": "#2 更新 · app",
                "diagnostic": ld.classify("#2 更新 · app", "OOMKilled", level="error", stamp=200),
            },
            {
                "stamp": 300,
                "source": "relay",
                "title": "Cloud Relay · inspect",
                "diagnostic": ld.classify("Cloud Relay · inspect", "HTTP 429", level="warn", stamp=300),
            },
        ]
        summary = ld.summarize_issues(rows)
        self.assertEqual(2, len(summary))
        # error severity ranked before warn
        self.assertEqual("oom", summary[0]["code"])
        self.assertEqual(2, summary[0]["count"])
        self.assertEqual(100, summary[0]["first_seen"])
        self.assertEqual(200, summary[0]["last_seen"])
        self.assertEqual(["docker", "container"], summary[0]["sources"])

    def test_net_accel_relay_status_logs_without_leaking_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            resp = MagicMock(status_code=401)
            resp.json.return_value = {"ok": False, "message": "授权 Key 无效"}
            sess = MagicMock()
            sess.__enter__.return_value = sess
            sess.get.return_value = resp
            with patch.object(net_accel, "_relay_session", return_value=sess):
                out = net_accel.relay_status(
                    url="https://relay.example.test",
                    key="SUPER_SECRET_KEY_12345",
                    data_dir=data,
                )
            self.assertFalse(out["ok"])
            rows, errors = runtime_logs.collect(data)
            self.assertFalse(errors)
            self.assertEqual("relay", rows[0]["source"])
            self.assertEqual("http_auth", rows[0]["diag_code"])
            self.assertNotIn("SUPER_SECRET_KEY_12345", repr(rows))

    def test_auto_archive_recovered_issues_and_subject_isolation(self):
        rows = [
            {
                "stamp": 100,
                "source": "relay",
                "level": "warn",
                "title": "Cloud Relay · inspect",
                "detail": "HTTP 429 retry-after: 30s",
                "app_version": "v2.36.0",
                "fingerprint": ld.make_fingerprint("http_rate_limit", "Cloud Relay · inspect"),
                "diagnostic": ld.classify("Cloud Relay · inspect", "HTTP 429", source="relay", level="warn", stamp=100),
            },
            {
                "stamp": 200,
                "source": "relay",
                "level": "ok",
                "title": "Cloud Relay · inspect",
                "detail": "HTTP 200 · 请求成功",
                "app_version": "v2.36.0",
                "fingerprint": "",
                "diagnostic": None,
            },
            {
                "stamp": 150,
                "source": "container",
                "level": "error",
                "title": "容器异常 · db",
                "detail": "OOMKilled",
                "app_version": "v2.36.0",
                "fingerprint": ld.make_fingerprint("oom", "容器异常 · db"),
                "diagnostic": ld.classify("容器异常 · db", "OOMKilled", source="container", level="error", stamp=150),
            },
            {
                "stamp": 250,
                "source": "recovery",
                "level": "ok",
                "title": "业务探针 · other-app",
                "detail": "recovered",
                "app_version": "v2.36.0",
                "fingerprint": "",
                "diagnostic": None,
            },
        ]
        active, archived = ld.split_issue_lifecycle(rows)
        self.assertEqual(["oom"], [i["code"] for i in active])
        self.assertEqual(["http_rate_limit"], [i["code"] for i in archived])
        self.assertEqual(200, archived[0]["resolved_at"])
        self.assertEqual("archived", archived[0]["status"])

    def test_collapse_rows_merges_duplicates_and_tracks_bounds(self):
        fp = ld.make_fingerprint("oom", "#1 更新 · api")
        rows = [
            {
                "stamp": 300, "source": "container", "level": "error",
                "title": "#2 更新 · api", "detail": "OOMKilled", "app_version": "v2.36.0",
                "fingerprint": fp,
                "diagnostic": ld.classify("#2 更新 · api", "OOMKilled", source="container", level="error", stamp=300),
            },
            {
                "stamp": 100, "source": "docker", "level": "error",
                "title": "#1 更新 · api", "detail": "OOMKilled", "app_version": "v2.35.1",
                "fingerprint": fp,
                "diagnostic": ld.classify("#1 更新 · api", "OOMKilled", source="docker", level="error", stamp=100),
            },
            {
                "stamp": 200, "source": "system", "level": "ok",
                "title": "heartbeat", "detail": "ok", "app_version": "v2.36.0",
                "fingerprint": "", "diagnostic": None,
            },
        ]
        issues = ld.summarize_issues(rows)
        collapsed = ld.collapse_rows(rows, issues)
        self.assertEqual(2, len(collapsed))
        top = collapsed[0]
        self.assertEqual(2, top["repeat_count"])
        self.assertEqual(100, top["first_seen"])
        self.assertEqual(300, top["last_seen"])
        self.assertEqual(["container", "docker"], top["merged_sources"])
        self.assertEqual(["v2.36.0", "v2.35.1"], top["versions"])
