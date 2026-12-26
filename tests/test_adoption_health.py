import json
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
            CREATE TABLE checks(name TEXT);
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
