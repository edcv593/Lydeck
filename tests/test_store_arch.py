import sqlite3
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock,patch

import store_arch as a
import store_environment as env


class ArchitectureTest(TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(a.DDL+"CREATE TABLE store_environment(source TEXT,path TEXT);")
        self.m=SimpleNamespace(status_db=lambda:self.conn)
        self.engine=Mock()
        self.now=int(time.time())
        self.engine.api.inspect_distribution.return_value={"Platforms":[{"os":"linux","architecture":"arm64"}]}

    def queue(self,path,*refs):
        doc={"services":{str(i):{"image":r} for i,r in enumerate(refs)}}
        self.conn.execute("INSERT INTO store_environment VALUES('test',?)",(path,))
        a.enqueue(self.conn,"test",path,doc,{"arch":"arm64"},self.now)

    def test_canonical_and_expiry(self):
        self.queue("a","nginx","docker.io/library/nginx:latest","localhost:5000/team/demo:1","ghcr.io/a/b:v1")
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),2)
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),0)
        self.assertEqual(a.stats(self.conn,self.now)["verified"],2)
        self.assertEqual(a.stats(self.conn,self.now+90000)["verified"],0)
        self.assertIsNone(a.reference("10.0.0.1/team/image:1"))
        self.assertIsNone(a.reference("docker.io/team/${APP}"))
        self.assertEqual(a.reference("library/nginx"),"docker.io/library/nginx:latest")

    def test_cooldown_isolated(self):
        self.queue("a","nginx","alpine","ghcr.io/team/demo:1")
        exc=Exception("toomanyrequests")
        exc.response=SimpleNamespace(headers={"Retry-After":"7200"})
        self.engine.api.inspect_distribution.side_effect=[exc,self.engine.api.inspect_distribution.return_value]
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),2)
        stats=a.stats(self.conn,self.now)
        self.assertGreaterEqual(stats["cooling"]["docker.io"],self.now+7200)
        self.assertEqual(stats["verified"],1)
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),0)

    def test_compatible_candidate_and_direct_gate(self):
        self.queue("a","example/tool:old")
        self.engine.api.inspect_distribution.side_effect=[
            {"Platforms":[{"os":"linux","architecture":"amd64"}]},
            {"Platforms":[{"os":"linux","architecture":"arm64"}]}]
        for _ in range(2):
            a.batch(self.m,self.engine,lambda _:None)
        row=dict(identity="app",environment="deferred",inspection="linux/arm64 · 本地无匹配镜像，远程架构待安装前确认",status="ok")
        a.annotate(row,("test","a"),a.snapshot(self.conn,self.now))
        self.assertEqual(row["environment"],"error")
        self.assertFalse(row["direct"])
        self.assertIn("tool:latest",str(row["recommendations"]))
        self.queue("b","example/tool:latest")
        row.update(environment="deferred",inspection="linux/arm64 · 本地无匹配镜像，远程架构待安装前确认")
        a.annotate(row,("test","b"),a.snapshot(self.conn,self.now))
        self.assertTrue(row["direct"])

    def test_batch_budget(self):
        self.queue("a",*["team/item:"+str(i) for i in range(10)])
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),8)
        self.assertEqual(self.engine.api.inspect_distribution.call_count,8)

    def test_port_preservation(self):
        service={"ports":["127.0.0.1:18080:9000","127.0.0.1:18080:9000/udp",{"published":"8000","target":80,"host_ip":"127.0.0.1"},"9001:90"]}
        doc={"services":{"php":service,"host":{"network_mode":"host","ports":["8000:80"]}}}
        with patch("ports.pick_random_ports",side_effect=[[20001],[20002]]):
            self.assertEqual(len(env.plan_ports(doc,{8000,18080})),2)
        self.assertEqual(service["ports"][:2],["127.0.0.1:20001:9000","127.0.0.1:20001:9000/udp"])
        self.assertEqual(service["ports"][2],{"published":"20002","target":80,"host_ip":"127.0.0.1"})
        self.assertEqual(service["ports"][3],"9001:90")
        self.assertEqual(doc["services"]["host"]["ports"],["8000:80"])
        with self.assertRaises(ValueError):
            env.verify_advanced(self.engine,doc,{20001})

    def test_grades(self):
        import store_plan as plan
        row=dict(status="ok",environment="warn",inspection="默认端口占用 8080",architecture="verified",direct=False)
        fields=plan.inputs("app",[{"mounts":[{"target":"/config"}]}])
        plan.grade(row,fields)
        self.assertFalse(row["direct"])
        self.assertEqual(row["grade"],"可自动安装")
        for item in ({"required_env":["PASSWORD"]},{"mounts":[{"target":"/config","read_only":True}]},{"mounts":[{"target":"/dev"}]}):
            plan.grade(row,plan.inputs("app",[item]))
            self.assertFalse(row["direct"])
        row.update(architecture="pending")
        plan.grade(row,fields)
        self.assertEqual(row["grade"],"规划通过待验架构")

    def test_adapt_only_confirmed(self):
        import store_plan as plan
        svc={"image":"ollama/ollama:old","runtime":"nvidia","deploy":{"resources":{"reservations":{"devices":[{"driver":"nvidia","capabilities":["gpu"]}]}}}}
        doc={"services":{"app":svc}}
        known={"docker.io/ollama/ollama:old":{"amd64"}}
        self.assertFalse(plan.adapt(doc,known,"arm64",True))
        known["docker.io/ollama/ollama:latest"]={"arm64"}
        self.assertEqual(len(plan.adapt(doc,known,"arm64",True)),2)
        self.assertEqual(svc,{"image":"docker.io/ollama/ollama:latest"})
        for attributes in ({"platform":"linux/amd64"},{"build":"."},{"image":"ollama/ollama:old@sha256:"+"a"*64}):
            svc.update(image="ollama/ollama:old")
            svc.pop("platform",None)
            svc.pop("build",None)
            svc.update(attributes)
            self.assertFalse(plan.adapt(doc,known,"arm64",True))

    def test_fair_queue_and_stats(self):
        self.queue("a",*["team/item:"+str(i) for i in range(14)],"ghcr.io/org/demo:v1")
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),9)
        self.assertIn("ghcr.io",self.engine.api.inspect_distribution.call_args_list[1].args[0])
        stats=a.stats(self.conn,self.now)
        self.assertEqual((stats["pending"],stats["percent"]),(6,60))

    def test_internal_conflicts(self):
        doc={"services":{"a":{"ports":["8000:80"]},"b":{"ports":["8000:90/udp","8000:90"]}}}
        with patch("ports.pick_random_ports",return_value=[21111]):
            self.assertEqual(len(env.plan_ports(doc,set())),1)
        self.assertEqual(doc["services"]["b"]["ports"],["21111:90/udp","21111:90"])

    def test_directory_safety(self):
        import store_plan as plan
        for path in ("/var/lib/mysql","/books","/root/.ollama","/home/node/.n8n","/var/www/html"):
            self.assertTrue(plan.auto_directory(path))
        for path in ("/dev/data","/var/run/docker.sock","/etc","/../config","./data"):
            self.assertFalse(plan.auto_directory(path))

    def test_advanced_parameters(self):
        import store_plan as plan
        service={"environment":{"TZ":"${TZ}","TOKEN":"${TOKEN}","APP_NAME":"mine"},
                 "volumes":["${CONFIG_DIR}:/config","/custom:/data","${LOG_DIR}:/logs:ro"]}
        doc={"services":{"demo":service}}
        self.assertEqual(len(plan.advanced_defaults(doc,"demo")),2)
        self.assertEqual(service["environment"],{"TZ":"UTC","TOKEN":"${TOKEN}","APP_NAME":"mine"})
        self.assertEqual(service["volumes"],["/srv/docker/demo/config_dir:/config","/custom:/data","${LOG_DIR}:/logs:ro"])
        self.assertFalse(plan.advanced_defaults(doc,"demo"))

    def test_recovery_pacing(self):
        self.queue("a","ghcr.io/demo/a","ghcr.io/demo/b","lscr.io/demo/b")
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),2)
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),0)
        self.conn.execute("UPDATE store_arch_pace SET next_at=0")
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),1)

    def test_metadata_and_diagnostics(self):
        self.queue("a","demo/a")
        self.engine.api.inspect_distribution.return_value={}
        with patch("store_arch.subprocess.run",return_value=SimpleNamespace(returncode=0,stdout=b'{"os":"linux","architecture":"arm64"}')) as run:
            a.batch(self.m,self.engine,lambda _:None)
            self.assertIn("imagetools",run.call_args.args[0])
        self.assertEqual(a.stats(self.conn,self.now)["verified"],1)
        for code,reason,label in [(401,"","unauthorized"),(403,"","forbidden"),(404,"","not_found"),(500,"429 too many requests","limited"),(0,"x509","tls"),(0,"no such host","dns")]:
            self.assertEqual(a.classify(code,reason),label)

    def test_cross_registry_candidate(self):
        self.queue("a","ccrisan/motioneye:master-amd64")
        self.engine.api.inspect_distribution.side_effect=[{"Platforms":[{"os":"linux","architecture":"amd64"}]}]+[self.engine.api.inspect_distribution.return_value]*2
        for _ in range(2):
            a.batch(self.m,self.engine,lambda _:None)
        row=dict(identity="motioneye",environment="deferred",inspection="linux/arm64",status="ok")
        a.annotate(row,("test","a"),a.snapshot(self.conn,self.now))
        self.assertIn("ghcr.io/motioneye-project",str(row["recommendations"]))
        self.assertFalse(row["direct"])

    def test_hardware_fit(self):
        import store_routes
        cpu=dict(route="cpu",source="a",path="1",environment="ok",inspection="",status="ok")
        gpu=dict(cpu,route="gpu",path="2",inspection="未检测到 NVIDIA 运行时")
        records=({"cpu":[("c","arm64")],"gpu":[("g","arm64")]},{"g":{"arm64"},"c":{"arm64"}},{})
        self.assertIs(store_routes.choose([gpu,cpu],records,{}),cpu)
        gpu.update(inspection="")
        self.assertIs(store_routes.choose([gpu,cpu],records,{}),gpu)

    def test_local_first_and_ttl(self):
        import docker
        self.engine.images.get.return_value.attrs={"Os":"linux","Architecture":"arm64"}
        self.assertEqual(a.on_demand(self.conn,self.engine,"demo:v1.2.3","arm64")["status"],"ok")
        self.engine.api.inspect_distribution.assert_not_called()
        self.engine.images.get.side_effect=docker.errors.ImageNotFound("not here")
        for n in (0,1,86401):
            self.assertEqual(a.on_demand(self.conn,self.engine,"demo:v1.2.3","arm64",self.now+n)["status"],"ok")
        self.assertEqual(self.engine.api.inspect_distribution.call_count,1)
        self.assertEqual(a.ttl("demo:latest"),86400)
        self.assertEqual(a.ttl("demo:v1.2.3"),30*86400)
        self.assertEqual(a.ttl("demo@sha256:"+"d"*64),365*86400)
        self.assertEqual(a.on_demand(self.conn,self.engine,"demo:v1.2.3","amd64")["status"],"error")

    def test_no_background_by_default(self):
        self.queue("a","demo/a")
        self.m.load_store_sync_state=lambda:{"enabled":True}
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),0)
        self.engine.api.inspect_distribution.assert_not_called()
        self.m.load_store_sync_state=lambda:{"deep_scan":True}
        self.assertEqual(a.batch(self.m,self.engine,lambda _:None),1)

    def test_no_registry_on_cooldown(self):
        import docker
        self.engine.images.get.side_effect=docker.errors.ImageNotFound("missing")
        self.conn.execute("INSERT INTO store_arch_limits VALUES(?,?,?)",("docker.io",self.now+300,1))
        self.assertEqual(a.on_demand(self.conn,self.engine,"demo:latest","arm64")["status"],"error")
        self.engine.api.inspect_distribution.assert_not_called()

    def test_planning_paths(self):
        import store_plan as plan
        cfg=plan.settings({"root":"/mnt/应用","downloads":"/mnt/downloads"})
        self.assertEqual(plan.directory(cfg,"foo","/config","svc_0"),"/mnt/应用/foo/svc_0-config")
        self.assertEqual(plan.directory(cfg,"foo","/downloads","1"),"/mnt/downloads")
        self.assertEqual(plan.directory(cfg,"foo","/etc/localtime","2",True),"/etc/localtime")
        for target in ("/etc/localtime","/etc/passwd","/run/docker.sock","/root","/dev/data"):
            self.assertFalse(plan.directory(cfg,"foo",target,"0"))
        for invalid in ("/","/etc","/var/lib/docker","/srv/../root","/tmp/$HOME","relative"):
            with self.assertRaises(ValueError):
                plan.settings({"root":invalid})

    def test_deployment_levels(self):
        import store_plan as plan
        base=dict(architecture="pending",environment="deferred",status="ok",inspection="远程架构待安装前确认")
        for extra,level in [({},"规划通过待验架构"),({"architecture":"verified","environment":"ok"},"可直接部署"),
                            ({"status":"native"},"高级安装"),({"environment":"unknown"},"需填写参数"),
                            ({"environment":"error"},"当前不兼容")]:
            row={**base,**extra}
            plan.grade(row,(False,False,False))
            self.assertEqual(row["grade"],level)
            self.assertNotEqual(row["direct"] and row["automatic"],True)

    def test_mount_inference_and_resources(self):
        import store_plan as plan
        cfg=plan.settings({"music":"/mnt/music","movies":"/mnt/films","models":"/mnt/ai","fonts":"/mnt/fonts"})
        for target in ["/2fauth","/clumoove","/app/packages/twenty-server/.local-storage","/root/.config","/var/lib/example"]:
            self.assertTrue(plan.directory(cfg,"demo",target,"0"))
        for target in ["/run/docker.sock","/proc/data","/root/.ssh/config","/dev/dri","/home/foo/.aws/config","/srv","/db-secret","/data/file"]:
            self.assertEqual(plan.mount_kind(target),"manual")
        for target in ["/etc/my.cnf","/usr/local/etc/php/conf.d/uploads.ini","/app/.env","/app/setup.sh"]:
            self.assertEqual(plan.mount_kind(target),"file")
            self.assertFalse(plan.directory(cfg,"test",target,"0"))
        self.assertEqual(plan.directory(cfg,"demo","/music","0",True),"/mnt/music")
        self.assertEqual(plan.directory(cfg,"demo","/usr/share/fonts","0",True),"/mnt/fonts")
        self.assertEqual(plan.directory(cfg,"demo","/root/.cache/huggingface","0"),"/mnt/ai/huggingface")
        self.assertEqual(plan.inputs("demo",[{"mounts":[{"target":"/music","read_only":True}]}],cfg),(False,False,True))

    def test_existing_file_only(self):
        import online_store,store_compose,yaml
        meta={"target":80,"env":{},"mounts":[{"target":"/etc/my.cnf","read_only":True}]}
        raw=online_store.configured_spec(meta,{"image":"db"},{"mount_0":"/mnt/mysql.cnf"},9000,"127.0.0.1")
        mount=yaml.safe_load(raw)["services"]["web"]["volumes"][0]
        self.assertTrue(mount["read_only"])
        self.assertFalse(mount["bind"]["create_host_path"])
        self.engine.containers.get.return_value.attrs={"Image":"panel"}
        with patch("socket.gethostname",return_value="a"*12),patch("pathlib.Path.read_text",return_value=""):
            self.engine.containers.run.return_value=b"0"
            with self.assertRaises(ValueError):
                store_compose.inspect_bind(self.engine,"/mnt/mysql.cnf",True,"/etc/my.cnf")
            self.engine.containers.run.return_value=b"1"
            self.assertEqual(store_compose.inspect_bind(self.engine,"/mnt/mysql.cnf",True,"/etc/my.cnf")["status"],"ok")

    def test_advanced_volume_defaults(self):
        import store_plan as plan
        cfg=plan.settings({"tv":"/mnt/series"})
        svc={"volumes":["${TV_DIR}:/tv:ro","/home/me:/data",{"type":"bind","source":"${TV_PATH}","target":"/tv","read_only":True}]}
        self.assertEqual(len(plan.advanced_defaults({"services":{"app":svc}},"demo",cfg)),2)
        self.assertEqual(svc["volumes"][:2],["/mnt/series:/tv:ro","/home/me:/data"])
        self.assertTrue(svc["volumes"][2]["read_only"])

    def test_auto_normalization(self):
        import online_store
        svc={"image":"nginx:${TAG-1.27}","ports":[{"target":80,"published":"${HOST_PORT}"}]}
        doc={"services":{"demo":svc}}
        self.assertEqual(len(online_store.portable_defaults(doc)),2)
        self.assertEqual(svc["image"],"nginx:1.27")
        self.assertEqual(svc["ports"][0]["published"],"80")
        svc["privileged"]=True
        self.assertTrue(online_store.deployment_review(doc)[0])

    def test_expiry_does_not_unlock_incompatible_image(self):
        import store_plan
        self.queue("app","example/web")
        self.conn.execute("UPDATE store_arch_queue SET result='verified',checked=5,due=10,platforms='amd64'")
        for clear in (False,True):
            if clear:
                a.clear_expired(self.conn,self.now)
            row=dict(identity="app",status="ok",environment="deferred",inspection="linux/arm64")
            a.annotate(row,("test","app"),a.snapshot(self.conn,self.now))
            store_plan.grade(row,(False,False,False))
            self.assertEqual(row["architecture"],"stale_mismatch")
            self.assertFalse(row["automatic"] or row["direct"])
            self.assertIn("待复核",row["grade"])
        a.batch(self.m,self.engine,lambda _:None)
        a.annotate(row,("test","app"),a.snapshot(self.conn,self.now))
        self.assertEqual(row["architecture"],"verified")

    def test_background_only_rechecks_expired_with_cooldown(self):
        self.queue("app","example/old","example/new")
        self.conn.execute("UPDATE store_arch_queue SET result='verified',checked=5,due=10,platforms='amd64' WHERE ref LIKE '%old:latest'")
        self.conn.execute("INSERT INTO store_arch_limits VALUES('docker.io',?,1)",(self.now+60,))
        with patch("docker.from_env",return_value=self.engine):
            self.assertFalse(a.recheck_one(self.m,self.now))
            self.assertTrue(a.recheck_one(self.m,self.now+61))
            self.assertFalse(a.recheck_one(self.m,self.now+62))
        self.engine.api.inspect_distribution.assert_called_once_with("docker.io/example/old:latest",auth_config={})

    def test_failure_preserves_previous_platforms(self):
        self.queue("app","example/web")
        self.conn.execute("UPDATE store_arch_queue SET result='verified',checked=5,due=10,platforms='amd64'")
        self.engine.api.inspect_distribution.side_effect=RuntimeError("timeout")
        a.batch(self.m,self.engine,lambda _:None)
        self.assertEqual(a.snapshot(self.conn,self.now)[3]["docker.io/example/web:latest"]["previous"],"amd64")

    def test_digest_reuse_and_tag_change(self):
        ref="docker.io/library/demo:latest"
        digest="sha256:"+"a"*64
        def check(image):
            a.probe(self.m,self.engine,(image,"docker.io",0,0),self.now,self.conn)
            return self.conn.execute("SELECT platforms FROM store_arch_queue WHERE ref=?",(image,)).fetchone()[0]
        api=self.engine.api.inspect_distribution
        api.return_value={"Descriptor":{"digest":digest},"Platforms":[{"os":"linux","architecture":"arm64"}]}
        self.assertEqual(check(ref),"arm64")
        api.return_value={"Descriptor":{"digest":digest}}
        with patch.object(a,"metadata",side_effect=AssertionError):
            self.assertEqual(check(ref),"arm64")
            self.assertEqual(check("docker.io/library/demo@"+digest),"arm64")
        self.assertEqual(api.call_count,2)
        self.assertEqual(a.stats(self.conn,self.now)["reused"],2)
        api.return_value={"Descriptor":{"digest":"sha256:"+"b"*64},"Platforms":[{"os":"linux","architecture":"amd64"}]}
        self.assertEqual(check(ref),"amd64")

    def test_smart_lanes_prioritize_deduplicate_and_back_off(self):
        self.m.load_store_sync_state=lambda:{"enabled":True}
        refs=["docker.io/library/demo"+str(i)+":latest" for i in range(10)]
        self.queue("a",*refs)
        def row(i,grade="规划通过待验架构"):
            return dict(grade=grade,cache=[{"image":refs[i]}])
        items=[row(i) for i in range(1,10)]+[row(1),row(0,"历史不兼容待复核")]
        with patch("store_routes.snapshot",return_value=items):
            run=lambda:a.smart_batch(self.m,self.engine,lambda _:None)
            self.assertEqual(run(),1)
            self.engine.api.inspect_distribution.assert_called_once_with(refs[1],auth_config={})
            self.assertEqual(run(),1)
            self.assertEqual(run(),2)
            self.engine.api.inspect_distribution.side_effect=RuntimeError("429 too many requests")
            self.assertEqual(run(),1)
            self.assertEqual(run(),0)
            self.assertIn("docker.io",a.stats(self.conn,self.now)["cooling"])

    def test_smart_skips_unrelated_and_paused(self):
        self.queue("a","example/web")
        ref="docker.io/example/web:latest"
        row={"grade":"高级安装","cache":[{"image":ref}]}
        self.assertNotIn(ref,a.priorities([row]))
        row["cache"][0]["previous"]="amd64"
        self.assertIn(ref,a.priorities([row]))
        self.m.load_store_sync_state=lambda:{"refresh_expired":False}
        with patch("store_routes.snapshot",return_value=[row]):
            self.assertEqual(a.smart_batch(self.m,self.engine),0)
        self.engine.api.inspect_distribution.assert_not_called()

    def test_cleanup_and_refresh(self):
        self.queue("p","demo/test","demo/other")
        a.batch(self.m,self.engine,lambda _:None)
        self.conn.execute("UPDATE store_arch_queue SET due=1 WHERE ref LIKE '%/test:latest'")
        self.conn.execute("INSERT INTO store_arch_limits VALUES(?,?,1)",("docker.io",self.now+999))
        self.assertEqual(a.clear_expired(self.conn,self.now),1)
        self.assertEqual(a.stats(self.conn,self.now)["verified"],1)
        row={"identity":"demo","cache":[{"image":"docker.io/demo/test:latest","checked":0}]}
        with patch("store_routes.snapshot",return_value=[row]),patch("docker.from_env",return_value=self.engine):
            self.assertEqual(a.refresh_app(self.m,self.conn,"demo",self.now),(0,1))
            self.conn.execute("DELETE FROM store_arch_limits")
            self.assertEqual(a.refresh_app(self.m,self.conn,"demo",self.now),(1,1))
            self.assertEqual(a.refresh_app(self.m,self.conn,"demo",self.now),(0,1))
        self.assertEqual(a.stats(self.conn,self.now)["verified"],2)
