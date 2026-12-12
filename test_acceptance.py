from unittest import TestCase
from unittest.mock import patch
import docker
from test_web import center


class Acceptance(TestCase):
    def setUp(self):
        center.worker_started=True
        self.web=center.app.test_client()
        self.auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}

    def test_home_offline(self):
        with patch("app.docker.from_env",side_effect=docker.errors.DockerException("hidden-socket-detail")):
            for ajax in (True,False):
                headers=dict(self.auth)
                if ajax:
                    headers["X-Requested-With"]="XMLHttpRequest"
                response=self.web.get("/",headers=headers)
                self.assertEqual(response.status_code,503)
                self.assertNotIn("hidden-socket-detail",response.text)
                self.assertIn("核对",response.json["message"] if ajax else response.text)

    def test_empty_inventory(self):
        with patch("app.docker.from_env") as engine:
            api=engine.return_value.api
            api.volumes.return_value={"Volumes":None}
            api.networks.return_value=[]
            api.containers.return_value=[]
            for page in ("ports","networks","volumes","containers"):
                response=self.web.get("/docker/"+page,headers=self.auth)
                self.assertEqual(response.status_code,200)
                self.assertNotIn("未能读取",response.text)
                self.assertNotIn("请检查本机 Docker 连接",response.text)
