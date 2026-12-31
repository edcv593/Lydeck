import json
import time
from unittest import TestCase
from unittest.mock import patch

import store_precheck
from tests.test_web import center


class StorePrecheckTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {
            "Authorization": "Basic YWRtaW46dGVzdC1vbmx5",
            "X-Requested-With": "XMLHttpRequest",
        }
        self.keys = ["casaos-precheckok"]
        self.paths = [
            "Apps/PrecheckOk/docker-compose.yml",
            "Apps/PrecheckBad/docker-compose.yml",
            "Apps/PrecheckNet/docker-compose.yml",
        ]
        self.names = ["PrecheckOk", "PrecheckBad", "PrecheckNet"]
        self.addCleanup(self._cleanup)
        with center.status_db() as db:
            for name, path in zip(self.names, self.paths):
                db.execute(
                    "INSERT OR REPLACE INTO store_index VALUES(?,?,?)",
                    ("casaos", name, json.dumps([path])),
                )

    def _cleanup(self):
        with center.status_db() as db:
            db.executemany("DELETE FROM store_modes WHERE source='casaos' AND path=?", [(p,) for p in self.paths])
        with store_precheck._precheck_lock:
            store_precheck._precheck_state.update({
                "running": False,
                "total": 0,
                "done": 0,
                "compatible": 0,
                "incompatible": 0,
                "skipped": 0,
                "last_app": "",
            })
        with center.status_db() as db:
            for name in self.names:
                db.execute("DELETE FROM store_index WHERE source='casaos' AND name=?", (name,))
            for path in self.paths:
                db.execute("DELETE FROM store_compatibility WHERE source='casaos' AND path=?", (path,))
            for key in self.keys:
                db.execute("DELETE FROM online_templates WHERE key=?", (key,))

    def test_install_routes_and_raw_preservation(self):
        import online_store as store
        path = "Apps/PrecheckBad/docker-compose.yml"
        for addition, mode in [("network_mode: host","advanced"), ("privileged: true","advanced"),
                               ("devices: [/dev/dri]","advanced"), ("ports: ['53:53/udp']","native"),
                               ("build: .","blocked"), ("env_file: .env","blocked")]:
            raw = "# keep this comment\nservices:\n  demo:\n    image: demo:1\n    " + addition + "\n"
            with patch.object(store, "_fetch_bytes", return_value=raw.encode()):
                with self.assertRaises(ValueError) as error:
                    store.fetch_template("casaos", path)
                self.assertEqual(error.exception.install_mode, mode)
                self.assertEqual(store.fetch_raw_compose("casaos",path,native=True)[1], raw)

    def test_mode_summary_and_store_card(self):
        import online_store as store
        groups, _ = store_precheck._collect_pending_prechecks(center)
        tasks = [g for g in groups if g[0][1] == "PrecheckBad"]
        with patch.object(store, "_fetch_bytes", return_value=b"services: {demo: {image: demo, privileged: true}}"):
            store_precheck._begin(tasks,True)
            store_precheck._drain(center,tasks)
        report = self.client.get("/store/precheck/history",headers=self.auth).get_json()
        self.assertEqual(report["batches"][0]["advanced"],1)
        self.assertEqual(report["batches"][0]["incompatible"],0)
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value = []
            page = self.client.get("/",headers=self.auth).text
            self.assertIn('data-source="casaos" data-store-state="advanced"',page)
            self.assertIn('data-install-method="advanced"',page)

    def test_planning_settings_roundtrip(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with patch("app.docker.from_env") as engine:
            engine.return_value.containers.list.return_value=[]
            self.client.get("/",headers=self.auth)
        with self.client.session_transaction() as sess:
            token=sess["csrf"]
        with TemporaryDirectory() as tmp, patch.object(center,"data",Path(tmp)):
            url="/store/auto-sync"
            self.assertFalse(self.client.get(url,headers=self.auth).get_json()["deep_scan"])
            form={"csrf":token,"plan_root":"/srv/my-apps","plan_puid":"1001","deep_scan":"1","enabled":"0"}
            response=self.client.post(url,data=form,headers=self.auth)
            self.assertEqual(response.status_code,200)
            cfg=self.client.get(url,headers=self.auth).get_json()
            self.assertTrue(cfg["deep_scan"])
            self.assertFalse(cfg["enabled"])
            self.assertEqual(cfg["planning"]["puid"],"1001")
            form["plan_root"]="/srv/../etc"
            self.assertEqual(self.client.post(url,data=form,headers=self.auth).status_code,400)
            self.assertEqual(self.client.get(url,headers=self.auth).get_json()["planning"]["root"],"/srv/my-apps")

    def test_repaired_stack_keeps_udp_mounts_and_health(self):
        import yaml
        from online_store import normalize_stack, configured_stack
        spec = {"volumes":{"cache":{}}, "services":{"web":{
            "image":"example:1", "ports":["53:53/udp", "8080:80"],
            "environment":{"app.name":"${APP-demo}"},
            "healthcheck":{"test":["CMD-SHELL","echo $$USER"]},
            "volumes":[{"type":"volume","source":"cache","target":"/cache"},
                       "${DIR:?required}:/config:ro"]}}}
        meta, doc = normalize_stack("1panel", "demo", spec)
        fields = {"web_mount_0":"/srv/demo", "port_1":"19053"}
        app = yaml.safe_load(configured_stack(meta, doc, fields, 19080, "127.0.0.1"))["services"]["web"]
        self.assertEqual(app["ports"], ["127.0.0.1:19080:80", "127.0.0.1:19053:53/udp"])
        self.assertEqual(app["environment"]["app.name"], "demo")
        self.assertEqual(app["healthcheck"]["test"][1], "echo $$USER")
        self.assertTrue(app["volumes"][1]["read_only"])
        self.assertEqual(app["volumes"][0]["source"], "cache")

    @patch("app.cli")
    def test_install_plan_rechecks_parameters_without_deploying(self, cli):
        with patch("app.docker.from_env") as engine, patch("app.deploy") as deploy, patch("platform.machine", return_value="x86_64"):
            engine.return_value.containers.list.return_value = []
            engine.return_value.images.get.return_value.attrs = {"Architecture":"amd64"}
            self.assertIn("data-install-check", self.client.get("/", headers=self.auth).text)
            with self.client.session_transaction() as sess:
                fields = {"csrf": sess["csrf"], "auto_ports":"1", "preview_only":"1"}
            plan = self.client.post("/install/whoami", data=fields, headers=self.auth).get_json()
            self.assertTrue(plan["ready"], plan)
            self.assertIn("--quiet",cli.call_args.args[0])
            changed = {"csrf":fields["csrf"], "preview_id":plan["preview_id"], "port":"19971"}
            self.assertEqual(self.client.post("/install/whoami", data=changed, headers=self.auth).status_code,409)
            engine.return_value.images.get.return_value.attrs = {"Architecture":"arm64"}
            changed["port"] = plan["ports"][0]
            self.assertEqual(self.client.post("/install/whoami", data=changed, headers=self.auth).status_code,409)
            deploy.assert_not_called()

    def test_template_defaults_and_diagnostics(self):
        from online_store import normalize
        meta, _ = normalize("casaos", "demo", {"services":{"app":{
            "image":"example:1", "ports":["${PORT:-18080}:80"],
            "volumes":["${ROOT:-/srv/app}:/config:ro"],
            "environment":{"TZ":"${TZ:-Asia/Shanghai}", "KEY":"${KEY:?required}"}}}})
        self.assertEqual(int(meta["port"]), 18080)
        self.assertEqual(meta["env"]["TZ"], "Asia/Shanghai")
        self.assertEqual(meta["required_env"], ["KEY"])
        self.assertTrue(meta["mounts"][0]["read_only"])
        self.assertIn("证书",center.install_failure("x509: unknown authority"))
        self.assertIn("DNS",center.install_failure("no such host"))

    def test_interrupted_batch_keeps_completed_counts(self):
        with center.status_db() as db:
            bid = db.execute("INSERT INTO store_batches(started,automatic,total) VALUES(0,0,5)").lastrowid
            try:
                db.execute("INSERT INTO store_results VALUES(?,?,?,?,?,?,?)",
                           (bid, "demo", "demo", "1panel", "bad", "网络模式", "host"))
                batch = store_precheck.history(db, bid, None)["batches"][0]
                self.assertIn("中断", batch["error"])
                self.assertEqual(batch["incompatible"], 1)
                self.assertEqual(batch["skipped"], 0)
            finally:
                db.execute("DELETE FROM store_results WHERE batch=?", (bid,))
                db.execute("DELETE FROM store_batches WHERE id=?", (bid,))

    def test_version_fallback_caches_only_rejected_path(self):
        with center.status_db() as db:
            db.execute("INSERT INTO store_index VALUES(?,?,?)", ("1panel", "VersionDemo", json.dumps(["v9", "v10"])))
        try:
            groups, _ = store_precheck._collect_pending_prechecks(center)
            selected = [g for g in groups if g[0][1] == "VersionDemo"]
            with patch.object(store_precheck.online_store, "fetch_template",
                              side_effect=[ValueError("unsupported"), ({"name":"VersionDemo"}, {"image":"demo"})]) as fetch:
                store_precheck._begin(selected, True)
                store_precheck._drain(center, selected)
            self.assertEqual([call.args[1] for call in fetch.call_args_list], ["v10", "v9"])
            with center.status_db() as db:
                rows = db.execute("SELECT path FROM store_compatibility WHERE source='1panel' AND path IN ('v9','v10')")
                self.assertEqual([r[0] for r in rows], ["v10"])
        finally:
            with center.status_db() as db:
                db.execute("DELETE FROM store_index WHERE name='VersionDemo'")
                db.execute("DELETE FROM store_compatibility WHERE source='1panel' AND path IN ('v9','v10')")
                db.execute("DELETE FROM online_templates WHERE key='1panel-versiondemo'")

    def test_sync_queues_only_successful_sources(self):
        with patch.object(center.curated_store, "sync_curated_catalog", return_value=(2,1,"repo")), \
             patch.object(center, "catalog_index", side_effect=OSError("offline")), \
             patch.object(center, "save_store_sync_state"), patch.object(center.automation_ops,"record_audit"), \
             patch.object(store_precheck,"after_sync",return_value="预检") as queue:
            result = center.sync_all_store_catalogs(("1panel","curated"), actor="自动同步")
            self.assertEqual(result["status"],"部分成功")
            queue.assert_called_once_with(center, ["curated"])
            queue.reset_mock()
            center.sync_all_store_catalogs(("1panel",))
            queue.assert_not_called()

    def test_duplicate_sources_fallback_once_and_reuse_ready(self):
        from unittest.mock import Mock
        def cleanup():
            with center.status_db() as db:
                db.execute("DELETE FROM store_index WHERE name IN ('Shared-App','shared_app','SharedApp')")
                db.execute("DELETE FROM store_compatibility WHERE path='shared-test-first'")
                db.execute("DELETE FROM online_templates WHERE key='fnos-shared-app'")
        self.addCleanup(cleanup)
        with center.status_db() as db:
            for source, name, path in [("curated","Shared-App","first"),("fnos","shared_app","second"),
                                       ("1panel","SharedApp","third")]:
                db.execute("INSERT INTO store_index VALUES(?,?,?)",(source,name,json.dumps(["shared-test-"+path])))
        groups, _ = store_precheck._collect_pending_prechecks(center)
        selected = [g for g in groups if center.store_identity(g[0][1]) == "sharedapp"]
        self.assertEqual(len(selected), 1)
        fetch = Mock(side_effect=[ValueError("unsupported"), ({"name":"shared_app"},{"image":"example"})])
        with patch.object(store_precheck.online_store, "fetch_template", fetch):
            store_precheck._begin(selected,True)
            store_precheck._drain(center,selected)
        self.assertEqual([c.args[0] for c in fetch.call_args_list],["curated","fnos"])
        self.assertEqual(store_precheck._precheck_state["compatible"],1)
        groups, _ = store_precheck._collect_pending_prechecks(center)
        self.assertFalse(any(center.store_identity(g[0][1])=="sharedapp" for g in groups))

    def test_sync_launches_worker_and_promotes_ready_template(self):
        def fetch(source, path, *args):
            if path == self.paths[0]:
                return {"name": self.names[0]}, {"image": "nginx:alpine"}
            raise OSError("unavailable")

        with patch.object(store_precheck.online_store, "fetch_template", side_effect=fetch) as calls:
            note = store_precheck.after_sync(center, ["casaos"])
            self.assertIn("自动启动", note)
            deadline = time.monotonic() + 5
            while store_precheck._precheck_state["running"] and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertFalse(store_precheck._precheck_state["running"])
            self.assertTrue(all(call.args[0] == "casaos" for call in calls.call_args_list))
            with center.status_db() as db:
                self.assertTrue(db.execute("SELECT 1 FROM online_templates WHERE key=?", (self.keys[0],)).fetchone())

    def test_auto_coalesces_sources_and_drains_after_manual(self):
        self.addCleanup(store_precheck._pending_sources.clear)
        with patch.object(store_precheck, "_collect_pending_prechecks", side_effect=[(["a"],0),(["b"],0)]) as collect, \
             patch.object(store_precheck.threading,"Thread") as thread, \
             patch.object(store_precheck,"_run_precheck_worker") as worker:
            store_precheck.after_sync(center, ["casaos"])
            store_precheck.after_sync(center, ["fnos"])
            store_precheck.after_sync(center, ["fnos","curated"])
            thread.return_value.start.assert_called_once()
            store_precheck._drain(center, ["a"])
            self.assertEqual(collect.call_args.kwargs["sources"], {"fnos","curated"})
            self.assertEqual(worker.call_count, 2)
            self.assertFalse(store_precheck._precheck_state["running"])

    def test_bulk_precheck_promotes_compatible_and_skips_network_errors(self):
        def fake_fetch(source, path, version=None):
            if "PrecheckOk" in path:
                meta = {
                    "name": "PrecheckOk",
                    "title": "PrecheckOk",
                    "description": "Ready app",
                    "category": "效率办公",
                    "categories": ["效率办公"],
                    "icon": "",
                    "port": 8188,
                    "target": 80,
                    "image": "nginx:alpine",
                    "services": [["app", "nginx:alpine", ["8188:80"], 0]],
                    "env": {},
                    "required_env": [],
                    "mounts": [],
                }
                spec = {
                    "services": {
                        "app": {"image": "nginx:alpine", "ports": ["8188:80"]}
                    }
                }
                return meta, spec
            if "PrecheckBad" in path:
                raise ValueError("不支持的模板语法")
            raise OSError("temporary network error")

        with patch("app.docker.from_env") as engine, patch(
            "store_precheck.online_store.fetch_template", side_effect=fake_fetch
        ):
            engine.return_value.containers.list.return_value = []
            self.client.get("/", headers=self.auth)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf"]

            res = self.client.post("/store/precheck", data={"csrf": csrf}, headers=self.auth)
            self.assertIn(res.status_code, (200, 202))
            data = res.get_json()
            self.assertGreaterEqual(data["total"], 3)

            deadline = time.time() + 5.0
            status = data
            while status.get("running") and time.time() < deadline:
                time.sleep(0.05)
                status = self.client.get("/store/precheck/status", headers=self.auth).get_json()

            self.assertFalse(status["running"])
            self.assertEqual(status["compatible"], 1)
            self.assertEqual(status["incompatible"], 1)
            self.assertEqual(status["skipped"], 1)
            with patch.dict(store_precheck._precheck_state, {"batch":None,"running":False}):
                report = self.client.get("/store/precheck/history", headers=self.auth).get_json()
            batch = report["batches"][0]
            self.assertTrue(batch["finished"])
            self.assertEqual([batch[k] for k in ("compatible","incompatible","skipped")], [1,1,1])
            self.assertEqual(len(report["items"]), 3)
            with patch.object(store_precheck,"_launch") as launch:
                self.client.post("/store/precheck", headers=self.auth,
                                 data={"csrf":csrf, "batch":batch["id"], "category":"暂时跳过"})
                self.assertEqual([g[0][1] for g in launch.call_args.args[1]], ["PrecheckNet"])

            with center.status_db() as db:
                ok_row = db.execute(
                    "SELECT key, source FROM online_templates WHERE key='casaos-precheckok'"
                ).fetchone()
                bad_row = db.execute(
                    "SELECT reason FROM store_compatibility WHERE source='casaos' AND path=?",
                    ("Apps/PrecheckBad/docker-compose.yml",),
                ).fetchone()
                net_row = db.execute(
                    "SELECT reason FROM store_compatibility WHERE source='casaos' AND path=?",
                    ("Apps/PrecheckNet/docker-compose.yml",),
                ).fetchone()
            self.assertIsNotNone(ok_row)
            self.assertIsNotNone(bad_row)
            self.assertIn("不支持的模板语法", bad_row[0])
            self.assertIsNone(net_row)

            html = self.client.get("/", headers=self.auth).get_data(as_text=True)
            for state in ("ready", "blocked", "pending"):
                self.assertIn(f'data-source="casaos" data-store-state="{state}"', html)
            self.assertIn('data-store-status="ready" aria-pressed="true"', html)
            self.assertIn("PrecheckOk", html)
            self.assertIn("一键安装", html)
            self.assertIn("PrecheckBad", html)
            self.assertIn("不兼容", html)
            self.assertIn("btn-store-precheck", html)

    def test_adapter_allows_safe_compose_fields_and_recheck(self):
        import online_store

        spec = {
            "x-fnos": {"note": "community"},
            "networks": {"1panel-network": {"external": True, "name": "1panel-network"}},
            "volumes": {"app_data": {"driver": "local"}},
            "services": {
                "app": {
                    "image": "${DOCKER_REGISTRY:-docker.io}/siyuan/siyuan:latest",
                    "hostname": "siyuan",
                    "shm_size": "256m",
                    "stdin_open": True,
                    "tty": True,
                    "privileged": False,
                    "cap_add": ["SYS_PTRACE"],
                    "logging": {"driver": "json-file"},
                    "networks": ["1panel-network"],
                    "ports": ["6806"],
                    "volumes": ["app_data:/siyuan/workspace"],
                    "command": ["--workspace=/siyuan/workspace", "--port=${APP_PORT:-6806}"],
                    "healthcheck": {"test": ["CMD-SHELL", "curl -f http://localhost:${APP_PORT:-6806}/ || exit 1"]},
                }
            },
        }
        meta, normalized = online_store.normalize_stack("1panel", "siyuan", spec)
        self.assertEqual(meta["name"], "siyuan")
        svc = normalized["services"]["app"]
        self.assertEqual(svc["image"], "docker.io/siyuan/siyuan:latest")
        self.assertEqual(svc["hostname"], "siyuan")
        self.assertNotIn("privileged", svc)
        self.assertEqual(svc["command"], ["--workspace=/siyuan/workspace", "--port=6806"])
    def test_adapter_allows_bridge_network_mode_and_rejects_host(self):
        import online_store

        bridge_spec = {
            "services": {
                "duplicati": {
                    "image": "lscr.io/linuxserver/duplicati:latest",
                    "network_mode": "bridge",
                    "ports": ["8200:8200"],
                }
            }
        }
        meta, svc = online_store.normalize_stack("casaos", "Duplicati", bridge_spec)
        self.assertEqual(meta["name"], "Duplicati")
        self.assertNotIn("network_mode", svc)

        host_spec = {
            "services": {
                "glances": {
                    "image": "nicolargo/glances:latest",
                    "network_mode": "host",
                    "ports": ["61208:61208"],
                }
            }
        }
        with self.assertRaisesRegex(ValueError, "network_mode"):
            online_store.normalize_stack("casaos", "Glances", host_spec)

    def test_repair_preview_and_apply(self):
        import store_repair
        import yaml
        raw = """services:
  demo:
    image: demo:1
    network_mode: host
    ports: ['18096:8096']
    devices: ['/dev/dri:/dev/dri']
    env_file: ./demo.env
    environment: {MODE: fixed}
"""
        with patch('online_store.fetch_raw_compose', return_value=('demo', raw, [])), \
             patch('online_store._fetch_bytes', return_value=b'KEY=upstream_secret\nMODE=demo'):
            plan, doc = store_repair.inspect_template('casaos', self.paths[0])
        self.assertNotIn('upstream_secret', str(plan))
        self.assertEqual(plan['ports'], [8096])
        spec, _ = store_repair.draft(plan, doc, {'0':'KEY=literal$val\nMODE=user'}, {})
        svc = yaml.safe_load(spec)['services']['demo']
        self.assertNotIn('ports',svc)
        self.assertEqual(svc['devices'], ['/dev/dri:/dev/dri'])
        self.assertEqual(svc['environment'], {'KEY':'literal$$val','MODE':'fixed'})
        with self.assertRaises(ValueError):
            store_repair.env_keys('casaos', self.paths[0], '../private.env')

    def test_repair_api(self):
        groups = [[('casaos', self.names[1], [self.paths[1]], None)]]
        with patch('online_store.fetch_template',side_effect=ValueError('env_file')):
            store_precheck._begin(groups,False)
            store_precheck._drain(center,groups)
        url = '/store/repairs'
        result = self.client.get(url,headers=self.auth)
        self.assertEqual(result.status_code,200)
        with self.client.session_transaction() as sess:
            self.auth['X-CSRF-Token'] = sess['csrf']
        row = next(x for x in result.json['items'] if x['name']==self.names[1])
        payload = {'identity':row['identity'],'action':'apply','confirmed':True}
        with patch('online_store.fetch_raw_compose',return_value=('test','services: {web: {image: nginx:1}}',[])):
            self.assertEqual(self.client.post(url,json=payload,headers=self.auth).status_code,409)
            payload['digest'] = self.client.post(url,json={'identity':row['identity']},headers=self.auth).json['digest']
            result = self.client.post(url,json=payload,headers=self.auth)
            self.assertEqual(result.status_code,200,result.data)

    def test_repair_removed_path_once(self):
        old = 'apps/dbhub/2.6.0/docker-compose.yml'
        new = old.replace('2.6.0','2.9.0')
        with center.status_db() as db:
            db.execute('INSERT OR REPLACE INTO store_index VALUES(?,?,?)',('1panel','RepairSample',json.dumps([old])))
        try:
            for version in (None, '2.6.0'):
                groups = [[('1panel','RepairSample',[old],version)]]
                with patch('store_repair.newer',return_value=new) as resolve, patch(
                    'online_store.fetch_template',side_effect=[ValueError('上游已移除这个模板版本'),ValueError('env_file')]
                ) as fetch:
                    store_precheck._begin(groups,False)
                    store_precheck._drain(center,groups)
                    self.assertFalse(store_precheck._precheck_state['error'])
                    self.assertEqual(fetch.call_count,1 if version else 2)
                    self.assertEqual(resolve.call_count,0 if version else 1)
                    with center.status_db() as db:
                        self.assertIn(new,json.loads(db.execute("SELECT paths FROM store_index WHERE name='RepairSample'").fetchone()[0]))
        finally:
            with center.status_db() as db:
                db.execute("DELETE FROM store_index WHERE name='RepairSample'")
                for table in ('store_modes','store_compatibility'):
                    db.execute(f"DELETE FROM {table} WHERE path IN (?,?)",(old,new))

    def test_shared_auto_adapter(self):
        import online_store as store
        import yaml
        raw = b"""services:
  web:
    image: nginx:alpine
    network_mode: host
    ports: [{target: 8080, published: '8181'}]
    devices: [/dev/dri:/dev/dri]
"""
        with patch('online_store._fetch_bytes',return_value=raw):
            with self.assertRaises(ValueError) as failure:
                store.fetch_template('casaos',self.paths[1])
            self.assertEqual(failure.exception.install_mode,'advanced')
            _,spec,warnings = store.fetch_raw_compose('casaos',self.paths[1])
            self.assertEqual(store.fetch_raw_compose('casaos',self.paths[1],native=True)[1],raw.decode())
        svc = yaml.safe_load(spec)['services']['web']
        self.assertNotIn('ports',svc)
        self.assertEqual(svc['devices'],['/dev/dri:/dev/dri'])
        self.assertIn('8080',str(warnings))

    def test_auto_env_rules(self):
        import store_repair
        for content in (b'', b'# example', b'TZ=UTC\nMODE=other\nAPP_DEBUG=false'):
            doc = {'services':{'a':{'env_file':'./service.env','environment':['MODE=fixed']}}}
            with patch('online_store._fetch_bytes',return_value=content) as read:
                self.assertTrue(store_repair.adapt('casaos',self.paths[0],doc))
                self.assertFalse(store_repair.adapt('casaos',self.paths[0],doc))
                self.assertEqual(read.call_count,1)
            svc = doc['services']['a']
            self.assertNotIn('env_file',svc)
            self.assertIn('fixed',str(svc))
        for content in (b'API_TOKEN=private',b'MAIL_PASSWORD=',b'URL=https://example.org'):
            doc = {'services':{'a':{'env_file':'./service.env'}}}
            with patch('online_store._fetch_bytes',return_value=content):
                notes = store_repair.adapt('casaos',self.paths[0],doc)
            self.assertIn('env_file',doc['services']['a'])
            self.assertNotIn('private',str(notes))

    def test_automatic_recheck_once(self):
        with center.status_db() as db:
            db.execute("INSERT OR REPLACE INTO store_modes VALUES('casaos',?,'blocked')",(self.paths[1],))
        tasks = [[('casaos',self.names[1],self.paths,None)]]
        with patch.object(store_precheck,'RULE_REVISION','test-rule-1'), \
             patch.object(store_precheck,'_collect_pending_prechecks',return_value=(tasks,0)), \
             patch('online_store._fetch_bytes',side_effect=[b'services: {demo: {image: nginx:1, ports: ["8080:80"], env_file: .env}}',b'']) as fetch:
            store_precheck.upgrade_rules(center)
            store_precheck.upgrade_rules(center)
            self.assertEqual(fetch.call_count,2)
            self.assertIn(self.paths[1],fetch.call_args_list[0].args[0])
            with center.status_db() as db:
                db.execute("DELETE FROM store_rule_runs WHERE revision='test-rule-1'")
                db.execute("DELETE FROM online_templates WHERE key='casaos-precheckbad'")
                self.assertFalse(db.execute("SELECT 1 FROM store_modes WHERE path=?",(self.paths[1],)).fetchone())

    def test_mail_defaults_are_typed_and_explicit_values_win(self):
        import store_repair
        self.assertFalse(store_repair.safe_default("DMS_TRUSTED_NETWORKS", "0.0.0.0/0"))
        self.assertFalse(store_repair.safe_default("MAIL_PORT", "99999"))
        self.assertFalse(store_repair.safe_default("MAIL_PASSWORD", "example"))
        doc = {"services":{"mail":{"env_file":"mail.env","environment":{"MAIL_PORT":"465"}}}}
        with patch("online_store._fetch_bytes",return_value=b"MAIL_PORT=25\nLOGROTATE_INTERVAL=weekly"):
            store_repair.adapt("casaos",self.paths[0],doc)
        self.assertEqual(doc["services"]["mail"],{"environment":{"MAIL_PORT":"465","LOGROTATE_INTERVAL":"weekly"}})

    def test_current_routes_do_not_count_failed_versions_as_apps(self):
        import store_routes
        paths = ["apps/demo/"+ver+"/docker-compose.yml" for ver in ("2.0","10.0","11.0","12.0")]
        with center.status_db() as db:
            db.execute("INSERT INTO store_index VALUES('1panel','RouteDemo',?)",(json.dumps(paths),))
            for path,mode in zip(paths,("advanced","advanced","native","blocked")):
                db.execute("INSERT INTO store_modes VALUES('1panel',?,?)",(path,mode))
                db.execute("INSERT INTO store_compatibility VALUES('1panel',?,?,?)",(path,"test",int(time.time())))
        try:
            result = self.client.get('/store/precheck/history',headers=self.auth).json["current"]
            self.assertEqual(sum(result['counts'].values()),result['total'])
            rows = [x for x in result["items"] if x["name"]=="RouteDemo"]
            self.assertEqual(len(rows),1)
            self.assertTrue(rows[0]["fallback"])
            self.assertEqual(rows[0]["path"],paths[1])
            self.assertEqual(rows[0]["status"],"advanced")
            with center.status_db() as db:
                db.execute("UPDATE store_compatibility SET checked_at=0 WHERE path IN (?,?)",tuple(paths[:2]))
                match = next(row for row in store_routes.snapshot(center,db) if row["name"]=="RouteDemo")
                self.assertEqual(match["status"],"native")
        finally:
            with center.status_db() as db:
                db.execute("DELETE FROM store_index WHERE name='RouteDemo'")
                for table in ('store_modes','store_compatibility'):
                    db.executemany("DELETE FROM "+table+" WHERE path=?",[(p,) for p in paths])

    def test_optional_mail_switches(self):
        import store_repair as r
        image="ghcr.io/docker-mailserver/docker-mailserver:18.1.2"
        keys=["SRS_SECRET","RELAY_PASSWORD","APP_KEY"]
        off={"ENABLE_SRS":"0","RELAY_HOST":"","DEFAULT_RELAY_HOST":"","RELAY_USER":""}
        self.assertEqual(r.optional_fields(image,keys,off),set(keys[:2]))
        for value in ("1","$ENABLE",""):
            self.assertFalse(r.optional_fields(image,keys,dict(off,ENABLE_SRS=value,RELAY_HOST="mail")))
        self.assertFalse(r.optional_fields("other/mail:1",keys,off))
        self.assertFalse(r.optional_fields("snipe/snipe-it:1",["MAIL_PASSWORD"],{"MAIL_HOST":"mail"}))

    def test_prebuilt_suggestion_needs_confirmation(self):
        import store_repair as r
        import yaml
        raw = 'services: {php: {image: "${IMAGE_NAME}", build: ./build, volumes: ["./data:/data"]}}'
        with patch("online_store.fetch_raw_compose",return_value=("php",raw,[])):
            plan,doc=r.inspect_template("1panel","apps/php/8/docker-compose.yml")
        self.assertEqual(plan["images"]["php"],"php:8-fpm")
        self.assertIn("build",doc["services"]["php"])
        spec,_=r.draft(plan,doc,{}, {})
        svc=yaml.safe_load(spec)["services"]["php"]
        self.assertNotIn("build",svc)
        self.assertEqual(svc["volumes"],["./data:/data"])
        self.assertEqual(svc["image"],"php:8-fpm")
        self.assertEqual(r.prebuilt_candidate({"image":"vendor/app:2"},"1panel","x"),"vendor/app:2")
        self.assertFalse(r.prebuilt_candidate({"image":"${IMAGE}"},"casaos","x"))

    def test_full_scan_validates_legacy_template_without_guessing_version(self):
        import store_routes
        key = self.keys[0]
        with center.status_db() as db:
            db.execute("INSERT OR REPLACE INTO online_templates VALUES(?,?,?,?)",
                       (key,"CasaOS",json.dumps({"name":self.names[0]}),"image: nginx:1"))
        tasks,_=store_precheck._collect_pending_prechecks(center,full=True)
        groups=[g for g in tasks if g[0][1]==self.names[0]]
        self.assertEqual(len(groups),1)
        with patch("online_store.fetch_template") as network, patch("store_environment.capture",return_value=None):
            store_precheck._begin(groups,True)
            store_precheck._drain(center,groups)
            network.assert_not_called()
        with center.status_db() as db:
            row=next(x for x in store_routes.snapshot(center,db) if x["name"]==self.names[0])
            self.assertTrue(row["legacy"])
            self.assertEqual(row["status"],"ok")
            self.assertEqual(row["environment"],"unknown")
            db.execute("UPDATE online_templates SET spec='image: demo:2' WHERE key=?",(key,))
            row=next(x for x in store_routes.snapshot(center,db) if x["name"]==self.names[0])
            self.assertFalse(row["legacy"])

    def test_real_environment_checks(self):
        import store_environment as env
        self.assertIsNone(env.cached({},"image: demo:1\ncap_add: [NET_ADMIN]"))
        self.assertIsNone(env.cached({},"image: demo:1\nnetwork_mode: host"))
        host=dict(arch="arm64",busy={8080},runtimes=set(),images={"demo:1":"amd64"},free=2**32)
        doc={"services":{"app":{"image":"demo:1","ports":["8080:80"],"runtime":"nvidia"}}}
        status,detail=env.check(doc,host)
        self.assertEqual(status,"error")
        for text in ("8080","架构","NVIDIA"):
            self.assertIn(text,detail)
        self.assertEqual(env.check(doc,None)[0],"unknown")
        host.update(busy=set(),runtimes={"nvidia"},images={"demo:1":"arm64"})
        del doc["services"]["app"]["runtime"]
        self.assertEqual(env.check(doc,host)[0],"ok")
        host["images"].clear()
        self.assertEqual(env.check(doc,host)[0],"deferred")
        host["busy"]={8080}
        self.assertEqual(env.check(doc,host)[0],"warn")

    def test_php_scaffold_advanced_only_and_native_preserved(self):
        import online_store as store
        import yaml
        for version,image in (("5","php:5.6-fpm"),("7","php:7.4-fpm"),("8","php:8-fpm")):
            path=f"apps/php/{version}/docker-compose.yml"
            svc={"image":"${IMAGE_NAME}","build":{"context":"./build"},"cap_add":["SYS_PTRACE"],
                 "ports":["127.0.0.1:${PANEL_APP_PORT_HTTP}:9000"],"volumes":["${PANEL_WEBSITE_DIR}:/www/"]}
            raw=yaml.safe_dump({"services":{"php":svc}})
            with patch("online_store._fetch_bytes",return_value=raw.encode()):
                with self.assertRaises(ValueError) as err:
                    store.fetch_template("1panel",path)
                self.assertEqual(err.exception.install_mode,"advanced")
                self.assertEqual(store.fetch_raw_compose("1panel",path,native=True)[1],raw)
                service=yaml.safe_load(store.fetch_raw_compose("1panel",path)[1])["services"]["php"]
                self.assertNotIn("cap_add",service)
                self.assertNotIn("build",service)
                self.assertEqual(service["ports"],["127.0.0.1:18080:9000"])
                self.assertEqual(service["image"],image)
            svc["volumes"].append("/custom:/etc/site")
            with patch("online_store._fetch_bytes",return_value=yaml.safe_dump({"services":{"php":svc}}).encode()):
                self.assertIn("build",yaml.safe_load(store.fetch_raw_compose("1panel",path)[1])["services"]["php"])
