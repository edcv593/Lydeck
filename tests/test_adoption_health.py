import json
import tarfile
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import docker
from flask import Flask

import adoption_health as health
import adoption_archive as archive
import discovery
import project_backups
import takeover


def container(name, digit):
    labels = {"com.docker.compose.project": "test", "com.docker.compose.service": name}
    attrs = {
        "Id": digit * 64, "Image": "sha256:" + "e" * 64, "State": {},
        "Config": {"Image": "test:latest", "Labels": labels, "Env": ["PRIVATE=hidden-value"]},
        "HostConfig": {"NetworkMode": "bridge", "Binds": ["/test:/data"]},
        "Mounts": [{"Type": "bind", "Source": "/test", "Destination": "/data", "RW": True}],
        "NetworkSettings": {"Networks": {"bridge": {}}},
    }
    return SimpleNamespace(id=attrs["Id"], name=name, attrs=attrs, labels=labels, status="running")


class AdoptionHealthTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        takeover.schema(self.conn)
        self.conn.executescript("""
            CREATE TABLE checks(name TEXT PRIMARY KEY,state TEXT,detail TEXT,successful INTEGER,notified TEXT);
            CREATE TABLE project_image_checks(project TEXT,service TEXT);
            CREATE TABLE policies(name TEXT, mode TEXT);
            CREATE TABLE stack_updates(project TEXT, mode TEXT);
        """)
        app = Flask(__name__)
        app.secret_key = "only-for-this-test"
        self.engine = Mock()
        self.live = []
        self.engine.containers.list.side_effect = lambda all: self.live

        def lookup(key):
            for c in self.live:
                if key in (c.name, c.id):
                    return c
            raise docker.errors.NotFound("gone")

        self.engine.containers.get.side_effect = lookup
        self.m = SimpleNamespace(app=app, status_db=lambda: self.conn, data=Path(tmp.name),
                                 operations=Lock(), managed_project=lambda db, c: None,
                                 docker=SimpleNamespace(errors=docker.errors, from_env=lambda **kw: self.engine))
        health.register(self.m)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["role"] = "admin"
        wake = patch.object(health.discovery, "wake")
        self.wake = wake.start()
        self.addCleanup(wake.stop)

    def pair(self, name="demo", old="a", new="b", baseline=True):
        original = container(name, old)
        replacement = container(name, new)
        with self.conn as conn:
            conn.execute("INSERT INTO adopted(project,cid,name,ref) VALUES(?,?,?,?)",
                         ("adopt-" + name, original.id, name, original.attrs["Config"]["Image"]))
            if baseline:
                health.remember(conn, original)
        self.live.append(replacement)
        return replacement

    def scan(self):
        return health.scan(self.m, self.engine)

    def post(self, rows, confirm=""):
        return self.client.post("/health/adoptions/repair", data={
            "token": [r["token"] for r in rows], "confirm": confirm})

    def test_batch_only_matching_identity_and_no_replay(self):
        first = self.pair()
        self.pair("second", "c", "d")
        rows = health.scan(self.m, self.engine, self.live)
        self.engine.containers.list.assert_not_called()
        self.assertEqual(["safe", "safe"], [r["mode"] for r in rows])
        self.assertNotIn("hidden-value", json.dumps(rows))
        self.assertNotIn("hidden-value", " ".join(self.conn.iterdump()))
        self.assertEqual(self.post(rows).get_json()["repaired"], 2)
        self.assertEqual(takeover.entry(self.conn, "adopt-demo")[0], first.id)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.post(rows).status_code, 409)
        self.wake.set.assert_called_once()

    def test_automatic_opt_in_and_strict_identity(self):
        self.pair()
        self.pair("legacy","c","d",False)
        health.reconcile(self.m)
        self.assertEqual(len(self.scan()),2)
        self.assertEqual(self.client.post("/health/adoptions/automatic",data={"enabled":"1"}).status_code,200)
        health.reconcile(self.m)
        self.assertEqual([r["name"] for r in self.scan()],["legacy"])
        self.assertEqual(len(health.settings(self.m)["history"]),2)

    def test_automatic_excludes_health_failure_and_drift(self):
        c = self.pair()
        c.attrs["State"]["Health"] = {"Status":"unhealthy"}
        self.client.post("/health/adoptions/automatic", data={"enabled":"1"})
        health.reconcile(self.m)
        self.assertEqual(len(self.scan()),1)
        c.attrs["State"]["Health"]["Status"]="healthy"
        c.attrs["Mounts"][0]["Source"]="/etc"
        self.assertEqual(self.scan()[0]["risk"],"极高")
        health.reconcile(self.m)
        self.assertEqual(len(self.scan()),1)
        self.client.post("/health/adoptions/automatic", data={"enabled":"0"})
        c.attrs["Mounts"][0]["Source"]="/test"
        health.reconcile(self.m)
        self.assertEqual(len(self.scan()),1)

    def test_reconcile_isolates_unhealthy_and_requires_confirmation_for_new_registry(self):
        first = self.pair("alpha")
        first.attrs["State"]["Health"] = {"Status":"unhealthy"}
        changed = self.pair("avdb", "c", "d")
        self.conn.execute("UPDATE adopted SET ref='avdb-custom:local-r18' WHERE name='avdb'")
        self.conn.commit()
        changed.attrs["Config"]["Image"] = "ghcr.io/team/avdb-custom:latest"
        self.pair("safe", "e", "f")
        self.client.post("/health/adoptions/automatic", data={"enabled":"1"})
        health.reconcile(self.m)
        pending = {item["name"]: item for item in self.scan()}
        self.assertEqual(set(pending), {"alpha", "avdb"})
        self.assertEqual(pending["avdb"]["mode"], "confirm")
        self.assertEqual(pending["avdb"]["old_ref"], "avdb-custom:local-r18")

    def test_online_migration_and_stale_preview(self):
        c = self.pair()
        c.attrs["Config"]["Image"] = "ghcr.io/demo/custom:latest"
        item = self.scan()[0]
        self.assertEqual(item["risk"],"中")
        self.assertTrue(item["online"])
        form = dict(remote="1",token=item["token"])
        url = "/health/adoptions/repair"
        self.assertEqual(self.client.post(url,data=form).status_code,409)
        form["confirm"]=c.name
        c.attrs["NetworkSettings"]["Ports"]={"80/tcp":[{"HostPort":"81"}]}
        self.assertEqual(self.client.post(url,data=form).status_code,409)
        item = self.scan()[0]
        self.assertEqual(item["risk"],"高")
        form["token"]=item["token"]
        self.assertEqual(self.client.post(url,data=form).status_code,200)
        self.assertEqual(health.discovery.scan_mode(self.conn,c),"remote")
        self.assertFalse(self.scan())

    def test_legacy_record_requires_single_confirmation(self):
        self.pair(baseline=False)
        rows = self.scan()
        self.assertEqual(rows[0]["mode"], "confirm")
        self.assertEqual(self.post(rows).status_code, 409)
        self.assertEqual(self.post(rows, "demo").status_code, 200)

    def test_changed_mount_and_race_cancel_batch(self):
        self.pair()
        second = self.pair("second", "c", "d")
        rows = self.scan()
        second.attrs["Mounts"][0]["Source"] = "/changed"
        self.assertEqual(self.post(rows).status_code, 409)
        rows = self.scan()
        self.assertEqual([r["mode"] for r in rows], ["safe", "confirm"])
        self.assertEqual(self.post(rows, "second").status_code, 409)
        self.assertEqual(takeover.entry(self.conn, "adopt-demo")[0], "a" * 64)

    def test_changed_image_or_project_requires_confirmation(self):
        c = self.pair()
        c.attrs["Image"] = "sha256:" + "f" * 64
        self.assertEqual(self.scan()[0]["mode"], "confirm")
        c.attrs["Image"] = "sha256:" + "e" * 64
        c.labels["com.docker.compose.project"] = "other"
        self.assertEqual(self.scan()[0]["mode"], "confirm")

    def test_admin_token_and_identity_validation(self):
        self.pair()
        rows = self.scan()
        with self.m.operations:
            self.assertEqual(self.post(rows).status_code, 409)
        self.assertEqual(self.post([{"token":"fake"}]).status_code, 409)
        self.live.append(container("renamed", "a"))
        self.assertEqual(self.post(rows).status_code, 409)
        self.assertEqual(self.scan()[0]["mode"], "blocked")
        with self.client.session_transaction() as session:
            session["role"] = "user"
        self.assertEqual(self.post(rows).status_code, 403)

    def test_privileged_locked_and_missing_never_repair(self):
        c = self.pair()
        rows = self.scan()
        c.attrs["HostConfig"]["Privileged"] = True
        self.assertEqual(self.scan()[0]["mode"], "blocked")
        self.assertEqual(self.post(rows, "demo").status_code, 409)
        c.attrs["HostConfig"]["Privileged"] = False
        self.conn.execute("INSERT INTO policies VALUES('demo','locked')")
        self.assertEqual(self.scan()[0]["mode"], "blocked")
        self.live.clear()
        self.assertFalse(self.scan()[0]["token"])

    def test_details_and_local_rebind(self):
        c = self.pair()
        c.attrs["Mounts"][0]["Source"] = "/private-path"
        c.attrs["NetworkSettings"]["Ports"] = {
            "8090/tcp": [{"HostIp":"127.0.0.1","HostPort":"18090"}]}
        row = self.scan()[0]
        diff = {item["label"]: item for item in row["diff"]}
        self.assertTrue(diff["挂载"]["changed"])
        self.assertTrue(diff["端口"]["changed"])
        self.assertFalse(diff["特权模式"]["changed"])
        self.assertNotIn("/private-path", json.dumps(row))
        r = self.client.post("/health/adoptions/repair", data={
            "confirm":"demo","token":row["token"],"local":"1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(discovery.scan_mode(self.conn, c), "local")
        self.assertNotIn("/private-path", " ".join(self.conn.iterdump()))
        self.assertEqual(self.scan(), [])
        result = takeover.update(self.m, self.conn, self.engine, "adopt-demo", {"base":"stale"})
        self.assertIn("已取消旧更新计划", result)

    def test_release_requires_confirmation_and_preserves_rollback(self):
        self.pair()
        self.conn.execute("UPDATE adopted SET pin='prev',pinned_id='image-old',previous='app:v1'")
        self.assertTrue(self.scan()[0]["has_rollback"])
        data = dict(project="adopt-demo", old_id="a"*64, confirm="wrong")
        path = "/health/adoptions/release"
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        data["confirm"] = "demo"
        self.assertEqual(self.client.post(path, data=data).status_code, 200)
        self.assertIsNone(takeover.entry(self.conn, "adopt-demo"))
        self.assertEqual(archive.protected_ids(self.conn), {"prev","image-old"})
        self.engine.containers.get.assert_not_called()
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        records = self.client.get("/health/adoptions/archive").get_json()["items"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["backup_count"], 0)
        self.assertEqual(records[0]["action"], "解除接管")
        self.engine.images.get.return_value.id = "image-old"
        result = self.client.post("/health/adoptions/archive/check", data={"id":"1"}).get_json()
        self.assertTrue(result["image_ok"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["backup_ok"])
        with self.client.session_transaction() as sess:
            sess["role"] = "user"
        self.assertEqual(self.client.get("/health/adoptions/archive").status_code, 403)
        self.assertEqual(self.client.post(path, data=data).status_code, 403)

    def test_archive_checks_exact_image_and_bound_snapshot_without_restoring(self):
        self.pair()
        key = "f"*32
        folder = self.m.data / "backups" / "adopt-demo" / key
        folder.mkdir(parents=True)
        path = folder / "mount-0.tar.gz"
        with tarfile.open(path, "w:gz") as tf:
            tf.addfile(tarfile.TarInfo("data.txt"))
        manifest = dict(project="adopt-demo", database=None, mounts=[{
            "type":"bind","source":"/test","file":path.name,"sha256":project_backups.checksum(path)}])
        (folder/"manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.conn.execute("UPDATE adopted SET pin='pin',pinned_id='image-old',previous='test:prev'")
        archive.link_snapshot(self.conn, self.m.data, "adopt-demo", "pin", key)
        self.assertEqual(self.post(self.scan(), "demo").status_code, 200)
        self.assertIsNone(takeover.entry(self.conn, "adopt-demo")[4])
        self.assertEqual(archive.protected_ids(self.conn), {"pin", "image-old"})
        def verify():
            return self.client.post("/health/adoptions/archive/check", data={"id":"1"}).get_json()
        self.engine.images.get.return_value.id = "wrong"
        self.assertFalse(verify()["image_ok"])
        self.engine.images.get.return_value.id = "image-old"
        self.assertTrue(verify()["ok"])
        path.write_bytes(b"changed")
        self.assertFalse(verify()["backup_ok"])
        self.engine.containers.run.assert_not_called()
