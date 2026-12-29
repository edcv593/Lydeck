import base64
import os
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
    def test_prebuilt_compose_templates_use_latest_and_stay_sync_compatible(self):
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
                self.assertEqual(image, "ghcr.io/edcv593/lydeck:latest")
                self.assertIn("healthcheck", center)
                vols = center.get("volumes") or []
                self.assertIn("/var/run/docker.sock:/var/run/docker.sock", vols)
                self.assertTrue(any(str(v).endswith(":/data") for v in vols))
                # Verify built-in self-update Compose sync still rewrites cleanly when a user pins a version tag.
                pinned_old = "ghcr.io/edcv593/lydeck:v2.18.5"
                pinned_new = "ghcr.io/edcv593/lydeck:v2.18.6"
                pinned_text = text.replace(image, pinned_old, 1)
                updated = compose_sync.render(pinned_text, "center", pinned_old, pinned_new)
                self.assertIsNotNone(updated)
                self.assertIn(pinned_new, updated)

    def test_ci_workflow_publishes_latest_only_on_stable_release_tags(self):
        wf = (ROOT / ".github/workflows/image.yml").read_text(encoding="utf-8")
        self.assertIn("type=raw,value=latest,enable=${{ startsWith(github.ref, 'refs/tags/v') && !contains(github.ref, '-') }}", wf)

    def test_dev_compose_template_and_env_example_are_valid(self):
        dev = yaml.safe_load((ROOT / "compose.dev.yaml").read_text(encoding="utf-8"))
        self.assertEqual(dev["services"]["center"].get("build"), ".")
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        for key in ("ADMIN_PASSWORD=", "LAN_HOST=", "BIND_IP=", "PANEL_PORT=", "TZ="):
            self.assertIn(key, env_example)

    def test_install_script_defaults_to_latest(self):
        script = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        self.assertIn('DEFAULT_VERSION="latest"', script)
        self.assertIn("ghcr.io/edcv593/lydeck", script)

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

    def test_compose_deploy_uses_accelerated_pull_when_candidates_available(self):
        spec = "services:\n  symedia:\n    image: shenxianmq/symedia:latest\n    ports:\n      - '8095:8095'\n"
        calls = []

        def fake_cli(args, **kwargs):
            calls.append(list(args))
            return ""

        with patch.object(app_mod, "cli", side_effect=fake_cli), \
             patch.object(app_mod.net_accel, "pull_candidates", return_value=[("relay.example/docker.io/shenxianmq/symedia:latest", {}, "relay")]):
            app_mod.deploy("center-symedia", 8095, spec, pull=True)

        self.assertIn(["pull", "shenxianmq/symedia:latest"], calls)
        self.assertFalse(any("compose" in c and "pull" in c for c in calls))
        self.assertTrue(any("compose" in c and "up" in c for c in calls))

    def test_container_error_diagnosis_ipv6_ports_and_cpu_step(self):
        import container_ops

        class FakeAPIError(Exception):
            def __init__(self, explanation):
                super().__init__(explanation)
                self.explanation = explanation

        msg_port = container_ops.explain_docker_error(
            FakeAPIError("driver failed programming external connectivity: Bind for 0.0.0.0:12900 failed: port is already allocated"),
            "启动",
        )
        self.assertIn("12900", msg_port)
        self.assertIn("占用", msg_port)

        msg_mount = container_ops.explain_docker_error(
            FakeAPIError("error while creating mount source path '/zspace/extdev/433060a9/AV': mkdir /zspace/extdev: read-only file system"),
            "启动",
        )
        self.assertIn("挂载路径", msg_mount)
        self.assertIn("/zspace/extdev/433060a9/AV", msg_mount)

        msg_net = container_ops.explain_docker_error(FakeAPIError("network custom_net not found"), "启动")
        self.assertIn("网络", msg_net)

        msg_redact = container_ops.explain_docker_error(FakeAPIError("failed with token=supersecret123"), "启动")
        self.assertNotIn("supersecret123", msg_redact)

        # IPv6 dual-stack port extraction, normalization (including legacy ::: syntax), and create kwargs
        attrs = {
            "Config": {"Image": "ghcr.io/sqzw-x/amane:latest", "Env": []},
            "HostConfig": {
                "NetworkMode": "bridge",
                "PortBindings": {
                    "8000/tcp": [
                        {"HostIp": "0.0.0.0", "HostPort": "12900"},
                        {"HostIp": "::", "HostPort": "23467"},
                    ]
                },
            },
            "Mounts": [],
        }
        extracted = container_ops.extract_editable_spec(attrs)
        self.assertIn("12900:8000/tcp", extracted["ports"])
        self.assertIn("[::]:23467:8000/tcp", extracted["ports"])

        normalized = container_ops.normalize_edit_payload(
            {"ports": "12900:8000/tcp\n:::23467:8000/tcp", "cpu_cores": "1"},
            extracted,
        )
        self.assertIn("[::]:23467:8000/tcp", normalized["ports"])
        self.assertEqual(normalized["cpu_cores"], 1.0)
        kwargs = container_ops._build_create_kwargs("amane", normalized)
        self.assertIn(("::", 23467), kwargs["ports"]["8000/tcp"])

        tpl = (ROOT / "templates/_containers.html").read_text(encoding="utf-8")
        self.assertIn('name="cpu_cores" type="number" step="any"', tpl)

        # Dual-stack identical wildcard ports (0.0.0.0:23467 + :::23467) collapse to single 23467:8000/tcp
        dual_same = {
            "Id": "abc123def456",
            "Name": "/amane",
            "State": {"Status": "exited"},
            "Config": {"Image": "ghcr.io/sqzw-x/amane:latest", "Env": []},
            "HostConfig": {
                "NetworkMode": "bridge",
                "PortBindings": {
                    "8000/tcp": [
                        {"HostIp": "0.0.0.0", "HostPort": "23467"},
                        {"HostIp": "::", "HostPort": "23467"},
                    ]
                },
            },
            "Mounts": [
                {"Type": "bind", "Source": "/b", "Destination": "/data", "RW": True},
                {"Type": "bind", "Source": "/a", "Destination": "/media", "RW": True},
            ],
        }
        spec_same = container_ops.extract_editable_spec(dual_same)
        self.assertEqual(spec_same["ports"], ["23467:8000/tcp"])
        self.assertEqual(spec_same["mounts"], ["/a:/media:rw", "/b:/data:rw"])

        # Shuffled Mounts order between preview and apply must keep preview token valid with zero fake mount diff
        with tempfile.TemporaryDirectory() as td:
            payload = {"ports": "25654:8000/tcp", "mounts": "/b:/data:rw\n/a:/media:rw"}
            plan = container_ops.preview_edit(td, dual_same, payload)
            self.assertEqual([c["field"] for c in plan["changes"]], ["端口映射"])

            shuffled = dict(dual_same, Mounts=list(reversed(dual_same["Mounts"])))
            before2 = container_ops.extract_editable_spec(shuffled)
            after2 = container_ops.normalize_edit_payload(payload, before2)
            import hashlib, json as _json
            canon2 = _json.dumps(
                [shuffled.get("Name"), shuffled["State"]["Status"], before2, after2],
                sort_keys=True,
                ensure_ascii=False,
            )
            hash2 = hashlib.sha256(canon2.encode()).hexdigest()[:24]
            self.assertTrue(container_ops._verify_plan(td, shuffled["Id"], hash2, plan["token"]))

    def test_container_rename_migrates_meta_and_guards_protected(self):
        from unittest.mock import MagicMock
        import container_meta
        import container_ops

        with tempfile.TemporaryDirectory() as td:
            container_meta.save_meta(td, "center-qmediasync-qmediasync-1", alias="QMediaSync", note="115 同步")
            client = MagicMock()
            c = MagicMock()
            c.id = "acbf8bd5cae912345678"
            c.name = "center-qmediasync-qmediasync-1"
            c.attrs = {
                "Id": c.id,
                "Name": "/center-qmediasync-qmediasync-1",
                "Config": {"Labels": {"com.docker.compose.project": "center-qmediasync"}},
            }
            client.containers.get.return_value = c

            res = container_ops.rename_container(client, td, c.id, "qmediasync")
            self.assertTrue(res["ok"])
            self.assertEqual(res["old_name"], "center-qmediasync-qmediasync-1")
            self.assertEqual(res["name"], "qmediasync")
            c.rename.assert_called_once_with("qmediasync")

            meta = container_meta.load_meta(td)
            self.assertNotIn("center-qmediasync-qmediasync-1", meta)
            self.assertEqual(meta["qmediasync"]["alias"], "QMediaSync")
            self.assertEqual(meta["qmediasync"]["note"], "115 同步")

            # Reject invalid name & unchanged name
            with self.assertRaises(ValueError):
                container_ops.rename_container(client, td, c.id, "-bad name")
            with self.assertRaises(ValueError):
                container_ops.rename_container(client, td, c.id, "center-qmediasync-qmediasync-1")

            # Protect panel itself (both by compose project and by hostname match)
            panel_c = MagicMock()
            panel_c.id = "panel1234567890"
            panel_c.name = "lydeck-center-1"
            panel_c.attrs = {"Id": panel_c.id, "Name": "/lydeck-center-1", "Config": {"Labels": {"com.docker.compose.project": "lydeck"}}}
            client.containers.get.return_value = panel_c
            with self.assertRaises(PermissionError):
                container_ops.rename_container(client, td, panel_c.id, "renamed-panel")

            self_c = MagicMock()
            self_c.id = "abcdef1234567890"
            self_c.name = "my-panel"
            self_c.attrs = {"Id": self_c.id, "Name": "/my-panel", "Config": {"Labels": {}}}
            client.containers.get.return_value = self_c
            with patch("container_ops.socket.gethostname", return_value="abcdef123456"):
                with self.assertRaises(PermissionError):
                    container_ops.rename_container(client, td, self_c.id, "renamed-self")


if __name__ == "__main__":
    unittest.main()
