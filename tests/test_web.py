import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sandbox = tempfile.TemporaryDirectory()
os.environ.update(DATA_DIR=sandbox.name, ADMIN_PASSWORD="test-only", LAN_HOST="localhost",
                  CATALOG_DIR=str(Path(__file__).resolve().parents[1] / "catalog"),
                  FN_SOURCES_DIR=str(Path(sandbox.name) / "fn"))
import app as center


class WebFlow(unittest.TestCase):
    def test_paths(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.assertEqual(client.get("/").status_code,401)
        with patch("app.docker.from_env") as engine, patch("app.deploy") as deploy:
            engine.return_value.containers.list.return_value = []
            self.assertEqual(client.get("/", headers=auth).status_code,200)
            with client.session_transaction() as s:
                token = s["csrf"]
            path = "/install/whoami"
            self.assertEqual(client.post(path,headers=auth,data={"port":"19001"}).status_code,403)
            fields = {"csrf":token,"port":"19001"}
            self.assertEqual(client.post(path,headers=auth,data=fields).status_code,302)
            self.assertEqual(client.post(path,headers=auth,data=fields).status_code,409)
            deploy.assert_called_once()
            c = MagicMock()
            c.name = "whoami"
            c.attrs = {"Config":{"Image":"traefik/whoami:latest"}, "HostConfig":{}, "State":{"Running":True}}
            c.labels = {"com.docker.compose.project":"center-whoami"}
            engine.return_value.containers.get.return_value = c
            fields.update(name="whoami",mode="auto")
            self.assertEqual(client.post("/updates/policy",headers=auth,data=fields).status_code,302)
            with center.status_db() as conn, patch("app.check", return_value=("有更新","abc")):
                with patch("app.update_policy.load_policy", return_value={"auto_update_enabled":False}):
                    center.inspect_one(conn,c,"scheduled")
                    deploy.assert_called_once()
                c.id = "a"*64
                c.status = "running"
                c.labels["com.docker.compose.service"]="whoami"
                engine.return_value.containers.list.return_value=[c]
                with patch("app.update_policy.load_policy", return_value={"auto_update_enabled":True}), patch("app.make_backup") as backup, patch("app.remote_config_digest",return_value="abc"):
                    center.inspect_one(conn,c,"scheduled")
                    backup.assert_called_once()
                self.assertEqual(deploy.call_count,2)
                self.assertEqual(conn.execute("select state from checks").fetchone()[0],"更新完成")

    def test_application_entry_selects_network(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        container = MagicMock()
        container.name = "routing-web"
        container.status = "running"
        container.labels = {"com.docker.compose.project": "center-routing-example"}
        container.attrs = {"NetworkSettings": {"Ports": {"5006/tcp": [{"HostPort": "18088"}]}}}
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)",
                         ("center-routing-example", 18088, "services: {web: {image: demo}}"))
            conn.execute("INSERT INTO links VALUES(?,?,?)",
                         (container.name, "", "https://routing.example.test"))
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = [container]
            for host in ("localhost", "127.0.0.1", "[::1]"):
                page = client.get("/", headers=auth, base_url=f"http://{host}:18090").text
                self.assertIn('href="http://localhost:18088"', page)
            page = client.get("/", headers=auth, base_url="https://panel.example.test").text
            self.assertIn('href="https://routing.example.test"', page)
            self.assertNotIn('href="http://localhost:18088"', page)

            api = MagicMock()
            api.name, api.status = "api", "running"
            api.labels = container.labels.copy()
            api.attrs = {"NetworkSettings": {"Ports": {"80/tcp": [{"HostPort": "18041"}]}}}
            with center.status_db() as conn:
                conn.execute("INSERT INTO links VALUES(?,?,?)", ("api", "", "https://api.test"))
            with patch("app.render_template", return_value="ok") as render:
                for order in ([container, api], [api, container]):
                    engine.return_value.containers.list.return_value = order
                    for host, url in [("localhost", "http://localhost:18088"), ("panel.test", "https://routing.example.test")]:
                        client.get("/", headers=auth, base_url="https://" + host)
                        ctx = render.call_args.kwargs
                        self.assertEqual(ctx["projects"]["routing-example"], url)
                        self.assertEqual(ctx["installed"][0]["url"], url)
                container.status = "exited"
                client.get("/", headers=auth)
                self.assertEqual(render.call_args.kwargs["installed"][0]["url"], "http://localhost:18041")

    def test_container_controls_require_session_and_guard_panel(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = []
            target = engine.return_value.containers.get.return_value
            target.short_id = "other"
            client.get("/", headers=auth)
            with client.session_transaction() as session:
                fields = {"name": "demo", "csrf": session["csrf"]}
            self.assertEqual(client.post("/containers/stop", headers=auth, data={"name":"demo"}).status_code, 403)
            self.assertEqual(client.post("/containers/restart", headers=auth, data=fields).status_code, 302)
            target.restart.assert_called_once_with(timeout=15)
            target.short_id = center.socket.gethostname()
            self.assertEqual(client.post("/containers/stop", headers=auth, data=fields).status_code, 409)
            target.stop.assert_not_called()
            target.logs.return_value = (chunk for chunk in [b"<script>log</script>"])
            response = client.get("/containers/logs/demo", headers=auth)
            self.assertEqual(response.content_type, "text/plain; charset=utf-8")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.data, b"<script>log</script>")

    def test_project_action_rejects_replaced_container(self):
        center.worker_started = True
        client = center.app.test_client()
        headers = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        with patch("app.docker.from_env") as engine:
            target = engine.return_value.containers.get.return_value
            target.id, target.name, target.status = "a"*64, "demo", "running"
            target.labels = {"com.docker.compose.project":"demo"}
            engine.return_value.containers.list.return_value = [target]
            page = client.get("/workbench/project/demo",headers=headers)
            self.assertIn('name="expected_id" value="'+target.id+'"',page.text)
            with client.session_transaction() as session:
                fields = dict(csrf=session["csrf"], name="demo", return_project="demo",
                              expected_id=target.id, expected_state="running")
            target.id = "b"*64
            self.assertEqual(client.post("/containers/restart",data=fields,headers=headers).status_code,409)
            target.restart.assert_not_called()
            fields["expected_id"] = target.id
            res = client.post("/containers/restart",data=fields,headers=headers)
            self.assertEqual(res.status_code,302)
            self.assertIn("/workbench/project/demo",res.location)
            target.restart.assert_called_once()

    def test_project_compose_draft_validates_and_preserves_deployment(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        name = "draft-test"
        original = "services: {web: {image: nginx:alpine}}"
        edited = "services: {web: {image: nginx:stable}}"
        path = "/workbench/project/" + name
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)", (name, 18095, original))
        with patch("app.docker.from_env") as engine, patch("app.cli") as validate, patch("app.deploy") as deploy:
            engine.return_value.containers.list.return_value = []
            page = client.get(path, headers=auth)
            self.assertIn(original, page.text)
            with client.session_transaction() as session:
                fields = {"csrf":session["csrf"], "revision":"0", "base":center.sha256(original.encode()).hexdigest(), "compose":"services: ["}
            self.assertEqual(client.post(path, headers=auth, data=fields).status_code, 400)
            validate.assert_not_called()
            fields["compose"] = edited
            self.assertEqual(client.post(path, headers=auth, data=fields).status_code, 302)
            self.assertIn(edited, client.get(path, headers=auth).text)
            self.assertEqual(client.post(path, headers=auth, data=fields).status_code, 409)
            validate.assert_called_once()
            deploy.assert_not_called()
        with center.status_db() as conn:
            self.assertEqual(conn.execute("SELECT spec FROM managed WHERE project=?", (name,)).fetchone()[0], original)

    def test_compose_failure_retains_checkpoint_for_manual_rollback(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        name = "apply-compose-test"
        original = "services: {web: {image: nginx:alpine}}"
        edited = "services: {web: {image: nginx:stable}}"
        path = "/workbench/project/" + name
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)", (name, 18095, original))
            conn.execute("INSERT INTO compose_drafts VALUES(?,?,1)", (name, edited))
            conn.execute("INSERT INTO draft_bases VALUES(?,?)", (name,center.sha256(original.encode()).hexdigest()))
        events = []
        def backup(*args):
            events.append("backup")
            return "a" * 32
        def deployment(*args, **kwargs):
            events.append("rollback" if kwargs["offline"] else "apply")
            if not kwargs["offline"]:
                raise RuntimeError("fixture failure")
        with patch("app.docker.from_env") as engine, patch("app.service_containers"), patch("app.pin_snapshot", return_value=original), patch("app.make_backup", side_effect=backup), patch("app.deploy", side_effect=deployment):
            engine.return_value.containers.list.return_value = []
            page = client.get(path, headers=auth)
            self.assertIn("预览已保存草稿", page.text)
            with client.session_transaction() as session:
                fields = {"csrf":session["csrf"], "revision":"1", "base":center.sha256(original.encode()).hexdigest()}
            page = client.post(path+"/compose/apply", headers=auth, data=fields, follow_redirects=True)
            self.assertIn("回滚 Compose", page.text)
            with center.status_db() as conn:
                self.assertEqual(conn.execute("SELECT phase FROM compose_releases WHERE project=?", (name,)).fetchone()[0], "failed")
            board = client.get("/docker/protection", headers=auth)
            self.assertIn(path + "?tab=rollback", board.text)
            self.assertIn("检查回滚点", board.text)
            fields["checkpoint"] = "a" * 32
            response = client.post(path+"/compose/rollback", headers=auth, data=fields)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(events, ["backup", "apply", "rollback"])
            board = client.get("/docker/protection", headers=auth)
            self.assertEqual(board.status_code, 200)
            self.assertNotIn(path + "?tab=rollback", board.text)

    def test_project_resource_stats_and_terminal_are_scoped(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = []
            container = engine.return_value.containers.get.return_value
            container.labels = {"com.docker.compose.project": "resource-demo"}
            container.status = "running"
            container.stats.return_value = {
                "cpu_stats": {"cpu_usage": {"total_usage": 200}, "system_cpu_usage": 1000, "online_cpus": 4},
                "memory_stats": {"usage": 2048, "limit": 4096, "stats": {"inactive_file": 512}},
                "networks": {"eth0": {"rx_bytes": 900, "tx_bytes": 120}, "eth1": {"rx_bytes": 100, "tx_bytes": 80}},
                "blkio_stats": {"io_service_bytes_recursive": [
                    {"op": "Read", "value": 1024}, {"op": "Write", "value": 512},
                    {"op": "read", "value": 512}, {"op": "Total", "value": 4096},
                ]},
            }
            root = "/workbench/project/resource-demo/containers/test"
            sample = client.get(root+"/stats", headers=auth).json
            self.assertEqual(sample["memory"], 1536)
            self.assertEqual((sample["rx"], sample["tx"], sample["read"], sample["write"]), (1000, 200, 1536, 512))
            container.stats.return_value.pop("blkio_stats")
            self.assertIsNone(client.get(root+"/stats", headers=auth).json["read"])
            self.assertEqual(client.get(root.replace("resource-demo", "other")+"/stats", headers=auth).status_code,404)
            client.get("/", headers=auth)
            with client.session_transaction() as session:
                csrf = session["csrf"]
            api = engine.return_value.api
            api.exec_create.return_value = {"Id": "test-exec"}
            api.exec_start.return_value._sock.recv.return_value = b"fixture shell"
            response = client.post(root+"/terminal", headers=auth, data={"csrf":csrf})
            self.assertEqual(response.status_code,201)
            url = "/workbench/terminal/"+response.json["token"]
            try:
                other = center.app.test_client()
                other.get("/", headers=auth)
                with other.session_transaction() as session:
                    wrong = session["csrf"]
                self.assertEqual(other.post(url, headers=auth, data={"csrf":wrong}).status_code,404)
                reply = client.post(url, headers=auth, data={"csrf":csrf,"input":"exit\n","rows":"28","cols":"90"})
                self.assertEqual(center.base64.b64decode(reply.json["output"]), b"fixture shell")
                api.exec_resize.assert_called_once_with("test-exec", height=28, width=90)
            finally:
                self.assertTrue(client.post(url, headers=auth, data={"csrf":csrf,"close":"yes"}).json["closed"])

    def test_fn_import(self):
        path = center.fn_sources / "demo"
        (path / "app/docker").mkdir(parents=True,exist_ok=True)
        (path / "manifest").write_text("display_name=demo")
        file = path / "app/docker/docker-compose.yaml"
        file.write_text('services: {web: {image: "demo:1", ports: ["8000:80"]}}')
        self.assertIn("fn-demo",center.portable_sources(center.fn_sources))
        file.write_text('services: {web: {image: demo, privileged: true}}')
        self.assertNotIn("fn-demo", center.portable_sources(center.fn_sources))

    def test_casa_preview(self):
        path = center.fn_sources / "casa-demo"
        path.mkdir(parents=True, exist_ok=True)
        (path / "docker-compose.yml").write_text("""
x-casaos:
  title: {en_us: Demo App}
  category: Utilities
services:
  web:
    image: example:1
    ports: ["8000:80"]
""", encoding="utf-8")
        metadata, spec, source = center.store_entries()["casa-casa-demo"]
        self.assertEqual((metadata["name"], source), ("Demo App", "CasaOS"))
        self.assertEqual(center.preview(spec), [("web", "example:1", ["${APP_PORT}:80"], 0)])


    def test_online_install_configuration(self):
        from online_store import normalize, configured_spec
        import yaml
        meta, service = normalize("1panel", "demo", yaml.safe_load("""
networks:
  1panel-network: {external: true}
services:
  demo:
    image: example:2
    networks: [1panel-network]
    ports: ["${PANEL_APP_PORT_HTTP}:8080"]
    volumes: ["./data:/data"]
    environment: {TZ: "${TZ}"}
"""))
        result = yaml.safe_load(configured_spec(meta, service, {"env_TZ":"Asia/Shanghai","mount_0":"/srv/demo"}, 19000, "127.0.0.1"))["services"]["web"]
        self.assertEqual(result["ports"], ["127.0.0.1:19000:8080"])
        self.assertEqual(result["environment"], {"TZ":"Asia/Shanghai"})
        self.assertEqual(result["volumes"][0]["source"], "/srv/demo")
        with self.assertRaises(ValueError):
            configured_spec(meta,service,{"mount_0":"../data"},19000,"127.0.0.1")

    def test_multiservice_store(self):
        from online_store import normalize_stack, configured_stack
        import yaml
        meta, template = normalize_stack("casaos", "demo", yaml.safe_load("""
services:
  web:
    image: nginx:alpine
    depends_on: [backend]
    ports: ["8080:80"]
    environment: {DEMO: fallback}
  backend:
    image: nginx:alpine
    volumes: ["state:/data"]
volumes:
  state: {}
"""))
        stack = yaml.safe_load(configured_stack(meta, template, {"web_env_DEMO":"hello","web_image_tag":"1.28-alpine"},19100,"127.0.0.1"))
        self.assertEqual(stack["services"]["web"]["image"], "nginx:1.28-alpine")
        self.assertEqual(stack["services"]["web"]["depends_on"], ["backend"])
        self.assertEqual(stack["services"]["web"]["ports"], ["127.0.0.1:19100:80"])
        self.assertEqual(stack["services"]["web"]["environment"], {"DEMO":"hello"})
        self.assertNotIn("ports",stack["services"]["backend"])
        self.assertEqual(stack["services"]["backend"]["volumes"], ["state:/data"])

    def test_synced_catalog_is_browsable(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        with patch("app.docker.from_env") as engine, patch("app.catalog_metadata", return_value={"Hugo":{"title":"Hugo","categories":["Developer"],"description":"官方简介","icon":"https://example.com/icon.svg"}}), patch("app.catalog_index", side_effect=[
            {"uptime-kuma":["apps/uptime-kuma/1.23.17/docker-compose.yml"]},
            {"Hugo":["Apps/Hugo/docker-compose.yml"]},
        ]):
            engine.return_value.containers.list.return_value = []
            self.assertEqual(client.get("/",headers=auth).status_code,200)
            with client.session_transaction() as session:
                token = session["csrf"]
            with patch("store_precheck.after_sync", return_value="自动预检") as schedule:
                self.assertEqual(client.post("/store/sync",headers=auth,data={"csrf":token}).status_code,302)
            schedule.assert_called_once_with(center, ["1panel", "casaos"])
            page = client.get("/",headers=auth).get_data(as_text=True)
            self.assertIn("apps/uptime-kuma/1.23.17/docker-compose.yml",page)
            self.assertIn("Apps/Hugo/docker-compose.yml",page)
            self.assertIn("官方简介",page)
            self.assertIn("https://example.com/icon.svg",page)
            self.assertIn("开发工具",page)
        self.assertNotIn('id="store-source"', page)

    def test_stack_update_and_rollback(self):
        import yaml
        from unittest.mock import Mock

        project = "test-stack"
        spec = yaml.safe_dump({"services":{"web":{"image":"example/web:1"},"api":{"image":"example/api:1"}}})
        engine = Mock()
        services = {"web": Mock(), "api": Mock()}
        for label, service in services.items():
            service.name = label
            service.id = "id-" + label
            service.attrs = {"Config":{"Image":f"example/{label}:1"}, "HostConfig":{}, "State":{"Running":True}}
        pinned = spec.replace("example/", "snapshot/")
        with center.status_db() as conn, patch("app.service_containers",return_value=services), patch("app.check", return_value=("有更新","sha256:new")), patch("app.pin_snapshot",return_value=pinned), patch("app.deploy") as deploy, patch("app.notify",return_value=True) as notify:
            conn.execute("INSERT INTO managed VALUES(?,?,?)",(project,19000,spec))
            self.assertEqual(center.stack_action(conn,engine,project,"scheduled"),"检测到项目更新")
            deploy.assert_not_called()
            center.stack_action(conn,engine,project,"policy",{"mode":"auto"})
            with patch("app.update_policy.load_policy", return_value={"auto_update_enabled":False}):
                self.assertEqual(center.stack_action(conn,engine,project,"scheduled"),"自动更新策略未开启")
                deploy.assert_not_called()
            with patch("app.update_policy.load_policy", return_value={"auto_update_enabled":True}), patch("app.make_backup"):
                self.assertEqual(center.stack_action(conn,engine,project,"scheduled"),"更新完成")
            self.assertTrue(deploy.call_args.kwargs["pull"])
            self.assertEqual(center.stack_action(conn,engine,project,"rollback"),"回滚完成")
            deploy.assert_called_with(project,19000,pinned,pull=False,offline=True)
            self.assertEqual(conn.execute("SELECT mode,notification FROM stack_updates WHERE project=?",(project,)).fetchone(),("manual","已发送"))
            self.assertEqual(notify.call_count,3)
            deploy.side_effect = [RuntimeError("unhealthy"),None]
            self.assertIn("自动恢复",center.stack_action(conn,engine,project,"upgrade",{"tag_web":"2"}))

    def test_stack_check_keeps_results_on_partial_registry_failure(self):
        from unittest.mock import Mock

        project = "partial-image-check"
        spec = "services: {web: {image: 'web:1'}, api: {image: 'api:1'}}"
        containers = {name: Mock() for name in ("web", "api")}
        for name, container in containers.items():
            container.name = name + "-partial"

        def registry(container, reference):
            if reference == "api:1":
                raise RuntimeError("429 too many requests")
            return "有更新", "sha256:next"

        with center.status_db() as conn, patch("app.service_containers", return_value=containers), patch("app.check", side_effect=registry), patch("app.deploy") as deploy:
            conn.execute("INSERT INTO managed VALUES(?,?,?)", (project, 19000, spec))
            outcome = center.stack_action(conn, Mock(), project, "check", {"tag_api": "2"})
            self.assertIn("1 个服务检查失败", outcome)
            self.assertEqual(conn.execute(
                "SELECT reference,state,detail FROM project_image_checks WHERE project=? AND service='api'", (project,)
            ).fetchone(), ("api:1", "检查失败", "镜像仓库限制请求频率"))
            self.assertEqual(conn.execute("SELECT state FROM checks WHERE name='web-partial'").fetchone(), ("有更新",))
            deploy.assert_not_called()

    def test_selected_image_preview_apply_and_failure_recovery(self):
        from unittest.mock import Mock

        project = "selected-image-upgrade"
        source = "services: {api: {image: 'api:1.0'}, web: {image: 'web:1.0'}}"
        containers = {name: Mock(name=name) for name in ("api", "web")}
        client = center.app.test_client()
        center.worker_started = True
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)", (project, 19000, source))
        calls = []
        def deploy(*args, **kwargs):
            calls.append(kwargs)
            if not kwargs.get("offline"):
                raise RuntimeError("upgrade failed")
        with patch("app.docker.from_env") as engine, patch("app.service_containers", return_value=containers), patch("app.remote_config_digest", return_value="sha256:previewed"), patch("app.pin_snapshot", return_value=source), patch("app.deploy", side_effect=deploy), patch("app.make_backup", side_effect=lambda *args: calls.append("backup")):
            engine.return_value.containers.list.return_value = []
            client.get("/", headers=auth)
            with client.session_transaction() as session:
                csrf = session["csrf"]
            path = "/projects/" + project
            response = client.post(path+"/image-preview", headers=auth, data={"csrf":csrf,"tag_api":"1.1"})
            self.assertEqual(response.json["services"][0]["target"], "api:1.1")
            self.assertEqual(calls, [])
            response = client.post(path+"/image-apply", headers=auth, data={"csrf":csrf,"image_plan":response.json["plan"]})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(calls[0], "backup")
            self.assertEqual(calls[1]["selected"], ("api",))
            self.assertEqual(calls[1]["expected"], {"api":"sha256:previewed"})
            self.assertEqual(calls[2]["selected"], ("api",))
            self.assertTrue(calls[2]["offline"])

    def test_snapshot_integrity_and_targets(self):
        import hashlib
        import json
        from project_backups import validated_snapshot, verify_database
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "a"*32
            folder = root / key
            folder.mkdir()
            archive = folder / "mount-0.tar.gz"
            import tarfile
            with tarfile.open(archive,"w:gz") as tar:
                tar.addfile(tarfile.TarInfo("data"))

            target = {"type":"volume","source":"test-volume"}
            metadata = {"mounts":[dict(target,file=archive.name,sha256=hashlib.sha256(archive.read_bytes()).hexdigest())],
                        "database":None}
            (folder/"manifest.json").write_text(json.dumps(metadata),encoding="utf-8")
            self.assertEqual(validated_snapshot(root,key,[target],None,"")[0],folder)
            with self.assertRaises(ValueError):
                validated_snapshot(root,key,[dict(target,source="another")],None,"")
            archive.write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                validated_snapshot(root,key,[target],None,"")
            with self.assertRaises(ValueError):
                verify_database("mysql")

    def test_backup_bundle_round_trip(self):
        from hashlib import sha256
        from io import BytesIO
        import json
        from project_backups import export_bundle, stage_bundle
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "b"*32
            folder = root / key
            folder.mkdir()
            archive = folder / "mount-0.tar.gz"
            archive.write_bytes(b"volume data")
            metadata = {"mounts":[{"file":archive.name,"sha256":sha256(b"volume data").hexdigest()}],"database":None}
            (folder/"manifest.json").write_text(json.dumps(metadata),encoding="utf-8")
            output = BytesIO()
            export_bundle(root,key,"test-project",b"test-key",output)
            raw = output.getvalue()
            imported = stage_bundle(root,"test-project",b"test-key",BytesIO(raw),10000)
            self.assertEqual((root/imported/archive.name).read_bytes(), b"volume data")
            with self.assertRaises(ValueError):
                stage_bundle(root,"different-project",b"test-key",BytesIO(raw),10000)
            with self.assertRaises(ValueError):
                stage_bundle(root,"test-project",b"different-key",BytesIO(raw),10000)

    def test_due_backup_only_runs_once(self):
        from unittest.mock import Mock
        project = "test-schedule"
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)",(project,19000,"services: {}"))
            conn.execute("INSERT INTO backup_plans VALUES(?,?,?,?,?)",(project,24,7,True,100))
        with patch("app.docker.from_env",return_value=Mock()), patch("app.make_backup") as backup:
            center.run_due_backups(101)
            center.run_due_backups(102)
            backup.assert_called_once()
        with center.status_db() as conn:
            self.assertEqual(conn.execute("SELECT next_run FROM backup_plans WHERE project=?",(project,)).fetchone()[0],86501)

    def test_store_duplicate_ready_order_is_stable(self):
        apps = [(key, {"categories":["media"]}) for key in
                ("casaos-plex", "fnos-plex-server", "curated-plexmediaserver", "1panel-plex")]
        for items in (apps,list(reversed(apps))):
            ready, remote, _ = center.browse_catalog(items, [], {}, None)
            self.assertEqual([k for k,_ in ready],["curated-plexmediaserver"])
            ready, _, _ = center.browse_catalog(items, [], {"1panel-plex":""}, None)
            self.assertEqual([k for k,_ in ready],["1panel-plex"])

    def test_catalog_deduplicates_sources_and_prefers_installed(self):
        apps = [("casaos-jellyfin", {"categories": ["media"]})]
        listings = [
            ("fnos", "jelly-fin", ["fnos-path"], {"categories": ["media"]}),
            ("1panel", "JellyFin", ["1panel-path"], {"categories": ["影音"]}),
            ("casaos", "emby", ["emby-path"], {"categories": ["media"]}),
        ]
        ready, remote, categories = center.browse_catalog(apps, listings, {"casaos-jellyfin": ""}, None)
        self.assertEqual([key for key, _ in ready], ["casaos-jellyfin"])
        self.assertEqual([name for _, name, _, _ in remote], ["emby"])
        self.assertEqual(categories, ["影音娱乐"])

    def test_store_preflight_marks_unsupported_template(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        path = "Apps/PreflightExample/docker-compose.yml"
        with center.status_db() as conn:
            conn.execute("INSERT INTO store_index VALUES(?,?,?)",
                         ("casaos", "PreflightExample", f'["{path}"]'))
        with patch("app.docker.from_env") as engine, patch("app.deploy") as deploy:
            engine.return_value.containers.list.return_value = []
            page = client.get("/", headers=auth)
            self.assertIn("检查兼容性", page.text)
            with client.session_transaction() as session:
                fields = {"csrf": session["csrf"], "source": "casaos", "path": path}
            with patch("app.fetch_template", side_effect=OSError):
                page = client.post("/store/import", headers=auth, data=fields, follow_redirects=True)
                self.assertIn("请稍后重试", page.text)
                self.assertNotIn("PreflightExample暂不可安装", page.text)
            with patch("app.fetch_template", side_effect=ValueError("服务 web 包含暂不支持的字段：privileged")):
                page = client.post("/store/import", headers=auth, data=fields, follow_redirects=True)
                self.assertIn("PreflightExample暂不可安装", page.text)
                self.assertIn("privileged", page.text)
            deploy.assert_not_called()

    def test_fnos_public_template(self):
        from io import BytesIO
        from online_store import fetch_template, configured_spec
        import yaml
        recipe = b"""services:
  actual-budget:
    image: ${DOCKER_MIRROR}docker.io/actualbudget/actual-server:${VERSION}
    ports: ["${TRIM_SERVICE_PORT}:5006"]
    volumes: ["${TRIM_PKGVAR:?}/data:/data"]
    environment: {TZ: Asia/Shanghai}
"""
        path = "apps/actual-budget/fnos/docker/docker-compose.yaml"
        with patch("online_store.urlopen", return_value=BytesIO(recipe)):
            meta, service = fetch_template("fnos", path, "26.12.0")
        self.assertEqual(service["image"], "docker.io/actualbudget/actual-server:26.12.0")
        compose = yaml.safe_load(configured_spec(meta,service,{"mount_0":"/opt/actual-data"},18185,"127.0.0.1"))
        web = compose["services"]["web"]
        self.assertEqual(web["ports"],["127.0.0.1:18185:5006"])
        self.assertEqual(web["volumes"][0]["source"],"/opt/actual-data")

        client = center.app.test_client()
        auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        listings = {"actual-budget": [path], "other": ["unused"]}
        metadata = {name: {"version": "26.12.0"} for name in listings}
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = []
            client.get("/", headers=auth)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        with patch("app.fnos_catalog", return_value=(listings, metadata)):
            with patch("store_precheck.after_sync", return_value="自动预检") as schedule:
                response = client.post("/store/sync-fnos", headers=auth, data={"csrf": csrf})
            schedule.assert_called_once_with(center, ["fnos"])
            self.assertEqual(response.status_code, 302)
        with patch("online_store.urlopen", return_value=BytesIO(recipe)):
            response = client.post("/store/import", headers=auth,
                                   data={"csrf": csrf, "source": "fnos", "path": path})
            self.assertIn("configure=fnos-actual-budget", response.location)

    def test_update_hub_guards_and_telegram(self):
        center.worker_started = True
        client = center.app.test_client()
        headers = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5","X-Requested-With":"XMLHttpRequest"}
        path = "/update-center"
        self.assertEqual(client.get(path).status_code,401)
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = []
            self.assertEqual(client.get(path,headers=headers).status_code,200)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        def submit(**fields):
            return client.post(path+"/submit",headers=headers,data=dict(csrf=csrf,**fields))
        self.assertEqual(submit(plan="tampered").status_code,409)
        self.assertEqual(submit(rollback="999999").status_code,409)
        self.assertEqual(submit().status_code,400)
        self.assertFalse(center.hub.busy.locked())
        with patch("app.telegram_config",return_value=["123:test","456"]), patch("app.urlopen") as send:
            import io
            send.return_value.__enter__.return_value = io.BytesIO(b'{"ok":true}')
            resp=client.post(path+"/telegram",headers=headers,data={"csrf":csrf,"test":"1"})
            self.assertEqual(resp.status_code,200)
            self.assertIn(b'456',send.call_args.args[0].data)
            send.side_effect=RuntimeError("123:test")
            resp=client.post(path+"/telegram",headers=headers,data={"csrf":csrf,"test":"1"})
            self.assertEqual(resp.status_code,409)
            self.assertNotIn(b"123:test",resp.data)

    def test_port_retry_and_notification_isolation(self):
        import delivery
        import ports
        center.worker_started=True
        client=center.app.test_client()
        auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        with patch("app.docker.from_env") as engine, patch("app.deploy",side_effect=[RuntimeError("address already in use"),None]) as deploy:
            engine.return_value.containers.list.return_value=[]
            self.assertEqual(client.get("/notifications",headers=auth).status_code,200)
            with client.session_transaction() as sess:
                csrf=sess["csrf"]
            with patch("app.store_entries",return_value={"demo-ports":({}, "services: {web: {image: nginx:alpine}}", "")}):
                r=client.post("/install/demo-ports",headers=auth,data={"csrf":csrf,"auto_ports":"1"})
                self.assertEqual(r.status_code,302)
                self.assertNotEqual(deploy.call_args_list[0].args[1],deploy.call_args_list[1].args[1])
            assigned=ports.assign({"auto_ports":"1"},3,{20000})
            self.assertEqual(len(set(assigned[k] for k in ("port","port_1","port_2"))),3)
            self.assertNotIn("20000",assigned.values())
            with self.assertRaises(ValueError):
                ports.assign({"port":"9090"},1,{9090})
            with patch("delivery.endpoint",return_value="configured"), patch("delivery.emit",side_effect=[True,RuntimeError(),True,True]):
                result=delivery.send(center,"failure","test")
                self.assertFalse(result["wecom"])
                self.assertTrue(result["webhook"])
            self.assertEqual(client.get("/update-center/results",headers=auth).status_code,200)

    def test_hub_settings(self):
        center.worker_started=True
        client=center.app.test_client()
        auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.assertEqual(client.get("/registries",headers=auth).status_code,200)
        with client.session_transaction() as sess:
            csrf=sess["csrf"]
        with patch("app.cli") as cli,patch("app.docker_registry_config",return_value=Path(sandbox.name)):
            r=client.post("/registries",headers=auth,data=dict(csrf=csrf,host="docker.io",username="demo",secret="secret-token"),follow_redirects=True)
            cli.assert_called_once_with(["login","--username","demo","--password-stdin"],timeout=20,secret_input="secret-token\n")
            self.assertNotIn(b"secret-token",r.data)
            self.assertIn("已配置登录",r.text)
            r=client.post("/registries",headers=auth,data=dict(csrf=csrf,host="docker.io",action="remove"))
            cli.assert_called_with(["logout"],timeout=15)
        self.assertEqual(client.post("/update-center/frequency",headers=auth,data=dict(csrf=csrf,hours="0")).status_code,400)
