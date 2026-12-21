import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import compose_sync as sync

OLD = "registry.example:5000/team/lydeck:v1.9.9"
NEW = "registry.example:5000/team/lydeck:v2.0.0"
DOC = f"services:\r\n  panel:\r\n    image: '{OLD}' # keep\r\n  other:\r\n    image: {OLD}\r\n"


class ComposeSyncTests(unittest.TestCase):
    def setUp(self):
        self.labels = {
            "com.docker.compose.project.working_dir": "/srv/my stack",
            "com.docker.compose.project.config_files": "/srv/my stack/docker-compose.yml",
            "com.docker.compose.service": "panel",
        }
        self.attrs = {"Config": {"Labels": self.labels, "Image": OLD}}

    def test_worker(self):
        client = Mock()
        sync.sync_after_upgrade(client, self.attrs, NEW)
        args = client.containers.run.call_args.kwargs
        self.assertEqual(args["command"], ["docker-compose.yml", "panel", OLD, NEW])
        self.assertEqual([m["Source"] for m in args["mounts"]], ["/srv/my stack"])
        self.assertTrue(args["network_disabled"])
        self.assertTrue(args["remove"])

    def test_unsafe_sources(self):
        for path in ("", "/outside/compose.yaml", "a.yml,b.yml", "../compose.yaml", "/etc/passwd"):
            self.labels["com.docker.compose.project.config_files"] = path
            self.assertIsNone(sync.project(self.attrs, NEW))
        self.assertIsNone(sync.project({}, NEW))

    def test_explicit_tag(self):
        self.assertEqual(sync.render(DOC, "panel", OLD, NEW), DOC.replace(OLD, NEW, 1))
        for ref in ("main", "latest", "v1.9.8", "v2.0.0-beta", "v1.9.9"):
            self.assertFalse(sync.is_upgrade(OLD, OLD.rsplit(":", 1)[0]+":"+ref))
        self.assertFalse(sync.is_upgrade(OLD, "other:v3.0.0"))
        for value in ("build: .", "image: ${IMAGE}", "image: changed", "image: &base "+OLD,
                      "image: "+OLD+"\n    image: "+OLD):
            self.assertIsNone(sync.render("services:\n  panel:\n    "+value, "panel", OLD, NEW))
        alias = f"services:\n  a: &a\n    image: {OLD}\n  panel: *a\n"
        self.assertIsNone(sync.render(alias, "panel", OLD, NEW))

    @unittest.skipUnless(hasattr(os, "fchown"), "Linux helper")
    def test_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "compose.yaml"
            path.write_bytes(DOC.encode())
            path.chmod(0o640)
            with patch.object(os, "replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    sync.rewrite(path, "panel", OLD, NEW)
            self.assertEqual(path.read_bytes(), DOC.encode())
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertTrue(sync.rewrite(path, "panel", OLD, NEW))
            self.assertEqual(path.read_bytes(), DOC.replace(OLD, NEW, 1).encode())
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertFalse(sync.rewrite(path, "panel", OLD, NEW))

    def test_helper_only_syncs_after_success(self):
        import ast
        import docker
        helper = next(ast.literal_eval(stmt.value) for stmt in ast.parse(
            (Path(__file__).resolve().parents[1] / "backend/self_update.py").read_text(encoding="utf8")).body
            if isinstance(stmt, ast.Assign) and getattr(stmt.targets[0], "id", "") == "_HELPER_SCRIPT")
        for status in ("running", "exited"):
            old, new, client = Mock(), Mock(), Mock()
            old.attrs = dict(self.attrs, HostConfig={}, Id="old")
            new.attrs = {"State": {}}
            new.status = status
            client.containers.get.side_effect = [old, new]
            client.api.create_container_from_config.return_value = {"Id": "new"}
            with patch.dict(os.environ, LYDECK_OLD_ID="old", LYDECK_TARGET_IMAGE=NEW), \
                    patch.object(docker, "from_env", return_value=client), patch("time.sleep"), \
                    patch.object(sync, "sync_after_upgrade", side_effect=OSError) as call:
                if status == "running":
                    exec(helper, {})
                    call.assert_called_once()
                    old.start.assert_not_called()
                else:
                    with self.assertRaises(SystemExit):
                        exec(helper, {})
                    call.assert_not_called()
                    old.start.assert_called_once()
