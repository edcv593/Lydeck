"""Tests for v2.37.0 M2: Compose deep governance and v2.37.0 release readiness."""
import io
import json
import tarfile
from unittest import TestCase
from unittest.mock import MagicMock, patch
import yaml

import compose_governance as cg
from tests.test_web import center


SAMPLE_COMPOSE = """services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: super-secret-db-password
      TZ: Asia/Shanghai
    volumes:
      - db_data:/var/lib/postgresql/data
    restart: unless-stopped
  web:
    image: nginx:1.27-alpine
    ports:
      - "18080:80"
    environment:
      APP_MODE: prod
      API_TOKEN: tok-very-secret-123
    depends_on:
      db:
        condition: service_healthy
    cpus: 1.5
    mem_limit: 512m
volumes:
  db_data: {}
"""


def _mock_container(name, service, image, status="running", health="healthy",
                    ports=None, mounts=None, env=None, restart="unless-stopped",
                    depends="", config_files="/srv/stacks/demo/compose.yaml",
                    working_dir="/srv/stacks/demo", compose_ver="2.29.1",
                    nano_cpus=0, memory=0, network_mode="demo_default", nets=None):
    c = MagicMock()
    c.name = name
    c.status = status
    labels = {}
    if service:
        labels["com.docker.compose.project"] = "gov-demo"
        labels["com.docker.compose.service"] = service
    if depends:
        labels["com.docker.compose.depends_on"] = depends
    if config_files:
        labels["com.docker.compose.project.config_files"] = config_files
    if working_dir:
        labels["com.docker.compose.project.working_dir"] = working_dir
    if compose_ver:
        labels["com.docker.compose.version"] = compose_ver
    c.labels = labels
    c.attrs = {
        "Id": f"{name}-id-1234567890",
        "Name": "/" + name,
        "State": {"Status": status, "Health": {"Status": health} if health else {}},
        "Config": {
            "Image": image,
            "Env": env or [],
            "Labels": labels,
            "Cmd": None,
            "Entrypoint": None,
        },
        "HostConfig": {
            "PortBindings": ports or {},
            "RestartPolicy": {"Name": restart},
            "NanoCpus": nano_cpus,
            "Memory": memory,
            "NetworkMode": network_mode,
        },
        "NetworkSettings": {"Networks": nets or {network_mode: {}}},
        "Mounts": mounts or [],
    }
    return c


class ComposeGovernanceUnitTests(TestCase):
    def test_detect_original_compose_safe_metadata(self):
        c1 = _mock_container(
            "demo-db", "db", "postgres:16-alpine",
            config_files="/secret-host/stacks/demo/docker-compose.yml,/secret-host/stacks/demo/override.yml",
            working_dir="/secret-host/stacks/demo",
        )
        info = cg.detect_original_compose([c1], project_name="gov-demo", managed_spec=None)
        self.assertEqual(info["source"], "external_compose")
        self.assertEqual(info["config_files"], ["docker-compose.yml", "override.yml"])
        self.assertTrue(info["has_multiple_files"])
        self.assertEqual(info["working_dir_names"], ["demo"])
        self.assertNotIn("/secret-host/stacks", json.dumps(info, ensure_ascii=False))

        standalone = _mock_container("solo", "", "busybox:latest", config_files="", working_dir="", compose_ver="")
        info2 = cg.detect_original_compose([standalone], project_name="solo", managed_spec=None)
        self.assertEqual(info2["source"], "standalone")

    def test_reverse_compose_masks_secrets_and_preserves_deps_and_tz(self):
        db = _mock_container(
            "demo-db", "db", "postgres:16-alpine",
            env=["PATH=/usr/bin", "TZ=Asia/Shanghai", "POSTGRES_PASSWORD=pw-secret-999"],
            mounts=[{"Type": "volume", "Name": "db_data", "Destination": "/var/lib/postgresql/data", "RW": True}],
            nets={"demo_net": {}},
        )
        web = _mock_container(
            "demo-web", "web", "nginx:1.27-alpine",
            ports={"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18080"}]},
            env=["API_TOKEN=tok-123", "DATABASE_URL=postgres://user:pass123@db:5432/app"],
            depends="db:service_healthy:true",
            nano_cpus=1500000000,
            memory=512 * 1048576,
            nets={"demo_net": {}},
        )
        res = cg.reverse_compose_from_containers([db, web], project_name="gov-demo", mask_secrets=True)
        self.assertTrue(res["ok"])
        self.assertNotIn("pw-secret-999", res["yaml"])
        self.assertNotIn("tok-123", res["yaml"])
        self.assertNotIn("pass123", res["yaml"])
        doc = yaml.safe_load(res["yaml"])
        self.assertEqual(doc["services"]["db"]["environment"]["TZ"], "Asia/Shanghai")
        self.assertEqual(doc["services"]["db"]["environment"]["POSTGRES_PASSWORD"], "${POSTGRES_PASSWORD}")
        self.assertEqual(doc["services"]["web"]["depends_on"]["db"]["condition"], "service_healthy")
        self.assertEqual(doc["services"]["web"]["cpus"], 1.5)
        self.assertEqual(doc["services"]["web"]["mem_limit"], "512m")
        self.assertIn("db_data", doc["volumes"])
        self.assertIn("demo_net", doc["networks"])

    def test_compute_runtime_drift_detects_all_categories_without_secret_leak(self):
        db = _mock_container(
            "demo-db", "db", "postgres:15-alpine",  # image drift
            status="exited",
            mounts=[],  # missing volume
            env=["POSTGRES_USER=app", "POSTGRES_PASSWORD=wrong-live-pw"],  # env value drift + missing TZ
            restart="no",  # restart drift
        )
        orphan = _mock_container("demo-worker", "worker", "alpine:latest")
        drift = cg.compute_runtime_drift(SAMPLE_COMPOSE, [db, orphan], project_name="gov-demo")
        self.assertTrue(drift["has_drift"])
        actions = {(i["service"], i["action"]) for i in drift["items"]}
        self.assertIn(("db", "state"), actions)
        self.assertIn(("db", "image"), actions)
        self.assertIn(("db", "volumes"), actions)
        self.assertIn(("db", "env_missing"), actions)
        self.assertIn(("db", "env_changed"), actions)
        self.assertIn(("db", "restart"), actions)
        self.assertIn(("web", "missing"), actions)
        self.assertIn(("worker", "extra"), actions)
        raw = json.dumps(drift, ensure_ascii=False)
        self.assertNotIn("super-secret-db-password", raw)
        self.assertNotIn("wrong-live-pw", raw)

    def test_env_editor_preserves_masked_secrets(self):
        matrix = cg.extract_env_matrix(SAMPLE_COMPOSE)
        db_env = {item["key"]: item for item in matrix[0]["env"]}
        self.assertTrue(db_env["POSTGRES_PASSWORD"]["masked"])
        self.assertEqual(db_env["POSTGRES_PASSWORD"]["value"], "")
        self.assertEqual(db_env["POSTGRES_USER"]["value"], "app")

        updated = cg.apply_env_updates(SAMPLE_COMPOSE, {
            "db": [
                {"key": "POSTGRES_USER", "value": "app2", "keep_existing": False},
                {"key": "POSTGRES_PASSWORD", "value": "", "keep_existing": True},
                {"key": "NEW_FLAG", "value": "enabled", "keep_existing": False},
            ]
        })
        doc = yaml.safe_load(updated)
        self.assertEqual(doc["services"]["db"]["environment"]["POSTGRES_USER"], "app2")
        self.assertEqual(doc["services"]["db"]["environment"]["POSTGRES_PASSWORD"], "super-secret-db-password")
        self.assertEqual(doc["services"]["db"]["environment"]["NEW_FLAG"], "enabled")

        with self.assertRaises(ValueError):
            cg.apply_env_updates(SAMPLE_COMPOSE, {"db": [{"key": "BAD KEY!", "value": "x"}]})

    def test_depends_graph_tiers_and_cycle_detection(self):
        graph = cg.extract_depends_graph(SAMPLE_COMPOSE)
        self.assertTrue(graph["valid"])
        self.assertEqual(graph["start_order"], [["db"], ["web"]])

        updated, tiers = cg.apply_depends_on_updates(SAMPLE_COMPOSE, {
            "web": [{"service": "db", "condition": "service_healthy", "required": True, "restart": True}],
        })
        self.assertEqual(tiers, [["db"], ["web"]])
        self.assertTrue(yaml.safe_load(updated)["services"]["web"]["depends_on"]["db"]["restart"])

        with self.assertRaisesRegex(ValueError, "循环依赖"):
            cg.apply_depends_on_updates(SAMPLE_COMPOSE, {
                "db": [{"service": "web", "condition": "service_started"}],
                "web": [{"service": "db", "condition": "service_started"}],
            })
        with self.assertRaises(ValueError):
            cg.apply_depends_on_updates(SAMPLE_COMPOSE, {"web": [{"service": "web"}]})
        with self.assertRaises(ValueError):
            cg.apply_depends_on_updates(SAMPLE_COMPOSE, {"web": [{"service": "ghost"}]})

    def test_export_and_import_bundle_security_checks(self):
        secret = b"s" * 32
        blob, manifest = cg.export_project_bundle(
            project="gov-demo",
            spec_text=SAMPLE_COMPOSE,
            history_rows=[{"id": 1, "digest": "abc", "action": "apply", "spec": SAMPLE_COMPOSE, "created_at": 1}],
            metadata={"managed": True},
            secret=secret,
            mask_secrets=True,
            app_version="v2.37.0",
        )
        self.assertIn("signature", manifest)
        info = cg.inspect_import_bundle(blob, secret=secret)
        self.assertTrue(info["ok"])
        self.assertEqual(info["signature_status"], "verified")
        self.assertNotIn("super-secret-db-password", info["compose_yaml"])
        self.assertNotIn("tok-very-secret-123", info["compose_yaml"])

        # Foreign instance key yields foreign_instance while SHA-256 still passes
        info_other = cg.inspect_import_bundle(blob, secret=b"x" * 32)
        self.assertEqual(info_other["signature_status"], "foreign_instance")

        # Tampered compose.yaml must fail SHA-256 check
        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as src, tarfile.open(fileobj=bad_buf, mode="w:gz") as dst:
            for member in src.getmembers():
                raw = src.extractfile(member).read()
                if member.name == "compose.yaml":
                    raw = raw + b"\n# tampered\n"
                t = tarfile.TarInfo(name=member.name)
                t.size = len(raw)
                dst.addfile(t, io.BytesIO(raw))
        with self.assertRaisesRegex(ValueError, "完整性校验失败"):
            cg.inspect_import_bundle(bad_buf.getvalue(), secret=secret)

        # Symlink member must be rejected
        sym_buf = io.BytesIO()
        with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
            sym = tarfile.TarInfo(name="evil")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)
        with self.assertRaises(PermissionError):
            cg.inspect_import_bundle(sym_buf.getvalue())


class ComposeGovernanceRouteTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}
        self.project = "gov-route-test"
        with center.status_db() as conn:
            conn.execute("DELETE FROM managed WHERE project=?", (self.project,))
            conn.execute("DELETE FROM compose_drafts WHERE project=?", (self.project,))
            conn.execute("DELETE FROM draft_bases WHERE project=?", (self.project,))
            conn.execute("DELETE FROM compose_history WHERE project=?", (self.project,))
            conn.execute("DELETE FROM compose_drift_state WHERE project=?", (self.project,))
            conn.execute("INSERT INTO managed VALUES(?,?,?)", (self.project, 18080, SAMPLE_COMPOSE))

    def tearDown(self):
        with center.status_db() as conn:
            for tbl in ("managed", "compose_drafts", "draft_bases", "compose_history", "compose_drift_state"):
                conn.execute(f"DELETE FROM {tbl} WHERE project IN (?,?)", (self.project, "gov-ext-test"))

    def _csrf(self):
        self.client.get(f"/workbench/project/{self.project}?tab=compose", headers=self.auth)
        with self.client.session_transaction() as sess:
            return sess["csrf"]

    def test_governance_env_depends_history_export_import_routes(self):
        fake = MagicMock()
        db_c = _mock_container("gov-db", "db", "postgres:16-alpine", env=["POSTGRES_USER=app", "POSTGRES_PASSWORD=super-secret-db-password", "TZ=Asia/Shanghai"], mounts=[{"Type": "volume", "Name": "db_data", "Destination": "/var/lib/postgresql/data", "RW": True}])
        web_c = _mock_container("gov-web", "web", "nginx:1.27-alpine", ports={"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18080"}]}, env=["APP_MODE=prod", "API_TOKEN=tok-very-secret-123"], restart="no", depends="db:service_healthy:true", nano_cpus=1500000000, memory=512 * 1048576)
        fake.containers.list.return_value = [db_c, web_c]

        self.assertEqual(self.client.get(f"/workbench/project/{self.project}/compose/governance").status_code, 401)
        with patch("app.docker.from_env", return_value=fake):
            page = self.client.get(f"/workbench/project/{self.project}?tab=compose", headers=self.auth)
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            for marker in ("compose-governance", "compose_governance.js", "cg-env-editor", "cg-depends-editor", "cg-export-link"):
                self.assertIn(marker, html)

            gov = self.client.get(f"/workbench/project/{self.project}/compose/governance", headers=self.auth)
            self.assertEqual(gov.status_code, 200)
            self.assertTrue(gov.json["ok"])
            self.assertFalse(gov.json["drift"]["has_drift"])
            self.assertEqual(len(gov.json["history"]), 1)

            # Visual env edit preserves secret and records history
            token = self._csrf()
            no_csrf = self.client.post(f"/workbench/project/{self.project}/compose/env", headers=self.auth, json={"service_envs": {}})
            self.assertEqual(no_csrf.status_code, 403)

            env_r = self.client.post(
                f"/workbench/project/{self.project}/compose/env",
                headers={**self.auth, "X-CSRF-Token": token},
                json={"service_envs": {"web": [
                    {"key": "APP_MODE", "value": "staging"},
                    {"key": "API_TOKEN", "value": "", "keep_existing": True},
                ]}},
            )
            self.assertEqual(env_r.status_code, 200)
            self.assertTrue(env_r.json["ok"])
            self.assertEqual(env_r.json["revision"], 1)

            # Cycle rejection
            cyc_r = self.client.post(
                f"/workbench/project/{self.project}/compose/depends",
                headers={**self.auth, "X-CSRF-Token": token},
                json={"depends_by_service": {"db": [{"service": "web"}], "web": [{"service": "db"}]}},
            )
            self.assertEqual(cyc_r.status_code, 400)
            self.assertIn("循环依赖", cyc_r.json["error"])

            # Valid depends update
            dep_r = self.client.post(
                f"/workbench/project/{self.project}/compose/depends",
                headers={**self.auth, "X-CSRF-Token": token},
                json={"depends_by_service": {"web": [{"service": "db", "condition": "service_completed_successfully"}]}},
            )
            self.assertEqual(dep_r.status_code, 200)
            self.assertEqual(dep_r.json["start_order"], [["db"], ["web"]])

            # History detail & restore to draft
            hist = self.client.get(f"/workbench/project/{self.project}/compose/history", headers=self.auth).json["history"]
            self.assertGreaterEqual(len(hist), 3)
            baseline_id = hist[-1]["id"]
            detail = self.client.get(f"/workbench/project/{self.project}/compose/history/{baseline_id}", headers=self.auth)
            self.assertEqual(detail.status_code, 200)
            self.assertNotIn("super-secret-db-password", detail.json["item"]["masked_yaml"])

            rest_r = self.client.post(
                f"/workbench/project/{self.project}/compose/history/{baseline_id}/restore",
                headers={**self.auth, "X-CSRF-Token": token},
                json={"apply_now": False},
            )
            self.assertEqual(rest_r.status_code, 200)
            self.assertFalse(rest_r.json["applied"])

            # Export masked bundle and preview+import into new project
            exp_r = self.client.get(f"/workbench/project/{self.project}/compose/export?include_secrets=0", headers=self.auth)
            self.assertEqual(exp_r.status_code, 200)
            bundle_bytes = exp_r.data

            prev_imp = self.client.post(
                "/workbench/compose/import-bundle",
                headers={**self.auth, "X-CSRF-Token": token},
                data={"preview": "1", "project": "gov-ext-test", "bundle": (io.BytesIO(bundle_bytes), "bundle.tar.gz")},
                content_type="multipart/form-data",
            )
            self.assertEqual(prev_imp.status_code, 200)
            self.assertEqual(prev_imp.json["signature_status"], "verified")

            imp_r = self.client.post(
                "/workbench/compose/import-bundle",
                headers={**self.auth, "X-CSRF-Token": token},
                data={"project": "gov-ext-test", "bundle": (io.BytesIO(bundle_bytes), "bundle.tar.gz")},
                content_type="multipart/form-data",
            )
            self.assertEqual(imp_r.status_code, 200)
            self.assertEqual(imp_r.json["project"], "gov-ext-test")

            # Drift overview endpoint
            ov_r = self.client.get("/workbench/compose/drift-overview?refresh=1", headers=self.auth)
            self.assertEqual(ov_r.status_code, 200)
            self.assertTrue(ov_r.json["ok"])

            # Adopt unmanaged external project
            with center.status_db() as conn:
                conn.execute("DELETE FROM managed WHERE project=?", ("gov-ext-test",))
            adopt_r = self.client.post(
                "/workbench/project/gov-ext-test/compose/adopt",
                headers={**self.auth, "X-CSRF-Token": token},
                json={"confirm": True},
            )
            self.assertEqual(adopt_r.status_code, 200)
            self.assertTrue(adopt_r.json["ok"])
