import io
import json
import tarfile
from unittest import TestCase
from unittest.mock import patch, call

import docker
from tests.test_web import center

ID = "sha256:" + "a"*64
REF = "demo:old"


class ImageActions(TestCase):
    def setUp(self):
        center.worker_started = True
        self.web = center.app.test_client()
        self.auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.web.get("/docker/images/pull",headers=self.auth)
        with self.web.session_transaction() as session:
            self.token = session["csrf"]
        engine = patch("image_actions.docker.from_env")
        self.addCleanup(engine.stop)
        self.client = engine.start().return_value
        self.api = self.client.api
        self.meta = {"Id":ID,"RepoTags":[REF]}
        self.api.inspect_image.return_value = self.meta

    def post(self, action="tag", **values):
        data = dict(image=ID,csrf=self.token,repo="demo",tag="new")
        data.update(values)
        return self.web.post("/docker/images/"+action,headers=self.auth,data=data)

    def test_guard(self):
        for route in ("tag","export"):
            self.assertEqual(self.post(route,csrf="bad").status_code,403)
        self.assertEqual(self.post(image="demo").status_code,400)
        self.assertEqual(self.post(tag="bad:tag").status_code,400)
        self.api.tag.assert_not_called()

    def test_conflict_and_repeat(self):
        self.api.inspect_image.side_effect = [self.meta,{"Id":"other"},self.meta,self.meta]
        self.assertEqual(self.post().status_code,409)
        self.assertEqual(self.post().status_code,200)
        self.api.tag.assert_not_called()

    def test_new_tag(self):
        self.api.inspect_image.side_effect = [self.meta,docker.errors.ImageNotFound("missing"),self.meta]
        self.assertEqual(self.post().json["ref"],"demo:new")
        self.api.tag.assert_called_once_with(ID,"demo",tag="new",force=False)
        self.api.remove_image.assert_not_called()
        self.assertEqual(self.api.inspect_image.call_args_list[-1],call("demo:new"))

    def test_reject_changed_tag(self):
        self.api.inspect_image.side_effect = [self.meta,{"Id":"another"}]
        self.assertEqual(self.post("export",ref=REF).status_code,303)
        self.api.get_image.assert_not_called()

    def test_archive(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf,mode="w") as tar:
            for name,content in [("manifest.json",json.dumps([{"RepoTags":[REF],"Config":"config.json","Layers":[]}]).encode()),
                                 ("config.json",b'{"architecture":"amd64","os":"linux"}')]:
                header = tarfile.TarInfo(name)
                header.size = len(content)
                tar.addfile(header,io.BytesIO(content))
        raw = buf.getvalue()
        self.api.get_image.return_value = (raw[n:n+255] for n in range(0,len(raw),255))
        with self.post("export",ref=REF) as res:
            self.assertEqual(res.status_code,200)
            self.assertEqual(res.data,raw)
            self.assertIn(".tar",res.headers["Content-Disposition"])
            with tarfile.open(fileobj=io.BytesIO(res.data)) as tar:
                item = json.load(tar.extractfile("manifest.json"))[0]
                self.assertEqual(item["RepoTags"],[REF])
                self.assertEqual(json.load(tar.extractfile(item["Config"]))["os"],"linux")
        self.client.close.assert_called_once()
        self.api.get_image.assert_called_once_with(REF,chunk_size=256*1024)

    def test_empty_stream(self):
        self.api.get_image.return_value = (x for x in [])
        self.assertEqual(self.post("export",ref=REF).status_code,303)
        self.client.close.assert_called_once()

