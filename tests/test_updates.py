import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from updates import check, config_digest, version_tags

class TestUpdates(unittest.TestCase):
    def setUp(self):
        self.image = {"Os": "linux", "Architecture": "amd64"}
        self.entry = {"Descriptor": {"platform": {"os": "linux", "architecture": "amd64"}},
                      "OCIManifest": {"config": {"digest": "sha256:abc"}}}

    def test_multiarch(self):
        other = {"Descriptor": {"platform": {"os": "linux", "architecture": "arm64"}}}
        self.assertEqual(config_digest([other, self.entry], self.image), "sha256:abc")
        with self.assertRaises(ValueError):
            config_digest([other], self.image)

    def test_update_status(self):
        c = SimpleNamespace(attrs={"Config": {"Image": "example:1"}},
                            image=SimpleNamespace(attrs=self.image, id="sha256:abc"))
        with patch("updates.cli", return_value=json.dumps(self.entry)):
            self.assertEqual(check(c)[0], "已是当前版本")
            c.image.id = "sha256:old"
            self.assertEqual(check(c)[0], "有更新")
        c.attrs["Config"]["Image"] = "example@sha256:abc"
        self.assertEqual(check(c)[0], "固定摘要")

    def test_version_selection_keeps_flavor_and_platform(self):
        from io import BytesIO
        data = {"results":[{"name":"ubuntu-7.4.9"},{"name":"ubuntu-7.4.12"},
                           {"name":"ubuntu-7.4.4"},{"name":"ubuntu-7.4.10-rc1"},
                           {"name":"alpine-7.4.18"},
                           {"name":"ubuntu-7.4.20","images":[{"os":"linux","architecture":"arm64"}]}]}
        with patch("updates.dockerhub.read",return_value=data):
            tags, _ = version_tags("zabbix/zabbix-java-gateway:ubuntu-7.4.5", self.image)
        self.assertEqual(tags, ["ubuntu-7.4.12", "ubuntu-7.4.9"])
    def test_private_registry_uses_https_auth_and_blocks_cross_host_paging(self):
        from urllib.error import HTTPError
        from registries import registry_tags
        challenge = HTTPError("https://registry.example/v2/tools/demo/tags/list", 401, "Unauthorized",
                              {"WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="registry"'}, None)
        calls = []
        def read(url, auth):
            calls.append((url, auth))
            if len(calls) == 1:
                raise challenge
            if "auth.example" in url:
                return {"token":"opaque"}, {}
            return {"tags":["1.2.3"]}, {"Link":'<https://wrong.example/v2/tools/demo/tags/list>; rel="next"'}
        with patch("registries.docker.auth.load_config") as credentials, patch("registries.read_json", side_effect=read):
            credentials.return_value.resolve_authconfig.return_value = {"username":"robot","password":"secret"}
            with self.assertRaisesRegex(ValueError, "令牌服务未获授权"):
                registry_tags("registry.example", "tools/demo")
            self.assertEqual(len(calls), 1)
            calls.clear()
            with self.assertRaisesRegex(ValueError, "分页地址"):
                registry_tags("registry.example", "tools/demo", "auth.example")
            self.assertTrue(calls[1][1].startswith("Basic "))
            self.assertEqual(calls[2][1], "Bearer opaque")
    def test_arm64_default_variant_matches_private_registry_descriptor(self):
        image = {"Os":"linux", "Architecture":"arm64", "Variant":"v8"}
        entry = {"Descriptor":{"platform":{"os":"linux","architecture":"arm64"}},
                 "OCIManifest":{"config":{"digest":"sha256:arm64"}}}
        attestation = {"Descriptor":{"platform":{"os":"unknown","architecture":"unknown"}},
                       "OCIManifest":{"config":{"digest":"sha256:attestation"}}}
        self.assertEqual(config_digest([entry, attestation], image), "sha256:arm64")
        entry["Descriptor"]["platform"]["variant"] = "v9"
        with self.assertRaises(ValueError):
            config_digest([entry, attestation], image)
    def test_hub_platform_and_authenticated_cache(self):
        import dockerhub
        dockerhub.clear()
        self.addCleanup(dockerhub.clear)
        local="sha256:"+"b"*64
        image=SimpleNamespace(id="sha256:index",attrs={"Architecture":"arm64","Os":"linux","Variant":"v8",
            "Descriptor":{"mediaType":"application/vnd.oci.image.index.v1+json","digest":"sha256:index"}})
        with patch("dockerhub.docker.auth.load_config") as auth, patch("dockerhub.requests.post") as login, patch("dockerhub.requests.get") as get:
            auth.return_value.resolve_authconfig.return_value={"username":"demo","password":"pat"}
            login.return_value.status_code=200
            login.return_value.json.return_value={"access_token":"test"}
            get.return_value.status_code=200
            get.return_value.json.return_value={"digest":"sha256:other","images":[{"os":"linux","architecture":"arm64","digest":local}]}
            for ref in ["redis:alpine","docker.io/library/redis:alpine"]:
                self.assertEqual(dockerhub.compare(ref,image,lambda *a,**k:local)[0],"已是当前版本")
            get.assert_called_once()
            self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],"Bearer test")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertIsNone(dockerhub.compare("ghcr.io/demo/a:1",image,None))
            self.assertEqual(check(SimpleNamespace(),"docker-manger-local:test")[0],"本地镜像")

    def test_hub_backoff(self):
        import dockerhub
        dockerhub.clear()
        self.addCleanup(dockerhub.clear)
        with patch("dockerhub.bearer",return_value=""),patch("dockerhub.requests.get") as get:
            get.return_value.status_code=429
            get.return_value.headers={"Retry-After":"120"}
            for tag in ("1","2"):
                with self.assertRaisesRegex(RuntimeError,"429"):
                    dockerhub.read("https://hub.docker.com/v2/namespaces/library/repositories/demo/tags/"+tag)
            get.assert_called_once()

    def test_update_modes_and_recovery(self):
        import discovery
        for state,tags,expected in [("有更新",[],"same"),("有更新",["1.1"],"both"),
                                    ("已是当前版本",["1.1"],"upgrade"),("已是当前版本",[],"none")]:
            result=dict(state=state,tags=tags)
            discovery.merge(result,{},42)
            self.assertEqual(result["kind"],expected)
            failed=dict(state="查询镜像仓库超时",tags=[],failed=True)
            discovery.merge(failed,result,99)
            self.assertTrue(failed["stale"])
            self.assertEqual(failed["last_good"]["stamp"],42)
            self.assertEqual(failed["last_good"]["kind"],expected)
            self.assertEqual(failed["kind"],"none")
            self.assertEqual(discovery.ttl(failed,21600),900)

    def test_duplicate_images_share_lookup_only_when_same_local_digest(self):
        import discovery
        a=SimpleNamespace(attrs={"Image":"digest-one"})
        b=SimpleNamespace(attrs={"Image":"digest-two"})
        with patch("discovery.query",return_value={"tags":[]}) as query:
            for c in [a,a,b]:
                discovery.resolve(None,c,"fixture/check:1.2",{})
            self.assertEqual(query.call_count,2)

    def test_transient_fallback_but_respect_rate_limit(self):
        c=SimpleNamespace(attrs={"Config":{"Image":"demo:1.0"}},
                          image=SimpleNamespace(attrs=self.image,id="sha256:abc"))
        with patch("updates.dockerhub.compare",side_effect=RuntimeError("HTTP 502")), patch("updates.cli",return_value=json.dumps(self.entry)):
            self.assertEqual(check(c)[0],"已是当前版本")
        with patch("updates.dockerhub.compare",side_effect=RuntimeError("HTTP 429")), patch("updates.cli") as cli:
            with self.assertRaises(RuntimeError):
                check(c)
            cli.assert_not_called()
