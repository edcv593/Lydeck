from unittest import TestCase
from unittest.mock import patch, MagicMock
import docker
from tests.test_web import center


class LaunchTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.web = center.app.test_client()
        self.auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.web.get("/docker/images/pull",headers=self.auth)
        with self.web.session_transaction() as session:
            self.data = dict(csrf=session["csrf"],image="sha256:"+"1"*64,name="test-web",
                             network="private",internal=["80","53"],protocol=["tcp","udp"],
                             external=["","15553"],source="/srv/demo",target="/config",mode="ro",
                             env="TOKEN=private=value\nTZ=Asia/Shanghai")
        mock = patch("image_deploy.docker.from_env")
        self.addCleanup(mock.stop)
        client = mock.start().return_value
        self.api = client.api
        self.api.inspect_image.return_value = {"Id":self.data["image"],"Config":{"Cmd":["serve"],"ExposedPorts":{"80/tcp":{}}}}
        self.api.networks.return_value = [dict(Name=n,Id=n,Driver="bridge" if n!="none" else "null")
                                          for n in ["private","bridge","none"]]
        self.api.containers.return_value = []
        client.containers.list.return_value = []
        sdk = docker.APIClient(base_url="tcp://127.0.0.1:12345", version="1.45")
        self.addCleanup(sdk.close)
        sdk.create_container_from_config = MagicMock(return_value={"Id":"created-id"})
        self.create = sdk.create_container_from_config
        self.api.create_host_config.side_effect = sdk.create_host_config
        self.api.create_container.side_effect = sdk.create_container
        self.api.inspect_container.return_value = {"State":{"Status":"running"}}

    def post(self,step="preview",**changes):
        return self.web.post("/docker/images/create/"+step,headers=self.auth,data={**self.data,**changes})

    def test_preview_and_confirm(self):
        self.assertIn("private",self.post("options").json["networks"])
        res = self.post()
        self.assertEqual(res.status_code,200)
        self.create.assert_not_called()
        self.assertNotIn("private=value",res.text)
        auto = res.json["plan"]["ports"]["80/tcp"]
        self.assertIn(auto,range(20000,32768))
        token = res.json["token"]
        self.assertEqual(self.post("apply",token=token).status_code,201)
        config = self.create.call_args.args[0]
        self.assertEqual(config["Image"],self.data["image"])
        host = config["HostConfig"]
        self.assertEqual(host["NetworkMode"],"private")
        self.assertEqual(host["PortBindings"]["80/tcp"][0]["HostPort"],str(auto))
        self.assertEqual(host["PortBindings"]["53/udp"][0]["HostPort"],"15553")
        self.assertTrue(host["Mounts"][0]["ReadOnly"])
        self.assertIn("TOKEN=private=value",config["Env"])
        self.api.start.assert_called_once_with("created-id")
        self.assertEqual(self.post("apply",token=token).status_code,409)
        self.create.assert_called_once()

    def test_invalid(self):
        self.assertEqual(self.post(csrf="wrong").status_code,403)
        for change in [dict(network="host"),dict(network="none"),dict(env="A=1\nA=2"),
                       dict(source="/var/run/docker.sock"),dict(source="/srv/../tmp"),
                       dict(name="bad/name"),dict(external=["10","10"]),dict(internal="0")]:
            self.assertEqual(self.post(**change).status_code,400,change)
        self.api.containers.return_value = [{"Names":["/test-web"]}]
        self.assertEqual(self.post().status_code,400)
        self.create.assert_not_called()

    def test_no_network(self):
        fields = dict(network="none",internal=[],protocol=[],external=[],mode="rw")
        token = self.post(**fields).json["token"]
        self.assertEqual(self.post("apply",token=token,**fields).status_code,201)
        host = self.create.call_args.args[0]["HostConfig"]
        self.assertEqual(host["NetworkMode"],"none")
        self.assertFalse(host.get("PortBindings"))
        self.assertFalse(host["Mounts"][0].get("ReadOnly"))

    def test_changed(self):
        self.assertEqual(self.post("apply",token=self.post().json["token"],env="X=changed").status_code,409)
        preview = self.post().json
        with patch("image_deploy.ports.reserved",return_value={preview["plan"]["ports"]["80/tcp"]}):
            self.assertEqual(self.post("apply",token=preview["token"]).status_code,400)
        token = self.post().json["token"]
        self.api.networks.return_value[0]["Id"]="changed"
        self.assertEqual(self.post("apply",token=token).status_code,409)
        self.create.assert_not_called()

    def test_command_required_before_preview(self):
        config = self.api.inspect_image.return_value["Config"]
        config["Cmd"] = []
        response = self.post()
        self.assertEqual(response.status_code,400)
        self.assertIn("没有默认启动命令",response.json["message"])
        self.create.assert_not_called()
        config["Entrypoint"] = ["/server"]
        self.assertEqual(self.post().status_code,200)

    def test_start_failure(self):
        self.api.start.side_effect = docker.errors.APIError("bind error")
        for state in ["running","created"]:
            self.api.inspect_container.return_value = {"State":{"Status":state}}
            response = self.post("apply",token=self.post().json["token"])
            self.assertEqual(response.status_code,400)
            if state=="running":
                self.api.remove_container.assert_not_called()
        self.api.remove_container.assert_called_once_with("created-id",v=True,force=False)

    def test_listener_drift_after_preview(self):
        with patch("ports.listeners",return_value=[]) as listeners:
            plan=self.post().json
            occupied=plan["plan"]["ports"]["80/tcp"]
            listeners.return_value=[{"public":occupied}]
            result=self.post("apply",token=plan["token"])
            self.assertIn(result.status_code,(400,409))
            self.create.assert_not_called()
