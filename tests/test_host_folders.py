import unittest
from unittest.mock import Mock, patch

import host_folders


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock()
        self.root = "/tmp/zfsv3/nvme17/user/data/Docker"
        self.engine.api.containers.return_value = [
            {"Mounts": [{"Type": "bind", "Source": self.root + "/homarr/config"},
                        {"Type": "bind", "Source": "/var/run/docker.sock"}]}]

    def test_shortcuts(self):
        result = host_folders.browse(self.engine, "", "")
        self.assertIn(self.root, result["folders"])
        self.assertIn("/opt", result["folders"])
        self.assertIn("/home", result["folders"])
        self.assertNotIn("/var/run", result["folders"])
        self.engine.containers.run.assert_not_called()

    @patch.dict("os.environ", {"LYDECK_FOLDER_ROOTS": "/disk1/apps:/etc:/root:/home/ubuntu"})
    def test_custom_disks(self):
        self.engine.api.containers.return_value = [{"Mounts": [
            {"Type": "bind", "Source": "/storage2/apps/music"},
            {"Type": "bind", "Source": "/var/lib/docker/volumes/x"}]}]
        folders = host_folders.roots(self.engine)
        self.assertTrue({"/disk1/apps", "/home/ubuntu", "/storage2"}.issubset(folders))
        self.assertFalse({"/etc", "/root", "/var/lib/docker"}.intersection(folders))

    def test_invalid_paths(self):
        for root, path in [("/", "/"), ("/etc", "/etc"), ("/srv", "/srv/../etc"),
                           ("/srv", "/srv1"), ("/srv", "/srv/.ssh"), ("/srv", "/srv/$HOME")]:
            with self.assertRaises(ValueError):
                host_folders.browse(self.engine, root, path)
        self.engine.containers.run.assert_not_called()

    @patch("self_update.find_self_container")
    def test_read_only(self, panel):
        panel.return_value.attrs = {"Image": "panel-image"}
        run = self.engine.containers.run
        run.return_value = b'["icons","data"]'
        result = host_folders.browse(self.engine, self.root, self.root + "/homarr")
        self.assertEqual(result["folders"], ["data", "icons"])
        options = run.call_args.kwargs
        self.assertTrue(options["mounts"][0]["ReadOnly"])
        self.assertEqual(options["mounts"][0]["Source"], self.root)
        self.assertEqual(options["network_mode"], "none")
        self.assertTrue(options["remove"])
