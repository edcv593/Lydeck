import json
from contextlib import closing
from unittest import TestCase
from unittest.mock import patch
import docker
import storage
from tests.test_web import center

IMAGE = "sha256:"+"a"*64
CACHE = "a12345bcdef123456"
M = 1024**2


class StorageTests(TestCase):
    def setUp(self):
        center.worker_started=True
        self.web=center.app.test_client()
        self.auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        fake=patch("storage.docker.from_env")
        self.addCleanup(fake.stop)
        api=self.api=fake.start().return_value.api
        api._version="1.47"
        self.image=dict(Id=IMAGE,Size=700*M,SharedSize=200*M,Containers=0,RepoTags=[])
        self.cache=dict(ID=CACHE,Size=240*M,Shared=False,InUse=False,Type="regular",
                        CreatedAt="2024-01-01T00:00:00Z",UsageCount=2)
        self.report=api.df.return_value=dict(LayersSize=700*M,Images=[self.image],BuildCache=[self.cache],
            Containers=[{"SizeRw":23*M}],Volumes=[{"UsageData":{"Size":-1}}])
        api.containers.return_value=[]
        api.images.return_value=[self.image]
        api.remove_image.return_value=[{"Deleted":IMAGE}]
        api.prune_builds.return_value={"CachesDeleted":[CACHE],"SpaceReclaimed":123}
        self.web.get("/docker/cleanup",headers=self.auth)
        with self.web.session_transaction() as session:
            self.token=session["csrf"]

    def post(self,kind="image",token=None,**kwargs):
        data=dict(action="apply" if token else "preview",csrf=self.token,kind=kind,
                  id=IMAGE if kind=="image" else CACHE,token=token or "")
        data.update(kwargs)
        return self.web.post("/docker/cleanup",headers=self.auth,data=data)

    def test_background_cleanup(self):
        import threading, time
        gate = threading.Event()
        def slow_remove(*args, **kwargs):
            gate.wait(5)
            return [{"Deleted":IMAGE}]
        self.api.remove_image.side_effect = slow_remove
        proof = self.post("batch").get_json()["token"]
        self.assertEqual(self.post("batch",proof).status_code,202)
        try:
            self.assertEqual(self.post("batch",proof).status_code,409)
            self.cache["InUse"]=True
        finally:
            gate.set()
        for _ in range(100):
            job=self.web.get("/docker/cleanup/status",headers=self.auth).get_json()
            if job["state"]!="running":
                break
            time.sleep(.02)
        self.assertEqual((job["state"],job["done"]),("stopped",1))
        self.api.prune_builds.assert_not_called()
        self.assertEqual(self.post("batch",proof).status_code,409)

    def test_archived_image_is_not_a_cleanup_candidate(self):
        with patch.object(storage, "archived_refs", return_value={IMAGE}):
            rows = storage.inspect_space(self.api, center.status_db)["rows"]
            self.assertIn("归档", next(r for r in rows if r["id"] == IMAGE)["reason"])
            self.api.images.return_value = [self.image]
            self.assertFalse(storage._collect_unused_images(self.api, center.status_db))

    def test_estimates(self):
        stats=storage.inspect_space(self.api,center.status_db)
        self.assertEqual(stats["eligible"],2)
        self.assertEqual(stats["estimate"],"740.00 MiB")
        self.assertEqual(stats["cards"][3]["used"],"未知")
        self.assertEqual(stats["cards"][2]["recover"],"0 B")

    def test_new_engine(self):
        self.api._version="1.52"
        self.api._result.return_value={
            "ImageUsage":{"Items":[self.image],"TotalSize":700*M},
            "ContainerUsage":{},"VolumeUsage":{},"BuildCacheUsage":{"Items":[self.cache]}}
        self.test_new_report()

    def test_new_report(self):
        self.assertEqual(self.post().json["row"]["estimate"],"500.00 MiB")
        self.api.remove_image.assert_not_called()

    def test_protected(self):
        self.assertEqual(self.post(csrf="bad").status_code,403)
        self.assertEqual(self.post(kind="volume").status_code,409)
        for values in [dict(Containers=1),dict(SharedSize=-1),dict(SharedSize=900*M),dict(RepoTags=["demo:stable"])]:
            with patch.dict(self.image,values):
                self.assertEqual(self.post().status_code,409)
        with patch("storage.pins",return_value=IMAGE):
            self.assertEqual(self.post().status_code,409)
        self.api.remove_image.assert_not_called()

    def test_new_reference(self):
        token = self.post().json["token"]
        self.api.containers.return_value=[dict(State="exited",ImageID=IMAGE)]
        self.assertEqual(self.post(token=token).status_code,409)
        self.api.containers.assert_called_with(all=True)
        self.api.remove_image.assert_not_called()

    def test_expired(self):
        with patch("storage.time.monotonic",return_value=100):
            token=self.post().json["token"]
        with patch("storage.time.monotonic",return_value=221):
            self.assertEqual(self.post(token=token).status_code,409)
        self.api.remove_image.assert_not_called()

    def test_once(self):
        token=self.post().json["token"]
        self.assertEqual(self.post(token=token).status_code,200)
        self.assertEqual(self.post(token=token).status_code,409)
        self.api.remove_image.assert_called_once_with(IMAGE,force=False,noprune=True)

    def test_cache_protection(self):
        for attrs in [dict(Shared=True),dict(Mutable=True),dict(InUse=True),dict(Type="internal"),
                      dict(LastUsedAt="2099-01-01T00:00:00Z"),dict(ID=".*")]:
            with patch.dict(self.cache,attrs):
                self.assertEqual(self.post("cache",id=self.cache["ID"]).status_code,409)
        token=self.post("cache").json["token"]
        self.cache["InUse"]=True
        self.assertEqual(self.post("cache",token).status_code,409)
        self.api.prune_builds.assert_not_called()

    def test_cache_dependency_and_version(self):
        self.report["BuildCache"].append(dict(self.cache,ID="childid",Parents=[CACHE]))
        self.assertEqual(self.post("cache").status_code,409)
        self.api._version="1.43"
        self.assertEqual(self.post("cache",id="childid").status_code,409)

    def test_prune_sdk(self):
        sdk=docker.APIClient(base_url="tcp://127.0.0.1:12345",version="1.47")
        self.addCleanup(sdk.close)
        with patch.object(sdk,"_post") as post, patch.object(sdk,"_result",return_value=self.api.prune_builds.return_value):
            self.api.prune_builds.side_effect=sdk.prune_builds
            token=self.post("cache").json["token"]
            self.assertEqual(self.post("cache",token).status_code,200)
            params=post.call_args.kwargs["params"]
            self.assertFalse(params["all"])
            self.assertEqual(json.loads(params["filters"]),{"id":["^"+CACHE+"$"],"until":["24h"]})
            post.assert_called_once()

    def test_no_fallback(self):
        token=self.post("cache").json["token"]
        self.api.prune_builds.side_effect=docker.errors.APIError("unsupported filter")
        self.assertEqual(self.post("cache",token).status_code,502)
        self.api.prune_builds.assert_called_once()
        self.api.remove_image.assert_not_called()

    def test_persistence_history_and_notify(self):
        import tempfile, threading, time
        from pathlib import Path
        from types import SimpleNamespace
        from flask import Flask
        notified = []
        with tempfile.TemporaryDirectory() as tmp:
            app2 = Flask(__name__)
            app2.secret_key = "test-secret"
            pull = SimpleNamespace(lock=threading.Lock(), job={"state":"idle"})
            ops = threading.Lock()
            storage.register(app2, center.status_db, ops, pull, Path(tmp)/"cleanup.sqlite3",
                             notify=lambda ev, msg: notified.append((ev, msg)))
            c = app2.test_client()
            with c.session_transaction() as s:
                s["csrf"] = "tok1"
            proof = c.post("/docker/cleanup", data=dict(action="preview", csrf="tok1", kind="batch")).get_json()["token"]
            res = c.post("/docker/cleanup", data=dict(action="apply", csrf="tok1", kind="batch", token=proof))
            self.assertEqual(res.status_code, 202)
            for _ in range(100):
                st = c.get("/docker/cleanup/status?history=1").get_json()
                if st["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(st["state"], "done")
            self.assertEqual((st["done"], st["total"], st["images_done"], st["cache_done"]), (2, 2, 1, 1))
            self.assertGreater(st["reclaimed"], 0)
            self.assertEqual(len(st["history"]), 1)
            self.assertEqual(st["history"][0]["id"], st["id"])
            self.assertEqual(len(notified), 1)
            self.assertEqual(notified[0][0], "cleanup")
            self.assertIn("2 / 2", notified[0][1])

            # Single cleanup also gets recorded in history without clobbering batch status
            tok_single = c.post("/docker/cleanup", data=dict(action="preview", csrf="tok1", kind="image", id=IMAGE)).get_json()["token"]
            self.assertEqual(c.post("/docker/cleanup", data=dict(action="apply", csrf="tok1", kind="image", id=IMAGE, token=tok_single)).status_code, 200)
            st2 = c.get("/docker/cleanup/status?history=1").get_json()
            self.assertEqual(len(st2["history"]), 2)
            self.assertEqual(st2["history"][0]["mode"], "single")
            self.assertEqual(st2["history"][1]["mode"], "batch")

    def test_restart_auto_recovery_and_pending_skip(self):
        import sqlite3, tempfile, threading, time
        from pathlib import Path
        from types import SimpleNamespace
        from flask import Flask
        cache2_id = "b23456cdef1234567"
        cache2 = dict(ID=cache2_id, Size=120*M, Shared=False, InUse=False, Type="regular",
                      CreatedAt="2024-01-01T00:00:00Z", UsageCount=1)
        self.report["BuildCache"] = [self.cache, cache2]
        items = storage.inspect_space(self.api, center.status_db)["rows"]
        self.assertEqual(len(items), 3)
        # Simulate crash after item 0 finished and item 1 (CACHE) was dispatched & already deleted by Docker
        self.report["BuildCache"] = [cache2]
        self.api.prune_builds.return_value = {"CachesDeleted":[cache2_id], "SpaceReclaimed":120*M}
        notified = []
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp)/"cleanup.sqlite3"
            seed_job = dict(
                id="recover123456", mode="batch", state="running", done=1, total=3,
                cursor=1, pending=1, skipped=0, reclaimed=500*M, reclaimed_label="500.00 MiB",
                images_done=1, cache_done=0, current=CACHE, started=time.time()-30,
                updated=time.time()-10, finished=None, resumed=False, resumed_count=0,
                message="正在清理…"
            )
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,status TEXT,items TEXT)")
                conn.execute("INSERT INTO runs VALUES (?,?,?)",
                             (seed_job["id"], json.dumps(seed_job), json.dumps(items)))
            app2 = Flask(__name__)
            pull = SimpleNamespace(lock=threading.Lock(), job={"state":"idle"})
            ops = threading.Lock()
            storage.register(app2, center.status_db, ops, pull, db_path,
                             notify=lambda ev, msg: notified.append((ev, msg)))
            c = app2.test_client()
            for _ in range(100):
                st = c.get("/docker/cleanup/status?history=1").get_json()
                if st["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(st["state"], "done")
            self.assertTrue(st["resumed"])
            self.assertEqual(st["resumed_count"], 1)
            self.assertEqual((st["done"], st["skipped"], st["total"]), (2, 1, 3))
            self.assertEqual(st["reclaimed"], 620*M)
            self.assertIn("未计入成功数", st["message"])
            self.api.prune_builds.assert_called_once()
            self.assertEqual(len(notified), 1)
            self.assertIn("面板重启后自动恢复", notified[0][1])

    def test_restart_expired_job_stops_safely(self):
        import sqlite3, tempfile, threading, time
        from pathlib import Path
        from types import SimpleNamespace
        from flask import Flask
        items = storage.inspect_space(self.api, center.status_db)["rows"]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp)/"cleanup.sqlite3"
            old_job = dict(
                id="expired123456", mode="batch", state="running", done=0, total=len(items),
                cursor=0, pending=None, skipped=0, reclaimed=0, reclaimed_label="0 B",
                started=time.time()-90000, updated=time.time()-90000, finished=None,
                resumed=False, resumed_count=0, message="正在清理…"
            )
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("CREATE TABLE runs(id TEXT PRIMARY KEY,status TEXT,items TEXT)")
                conn.execute("INSERT INTO runs VALUES (?,?,?)",
                             (old_job["id"], json.dumps(old_job), json.dumps(items)))
            app2 = Flask(__name__)
            pull = SimpleNamespace(lock=threading.Lock(), job={"state":"idle"})
            storage.register(app2, center.status_db, threading.Lock(), pull, db_path)
            st = app2.test_client().get("/docker/cleanup/status").get_json()
            self.assertEqual(st["state"], "stopped")
            self.assertIn("24 小时", st["message"])
            self.api.remove_image.assert_not_called()
            self.api.prune_builds.assert_not_called()

    def test_tagged_unused_images_hint_and_protection(self):
        with patch.dict(self.image, {"RepoTags":["docker-manger-osaka-ui:old"]}):
            stats = storage.inspect_space(self.api, center.status_db)
            self.assertEqual(stats["tagged_unused"], 1)
            self.assertEqual(stats["eligible"], 1)
            html = self.web.get("/docker/cleanup", headers=self.auth).get_data(as_text=True)
            self.assertIn("/docker/images?unused=1", html)
            self.assertIn("前往删除", html)
            self.assertIn("保留标签", html)
            self.assertEqual(self.post("image").status_code, 409)



