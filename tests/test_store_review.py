from unittest import TestCase
from unittest.mock import patch
from io import BytesIO
import json
import yaml
from tests.test_web import center
from online_store import normalize_stack


recipe = """services:
  web:
    image: example/web:2
    ports: ["8200:80"]
    depends_on:
      db:
        condition: service_healthy
    environment:
      DATABASE_SECRET: "${DB_PASSWORD:?required}"
  db:
    image: example/db:1
    healthcheck:
      test: ["CMD", "check"]
    volumes: ["state:/data"]
volumes:
  state: {}
"""


class Review(TestCase):
    def test_graph(self):
        for value,msg in [({"depends_on":["web"]},"循环"),({"depends_on":["unknown"]},"缺少依赖"),
                          ({"healthcheck":{"disable":True}},"已禁用"),
                          ({"volumes":["state:/data","./demo:/data/"]},"重复挂载")]:
            spec=yaml.safe_load(recipe)
            spec["services"]["db"].update(value)
            with self.assertRaisesRegex(ValueError,msg):
                normalize_stack("casaos","demo",spec)

    def test_alias(self):
        entries=[("fnos-actual-budget",dict(categories=["tools"]))]
        listings=[("casaos","ActualServer",["one"],{}),("casaos","Plexamp",["two"],{}),
                  ("1panel","plex",["three"],{})]
        apps,remote,_=center.browse_catalog(entries,listings,{"fnos-actual-budget":""},None)
        self.assertEqual(len(apps),1)
        self.assertEqual([row[1] for row in remote],["Plexamp","plex"])

    def test_recheck(self):
        center.worker_started=True
        client=center.app.test_client()
        auth={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5","X-Requested-With":"XMLHttpRequest"}
        key="casaos-roundeleven"
        path="Apps/RoundEleven/docker-compose.yml"
        with center.status_db() as db:
            db.execute("INSERT INTO store_index VALUES(?,?,?)",("casaos","RoundEleven",json.dumps([path])))
        self.addCleanup(self.clean,key,path)
        with patch("app.docker.from_env") as engine,patch("app.deploy") as deploy:
            engine.return_value.containers.list.return_value=[]
            client.get("/",headers=auth)
            with client.session_transaction() as s:
                csrf=s["csrf"]
            def check(body):
                with patch("online_store.urlopen",return_value=BytesIO(body.encode())):
                    return client.post("/store/import",headers=auth,data=dict(source="casaos",path=path,csrf=csrf),follow_redirects=True)
            self.assertIn("重新检查",check(recipe.replace("db:\n        condition","missing:\n        condition")).text)
            page=check(recipe)
            self.assertIn("健康检查通过",page.text)
            self.assertIn("DATABASE_SECRET · 必填",page.text)
            with center.status_db() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM store_compatibility WHERE path=?",(path,)).fetchone())
            fields=dict(csrf=csrf,auto_ports="1")
            def install():
                return client.post("/install/"+key,headers=auth,data=fields)
            self.assertEqual(install().status_code,400)
            deploy.assert_not_called()
            fields["web_env_DATABASE_SECRET"]="fixture"
            deploy.side_effect=RuntimeError("unhealthy secret-content")
            response=install()
            self.assertIn("健康检查失败",response.json["message"])
            self.assertNotIn("secret-content",response.text)
            deploy.side_effect=None
            self.assertEqual(install().status_code,302)
            services=yaml.safe_load(deploy.call_args.args[2])["services"]
            self.assertEqual(services["web"]["depends_on"]["db"]["condition"],"service_healthy")
            self.assertEqual(services["db"]["volumes"],["state:/data"])

    def clean(self,key,path):
        with center.status_db() as db:
            db.execute("DELETE FROM store_index WHERE name='RoundEleven'")
            db.execute("DELETE FROM online_templates WHERE key=?",(key,))
            db.execute("DELETE FROM store_compatibility WHERE path=?",(path,))
            db.execute("DELETE FROM managed WHERE project=?",("center-"+key,))

    def test_preflight_diagnostics(self):
        spec = yaml.safe_load(recipe)
        spec["services"]["web"].update(privileged=True, ports=["53:53/udp"])
        spec["services"]["db"].update(env_file="secret.env", environment=[{"password":"secret-value"}])
        with self.assertRaises(ValueError) as error:
            normalize_stack("casaos","demo",spec)
        detail = str(error.exception)
        for key in ("services.web.privileged","services.db.env_file","services.db.environment",
                    "services.web.ports[0]", "TCP", "无需特权"):
            self.assertIn(key, detail)
        self.assertNotIn("secret", detail)

    def test_single_advanced(self):
        from online_store import configured_stack
        service = dict(image="demo:1", ports=["8080:80", "8081:81"],
                       volumes=["state:/data"], healthcheck={"test":["CMD","check"]})
        meta, template = normalize_stack("casaos","demo",dict(services={"ui":service},volumes={"state":{}}))
        result = yaml.safe_load(configured_stack(meta,template,{"port_1":"18081"},18080,"127.0.0.1"))
        ui = result["services"]["ui"]
        self.assertEqual(ui["ports"], ["127.0.0.1:18080:80","127.0.0.1:18081:81"])
        self.assertEqual(ui["volumes"],service["volumes"])
        self.assertEqual(ui["healthcheck"],service["healthcheck"])

    def test_bad_shapes(self):
        for key,value in [("ports","8080:80"),("volumes",42),("healthcheck",True),("ports",["80:${TARGET}"]),("ports",["80:${TARGET}/tcp"])]:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError,"services.web."+key):
                normalize_stack("1panel","demo",{"services":{"web":{"image":"demo",key:value}}})
