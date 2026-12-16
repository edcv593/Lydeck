import json
from unittest import TestCase
from unittest.mock import patch
import docker
import storage
from test_web import center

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


