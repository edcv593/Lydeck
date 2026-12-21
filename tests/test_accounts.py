import tempfile
from pathlib import Path
from unittest import TestCase
from flask import Flask
import accounts


class Accounts(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.app=self.build()
        self.web=self.app.test_client()

    def build(self):
        app=Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        accounts.register(app,self.root,"test-only","fixture")
        app.add_url_rule("/", "home", lambda: "ok")
        return app

    def csrf(self,client):
        with client.session_transaction() as s:
            return s["csrf"]

    def login(self,client,password="test-only",remember="",target=""):
        client.get("/login")
        return client.post("/login"+target,data=dict(username="admin",password=password,
                           remember=remember,csrf=self.csrf(client)))

    def test_entry_and_csrf(self):
        r=self.web.get("/",headers={"Accept":"text/html"})
        self.assertEqual(r.status_code,302)
        self.assertIn("/login",r.location)
        for response in (r,self.web.get("/"),self.login(self.web,"incorrect")):
            self.assertNotIn("WWW-Authenticate",response.headers)
        self.assertEqual(self.web.post("/login").status_code,403)
        signed_in=self.login(self.web,target="?next=//other.example")
        self.assertEqual(signed_in.location,"/")
        self.assertNotIn("Expires=",signed_in.headers["Set-Cookie"])
        self.assertEqual(self.web.post("/logout").status_code,403)
        self.assertNotIn("Expires=",self.web.get("/account").headers.get("Set-Cookie",""))
        self.assertEqual(self.web.get("/account").status_code,200)

    def test_remember_restart_and_revocation(self):
        r=self.login(self.web,remember="1")
        self.assertIn("Expires=",r.headers["Set-Cookie"])
        cookie=self.web.get_cookie("dm_session").value
        other=self.build().test_client()
        other.set_cookie("dm_session",cookie)
        self.assertEqual(other.get("/").status_code,200)
        self.web.post("/logout",data={"csrf":self.csrf(self.web)})
        self.assertEqual(other.get("/").status_code,401)
        self.assertEqual(self.web.get("/",auth=("admin","test-only"),headers={"Sec-Fetch-Mode":"navigate"}).status_code,401)

    def test_change_revokes_all(self):
        other=self.app.test_client()
        self.login(other)
        self.login(self.web)
        fields=dict(current="wrong",new="sample-only-new",confirm="sample-only-new",csrf=self.csrf(self.web))
        self.assertEqual(self.web.post("/account",data=fields).status_code,401)
        fields["current"]="test-only"
        self.assertEqual(self.web.post("/account",data=fields).status_code,303)
        self.assertEqual(other.get("/").status_code,401)
        self.assertEqual(self.web.get("/",auth=("admin","test-only")).status_code,401)
        self.assertEqual(self.login(self.web,fields["new"]).status_code,303)
        self.assertNotIn(fields["new"].encode(),(self.root/"account.sqlite").read_bytes())

    def test_throttle(self):
        for _ in range(8):
            self.assertEqual(self.login(self.web,"bad").status_code,401)
        self.assertEqual(self.login(self.web,"bad").status_code,429)

