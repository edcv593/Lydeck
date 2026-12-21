import unittest
from unittest.mock import patch, MagicMock
import threading
import time
from tests.test_web import center
from image_pull import Pull, validate, failure


class ImagePullTests(unittest.TestCase):
    def test_reference(self):
        self.assertEqual(validate("registry.example.org:5000/team/api","2.0"),"registry.example.org:5000/team/api:2.0")
        self.assertEqual(validate("nginx","latest"),"nginx:latest")
        for repo,tag in [("http://x/a","v1"),("a:b","c"),("foo/../bar","x"),("repo","--all"),("x","x/y"),("x","")]:
            with self.assertRaises(ValueError):
                validate(repo,tag)

    def test_api(self):
        center.worker_started = True
        web = center.app.test_client()
        path = "/docker/images/pull"
        auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.assertEqual(web.get(path).status_code,401)
        self.assertEqual(web.post(path,headers=auth).status_code,403)
        web.get(path,headers=auth)
        with web.session_transaction() as session:
            csrf = session["csrf"]
        self.assertEqual(web.post(path,headers=auth,data={"csrf":csrf}).status_code,400)
        with patch("image_pull.docker.from_env") as engine:
            gate = threading.Event()
            def stream():
                yield {"id":"abcdef12","status":"Downloading","progressDetail":{"current":20,"total":100}}
                gate.wait(3)
                yield {"status":"Status: Image is up to date for alpine:latest"}
            api = engine.return_value.api
            api.pull.return_value = stream()
            api.inspect_image.return_value = {"Id":"sha256:123456789abc"}
            def submit():
                return web.post(path,headers=auth,data=dict(csrf=csrf,repo="alpine",tag="latest"))
            try:
                self.assertEqual(submit().status_code,202)
                self.assertEqual(submit().status_code,409)
                for _ in range(100):
                    job = web.get(path,headers=auth).json
                    if job["layers"]:
                        break
                    time.sleep(.01)
                self.assertEqual(job["layers"]["abcdef12"]["current"],20)
            finally:
                gate.set()
            for _ in range(100):
                job = web.get(path,headers=auth).json
                if job["state"]!="running":
                    break
                time.sleep(.01)
            self.assertEqual(job["state"],"done")
            api.pull.assert_called_once_with("alpine",tag="latest",stream=True,decode=True)
            api.inspect_image.assert_called_once_with("alpine:latest")
            engine.return_value.containers.assert_not_called()

    def test_errors(self):
        with patch("image_pull.docker.from_env") as engine:
            task = Pull()
            api = engine.return_value.api
            api.pull.return_value = [{"status":"Downloading"}]
            task.run("demo","1")
            self.assertEqual(task.snapshot()["state"],"error")
            api.inspect_image.assert_not_called()
            api.pull.return_value = [{"error":"429 secret-value"}]
            task.run("demo","1")
            self.assertFalse(task.start("demo","1"))
            self.assertGreater(task.snapshot()["retry"],0)
            self.assertNotIn("secret-value",str(task.snapshot()))
        self.assertIn("拒绝",failure("unauthorized")[0])
        self.assertIn("架构",failure("no matching manifest")[0])
        self.assertIn("网络",failure("TLS handshake timeout")[0])

