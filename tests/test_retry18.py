from hashlib import sha256
from unittest import TestCase
from unittest.mock import MagicMock, patch
from tests.test_web import center
import update_center


class RetryFlow(TestCase):
    def test_recheck(self):
        center.worker_started = True
        client = center.app.test_client()
        auth = {"Authorization":"Basic YWRtaW46dGVzdC1vbmx5"}
        project = "round18-demo"
        source = "services: {web: {image: demo/web:1}, api: {image: demo/api:1}}"
        with center.status_db() as db:
            db.execute("INSERT INTO managed VALUES(?,?,?)", (project, 18442, source))
        path = "/projects/" + project + "/image-preview"
        client.get("/update-center/history", headers=auth)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        digest = "sha256:" + "a"*64
        web, api = MagicMock(), MagicMock()
        web.image.id = digest
        api.image.id = "old"
        fields = dict(csrf=csrf, tag_web="1", tag_api="2", same_tag="1", retry_base="old")
        with patch("app.docker.from_env"), patch("app.service_containers", return_value=dict(web=web, api=api)), patch("app.remote_config_digest", return_value=digest):
            self.assertEqual(client.post(path, headers=auth, data=fields).status_code, 409)
            fields["retry_base"] = sha256(source.encode()).hexdigest()
            result = client.post(path, headers=auth, data=fields).get_json()
            self.assertEqual([r["name"] for r in result["services"]], ["api"])
            with patch("update_center.threading.Thread") as worker, patch("app.stack_action", return_value="仓库超时"), patch("delivery.send", return_value={}):
                worker.return_value.start.side_effect = lambda: worker.call_args.kwargs["target"](*worker.call_args.kwargs["args"])
                response = client.post("/update-center/submit", headers=auth, data=dict(csrf=csrf,plan=result["plan"]))
                self.assertEqual(response.status_code, 202)
            job = client.get("/update-center/history", headers=auth).get_json()["jobs"][0]
            self.assertEqual(job["category"], "网络与仓库")
            self.assertEqual(job["retry"]["tags"], {"api":"2"})
            self.assertNotIn("csrf", job["retry"])
            fields.pop("tag_api")
            self.assertTrue(client.post(path, headers=auth, data=fields).get_json()["current"])

    def test_classification(self):
        self.assertEqual(update_center.failure_group("预览摘要变化"), "版本与配置")
        self.assertEqual(update_center.failure_group("仓库限流"), "访问与限流")
        self.assertEqual(update_center.failure_group("备份失败"), "恢复与备份")
