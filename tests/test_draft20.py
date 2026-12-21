from unittest import TestCase
from unittest.mock import patch
from hashlib import sha256
from tests.test_web import center

live = """services:
  web:
    image: demo:1
    ports: ["9010:80"]
    volumes: ["/private/location:/data"]
    networks: [front]
    command: ["start", "secret-arg"]
    environment: {TOKEN: secret-token}
networks: {front: {}}
"""
draft = live.replace("demo:1","demo:2").replace("9010","9011").replace("/data","/config:ro").replace("front","back").replace("secret-","new-")


def digest(text):
    return sha256(text.encode()).hexdigest()


class DraftProtection(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        self.name = "review20-"+self._testMethodName.replace("_","-")
        self.path = "/workbench/project/"+self.name
        with center.status_db() as db:
            db.execute("INSERT INTO managed VALUES(?,?,?)",(self.name,19113,live))
        docker = patch("app.docker.from_env")
        docker.start().return_value.containers.list.return_value = []
        self.addCleanup(docker.stop)
        self.client.get(self.path,headers=self.auth)
        with self.client.session_transaction() as s:
            self.fields = dict(csrf=s["csrf"],revision="0",compose=draft,base=digest(live))

    def post(self,suffix=""):
        return self.client.post(self.path+suffix,headers=self.auth,data=self.fields)

    def upgrade(self,*args,**kwargs):
        with center.status_db() as db:
            db.execute("UPDATE managed SET spec=? WHERE project=?",(live.replace("demo:1","demo:3"),self.name))

    def test_conflicts(self):
        with patch("app.cli"), patch("app.make_backup") as backup:
            self.assertEqual(self.post().status_code,302)
            self.assertEqual(self.post().status_code,409)
            self.fields["revision"]="1"
            self.upgrade()
            self.assertEqual(self.post().status_code,409)
            self.fields["base"]=digest(live.replace("demo:1","demo:3"))
            self.assertEqual(self.post("/compose/apply").status_code,409)
            self.assertEqual(self.post().status_code,409)
            self.fields["reviewed"]="1"
            self.assertEqual(self.post().status_code,302)
            backup.assert_not_called()

    def test_race(self):
        with patch("app.cli",side_effect=self.upgrade):
            response=self.post()
            self.assertEqual(response.status_code,409)
            self.assertIn("demo:2",response.text)
            with center.status_db() as db:
                self.assertIsNone(db.execute("SELECT revision FROM compose_drafts WHERE project=?",(self.name,)).fetchone())

    def test_summary(self):
        with patch("app.cli"):
            self.assertEqual(self.post().status_code,302)
        page=self.client.get(self.path,headers=self.auth).text
        preview=page.split('id="draft-diff">')[1].split("</section>")[0]
        for value in ("secret-token","new-token","secret-arg","new-arg","/private/location"):
            self.assertNotIn(value,preview)
        for value in ("demo:1","demo:2","9011:80","/config","只读","front","back","环境变量"):
            self.assertIn(value,preview)
