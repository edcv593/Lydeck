import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
import docker
import container_ops
from tests.test_web import center


class Round45To51CoreDockerTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()

    def test_r45_edit_preview_diff_and_protected_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            attrs = {
                "Id": "1111222233334444",
                "Name": "/demo-app",
                "Config": {"Image": "nginx:1.25", "Env": ["TZ=Asia/Tokyo", "DB_PASS=secret123"], "Cmd": ["nginx"]},
                "HostConfig": {"RestartPolicy": {"Name": "no"}, "NetworkMode": "bridge", "NanoCpus": 1000000000, "Memory": 268435456},
                "NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}},
                "Mounts": [],
            }
            plan = container_ops.preview_edit(Path(folder), attrs, {
                "image": "nginx:1.27",
                "ports": "8088:80/tcp",
                "env": "TZ=Asia/Tokyo\nDB_PASS=••••••\nMODE=prod",
                "restart_policy": "unless-stopped",
            })
            self.assertTrue(plan["token"])
            fields = {c["field"] for c in plan["changes"]}
            self.assertIn("镜像", fields)
            self.assertIn("端口映射", fields)
            self.assertIn("环境变量", fields)
            self.assertIn("重启策略", fields)

            # Ensure untouched masked secret stayed secret123 internally, not sentinel
            norm = container_ops.normalize_edit_payload(
                {"env": "DB_PASS=••••••"},
                container_ops.extract_editable_spec(attrs),
            )
            self.assertEqual(dict(norm["env"])["DB_PASS"], "secret123")

    def test_r45_apply_edit_rolls_back_on_create_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            old_container = MagicMock()
            old_container.attrs = {
                "Id": "aaaa1111bbbb2222",
                "Name": "/my-web",
                "State": {"Status": "running"},
                "Config": {"Image": "nginx:1.25", "Env": []},
                "HostConfig": {"RestartPolicy": {"Name": "no"}, "NetworkMode": "bridge"},
                "NetworkSettings": {"Ports": {}},
                "Mounts": [],
            }
            plan = container_ops.preview_edit(Path(folder), old_container.attrs, {"image": "nginx:bad"})
            fake_client = MagicMock()
            fake_client.containers.get.return_value = old_container
            fake_client.containers.create.side_effect = RuntimeError("port already in use")

            with self.assertRaises(RuntimeError) as ctx:
                container_ops.apply_edit(fake_client, Path(folder), "aaaa1111bbbb2222", {"image": "nginx:bad"}, plan["token"])
            self.assertIn("自动回滚", str(ctx.exception))
            old_container.stop.assert_called_once()
            self.assertEqual(old_container.rename.call_count, 2)
            old_container.rename.assert_called_with("my-web")
            old_container.start.assert_called_once()

    def test_r46_clone_and_compose_export_redacts_secrets(self):
        attrs = {
            "Id": "cccc3333dddd4444",
            "Name": "/actual-budget",
            "Config": {"Image": "actualbudget/actual-server:latest", "Env": ["TZ=UTC", "API_SECRET=topsecret"]},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": "bridge"},
            "NetworkSettings": {"Ports": {"5006/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5006"}]}},
            "Mounts": [{"Type": "volume", "Name": "actual_data", "Destination": "/data", "RW": True}],
        }
        yml = container_ops.container_to_compose(attrs)
        self.assertIn("actualbudget/actual-server:latest", yml)
        self.assertIn("${API_SECRET}", yml)
        self.assertNotIn("topsecret", yml)

        fake_src = MagicMock()
        fake_src.attrs = attrs
        fake_cloned = MagicMock()
        fake_cloned.id = "newid123"
        fake_client = MagicMock()
        fake_client.containers.get.return_value = fake_src
        fake_client.containers.create.return_value = fake_cloned
        res = container_ops.clone_container(fake_client, "cccc3333dddd4444", "actual-copy", keep_ports=False)
        self.assertEqual(res["id"], "newid123")
        self.assertNotIn("ports", fake_client.containers.create.call_args.kwargs)

    def test_r47_r48_r51_pages_and_endpoints(self):
        fake_docker = MagicMock()
        fake_docker.api.containers.return_value = []
        fake_c = MagicMock()
        fake_c.name = "/demo"
        fake_c.id = "1234567890ab"
        fake_c.logs.return_value = b"2026-12-13T12:00:00Z INFO ok\n2026-12-13T12:00:01Z ERROR crash\n"
        fake_docker.containers.list.return_value = [fake_c]
        fake_vol = MagicMock()
        fake_vol.name = "test_vol"
        fake_vol.attrs = {"Name": "test_vol", "Driver": "local", "Mountpoint": "/var/lib/docker/volumes/test_vol/_data"}
        fake_docker.volumes.create.return_value = fake_vol
        fake_docker.volumes.get.return_value = fake_vol

        with patch("console_views.docker.from_env", return_value=fake_docker):
            logs_page = self.client.get("/docker/logs", auth=("admin", "test-only"))
            self.assertEqual(logs_page.status_code, 200)
            self.assertIn('id="log-center"', logs_page.get_data(as_text=True))

            q_res = self.client.get("/docker/logs/query?level=error", auth=("admin", "test-only"))
            self.assertEqual(q_res.status_code, 200)
            self.assertEqual(len(q_res.json["entries"]), 1)
            self.assertEqual(q_res.json["entries"][0]["severity"], "error")

            v_insp = self.client.get("/docker/volumes/test_vol/inspect", auth=("admin", "test-only"))
            self.assertEqual(v_insp.status_code, 200)
            self.assertEqual(v_insp.json["driver"], "local")

    def test_rollback_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            client = MagicMock()
            old = client.containers.get.return_value
            old.attrs = {"Id":"demo", "Name":"/web", "State":{"Status":"running"},
                         "Config":{"Image":"web:1"}}
            plan = container_ops.preview_edit(folder, old.attrs, {"image":"web:2"})
            client.containers.create.side_effect = RuntimeError("create failed")
            old.start.side_effect = RuntimeError("cannot restart")
            with self.assertRaisesRegex(RuntimeError, "未能确认回滚"):
                container_ops.apply_edit(client, folder, "demo", {"image":"web:2"}, plan["token"])

    def test_changed_state_invalidates_preview_before_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            client = MagicMock()
            old = client.containers.get.return_value
            old.attrs = {"Id":"demo", "Name":"/web", "State":{"Status":"running"},
                         "Config":{"Image":"web:1"}}
            plan = container_ops.preview_edit(folder, old.attrs, {"image":"web:2"})
            old.attrs["Name"] = "/another"
            with self.assertRaisesRegex(ValueError, "重新预览"):
                container_ops.apply_edit(client, folder, "demo", {"image":"web:2"}, plan["token"])
            old.stop.assert_not_called()
            old.rename.assert_not_called()

    def test_form_preview_validates_session(self):
        auth = ("admin", "test-only")
        self.client.get("/login")
        with self.client.session_transaction() as session:
            token = session["csrf"]
        path = "/docker/containers/demo/edit/preview"
        self.assertEqual(self.client.post(path,auth=auth,data={"image":"web:2"}).status_code,403)
        with patch("console_views.docker.from_env") as engine:
            engine.return_value.containers.get.return_value.attrs = {
                "Id":"demo", "Name":"/web", "State":{"Status":"running"}, "Config":{"Image":"web:1"}}
            r = self.client.post(path,auth=auth,data={"image":"web:2","csrf":token})
            self.assertEqual(r.status_code,200)
            self.assertTrue(r.json["token"])

    def test_rebuild_preserves_user_and_rejects_auto_remove(self):
        opts = {}
        container_ops.preserve_runtime({"Config":{"User":"1001"}, "HostConfig":{"ReadonlyRootfs":True}}, opts)
        self.assertEqual(opts, {"user":"1001", "read_only":True})
        with self.assertRaises(ValueError):
            container_ops.preserve_runtime({"HostConfig":{"AutoRemove":True}}, {})

    def test_snapshot_rejects_links_and_parent_paths(self):
        import tarfile
        import storage_ops
        with tempfile.TemporaryDirectory() as root:
            archive = Path(root)/"sample.tar"
            for name, kind in (("../outside",tarfile.REGTYPE), ("link",tarfile.SYMTYPE)):
                with tarfile.open(archive,"w") as out:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    out.addfile(member)
                with self.assertRaises(ValueError):
                    storage_ops.validate_snapshot(archive)

    def test_occupied_volume_cannot_be_removed(self):
        import storage_ops
        engine = MagicMock()
        engine.volumes.get.return_value.attrs = {"Driver":"local"}
        engine.api.containers.return_value = [{"State":"exited"}]
        with self.assertRaises(ValueError):
            storage_ops.manage(engine,Path("."),"data","delete",{"confirm":"data"})
        engine.volumes.get.return_value.remove.assert_not_called()
