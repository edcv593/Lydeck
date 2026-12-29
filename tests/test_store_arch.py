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
        self.assertTrue(row["direct"])
        self.assertEqual(row["grade"],"自动适配")
        for item in ({"required_env":["PASSWORD"]},{"mounts":[{"target":"/config","read_only":True}]},{"mounts":[{"target":"/dev"}]}):
            plan.grade(row,plan.inputs("app",[item]))
            self.assertFalse(row["direct"])
        row.update(architecture="pending")
        plan.grade(row,fields)
        self.assertEqual(row["grade"],"等待检测")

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
