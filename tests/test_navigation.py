from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from tests.test_web import center


class Navigation(TestCase):
    def setUp(self):
        center.worker_started=True
        self.web=center.app.test_client()
        self.auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        mock=patch("app.docker.from_env")
        self.addCleanup(mock.stop)
        self.engine=mock.start().return_value
        self.name="navigation-fixture"
        self.engine.containers.list.return_value=[SimpleNamespace(
            name=self.name, id="a"*64, labels={}, status="running",
            attrs={"NetworkSettings":{"Ports":{}},"Config":{"Image":"test:v1"}})]

    def tearDown(self):
        with center.status_db() as db:
            db.execute("DELETE FROM favorites WHERE project=?",(self.name,))
            db.execute("DELETE FROM links WHERE name=?",(self.name,))

    def test_favorite_and_entry(self):
        with center.status_db() as db:
            db.execute("INSERT INTO links VALUES(?,?,?)",(self.name,"http://localhost:8700","https://demo.example.org"))
        self.web.get("/",headers=self.auth)
        with self.web.session_transaction() as session:
            fields=dict(csrf=session["csrf"],project=self.name,category="工具")
        def save(**kw):
            return self.web.post("/favorites",headers=self.auth,data={**fields,**kw})
        self.assertEqual(save(csrf="bad").status_code,403)
        self.assertEqual(save(category="a"*25).status_code,400)
        self.assertEqual(save().status_code,302)
        for host,link in (("localhost","http://localhost:8700"),("remote.example.org","https://demo.example.org")):
            page=self.web.get("/",base_url="https://"+host,headers=self.auth).text
            self.assertIn('data-group="工具"',page)
            self.assertIn('class="btn project-open" href="'+link+'"',page)
            self.assertIn('data-lan="http://localhost:8700"',page)
            self.assertIn('data-wan="https://demo.example.org"',page)
        self.assertEqual(save(action="remove").status_code,302)
        self.assertNotIn('data-group="工具"',self.web.get("/",headers=self.auth).text)

    def test_event_identity(self):
        self.engine.api.info.return_value={}
        self.engine.events.return_value.__iter__.return_value=iter([dict(time=1800000000,Action="oom",
            Actor=dict(ID="e"*64,Attributes=dict(name=self.name)))])
        result=self.web.get("/docker/dashboard",headers=self.auth)
        self.assertIn("/docker/containers?event="+"e"*64,result.text)
        self.assertIn('data-issue="1"',result.text)


