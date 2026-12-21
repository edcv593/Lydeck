import unittest
from unittest.mock import Mock, patch

import net_accel
import updates


class PullTest(unittest.TestCase):
    ref = "mdcng/mdc:latest"
    mirror = "relay.test/docker.io/mdcng/mdc:latest"

    def setUp(self):
        self.engine = Mock()
        self.image = self.engine.images.get.return_value
        candidates = patch.object(net_accel, "pull_candidates", return_value=[(self.mirror, None, "relay")])
        candidates.start()
        self.addCleanup(candidates.stop)

    def test_mismatch_switches_to_verified_origin(self):
        expected = "sha256:" + "a"*64
        stale, good = Mock(), Mock()
        self.engine.images.pull.side_effect = [stale, good]
        self.engine.images.get.return_value = good
        verify = Mock(side_effect=[("有更新",expected),("已是当前版本",expected)])
        self.assertIs(updates.recover_verified_image(self.engine,self.ref,expected,verify),good)
        stale.tag.assert_not_called()
        good.tag.assert_called_once_with("mdcng/mdc",tag="latest")
        self.assertEqual(self.engine.images.pull.call_args.args[0],"registry-1.docker.io/mdcng/mdc")

    def test_changed_preview_never_retags(self):
        with self.assertRaisesRegex(RuntimeError,"重新预览"):
            updates.recover_verified_image(self.engine,self.ref,"sha256:"+"1"*64,
                                           Mock(return_value=("已是当前版本","sha256:"+"2"*64)))
        self.engine.images.pull.return_value.tag.assert_not_called()

    def test_transient_cooldown_and_no_secret_in_trace(self):
        net_accel.reset_trace()
        self.addCleanup(net_accel.reset_trace)
        with patch.dict(net_accel._relay_until,{},clear=True), patch("net_accel.time.sleep"), patch.object(
                net_accel,"pull_candidates",return_value=[(self.mirror,{"password":"hidden"},"relay")]):
            self.engine.images.pull.side_effect=[RuntimeError("TLS handshake timeout hidden")]*2+["direct","direct"]
            for _ in range(2):
                self.assertEqual(net_accel.pull_image_accelerated(self.engine,self.ref),"direct")
            self.assertIn("短暂退避",net_accel.trace_text())
            self.assertNotIn("hidden",net_accel.trace_text())
            self.assertFalse(net_accel.transient_pull("x509: certificate invalid"))

    def test_sync_cli_actually_pulls(self):
        with patch("docker.from_env", return_value=self.engine), patch("updates.subprocess.run") as cli:
            updates.cli(["pull", self.ref])
            cli.assert_not_called()
        self.engine.images.pull.assert_called_once_with("relay.test/docker.io/mdcng/mdc", tag="latest", auth_config=None)
        self.image.tag.assert_called_once_with("mdcng/mdc", tag="latest")
        self.engine.images.get.assert_called_with(self.ref)

    def test_retag_failure_falls_back(self):
        self.image.tag.return_value = False
        result = net_accel.pull_image_accelerated(self.engine, self.ref)
        self.engine.images.pull.assert_called_with("mdcng/mdc", tag="latest")
        self.assertIs(result, self.engine.images.pull.return_value)
        self.engine.images.remove.assert_not_called()

    def test_stream_stays_lazy(self):
        events = [{"status": "downloaded"}]
        self.engine.api.pull.return_value = iter(events)
        stream = net_accel.pull_image_accelerated(self.engine, self.ref, stream=True)
        self.engine.api.pull.assert_not_called()
        self.assertEqual(list(stream), events)
        self.image.tag.assert_called_once()

    def test_direct_failure_propagates(self):
        self.engine.images.pull.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            net_accel.pull_image_accelerated(self.engine, self.ref)
