from unittest import TestCase
from unittest.mock import patch, Mock
from types import SimpleNamespace
from tests.test_web import center
import discovery
import dockerhub
import updates
import delivery


class UpdateReview(TestCase):
    def test_tags_variant_and_duplicates(self):
        def tag(name,arch,variant=None):
            return dict(name=name,images=[dict(os="linux",architecture=arch,variant=variant)])
        tags=[tag("1.2.11","arm","v7"),tag("1.2.9","arm","v6"),tag("1.2.11","arm","v7"),
              tag("1.2.12","arm64"),tag("1.2.13","arm64","v9"),tag("1.2.14","unknown"),
              tag("1.2.15-rc","arm","v7"),tag("1.2.5","arm","v7")]
        with patch("dockerhub.read",return_value={"results":tags}):
            arm=dict(Os="linux",Architecture="arm",Variant="v7")
            self.assertEqual(updates.version_tags("demo/app:1.2.4",arm)[0],["1.2.11","1.2.5"])
            self.assertEqual(updates.version_tags("demo/app:1.2.4",dict(Os="linux",Architecture="arm64"))[0],["1.2.12"])

    def test_cooldown(self):
        result=dict(failed=True,failure="镜像仓库限制请求频率")
        with patch("dockerhub.cooldown",0),patch("dockerhub.time.time",return_value=100):
            with self.assertRaises(RuntimeError):
                dockerhub.validate(SimpleNamespace(status_code=429,headers={"Retry-After":"120"}))
            self.assertEqual(discovery.retry_at("example/web:1",100,result),220)
            self.assertEqual(discovery.retry_at("ghcr.io/example/web:1",100,result),160)
            with patch("dockerhub.requests.get") as get, self.assertRaises(RuntimeError):
                dockerhub.read("https://hub.docker.com/v2/namespaces/demo/repositories/web/tags",ttl=0)
            get.assert_not_called()

    def test_transient_retry(self):
        c=SimpleNamespace(attrs={"Image":"digest"})
        with patch("discovery.shared",{}),patch("discovery.time.monotonic") as clock,patch("discovery.query") as query:
            query.side_effect=[dict(failed=True,failure="timeout"),dict(state="已是当前版本")]
            clock.return_value=50
            for t in [50,55,61]:
                clock.return_value=t
                result=discovery.resolve(None,c,"fixture/round10:1.2",{})
            self.assertEqual(result["state"],"已是当前版本")
            self.assertEqual(query.call_count,2)

    def test_preview_only(self):
        center.worker_started=True
        with patch("delivery.emit") as emit:
            r=center.app.test_client().get("/notifications",headers={"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"})
            self.assertEqual(r.status_code,200)
            for text in delivery.EVENTS.values():
                self.assertIn(text,r.text)
            self.assertIn("example/web:1.2.0",r.text)
            emit.assert_not_called()

    def test_error_summary(self):
        for message,key in [("no such host","DNS"),("x509: certificate expired","证书"),("HTTP 403","认证")]:
            summary=updates.check_error(RuntimeError("hidden-secret "+message))
            self.assertIn(key,summary)
            self.assertNotIn("hidden",summary)
