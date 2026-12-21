"""R106 verification: 15 curated starter apps audit + enhanced preflight (duplicate ports, risks, arch normalization)."""
from pathlib import Path
import unittest
from unittest.mock import patch
import yaml

import store_compose
import store_precheck
import store_quality_audit


class R106CuratedStoreAndPreflightTests(unittest.TestCase):
    def test_curated_starter_has_15_valid_apps_with_100_percent_compatibility(self):
        apps_dir = Path("curated_store_starter/apps")
        dirs = sorted(p for p in apps_dir.iterdir() if p.is_dir())
        self.assertGreaterEqual(len(dirs), 15)
        for d in dirs:
            meta_file = d / "meta.yml"
            comp_file = d / "docker-compose.yml"
            self.assertTrue(meta_file.is_file(), f"missing meta.yml in {d.name}")
            self.assertTrue(comp_file.is_file(), f"missing docker-compose.yml in {d.name}")
            meta = yaml.safe_load(meta_file.read_text(encoding="utf-8"))
            self.assertTrue(meta.get("title"), f"missing title in {d.name}")
            self.assertTrue(meta.get("description"), f"missing description in {d.name}")

        report = store_quality_audit.audit_four_sources(".", host_arch="arm64")
        curated = report["by_source"]["curated"]
        self.assertGreaterEqual(curated["total"], 15)
        self.assertEqual(curated["failed"], 0, curated.get("reasons"))
        self.assertEqual(curated["compatibility_rate"], 100.0)

    def test_preflight_detects_duplicate_ports_and_sensitive_mounts(self):
        spec = {
            "services": {
                "a": {"image": "nginx:alpine", "ports": ["18910:80"], "platform": "linux/arm64"},
                "b": {
                    "image": "nginx:alpine",
                    "ports": ["18910:80"],
                    "privileged": True,
                    "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
                },
            }
        }
        with patch.object(store_compose, "_port_in_use", return_value=False):
            res = store_compose.run_preflight(spec, mount_paths=[], host_arch="aarch64")
        self.assertFalse(res["ready"])
        items = {c["item"]: c for c in res["checks"]}
        self.assertIn("端口冲突 (18910)", items)
        self.assertEqual(items["端口冲突 (18910)"]["status"], "error")
        self.assertEqual(items["镜像架构"]["status"], "ok")
        warns = [c["detail"] for c in res["checks"] if c["status"] == "warn"]
        self.assertTrue(any("privileged" in w for w in warns))
        self.assertTrue(any("docker.sock" in w for w in warns))

    def test_store_precheck_includes_curated_source_label(self):
        self.assertIn("curated", store_precheck._SOURCE_LABELS)


if __name__ == "__main__":
    unittest.main()
