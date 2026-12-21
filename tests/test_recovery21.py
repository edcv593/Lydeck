import json
import re
import tarfile
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from tests.test_web import center
from project_backups import checksum, validated_snapshot


class Recovery(TestCase):
    def setUp(self):
        center.worker_started=True
        self.name="review21-"+self._testMethodName.replace("_","-")
        self.key="a"*32
        self.root=center.backup_root(self.name)
        self.folder=self.root/self.key
        self.folder.mkdir()
        self.file=self.folder/"mount-0.tar.gz"
        with tarfile.open(self.file,"w:gz") as tar:
            tar.addfile(tarfile.TarInfo("data"))
        self.mounts=[dict(type="volume",source="app_data")]
        self.meta=dict(project=self.name,database=None,mounts=[
            dict(self.mounts[0],file=self.file.name,sha256=checksum(self.file))])
        self.save()
        with center.status_db() as db:
            db.execute("INSERT INTO managed VALUES(?,?,?)",(self.name,18101,"services: {web: {image: demo}}"))
            db.execute("INSERT INTO backups VALUES(?,?,?,?)",(self.name,self.key,int(time.time()),"手动"))
        self.web=center.app.test_client()
        self.auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.web.get("/update-center/history",headers=self.auth)
        with self.web.session_transaction() as s:
            self.form=dict(csrf=s["csrf"],project=self.name,snapshot=self.key,confirm="yes")
        self.container=SimpleNamespace(id="123",status="running",name="demo-web")
        for target, value in [("docker.from_env",None),("backup_targets",({"web":self.container},None,self.mounts)),
                              ("quiesce",None),("record_snapshot",self.key),("apply_snapshot",None)]:
            mock=patch("app."+target)
            self.addCleanup(mock.stop)
            obj=mock.start()
            if value is not None:
                obj.return_value=value
            setattr(self,target.split(".")[-1],obj)

    def save(self):
        (self.folder/"manifest.json").write_text(json.dumps(self.meta),encoding="utf8")

    def post(self,action):
        return self.web.post("/backups/"+action,headers=self.auth,data=self.form)

    def preview(self):
        page=self.post("preview")
        self.assertEqual(page.status_code,200)
        self.assertIn("app_data",page.text)
        self.assertIn("demo-web",page.text)
        self.form["preview"]=re.search('name="preview" value="([^"]+)"',page.text)[1]
        self.quiesce.assert_not_called()

    def test_single_use(self):
        self.assertEqual(self.post("restore").status_code,409)
        self.preview()
        self.assertEqual(self.post("restore").status_code,302)
        self.assertEqual(self.post("restore").status_code,409)
        self.quiesce.assert_called_once()
        self.apply_snapshot.assert_called_once()

    def test_changed_target(self):
        self.preview()
        self.container.id="another"
        self.assertEqual(self.post("restore").status_code,409)
        self.container.id="123"
        self.file.write_bytes(b"broken")
        self.assertEqual(self.post("restore").status_code,409)
        self.quiesce.assert_not_called()
        self.apply_snapshot.assert_not_called()

    def test_truncated(self):
        self.file.write_bytes(self.file.read_bytes()[:-5])
        self.meta["mounts"][0]["sha256"]=checksum(self.file)
        self.save()
        result=self.post("preview")
        self.assertEqual(result.status_code,409)
        self.assertNotIn('name="preview"',result.text)
        self.quiesce.assert_not_called()

    def test_scope(self):
        with self.assertRaisesRegex(ValueError,"数据库"):
            validated_snapshot(self.root,self.key,self.mounts,SimpleNamespace(name="db"),"demo")
        self.meta["project"]="unrelated"
        self.save()
        self.assertEqual(self.post("preview").status_code,409)
        self.meta["project"]=self.name
        self.meta["mounts"][0]["file"]="database.sql"
        self.save()
        self.assertEqual(self.post("preview").status_code,409)
        self.quiesce.assert_not_called()
