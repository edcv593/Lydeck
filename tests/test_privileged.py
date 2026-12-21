import copy
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_web import center
import takeover


class PrivilegeTests(unittest.TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.client.get("/update-center/history", headers=self.auth)
        with self.client.session_transaction() as s:
            self.csrf = s["csrf"]
        cid = "ab"*32
        self.c = SimpleNamespace(image=Mock(), id=cid, name="test-nas", status="running", labels={}, attrs={
            "Id":cid, "State":{}, "Image":"sha256:old",
            "Config":{"Image":"example/nas:1","Env":[],"Cmd":["run"]},
            "HostConfig":{"NetworkMode":"bridge", "RestartPolicy":{}, "Privileged":True,
                          "Devices":[{"PathOnHost":"/dev/test"}], "CapAdd":["NET_ADMIN"]},
            "Mounts":[], "NetworkSettings":{"Networks":{}, "Ports":{}}})
        self.p = "adopt-" + cid[:20]
        self.engine = Mock()
        self.engine.containers.get.return_value = self.c
        self.engine.containers.list.return_value = [self.c]
        d = patch("app.docker.from_env", return_value=self.engine)
        d.start()
        self.addCleanup(d.stop)

    def tearDown(self):
        with center.status_db() as db:
            db.execute("delete from privileged_grants where cid=?", (self.c.id,))
            db.execute("delete from adopted where project=?", (self.p,))
            db.execute("delete from managed where project=?", (self.p,))
            db.execute("delete from stack_updates where project=?", (self.p,))

    def post(self, endpoint="privilege", **kwargs):
        fields = dict(id=self.c.id, csrf=self.csrf, confirm=self.c.name, action="grant")
        fields.update(kwargs)
        return self.client.post("/update-center/"+endpoint, headers=self.auth, data=fields)

    def test_grant_revoke_and_drift(self):
        self.assertTrue(takeover.blocked(self.c))
        self.assertEqual(self.post("adopt").status_code, 409)
        self.assertEqual(self.post(confirm="wrong").status_code,409)
        self.assertEqual(self.post().status_code,200)
        page=self.client.get("/update-center",headers=self.auth)
        self.assertIn("撤销授权",page.text)
        with center.status_db() as db:
            token = (self.c.id, takeover.grant(db,self.c,self.p,"container"))
            self.assertTrue(takeover.approved(db,self.c,self.p,"container",token))
            self.assertFalse(takeover.approved(db,self.c,self.p,"container",None))
            self.c.attrs["HostConfig"]["CapAdd"].append("SYS_ADMIN")
            self.assertFalse(takeover.approved(db,self.c,self.p,"container",token))
            self.c.attrs["HostConfig"]["CapAdd"].pop()
        self.assertEqual(self.post(action="revoke").status_code,200)
        with center.status_db() as db:
            self.assertFalse(takeover.approved(db,self.c,self.p,"container",token))

    def test_other_blocks(self):
        self.c.attrs["Mounts"]=[dict(Type="bind",Source="/var/run/docker.sock",Destination="/sock",RW=True)]
        self.assertEqual(self.post().status_code,409)
        self.c.attrs["Mounts"]=[]
        for k,v in [("AutoRemove",True),("Links",["db"]),("PidMode","container:example")]:
            self.c.attrs["HostConfig"][k]=v
            self.assertEqual(self.post().status_code,409)
            del self.c.attrs["HostConfig"][k]

    def test_privileged_checkbox_keeps_grid_cell(self):
        from pathlib import Path
        script = (Path(__file__).resolve().parents[1] / "static/updates.js").read_text(encoding="utf8")
        self.assertIn('box(r).style.visibility="hidden"', script)
        self.assertNotIn("box(r).hidden=true", script)

    def test_runtime_defaults(self):
        old = dict(User="appuser", WorkingDir="/home/appuser/", Env=["PATH=old","TZ=old","DROP=y"])
        new = dict(User="", WorkingDir="/app", Env=["PATH=new","TZ=new","MUSIC_DL_CONTAINER=1"])
        cfg = dict(User="appuser", WorkingDir="/home/appuser", Env=["PATH=old","TZ=","DROP=y","CUSTOM=1"])
        takeover.inherit_runtime(cfg, old, new)
        self.assertEqual((cfg["User"], cfg["WorkingDir"]), ("", "/app"))
        self.assertCountEqual(cfg["Env"], ["PATH=new","TZ=","MUSIC_DL_CONTAINER=1","CUSTOM=1"])
        cfg.update(User="1001", WorkingDir="/custom")
        takeover.inherit_runtime(cfg, old, new)
        self.assertEqual((cfg["User"], cfg["WorkingDir"]), ("1001","/custom"))

    def test_diagnostic(self):
        c = Mock()
        c.attrs = {"State":{"ExitCode":1, "Error":"token=private"}}
        c.logs.return_value = b"Web setup token: private\nsu-exec: setgroups(1000): Operation not permitted"
        result = takeover.diagnostic(c)
        self.assertIn("setgroups(1000)", result)
        self.assertNotIn("private", result)
        c.logs.assert_called_once_with(tail=50, timestamps=False)

    def test_volume_preview_and_bind_scope(self):
        self.c.attrs["HostConfig"]["Privileged"] = False
        self.c.image.attrs = {"Config":{"Volumes":{"/logo":{}}}}
        self.assertEqual(self.post("adopt").status_code,200)
        digest = "sha256:"+"2"*64
        self.engine.images.get.return_value = SimpleNamespace(id=digest,attrs={"Config":{"Volumes":{"/data":{}}}})
        with patch("app.remote_config_digest",return_value=digest), patch("app.cli") as pull:
            result=self.client.post("/projects/"+self.p+"/image-preview",headers=self.auth,
                data=dict(csrf=self.csrf,tag_container="2",same_tag="1",fetch_volumes="1")).get_json()
            pull.assert_called_once()
        self.assertEqual(result["services"][0]["volumes"]["pending"],["/data"])
        for bad in ('{"/logo":"/srv/config"}','{"/data":"/etc"}'):
            self.assertEqual(self.post("submit",plan=result["plan"],volume_paths=bad).status_code,400)
        with patch("update_center.threading.Thread") as worker, patch("takeover.update",return_value="已取消") as call, patch("delivery.send",return_value={}):
            worker.return_value.start.side_effect=lambda:worker.call_args.kwargs["target"]()
            response=self.post("submit",plan=result["plan"],volume_paths='{"/data":"/srv/data"}')
            self.assertEqual(response.status_code,202)
            self.assertEqual(call.call_args.args[4]["volume_paths"],{"/data":"/srv/data"})

    def test_confirmation(self):
        self.c.attrs["Config"]["User"] = "appuser"
        self.c.image.attrs = {"Config":{"User":"appuser"}}
        self.engine.images.get.return_value = SimpleNamespace(id="new",attrs={"Config":{"User":""}})
        self.assertEqual(self.post().status_code,200)
        with patch("app.remote_config_digest",return_value="sha256:"+"1"*64):
            res=self.client.post("/projects/"+self.p+"/image-preview",headers=self.auth,
                                 data=dict(csrf=self.csrf,tag_container="2",same_tag="1"))
        token=res.get_json()["plan"]
        self.assertEqual(self.post("submit",plan=token).status_code,403)
        with center.app.test_request_context():
            other = center.preview_serializer().loads(token)
            other["project"]="test-other"
            other["tags"]={"web":"2"}
            other["digests"]={"web":"new"}
            spec="services: {web: {image: example/other:1}}"
            other["base"]=center.sha256(spec.encode()).hexdigest()
            second=center.preview_serializer().dumps(other)
        with center.status_db() as db:
            db.execute("INSERT INTO managed VALUES(?,?,?)",("test-other",18469,spec))
        try:
            self.assertEqual(self.post("submit",plan=[token,second],privileged_id=self.c.id).status_code,403)
        finally:
            with center.status_db() as db:
                db.execute("DELETE FROM managed WHERE project='test-other'")
        self.assertEqual(self.post("submit",plan=token,privileged_id=self.c.id,confirm="x").status_code,409)
        with patch("update_center.threading.Thread") as worker, patch("takeover.update",return_value="已取消") as call, patch("delivery.send",return_value={}):
            worker.return_value.start.side_effect=lambda:worker.call_args.kwargs["target"]()
            review = self.post("submit",plan=token,privileged_id=self.c.id).get_json()["runtime_review"]
            call.assert_not_called()
            self.assertIn("root", review["warning"])
            self.assertEqual((review["before"], review["after"]), ("appuser", "root"))
            self.assertIn("备份", review["reminder"])
            self.assertEqual(self.post("submit",plan=token,privileged_id=self.c.id,
                                       runtime_confirm=self.c.name,runtime_stamp=review["stamp"]).status_code,202)
            self.assertEqual(call.call_args.args[-1][2], review["stamp"])
            self.assertEqual(call.call_args.args[-1][0], self.c.id)

    def test_failed_new_container_restores_original(self):
        self.assertEqual(self.post().status_code, 200)
        c = self.c
        c.reload, c.stop, c.start, c.rename = Mock(), Mock(), Mock(), Mock()
        c.stop.side_effect = lambda **kw: setattr(c, "status", "exited")
        c.start.side_effect = lambda: setattr(c, "status", "running")
        c.rename.side_effect = lambda name: setattr(c, "name", name)
        c.image.attrs = {"Config":{"Cmd":["run"]}}
        fresh = Mock()
        fresh.attrs = copy.deepcopy(c.attrs)
        fresh.attrs["Image"] = "new"
        fresh.start.side_effect = RuntimeError("unhealthy")
        self.engine.containers.get.side_effect = lambda cid: c if cid == c.id else fresh
        self.engine.api.create_container_from_config.return_value = {"Id":"replacement"}
        img = self.engine.images.get.return_value
        img.id = "new"
        img.attrs = {"Config":{"Cmd":["run"]}}
        with center.status_db() as db, patch("app.cli"), patch("app.check",return_value=("已是当前版本","new")), patch("app.record_snapshot"), patch("app.backup_root"):
            row = takeover.entry(db,self.p)
            plan = dict(base=takeover.hashlib.sha256(takeover.source(row).encode()).hexdigest(),
                        ids={"container":c.id}, inspect=takeover.fingerprint(c),
                        tags={"container":"2"}, digests={"container":"new"})
            ticket = (c.id, takeover.grant(db,c,self.p,"container"))
            result = takeover.update(center,db,self.engine,self.p,plan,ticket)
            self.assertIn("已自动恢复",result)
            fresh.start.assert_called_once()
            self.engine.api.remove_container.assert_called_once_with("replacement",force=True,v=False)
            c.start.assert_called_once()
            self.assertEqual((c.name,c.status),("test-nas","running"))
            self.assertEqual(takeover.entry(db,self.p)[0],c.id)
            cfg=self.engine.api.create_container_from_config.call_args.args[0]
            for field in ("Privileged", "Devices", "CapAdd"):
                self.assertEqual(cfg["HostConfig"][field], c.attrs["HostConfig"][field])

    def test_non_admin(self):
        with center.app.test_request_context(method="POST",data={"id":self.c.id,"confirm":self.c.name,"action":"grant"}):
            from flask import session
            from werkzeug.exceptions import Forbidden
            session["role"]="operator"
            with self.assertRaises(Forbidden):
                center.app.view_functions["privilege"]()

    def test_managed_no_schedule(self):
        spec = "services: {web: {image: example/nas:1, privileged: true}}"
        self.c.labels={"com.docker.compose.project":self.p,"com.docker.compose.service":"web"}
        with center.status_db() as db:
            db.execute("insert into managed values(?,?,?)",(self.p,18000,spec))
        self.assertEqual(self.post().status_code,200)
        with center.status_db() as db, patch("app.deploy") as deploy:
            self.assertFalse(takeover.entry(db,self.p))
            for action in ("scheduled","upgrade"):
                result=center.perform_stack_action(db,self.engine,self.p,action,plan={"base":center.sha256(spec.encode()).hexdigest(),"tags":{"web":"2"}})
                self.assertIn("特权",result)
            deploy.assert_not_called()
