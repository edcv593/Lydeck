import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import net_accel

REF = "registry.kspeeder.com/linkease/kspeeder:latest"


class Relay210(unittest.TestCase):
    def setUp(self):
        net_accel.reset_trace()
        self.addCleanup(net_accel.reset_trace)

    def test_route(self):
        with patch.object(net_accel, "relay_config", return_value=("https://example.org", "secret")), patch.object(net_accel, "current_settings", return_value={}):
            ref, auth, _ = net_accel.pull_candidates(REF)[0]
            self.assertEqual(ref, "example.org/" + REF)
            self.assertEqual(auth["password"], "secret")
            self.assertFalse(net_accel.pull_candidates(REF + "@sha256:abc"))

    def test_probe(self):
        with patch.object(net_accel, "relay_config", return_value=("https://example.org", "secret")), patch.object(net_accel, "_relay_session") as session:
            get = session.return_value.__enter__.return_value.get
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.raw.read.return_value = b'{"schemaVersion":2,"manifests":[{}]}'
            self.assertTrue(net_accel.test_registry(REF, None)[0])
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            response.status_code = 401
            self.assertFalse(net_accel.test_registry(REF, None)[0])
            self.assertFalse(net_accel.test_registry("https://bad.test", None)[0])

    def test_fallback(self):
        engine = Mock()
        engine.images.pull.side_effect = [RuntimeError("EOF secret"), RuntimeError("EOF secret"), "ok"]
        with patch.object(net_accel, "pull_candidates", return_value=[("example.org/" + REF, {"password":"secret"}, "test")]), patch("net_accel.time.sleep"):
            self.assertEqual(net_accel.pull_image_accelerated(engine, REF), "ok")
        self.assertIn("云中继", net_accel.trace_text())
        self.assertIn("Docker 默认·成功", net_accel.trace_text())
        self.assertNotIn("secret", net_accel.trace_text())

    def test_admin_and_license(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder, patch.dict(os.environ, RELAY_DATA_DIR=folder, RELAY_ADMIN_SECRET="test-only"):
            spec = importlib.util.spec_from_file_location("relay", Path(__file__).resolve().parents[1] / "cloud_relay/relay_server.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            client = mod.app.test_client()
            self.assertEqual(client.get("/relay/v1/registries").status_code, 401)
            self.assertEqual(client.post("/admin/registries").status_code, 403)
            with client.session_transaction() as s:
                s["relay_admin"] = True
            self.assertEqual(client.get("/admin").status_code, 200)
            with client.session_transaction() as s:
                csrf = s["registry_csrf"]
            self.assertEqual(client.post("/admin/registries", data=dict(csrf=csrf, hosts="127.0.0.1")).status_code, 400)
            with patch.object(mod, "public_address", return_value="1.1.1.1"):
                self.assertEqual(client.post("/admin/registries", data=dict(csrf=csrf, hosts="registry.example.com")).status_code, 302)
            key = mod.create_license()["license_key"]
            auth = {"Authorization":"Bearer " + key}
            response = Mock(status_code=200,headers={"Content-Length":"1234"})
            response.json.return_value={"config":{"digest":"sha256:"+"a"*64}}
            with patch.object(mod,"_registry_request",return_value=response) as request:
                body={"reference":REF}
                for fresh in (False,False,True):
                    data=client.post("/relay/v1/inspect",headers=auth,json=dict(body,fresh=fresh)).get_json()
                    self.assertTrue(data["ok"])
                self.assertEqual(request.call_count,2)
                request.side_effect=[mod.requests.Timeout(),response]
                with patch.object(mod.time,"sleep"):
                    head=client.head("/v2/registry.kspeeder.com/linkease/kspeeder/manifests/latest",headers=auth)
                self.assertEqual(request.call_args.kwargs["accept"],mod.MANIFEST_ACCEPT)
                self.assertEqual(head.status_code,200)
                self.assertEqual(head.headers["Content-Length"],"1234")
            hosts = client.get("/relay/v1/registries", headers=auth).get_json()["registries"]
            self.assertIn("registry.example.com", hosts)
            self.assertIn("registry.kspeeder.com", hosts)
            with patch("socket.getaddrinfo", return_value=[(0,0,0,0,("10.0.0.1",443))]):
                self.assertFalse(mod.upstream_for("registry.example.com"))
            self.assertEqual(client.get("/v2/evil.test/a/manifests/latest", headers=auth).status_code, 404)
