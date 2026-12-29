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

    def test_unused_summary_aggregates_tagged_rollback_containers_and_volumes(self):
        img_tagged = "sha256:" + "b" * 64
        img_rb1 = "sha256:" + "c" * 64
        img_rb_arch = "sha256:" + "d" * 64
        img_used = "sha256:" + "e" * 64
        self.report["Images"] = [
            self.image,
            dict(Id=img_tagged, Size=300*M, SharedSize=100*M, Containers=0, RepoTags=["nginx:1.25"]),
            dict(Id=img_rb1, Size=280*M, SharedSize=80*M, Containers=0, RepoTags=["lydeck-rollback/panel:v2.16.6-1", "ghcr.io/edcv593/lydeck:v2.16.6"]),
            dict(Id=img_rb_arch, Size=250*M, SharedSize=50*M, Containers=0, RepoTags=["docker-manger-rollback/aaaabbbbccccdddd1111222233334444:saved"]),
            dict(Id=img_used, Size=400*M, SharedSize=0, Containers=1, RepoTags=["redis:7"]),
        ]
        self.report["Containers"] = [
            {"Id": "c-run", "State": "running", "SizeRw": 10*M},
            {"Id": "c-stop", "State": "exited", "SizeRw": 35*M},
        ]
        self.report["Volumes"] = [
            {"Name": "v-used", "UsageData": {"RefCount": 1, "Size": 50*M}},
            {"Name": "v-idle", "UsageData": {"RefCount": 0, "Size": 64*M}},
        ]
        self.api.containers.return_value = [
            {"Id": "c-run", "ImageID": img_used, "State": "running"},
            {"Id": "c-stop", "ImageID": img_used, "State": "exited"},
        ]
        with patch.object(storage, "archived_refs", return_value={img_rb_arch}):
            stats = storage.inspect_space(self.api, center.status_db)
        u = stats["unused_summary"]
        self.assertEqual(u["dangling_count"], 1)
        self.assertEqual(u["cache_count"], 1)
        self.assertEqual(u["tagged_count"], 1)
        self.assertEqual(u["tagged_bytes"], 300*M)
        self.assertEqual(u["tagged_unique_bytes"], 200*M)
        self.assertEqual(u["rollback_count"], 1)
        self.assertEqual(u["rollback_bytes"], 280*M)
        self.assertEqual(u["stopped_containers_count"], 1)
        self.assertEqual(u["stopped_containers_bytes"], 35*M)
        self.assertEqual(u["unused_volumes_count"], 1)
        self.assertEqual(u["unused_volumes_bytes"], 64*M)

        with patch.object(storage, "archived_refs", return_value={img_rb_arch}):
            html = self.web.get("/docker/cleanup", headers=self.auth).get_data(as_text=True)
        self.assertIn('id="sp-unused-hub"', html)
        self.assertIn('id="sp-clean-all-unused"', html)
        self.assertIn('id="sp-clean-rollback"', html)
        self.assertIn('value="unused_rollback"', html)
        self.assertIn('class="space-unused-del"', html)

    def test_batch_delete_all_unused_and_rollback_prune_modes(self):
        import time
        img_run = "sha256:" + "1" * 64
        img_u1 = "sha256:" + "2" * 64
        img_u2 = "sha256:" + "3" * 64
        img_rb_new = "sha256:" + "4" * 64
        img_rb_old = "sha256:" + "5" * 64
        img_tk_new = "sha256:" + "6" * 64
        img_tk_old = "sha256:" + "7" * 64
        img_rb_arch = "sha256:" + "8" * 64
        img_rb_pin = "sha256:" + "9" * 64
        self.api.containers.return_value = [{"Id": "c1", "ImageID": img_run, "State": "running"}]
        self.api.images.return_value = [
            dict(Id=img_run, RepoTags=["app:live"], Size=100*M, Created=1700000900),
            dict(Id=img_u1, RepoTags=["nginx:old"], Size=120*M, Created=1700000200),
            dict(Id=img_u2, RepoTags=["redis:old"], Size=80*M, Created=1700000100),
            dict(Id=img_rb_new, RepoTags=["lydeck-rollback/panel:v2.25.0-2"], Size=280*M, Created=1700000800),
            dict(Id=img_rb_old, RepoTags=["lydeck-rollback/panel:v2.16.6-1", "ghcr.io/edcv593/lydeck:v2.16.6"], Size=270*M, Created=1700000300),
            dict(Id=img_tk_new, RepoTags=["docker-manger-rollback/" + "a"*32 + ":saved"], Size=500*M, Created=1700000700),
            dict(Id=img_tk_old, RepoTags=["docker-manger-rollback/" + "b"*32 + ":saved"], Size=500*M, Created=1700000250),
            dict(Id=img_rb_arch, RepoTags=["docker-manger-rollback/" + "c"*32 + ":saved"], Size=400*M, Created=1700000150),
            dict(Id=img_rb_pin, RepoTags=["docker-manger-rollback/svc:pin-0"], Size=300*M, Created=1700000100),
        ]
        self.api.remove_image.return_value = [{"Untagged": "ok"}]

        with patch.object(storage, "archived_refs", return_value={img_rb_arch}), \
             patch.object(storage, "pins", return_value="docker-manger-rollback/svc:pin-0"):
            # 1. all_unused selects only normal unused tagged images
            res_all = self.web.post(
                "/docker/images/batch-delete",
                headers=self.auth,
                data={"csrf": self.token, "action": "preview", "mode": "all_unused"},
            )
            self.assertEqual(res_all.status_code, 200)
            self.assertEqual({i["id"] for i in res_all.get_json()["items"]}, {img_u1, img_u2})

            # 2. rollback_prune keep=1 keeps newest panel rollback + newest takeover rollback, skips archived & pinned
            res_rb1 = self.web.post(
                "/docker/images/batch-delete",
                headers=self.auth,
                data={"csrf": self.token, "action": "preview", "mode": "rollback_prune", "keep": "1"},
            )
            self.assertEqual(res_rb1.status_code, 200)
            rb1_data = res_rb1.get_json()
            self.assertEqual({i["id"] for i in rb1_data["items"]}, {img_rb_old, img_tk_old})

            # 3. rollback_prune keep=0 selects all unreferenced historical rollbacks, still protecting archived & pinned
            res_rb0 = self.web.post(
                "/docker/images/batch-delete",
                headers=self.auth,
                data={"csrf": self.token, "action": "preview", "mode": "rollback_prune", "keep": "0"},
            )
            self.assertEqual(res_rb0.status_code, 200)
            self.assertEqual({i["id"] for i in res_rb0.get_json()["items"]}, {img_rb_new, img_rb_old, img_tk_new, img_tk_old})

            # 4. Apply rollback_prune keep=1 and verify multi-repo rollback image untags both RepoTags
            applied = self.web.post(
                "/docker/images/batch-delete",
                headers=self.auth,
                data={"csrf": self.token, "action": "apply", "token": rb1_data["token"]},
            )
            self.assertEqual(applied.status_code, 202)
            for _ in range(100):
                st = self.web.get("/docker/cleanup/status", headers=self.auth).get_json()
                if st["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual((st["state"], st["done"]), ("done", 2))
            removed_refs = {c.args[0] for c in self.api.remove_image.call_args_list}
            self.assertIn("lydeck-rollback/panel:v2.16.6-1", removed_refs)
            self.assertIn("ghcr.io/edcv593/lydeck:v2.16.6", removed_refs)
            self.assertIn(img_tk_old, removed_refs)

    def test_batch_cleanup_peels_cache_dag_in_one_pass_and_protects_live_branch(self):
        import time
        gp = "gp1111111111"
        p1 = "p11111111111"
        c1 = "c11111111111"
        p_live = "plive1111111"
        c_live = "clive1111111"
        base = dict(Shared=False, InUse=False, Type="regular", CreatedAt="2024-01-01T00:00:00Z", UsageCount=1)
        caches = [
            dict(base, ID=gp, Size=100*M, Parents=[]),
            dict(base, ID=p1, Size=80*M, Parents=[gp]),
            dict(base, ID=c1, Size=40*M, Parents=[p1]),
            dict(base, ID=p_live, Size=90*M, Parents=[]),
            dict(base, ID=c_live, Size=30*M, InUse=True, Parents=[p_live]),
        ]
        self.report["Images"] = []
        self.api.images.return_value = []
        self.report["BuildCache"] = list(caches)

        # Single-item delete on parent p1 must STILL be rejected while child c1 exists
        self.assertEqual(self.post("cache", id=p1).status_code, 409)

        # Inspect space counts full cleanable DAG branch (c1 -> p1 -> gp = 3 items, 220 MiB), excluding p_live/c_live
        stats = storage.inspect_space(self.api, center.status_db)
        self.assertEqual(stats["eligible"], 3)
        self.assertEqual(stats["estimate"], "220.00 MiB")
        self.assertEqual(stats["unused_summary"]["cache_count"], 3)
        self.assertEqual(stats["unused_summary"]["cache_cascade_count"], 2)

        # Batch preview orders strictly leaf -> parent -> grandparent
        prev = self.post("batch")
        self.assertEqual(prev.status_code, 200)
        pdata = prev.get_json()
        self.assertEqual([item["id"] for item in pdata["items"]], [c1, p1, gp])

        # Apply deletes all 3 in a single background pass without leaving leftovers
        deleted = []
        def fake_prune(filters=None, all=False):
            cid = filters["id"].strip("^$")
            deleted.append(cid)
            self.report["BuildCache"] = [x for x in self.report["BuildCache"] if x["ID"] != cid]
            return {"CachesDeleted": [cid], "SpaceReclaimed": 10*M}
        self.api.prune_builds.side_effect = fake_prune

        res = self.post("batch", pdata["token"])
        self.assertEqual(res.status_code, 202)
        for _ in range(100):
            st = self.web.get("/docker/cleanup/status", headers=self.auth).get_json()
            if st["state"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual((st["state"], st["done"], st["total"]), ("done", 3, 3))
        self.assertEqual(deleted, [c1, p1, gp])
        # After one pass, zero cleanable caches remain (p_live still protected by c_live)
        after = storage.inspect_space(self.api, center.status_db)
        self.assertEqual(after["eligible"], 0)
        self.assertEqual(after["estimate"], "0 B")

    def test_unified_one_click_cleanup_includes_unused_tagged_and_rollback_images(self):
        import time
        img_tagged = "sha256:" + "2" * 64
        img_rb = "sha256:" + "3" * 64
        img_arch = "sha256:" + "4" * 64
        self.report["Images"] = [
            dict(Id=img_tagged, Size=300*M, SharedSize=0, Containers=0, RepoTags=["nginx:unused"]),
            dict(Id=img_rb, Size=400*M, SharedSize=0, Containers=0, RepoTags=["lydeck-rollback/panel:v2.16.0-1"]),
            dict(Id=img_arch, Size=250*M, SharedSize=0, Containers=0, RepoTags=["docker-manger-rollback/" + "f"*32 + ":saved"]),
        ]
        self.report["BuildCache"] = []
        self.api.containers.return_value = []
        self.api.images.side_effect = lambda filters=None: [] if (filters and filters.get("dangling")) else [
            dict(Id=img_tagged, RepoTags=["nginx:unused"], Size=300*M, Created=1700000100),
            dict(Id=img_rb, RepoTags=["lydeck-rollback/panel:v2.16.0-1"], Size=400*M, Created=1700000200),
            dict(Id=img_arch, RepoTags=["docker-manger-rollback/" + "f"*32 + ":saved"], Size=250*M, Created=1700000300),
        ]
        self.api.remove_image.return_value = [{"Deleted": "ok"}]

        with patch.object(storage, "archived_refs", return_value={img_arch}):
            # Page hero must enable #sp-all and display combined 700.00 MiB even when dangling/cache == 0
            html = self.web.get("/docker/cleanup", headers=self.auth).get_data(as_text=True)
            self.assertIn('id="sp-all"', html)
            self.assertNotIn('id="sp-all" disabled', html)
            self.assertIn("700.00 MiB", html)
            self.assertIn('id="space-batch-scope"', html)

            # Unified batch preview with unused_tagged + rollback enabled
            prev = self.post(
                "batch",
                include_safe="1",
                include_unused_tagged="1",
                include_rollback="1",
                rollback_keep="0",
            )
            self.assertEqual(prev.status_code, 200)
            pdata = prev.get_json()
            self.assertEqual(pdata["estimate"], "700.00 MiB")
            self.assertEqual(pdata["breakdown"], {"dangling": 0, "cache": 0, "unused_tagged": 1, "rollback": 1})
            self.assertEqual({item["id"] for item in pdata["items"]}, {img_tagged, img_rb})

            # Apply runs both in one background job and never touches archived img_arch
            res = self.post("batch", pdata["token"])
            self.assertEqual(res.status_code, 202)
            for _ in range(100):
                st = self.web.get("/docker/cleanup/status", headers=self.auth).get_json()
                if st["state"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual((st["state"], st["done"], st["total"]), ("done", 2, 2))
            removed_refs = {c.args[0] for c in self.api.remove_image.call_args_list}
            self.assertEqual(removed_refs, {img_tagged, img_rb})



