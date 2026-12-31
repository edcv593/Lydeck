import io
import sqlite3
import tarfile
import unittest
from unittest.mock import Mock, patch

import yaml
import online_store as online
import store_plan as plan
import store_smart as smart
import store_routes as routes


class StoreSmart(unittest.TestCase):
    def test_paths(self):
        for path in ("/usr/share/kibana/data","/etc/linkding/data","/usr/app/data",
                     "/usr/src/app/config","/var/log/mysql","/var/cache/ntfy","/var/opt/bytebase"):
            self.assertTrue(plan.directory(plan.DEFAULTS,"app",path,"0").startswith("/srv/docker/app/"))
            self.assertFalse(plan.directory(plan.DEFAULTS,"app",path,"0",True))
        for path in ("/etc/passwd","/var/log/app.key","/var/log/.ssh","/dev/data","/root","/app/.env"):
            self.assertFalse(plan.directory(plan.DEFAULTS,"app",path,"0"))

    def test_shared_credentials(self):
        placeholder="$"+"{PASS:?required}"
        services={"db":{"image":"postgres","environment":{"POSTGRES_PASSWORD":placeholder}},
                  "web":{"image":"web","ports":["8080:80"],"depends_on":["db"],
                         "environment":{"DB_HOST":"$"+"{DB_HOST}","DB_PASSWORD":placeholder}}}
        self.assertTrue(smart.dependencies(services))
        meta,spec=online.normalize_stack("fnos","demo",{"services":services})
        smart.mark_secrets(meta,services)
        a={"install_nonce":"a"*32}
        b=a.copy()
        for fields in (a,b):
            smart.generate(meta,fields,"private","demo")
        self.assertEqual(a,b)
        doc=yaml.safe_load(online.configured_stack(meta,spec,a,8080,"127.0.0.1"))
        web=doc["services"]["web"]["environment"]
        self.assertEqual(web["DB_HOST"],"db")
        self.assertEqual(web["DB_PASSWORD"],doc["services"]["db"]["environment"]["POSTGRES_PASSWORD"])
        self.assertEqual(len(web["DB_PASSWORD"]),32)
        a["web_env_DB_PASSWORD"]="different"
        with self.assertRaises(ValueError):
            smart.generate(meta,a,"private","demo")

    def test_no_external_or_ambiguous_link(self):
        services={"db":{"image":"mysql"},"db2":{"image":"mysql"},
                  "web":{"depends_on":["db","db2"],"environment":{"DB_HOST":"$"+"{DB_HOST}"}}}
        self.assertFalse(smart.dependencies(services))
        meta={"env":{"API_KEY":""}}
        smart.mark_secrets(meta,{"web":{"environment":{"API_KEY":"$"+"{API_KEY}"}}})
        self.assertNotIn("generated_env",meta)

    def test_inline_config(self):
        doc={"configs":{"cfg":{"content":"setting: true"}},
             "services":{"web":{"image":"demo","ports":["8080:80"],
                                "configs":[{"source":"cfg","target":"/app/config.yml"}]}}}
        with patch.object(online,"_fetch_bytes",return_value=yaml.safe_dump(doc).encode()):
            meta,spec=online.fetch_template("casaos","Apps/Demo/docker-compose.yml")
        raw=online.configured_stack(meta,spec,{},8080,"127.0.0.1")
        self.assertEqual(yaml.safe_load(raw)["configs"],doc["configs"])
        doc["configs"]["cfg"]={"file":"/etc/passwd"}
        self.assertIsNone(smart.inline_configs(doc))

    def test_local_config(self):
        engine=Mock()
        box=engine.containers.create.return_value
        buf=io.BytesIO()
        data=b"port: 80"
        with tarfile.open(fileobj=buf,mode="w") as tar:
            info=tarfile.TarInfo("config.yml")
            info.size=len(data)
            tar.addfile(info,io.BytesIO(data))
        box.get_archive.return_value=([buf.getvalue()],{"size":len(data)})
        doc={"services":{"web":{"image":"demo","volumes":[{"target":"/app/config.yml",
              "read_only":True,"_image_default":True}]}}}
        self.assertTrue(smart.fill_configs(doc,engine))
        self.assertEqual(doc["configs"]["lydeck_default_0"]["content"],data.decode())
        box.remove.assert_called_once_with(v=True)
        box.start.assert_not_called()
        for path in ("/app/../config.yml","/etc/shadow","/app/.env"):
            self.assertFalse(smart.config_target(path))

    def test_service_paths(self):
        for path in ("/etc/ntfy","/etc/prometheus/","/configs/sandbox","/var/puter"):
            self.assertTrue(plan.directory(plan.DEFAULTS,"app",path,"0").startswith("/srv/docker/app/"))
            self.assertFalse(plan.directory(plan.DEFAULTS,"app",path,"0",True))
        for path in ("/etc/ssh","/etc/shadow","/etc","/var/run/docker.sock","/configs/../root"):
            self.assertFalse(plan.directory(plan.DEFAULTS,"app",path,"0"))
        self.assertFalse(smart.config_target("/app/secrets.yaml"))

    def test_write_plan_never_creates_volume(self):
        engine=Mock()
        def example(engine,image,target,owner):
            owner.extend([1000,1000])
            return "port=80"
        doc={"services":{"web":{"image":"app","volumes":[{"target":"/app/config.ini",
              "read_only":False,"_image_default":True}]}}}
        seeds={}
        with patch.object(smart,"image_default",side_effect=example):
            smart.fill_configs(doc,engine,seeds)
        engine.volumes.create.assert_not_called()
        self.assertEqual(seeds["lydeck_default_0"],(b"port=80",[1000,1000]))
        self.assertEqual(doc["services"]["web"]["volumes"][0]["volume"]["subpath"],"config")
        with patch("store_compose.helper_image",return_value="panel"):
            box=engine.containers.create.return_value
            box.get_archive.return_value=([],{"size":7})
            smart.initialize(engine,doc,seeds,"demo")
            box.start.assert_not_called()
            box.remove.assert_called_once_with(v=True)
            self.assertTrue(doc["volumes"]["lydeck_default_0"]["name"].startswith("lydeck-config-"))

    def test_copy_directory_ordinary_and_stack(self):
        for slug,path in plan.COPY_DIRS.items():
            key="1panel-"+slug
            self.assertEqual(plan.directory(plan.DEFAULTS,key,path,"0"),"@volume")
            self.assertFalse(plan.directory(plan.DEFAULTS,key,path,"0",True))
            self.assertNotEqual(plan.directory(plan.DEFAULTS,"custom-test",path,"0"),"@volume")
        doc={"services":{"web":{"image":"app","ports":["8080:80"],"volumes":["./defaults:/etc/nginx"]}}}
        for stack in [False,True]:
            meta,spec=online.normalize_stack("casaos","dify",doc,force_stack=stack)
            service=online.configured_stack if stack else online.configured_spec
            form={"web_mount_0" if stack else "mount_0":"@volume"}
            data=yaml.safe_load(service(meta,spec,form,8080,"127.0.0.1",app_key="casaos-dify"))
            mount=data["services"]["web"]["volumes"][0]
            self.assertEqual(mount["type"],"volume")
            self.assertIn(mount["source"],data["volumes"])
            with self.assertRaises(ValueError):
                service(meta,spec,form,8080,"127.0.0.1",app_key="casaos-other")

    def test_mirror(self):
        ref="docker.io/linuxserver/emby:latest"
        alt="lscr.io/linuxserver/emby:latest"
        doc={"services":{"web":{"image":ref}}}
        known={ref:{"amd64"},alt:{"arm64"}}
        self.assertFalse(plan.adapt(doc,known,"arm64"))
        self.assertTrue(plan.adapt(doc,known,"arm64",allow_mirror=True))
        self.assertEqual(doc["services"]["web"]["image"],alt)

    def test_trends(self):
        c=sqlite3.connect(":memory:")
        row=dict(identity="demo",batch=1,grade="可自动安装",environment="ok")
        with patch.object(routes,"snapshot",return_value=[row]):
            routes.record_grades(None,c,1)
            row.update(batch=2,grade="高级安装")
            routes.record_grades(None,c,2)
            routes.trends(c,[row])
            self.assertEqual(row["trend"],"lost")
            row.update(batch=3,grade="可直接部署")
            routes.record_grades(None,c,3)
            routes.trends(c,[row])
            self.assertEqual(row["trend"],"gained")

    def test_risky_stays_advanced(self):
        svc={"privileged":True,"network_mode":"host","cap_add":["NET_ADMIN"],"devices":[]}
        self.assertTrue(smart.portable({"web":svc}))
        self.assertEqual(len(online.deployment_review({"services":{"web":svc}})[0]),3)
