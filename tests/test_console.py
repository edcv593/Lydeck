from unittest import TestCase
from unittest.mock import patch
from tests.test_web import center
from console_views import pages


class Console(TestCase):
    def setUp(self):
        center.worker_started = True
        self.web = center.app.test_client()
        self.auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        mock = patch("console_views.docker.from_env")
        self.addCleanup(mock.stop)
        self.engine = mock.start().return_value
        api = self.api = self.engine.api
        api.df.return_value = dict(Images=[],Containers=[],Volumes=[],BuildCache=[],LayersSize=0)
        api.info.return_value = dict(Name="Osaka",NCPU=4,ServerVersion="27.5")
        api.containers.return_value = [dict(Id=str(n),Names=["/"+name],ImageID="active",
            State="running" if n!=2 else "exited",Image="example:latest",Ports=[dict(
                PublicPort=8080+n,PrivatePort=80,Type="tcp",IP="127.0.0.1")])
            for n,name in enumerate(["uptime-kuma","actual-budget","whoami","redis","it-tools","zabbix"])]
        api.images.return_value = [dict(Id=i,Created=1800000000,Size=20000000,RepoTags=tags)
            for i,tags in [("active",[]),("tagged",["test:latest"]),("sha256:"+"a"*64,[])]]
        api.volumes.return_value = {"Volumes":[dict(Name="db",Driver="local")]}
        api.networks.return_value = [dict(Name="default",Driver="bridge")]
        self.engine.events.return_value.__iter__.return_value = [
            dict(time=1800000000+i*100,Action=action,Actor=dict(Attributes=dict(name=c["Names"][0][1:])))
            for i,(action,c) in enumerate(zip(["create","start","stop","start","create","start"],api.containers.return_value))]

    def test_volume_links_and_stopped_references(self):
        name = "volume-test-managed"
        with center.status_db() as conn:
            conn.execute("INSERT INTO managed VALUES(?,?,?)",(name,18411,"services: {}"))
        try:
            read = dict(Type="volume", Name="db", Destination="/read", RW=False,Source="private-path")
            write = dict(read,Destination="/data", RW=True)
            cs = self.api.containers.return_value
            self.api.containers.return_value = [cs[2],cs[1]]
            cs[2].update(Mounts=[read,write],Labels={"com.docker.compose.project":name})
            cs[1].update(Mounts=[dict(write,Type="bind")])
            def page():
                return self.web.get("/docker/volumes",headers=self.auth).text
            html = page()
            self.api.containers.assert_called_with(all=True)
            for value in ("已停止","1 个容器","/read","只读","/data","读写",name+"?tab=backups"):
                self.assertIn(value,html)
            for value in ("private-path","共享挂载","actual-budget"):
                self.assertNotIn(value,html)
            cs[1]["Mounts"] = [write]
            self.assertIn("共享挂载",page())
            self.assertNotIn("<form",page())
            self.api.remove_volume.assert_not_called()
            self.api.prune_volumes.assert_not_called()
        finally:
            with center.status_db() as conn:
                conn.execute("DELETE FROM managed WHERE project=?",(name,))

    def test_volume_incomplete(self):
        self.api.volumes.return_value["Warnings"] = ["private-warning"]
        page = self.web.get("/docker/volumes",headers=self.auth).text
        self.assertIn("引用待核实",page)
        self.assertNotIn("未发现引用",page)
        self.assertNotIn("private-warning",page)

    def test_views(self):
        for page in pages:
            response = self.web.get("/docker/"+page,headers=self.auth)
            self.assertEqual(response.status_code,200)
            self.assertNotIn("未能读取",response.text)
        self.assertEqual(self.web.get("/docker/resources").status_code,401)
        self.assertEqual(self.web.get("/docker/resources",headers=self.auth).status_code,200)

    def test_cleanup(self):
        url = "/docker/cleanup"
        self.web.get(url,headers=self.auth)
        with self.web.session_transaction() as session:
            token = session["csrf"]
        for image in ("active","tagged","missing"):
            self.assertEqual(self.web.post(url,headers=self.auth,data=dict(csrf=token,image=image)).status_code,409)
        self.api.remove_image.assert_not_called()
        target = "sha256:"+"a"*64
        self.assertEqual(self.web.post(url,headers=self.auth,data=dict(csrf=token,image=target)).status_code,409)
        self.api.remove_image.assert_not_called()

    def test_image_links(self):
        from console_views import images
        from unittest.mock import patch
        self.api.images.return_value[0]["RepoTags"] = ["demo:latest","demo:1"]
        with patch("console_views.discovery.cache",return_value={
            "0":("example:latest",1700000000,{"kind":"upgrade"},""),
            "1":("example:latest",1700000000,{"kind":"none","failure":"timeout"},"")
        }):
            rows = images(self.api,center.status_db)
        self.assertEqual(len(rows[0]["links"]),6)
        self.assertEqual(len(rows[0]["tags"]),2)
        self.assertTrue(rows[0]["update"])
        self.assertEqual(rows[0]["links"][1]["status"],"检查异常")
        self.assertFalse(rows[1]["update"])
        self.assertEqual(rows[1]["links"],[])

    def test_container_inventory(self):
        from unittest.mock import patch
        first = self.api.containers.return_value[0]
        first.update(Id="a"*64,Labels={"com.docker.compose.project":"suite","private":"never-show"},
                     NetworkSettings={"Networks":{"private":{}}},
                     Mounts=[{"Source":"/hidden-source","Destination":"/media","RW":False}])
        with patch("console_views.socket.gethostname",return_value="a"*12):
            response=self.web.get("/docker/containers/list",headers=self.auth)
        rec=next(item for item in response.json if item["id"]==first["Id"])
        self.assertEqual(rec["project"],"suite")
        self.assertTrue(rec["protected"])
        self.assertEqual(rec["networks"],["private"])
        self.assertEqual(rec["mounts"],["/media · 只读"])
        self.assertNotIn("hidden-source",response.text)
        self.assertNotIn("never-show",response.text)
        self.assertEqual(self.web.get("/docker/containers/list").status_code,401)

    def guarded_action(self, action="stop", **changes):
        self.web.get("/docker/containers/list",headers=self.auth)
        with self.web.session_transaction() as session:
            token=session["csrf"]
        data=dict(name="demo",expected_id="a"*64,expected_state="running",csrf=token)
        return self.web.post("/containers/"+action,data={**data,**changes},
                             headers={**self.auth,"X-Requested-With":"XMLHttpRequest"})

    def test_guarded_container_actions(self):
        c=self.engine.containers.get.return_value
        c.name="demo"
        c.id="a"*64
        c.status="running"
        for changes in [dict(expected_state="exited"),dict(expected_id="b"*64),dict(name="replacement")]:
            self.assertEqual(self.guarded_action(**changes).status_code,409)
        self.assertEqual(self.guarded_action(csrf="wrong").status_code,403)
        self.assertEqual(self.guarded_action("start").status_code,409)
        c.start.assert_not_called()
        with patch("app.socket.gethostname",return_value=c.short_id):
            self.assertEqual(self.guarded_action().status_code,409)
        c.stop.assert_not_called()

    def test_container_feedback(self):
        c=self.engine.containers.get.return_value
        c.name="demo"
        c.id="a"*64
        for action,before,after in [("start","exited","running"),("restart","running","running"),("stop","running","exited")]:
            c.status=before
            c.reload.side_effect=lambda: setattr(c,"status",after)
            result=self.guarded_action(action,expected_state=before)
            self.assertEqual(result.json,dict(id=c.id,state=after))
            self.engine.containers.get.assert_called_with(c.id)
            getattr(c,action).assert_called_once()

