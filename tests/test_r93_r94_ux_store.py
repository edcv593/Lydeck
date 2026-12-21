"""Regression tests for R93 (unified UX: search, pagination, batch feedback, retry, mobile) and R94 (4-source store quality)."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-r93-94-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("SESSION_SECRET", "test-secret-r93-r94")

import app as center
import store_compose
import store_quality_audit


class R93R94UxAndStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_data = center.data
        center.data = Path(self.tmp.name)
        center.app.config["TESTING"] = True
        self.client = center.app.test_client()
        page = self.client.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', page.get_data(as_text=True))
        self.client.post("/login", data={"username": "admin", "password": os.environ["ADMIN_PASSWORD"], "csrf": m.group(1)})

    def tearDown(self):
        center.data = self.orig_data
        self.tmp.cleanup()

    # --- R93: Unified UX across networks, ports, notifications, workbench ---

    def test_r93_notifications_has_search_pagination_retry_and_batch_test(self):
        res = self.client.get("/notifications")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        for marker in ("delivery-search", "delivery-pager", "delivery-prev", "delivery-next", "delivery-retry-btn", "btn-test-all", "@media(max-width:760px)"):
            self.assertIn(marker, html)

    def test_r93_network_and_ports_templates_have_search_pagination_and_mobile_layout(self):
        net_html = Path("templates/_network.html").read_text(encoding="utf-8")
        for marker in ('id="net-pager"', 'id="net-prev"', 'id="net-next"', 'type="search"', 'id="port-sort"', 'id="port-check-input"'):
            self.assertIn(marker, net_html)
        net_css = Path("static/netops.css").read_text(encoding="utf-8")
        self.assertIn("@media", net_css)

    # --- R94: 4-source store quality audit ---

    def test_r94_four_source_sampling_dedup_port_conflict_and_multiservice(self):
        report = store_quality_audit.audit_four_sources(root_dir=".", host_arch="arm64", occupied_ports={18902})
        self.assertEqual(set(report["by_source"].keys()), {"curated", "fnos", "1panel", "casaos"})
        self.assertGreaterEqual(report["by_source"]["curated"]["total"], 5)
        self.assertEqual(report["by_source"]["curated"]["compatibility_rate"], 100.0)
        # Port 18902 conflict flagged on 1panel-stack
        rec_1p = next(r for r in report["records"] if r["name"] == "1panel-stack")
        self.assertFalse(rec_1p["ok"])
        self.assertTrue(any("18902" in reason for reason in rec_1p["reasons"]))
        # Malformed YAML caught on casaos-broken-yaml
        rec_bad = next(r for r in report["records"] if r["name"] == "casaos-broken-yaml")
        self.assertFalse(rec_bad["ok"])

        # Deduplication across sources
        apps = [
            ("whoami", {"title": "Whoami", "category": "工具"}),
        ]
        listings = [
            ("fnos", "whoami", [], {"title": "Whoami", "category": "Tools"}),
            ("1panel", "uptime-kuma", [], {"title": "Uptime Kuma", "category": "监控"}),
            ("casaos", "uptime-kuma", [], {"title": "Uptime Kuma", "category": "Monitor"}),
        ]
        kept_listings = store_compose.deduplicate_catalog(apps, listings)
        kuma = [x for x in kept_listings if "uptime-kuma" in str(x[1]).lower()]
        self.assertEqual(len(kuma), 1)
        self.assertEqual(len(kept_listings), 1)

        # Multi-service preflight passes when ports free
        multi_yaml = "services:\n  db:\n    image: postgres:16-alpine\n  web:\n    image: nginx:alpine\n    depends_on:\n      - db\n    ports:\n      - '18991:80'\n"
        import yaml as _yaml
        with patch("store_compose._port_in_use", return_value=False):
            pf = store_compose.run_preflight(_yaml.safe_load(multi_yaml), host_ports=[18991], data_dir=self.tmp.name, host_arch="arm64")
        self.assertTrue(pf.get("ready", pf.get("ok")))


if __name__ == "__main__":
    unittest.main()
