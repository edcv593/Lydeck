import base64
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dm-deploy-tpl-"))
os.environ.setdefault("ADMIN_PASSWORD", "test-only")
os.environ.setdefault("LAN_HOST", "localhost")

import app as app_mod
import compose_sync


class TestDeployTemplates(unittest.TestCase):
    def test_prebuilt_compose_templates_are_valid_and_self_update_compatible(self):
        templates = [
            ROOT / "compose.yaml",
            ROOT / "deploy/compose/nas-quick.yaml",
            ROOT / "deploy/compose/linux-proxy.yaml",
        ]
        for path in templates:
            with self.subTest(template=str(path.relative_to(ROOT))):
                text = path.read_text(encoding="utf-8")
                data = yaml.safe_load(text)
                self.assertIn("services", data)
                self.assertIn("center", data["services"])
                center = data["services"]["center"]
                image = center.get("image", "")
                self.assertRegex(image, r"^ghcr\.io/edcv593/lydeck:v\d+\.\d+\.\d+$")
                self.assertNotIn(":latest", image)
                self.assertIn("healthcheck", center)
                vols = center.get("volumes") or []
                self.assertIn("/var/run/docker.sock:/var/run/docker.sock", vols)
                self.assertTrue(any(str(v).endswith(":/data") for v in vols))
                # Verify built-in self-update Compose sync can cleanly rewrite the image tag.
                bumped = re.sub(
                    r":v(\d+)\.(\d+)\.(\d+)$",
                    lambda m: f":v{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}",
                    image,
                )
                updated = compose_sync.render(text, "center", image, bumped)
                self.assertIsNotNone(updated)
                self.assertIn(bumped, updated)

    def test_dev_compose_template_and_env_example_are_valid(self):
        dev = yaml.safe_load((ROOT / "compose.dev.yaml").read_text(encoding="utf-8"))
        self.assertEqual(dev["services"]["center"].get("build"), ".")
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        for key in ("ADMIN_PASSWORD=", "LAN_HOST=", "BIND_IP=", "PANEL_PORT=", "TZ="):
            self.assertIn(key, env_example)

    def test_install_script_matches_app_version_and_forbids_latest(self):
        script = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        self.assertIn(f'DEFAULT_VERSION="{app_mod.APP_VERSION}"', script)
        self.assertIn("ghcr.io/edcv593/lydeck", script)
        self.assertIn("latest", script)

    def test_home_falls_back_when_lan_host_env_is_unset(self):
        app_mod.worker_started = True
        with tempfile.TemporaryDirectory() as td:
            old_data = app_mod.data
            app_mod.data = Path(td)
            try:
                client = app_mod.app.test_client()
                raw_cred = f"admin:{app_mod.password}".encode("utf-8")
                auth = {"Authorization": "Basic " + base64.b64encode(raw_cred).decode("ascii")}
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("LAN_HOST", None)
                    with patch("app.docker.from_env") as engine:
                        engine.return_value.containers.list.return_value = []
                        resp = client.get("/", headers=auth, base_url="http://192.168.1.88:8090")
                self.assertEqual(resp.status_code, 200)
            finally:
                app_mod.data = old_data


if __name__ == "__main__":
    unittest.main()
