"""Regression tests for LyDeck v2.14.2 bug fixes."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import delivery as d
import discovery
import self_update
import takeover
import update_center


class V2142RegressionTests(unittest.TestCase):
    def test_prepare_networks_matches_primary_by_name_id_and_default(self):
        engine = Mock()
        engine.networks.get.side_effect = lambda name: SimpleNamespace(id="id-" + name)

        cfg = {
            "HostConfig": {"NetworkMode": "primary"},
            "NetworkingConfig": {
                "EndpointsConfig": {"other": {"Aliases": ["a"]}, "primary": {"Aliases": ["main"]}}
            },
        }
        extra = takeover.prepare_networks(cfg, engine)
        self.assertEqual(extra, {"other": {"Aliases": ["a"]}})
        self.assertEqual(list(cfg["NetworkingConfig"]["EndpointsConfig"]), ["primary"])

        cfg_by_id = {
            "HostConfig": {"NetworkMode": "id-netb"},
            "NetworkingConfig": {"EndpointsConfig": {"neta": {}, "netb": {}}},
        }
        extra2 = takeover.prepare_networks(cfg_by_id, engine)
        self.assertEqual(extra2, {"neta": {}})
        self.assertEqual(list(cfg_by_id["NetworkingConfig"]["EndpointsConfig"]), ["netb"])

        cfg_default = {
            "HostConfig": {"NetworkMode": "default"},
            "NetworkingConfig": {"EndpointsConfig": {"bridge": {}, "side": {}}},
        }
        extra3 = takeover.prepare_networks(cfg_default, engine)
        self.assertEqual(extra3, {"side": {}})
        self.assertEqual(list(cfg_default["NetworkingConfig"]["EndpointsConfig"]), ["bridge"])

        cfg_missing = {
            "HostConfig": {"NetworkMode": "missing-net"},
            "NetworkingConfig": {"EndpointsConfig": {"bridge": {}}},
        }
        with self.assertRaises(RuntimeError):
            takeover.prepare_networks(cfg_missing, engine)

    def test_update_center_reason_distinguishes_not_found_errors(self):
        self.assertIn("容器网络不存在", update_center.reason("network not found: app_net"))
        self.assertIn("容器网络不存在", update_center.reason("No such network: custom"))
        self.assertIn("镜像或标签不存在", update_center.reason("manifest unknown"))
        self.assertIn("启动程序", update_center.reason('exec: "app": executable file not found'))
        generic = update_center.reason("404 Client Error: Not Found")
        self.assertIn("未找到所需资源", generic)
        self.assertNotIn("镜像或标签不存在", generic)

    def test_ntfy_receipt_validation_skip_tracing_and_retry(self):
        with TemporaryDirectory() as data, \
                patch("delivery.requests.post") as post, \
                patch.dict("os.environ", {"UPDATE_WEBHOOK": ""}):
            m = SimpleNamespace(data=Path(data), telegram_config=lambda: None)
            path = m.data / "push-ntfy.json"
            cfg = {
                "topic": "demo",
                "server": "https://ntfy.example/demo",
                "events": ["failure"],
                "enabled": False,
            }
            path.write_text(json.dumps(cfg), encoding="utf-8")

            # Disabled channel records skip, does not send, does not count as failure
            self.assertEqual(d.send(m, "failure", "demo"), {})
            post.assert_not_called()
            recs = d.recent(m)
            self.assertTrue(recs[0]["skipped"])
            self.assertIn("通道已关闭", recs[0]["reason"])
            self.assertEqual(d.failure_summary(m), [])

            # Unsubscribed event records skip
            cfg["enabled"] = True
            path.write_text(json.dumps(cfg), encoding="utf-8")
            self.assertEqual(d.send(m, "available", "demo"), {})
            post.assert_not_called()
            self.assertIn("未订阅此事件", d.recent(m)[0]["reason"])

            # Wrong topic in ntfy JSON receipt fails, allowing immediate retry inside merge window
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"id": "1", "topic": "wrong", "event": "message"}
            with patch.object(d, "load_policy", return_value={"merge_window_seconds": 60}), \
                    patch.dict(d._merge_cache, {}, clear=True):
                self.assertFalse(d.send(m, "failure", "demo")["ntfy"])
                self.assertEqual(post.call_args.args[0], "https://ntfy.example/")
                # Correct receipt succeeds on immediate retry
                post.return_value.json.return_value = {"id": "2", "topic": "demo", "event": "message"}
                self.assertTrue(d.send(m, "failure", "demo")["ntfy"])
                # Duplicate within merge window is now skipped and traced
                self.assertEqual(d.send(m, "failure", "demo"), {})
                self.assertEqual(post.call_count, 2)
                self.assertTrue(d.recent(m)[0]["skipped"])
                self.assertIn("重复事件", d.recent(m)[0]["reason"])

    def test_self_update_github_release_fetch_and_layer_reset(self):
        payload = json.dumps({
            "tag_name": "v2.14.2",
            "body": "Bug fixes",
            "html_url": "https://github.com/edcv593/Lydeck/releases/tag/v2.14.2",
        }).encode("utf-8")

        class _Resp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return payload

        with patch("self_update.net_accel.relay_config", return_value=None), \
                patch("self_update.net_accel.proxy_map", return_value={}), \
                patch("self_update.urllib.request.urlopen", return_value=_Resp()):
            info = self_update._fetch_github_latest_release("edcv593/Lydeck")
            self.assertEqual(info["tag"], "v2.14.2")
            self.assertEqual(info["notes"], "Bug fixes")
            self.assertIn("v2.14.2", info["url"])

        with TemporaryDirectory() as data:
            self_update.update_state(
                data,
                state="ready",
                target_version="v2.14.2",
                progress=100,
                layers_done=14,
                layers_total=15,
            )
            st = self_update._reconcile_post_upgrade(data, "v2.14.2")
            self.assertEqual(st["state"], "idle")
            self.assertEqual(st["layers_done"], 0)
            self.assertEqual(st["layers_total"], 0)
            self.assertEqual(st["progress"], 0)

    def test_discovery_sweep_prunes_stale_cache_and_checks(self):
        import sqlite3
        with TemporaryDirectory() as data:
            db_path = Path(data) / "center.sqlite"

            def open_db():
                conn = sqlite3.connect(db_path)
                conn.execute("CREATE TABLE IF NOT EXISTS registry_settings(host TEXT PRIMARY KEY, token_host TEXT)")
                conn.execute("CREATE TABLE IF NOT EXISTS managed(project TEXT PRIMARY KEY, port INTEGER, spec TEXT)")
                conn.execute("CREATE TABLE IF NOT EXISTS adopted(project TEXT PRIMARY KEY, cid TEXT, name TEXT, ref TEXT)")
                conn.execute("CREATE TABLE IF NOT EXISTS checks(name TEXT PRIMARY KEY, state TEXT, detail TEXT, successful INTEGER, notified TEXT)")
                return conn

            live_c = SimpleNamespace(
                id="livecid1234567890",
                name="live-app",
                labels={},
                attrs={"Config": {"Image": "nginx:1.27"}},
            )
            with open_db() as conn:
                discovery.cache(conn)
                now = int(1798000000)
                conn.execute("INSERT INTO version_cache VALUES(?,?,?,?,?)",
                             ("livecid1234567890", "nginx:1.27", now, json.dumps({"kind": "same", "state": "已是当前版本", "tags": []}), ""))
                conn.execute("INSERT INTO version_cache VALUES(?,?,?,?,?)",
                             ("deadcid0000000000", "old:1", now, json.dumps({"kind": "same", "state": "有更新", "tags": []}), ""))
                conn.execute("INSERT INTO checks VALUES(?,?,?,?,?)", ("live-app", "已是当前版本", "", now, ""))
                conn.execute("INSERT INTO checks VALUES(?,?,?,?,?)", ("ghost-app", "待复查", "", now, ""))
                conn.commit()

            fake_engine = Mock()
            fake_engine.containers.list.return_value = [live_c]
            fake_docker = SimpleNamespace(from_env=lambda: fake_engine)
            fake_app = SimpleNamespace(logger=Mock())
            m = SimpleNamespace(docker=fake_docker, status_db=open_db, app=fake_app)

            with patch.object(discovery, "resolve", return_value={"kind": "same", "state": "已是当前版本", "tags": []}), \
                    patch("discovery.time.time", return_value=1798000010):
                discovery.sweep(m)

            with open_db() as conn:
                vc_ids = {r[0] for r in conn.execute("SELECT cid FROM version_cache").fetchall()}
                chk_names = {r[0] for r in conn.execute("SELECT name FROM checks").fetchall()}
            self.assertEqual(vc_ids, {"livecid1234567890"})
            self.assertEqual(chk_names, {"live-app"})

    def test_self_update_checkbox_persists_and_guards_polling_clobber(self):
        root = Path(__file__).resolve().parents[1]
        su_js = (root / "static/self_update.js").read_text(encoding="utf-8")
        self.assertIn("mutationSeq", su_js)
        self.assertIn("draftPrefs", su_js)
        self.assertIn("autoPrepareEl.onchange", su_js)
        self.assertIn("reqSeq < mutationSeq", su_js)
        css = (root / "static/console-polish.css").read_text(encoding="utf-8")
        self.assertIn("white-space: nowrap;", css)

    def test_afdian_sponsor_showcase_and_relay_plan_prices(self):
        root = Path(__file__).resolve().parents[1]
        reg_html = (root / "templates/registries.html").read_text(encoding="utf-8")
        for token in ("afd-shell", "afd-split", 'data-tier="monthly"', 'data-tier="yearly"', 'data-tier="lifetime"', 'data-tier="tip"', "https://afdian.com/a/lydeck"):
            self.assertIn(token, reg_html)
        import importlib.util
        with TemporaryDirectory() as tmp, patch.dict("os.environ", {"RELAY_DATA_DIR": tmp}):
            spec = importlib.util.spec_from_file_location("relay_server_v2144", root / "cloud_relay/relay_server.py")
            rmod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(rmod)
            self.assertEqual(rmod.DEFAULT_PRICE_TIERS[0], {"min_amount": 98.0, "tier": "lifetime"})
            rmod.DB_PATH = Path(tmp) / "relay.sqlite"
            rc = rmod.app.test_client()
            resp = rc.get("/relay/v1/plans")
            self.assertEqual(resp.status_code, 200)
            by_code = {p["code"]: p for p in resp.get_json()["plans"]}
            self.assertEqual(by_code["lifetime"]["price"], 98.0)
            self.assertEqual(by_code["lifetime"]["daily_inspect_limit"], 0)
            self.assertEqual(by_code["lifetime"]["daily_pull_mb_limit"], 10240)
            self.assertEqual(by_code["yearly"]["price"], 68.0)
            self.assertEqual(by_code["yearly"]["daily_inspect_limit"], 3000)
            self.assertEqual(by_code["yearly"]["daily_pull_mb_limit"], 6144)
            self.assertEqual(by_code["monthly"]["price"], 9.9)
            self.assertEqual(by_code["monthly"]["daily_inspect_limit"], 300)
            self.assertEqual(by_code["monthly"]["daily_pull_mb_limit"], 3072)
            self.assertEqual(by_code["trial"]["price"], 1.9)
            self.assertEqual(by_code["trial"]["daily_inspect_limit"], 30)
            self.assertEqual(by_code["trial"]["daily_pull_mb_limit"], 1024)
            self.assertEqual(by_code["free"]["daily_inspect_limit"], 3)
            self.assertEqual(by_code["free"]["daily_pull_mb_limit"], 200)

    def test_partial_secret_mask_ui_assets(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / "static/account.js").read_text(encoding="utf-8")
        css = (root / "static/console-polish.css").read_text(encoding="utf-8")
        for token in ("dmMaskSecret", "dmEnhanceSecretInputs", "dm-secret-wrap", "dm-secret-mask", "is-masked"):
            self.assertIn(token, js)
        for token in (".dm-secret-wrap.is-masked > input", ".dm-secret-mask", "pointer-events: none"):
            self.assertIn(token, css)

    def test_store_no_flash_and_auto_sync_task(self):
        import automation_ops
        root = Path(__file__).resolve().parents[1]
        idx_html = (root / "templates/index.html").read_text(encoding="utf-8")
        css = (root / "static/panel.css").read_text(encoding="utf-8")
        self.assertIn('document.documentElement.dataset.view=h', idx_html)
        self.assertIn('action="/store/sync-all"', idx_html)
        self.assertIn('id="store-auto-sync-enabled"', idx_html)
        self.assertIn('html[data-view="store"] #installed', css)
        self.assertIn("store_sync", automation_ops.TASK_TYPES)
        with TemporaryDirectory() as tmp:
            t = automation_ops.upsert_task(tmp, name="商店自动同步", task_type="store_sync", cron_expr="0 4 * * *", enabled=True)
            fake_m = SimpleNamespace(
                data=Path(tmp),
                sync_all_store_catalogs=lambda actor="系统": {"ok": True, "status": "成功", "message": "1panel 10 · fnos 8"},
                app=SimpleNamespace(logger=Mock()),
            )
            res = automation_ops.run_task(fake_m, t["id"], actor="admin")
            self.assertEqual(res["last_status"], "成功")
            self.assertIn("1panel 10", res["last_message"])

    def test_compose_modular_parse_and_lossless_apply(self):
        import store_compose
        import yaml
        sample = """services:
  arcane:
    image: ghcr.io/getarcaneapp/manager:v3.4.2
    container_name: arcane
    ports:
      - ${TRIM_SERVICE_PORT}:3552
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - /srv/docker/arcane/data:/app/data
    environment:
      - TZ=Asia/Shanghai
      - ENCRYPTION_KEY=${wizard_encryption_key}
      - JWT_SECRET=${wizard_jwt_secret}
    devices:
      - /dev/dri:/dev/dri
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:3552"]
"""
        parsed = store_compose.parse_compose_form(sample)
        self.assertTrue(parsed["ok"])
        ph_map = {p["name"]: p["kind"] for p in parsed["placeholders"]}
        self.assertEqual(ph_map["TRIM_SERVICE_PORT"], "port")
        self.assertEqual(ph_map["wizard_encryption_key"], "secret")
        self.assertEqual(ph_map["wizard_jwt_secret"], "secret")
        svc = parsed["services"][0]
        self.assertEqual(svc["name"], "arcane")
        self.assertEqual(svc["ports"][0]["container"], "3552")
        self.assertTrue(any(e["key"] == "JWT_SECRET" and e["is_secret"] for e in svc["environment"]))

        svc["restart"] = "unless-stopped"
        svc["volumes"][1]["source"] = "/opt/arcane/data"
        applied = store_compose.apply_compose_form(sample, {
            "placeholders": [
                {"name": "TRIM_SERVICE_PORT", "value": "3552"},
                {"name": "wizard_encryption_key", "value": "enc_abc123"},
                {"name": "wizard_jwt_secret", "value": "jwt_xyz789"},
            ],
            "services": [svc],
        })
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["placeholders"], [])
        doc = yaml.safe_load(applied["yaml"])
        arcane = doc["services"]["arcane"]
        self.assertEqual(arcane["ports"], ["3552:3552"])
        self.assertEqual(arcane["restart"], "unless-stopped")
        self.assertIn("/opt/arcane/data:/app/data", arcane["volumes"])
        self.assertIn("ENCRYPTION_KEY=enc_abc123", arcane["environment"])
        self.assertIn("JWT_SECRET=jwt_xyz789", arcane["environment"])
        # Advanced fields outside the visual form MUST remain untouched
        self.assertEqual(arcane["devices"], ["/dev/dri:/dev/dri"])
        self.assertIn("healthcheck", arcane)

    def test_dockerfile_sets_gunicorn_header_limit_and_capture_output(self):
        df = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--limit-request-field_size", df)
        self.assertIn("--capture-output", df)


if __name__ == "__main__":
    unittest.main()
