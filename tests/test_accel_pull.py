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
