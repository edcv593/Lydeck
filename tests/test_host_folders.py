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

    @patch("self_update.find_self_container")
    def test_mkdir_rename_and_rmdir_with_guards(self, panel):
        panel.return_value.attrs = {"Image": "panel-image"}
        run = self.engine.containers.run

        # 1. mkdir creates folder and returns sorted listing
        run.return_value = b'{"ok": true, "names": ["config", "data"]}'
        res = host_folders.mkdir(self.engine, self.root, self.root + "/homarr", "data")
        self.assertTrue(res["ok"])
        self.assertEqual(res["created"], "data")
        self.assertEqual(res["path"], self.root + "/homarr/data")
        self.assertEqual(res["folders"], ["config", "data"])
        opts = run.call_args.kwargs
        self.assertFalse(opts["mounts"][0]["ReadOnly"])
        self.assertTrue(opts["read_only"])
        self.assertEqual(opts["network_mode"], "none")

        # 2. invalid names rejected before spawning helper container
        run.reset_mock()
        for bad in ("", "   ", ".", "..", ".hidden", "a/b", "a\\b", "foo$bar"):
            with self.assertRaises(ValueError):
                host_folders.mkdir(self.engine, self.root, self.root + "/homarr", bad)
        run.assert_not_called()

        # 3. rename refuses folders currently bind-mounted by an existing container
        with self.assertRaises(host_folders.FolderConflictError):
            host_folders.rename(self.engine, self.root, self.root + "/homarr", "config", "cfg2")
        with self.assertRaises(host_folders.FolderConflictError):
            host_folders.rename(self.engine, self.root, self.root, "homarr", "homarr2")
        run.assert_not_called()

        # 4. rename succeeds for unmounted folder
        run.return_value = b'{"ok": true, "names": ["config", "data2"]}'
        r_ren = host_folders.rename(self.engine, self.root, self.root + "/homarr", "data", "data2")
        self.assertTrue(r_ren["ok"])
        self.assertEqual(r_ren["new_name"], "data2")
        self.assertEqual(r_ren["folders"], ["config", "data2"])

        # 5. rmdir rejects non-empty and mounted directories
        with self.assertRaises(host_folders.FolderConflictError):
            host_folders.rmdir(self.engine, self.root, self.root + "/homarr", "config")
        run.return_value = b'{"error": "not_empty"}'
        with self.assertRaises(host_folders.FolderConflictError):
            host_folders.rmdir(self.engine, self.root, self.root + "/homarr", "data2")
        run.return_value = b'{"ok": true, "names": ["config"]}'
        r_rm = host_folders.rmdir(self.engine, self.root, self.root + "/homarr", "data2")
        self.assertTrue(r_rm["ok"])
        self.assertEqual(r_rm["folders"], ["config"])

    @patch("self_update.find_self_container")
    def test_zspace_pool_roots_fuse_mounts_and_rslave_fallback(self, panel):
        import docker.errors

        panel.return_value.attrs = {"Image": "panel-image"}
        self.engine.api.containers.return_value = [
            {"Mounts": [
                {"Type": "bind", "Source": "/tmp/zfsv3/nvme17/13040705017/data/Docker/lydeck"},
                {"Type": "bind", "Source": "/tmp/zfsv3/nvme17/13040705017/data/Docker/music"},
                {"Type": "bind", "Source": "/tmp/zfsv3/nvme17/13040705017/data/Docker/strmbank/media"},
                {"Type": "bind", "Source": "/tmp/zfsv3/sata11/13040705017/data/CloudNAS", "Propagation": "rshared"},
                {"Type": "bind", "Source": "/zspace/extdev/433060a9/AV"},
                {"Type": "bind", "Source": "/opt/komari-agent"},
                {"Type": "bind", "Source": "/tmp/zfsv3/nvme17/13040705017/data/Docker/app/config.yml"},
            ]}
        ]
        found = host_folders.roots(self.engine)
        self.assertIn("/tmp/zfsv3/nvme17/13040705017/data", found)
        self.assertIn("/tmp/zfsv3/nvme17/13040705017/data/Docker", found)
        self.assertIn("/tmp/zfsv3/sata11/13040705017/data", found)
        self.assertIn("/tmp/zfsv3/sata11/13040705017/data/CloudNAS", found)
        self.assertIn("/zspace/extdev/433060a9", found)
        self.assertIn("/zspace", found)
        # Deep 2nd/3rd-level app subdirs and subdirs under standard /opt must NOT clutter top-level roots
        self.assertNotIn("/tmp/zfsv3/nvme17/13040705017/data/Docker/music", found)
        self.assertNotIn("/tmp/zfsv3/nvme17/13040705017/data/Docker/strmbank/media", found)
        self.assertNotIn("/zspace/extdev/433060a9/AV", found)
        self.assertNotIn("/opt/komari-agent", found)
        self.assertNotIn("/tmp/zfsv3/nvme17/13040705017/data/Docker/app/config.yml", found)

        # Root browse returns friendly grouped metadata alongside folders
        root_listing = host_folders.browse(self.engine, "", "")
        items_by_path = {it["path"]: it for it in root_listing.get("items") or []}
        self.assertIn("nvme17", items_by_path["/tmp/zfsv3/nvme17/13040705017/data"]["title"])
        self.assertEqual(items_by_path["/tmp/zfsv3/nvme17/13040705017/data"]["badge"], "存储池")
        self.assertEqual(items_by_path["/zspace/extdev/433060a9"]["badge"], "外接盘")
        self.assertEqual(items_by_path["/tmp/zfsv3/sata11/13040705017/data/CloudNAS"]["badge"], "共享挂载")
        self.assertEqual(items_by_path["/opt"]["group"], "system")

        # First call with rslave fails on private host mount -> automatically retries without propagation
        run = self.engine.containers.run
        run.side_effect = [
            docker.errors.APIError("path is not a shared or slave mount"),
            b'["CloudNAS","Docker","Media"]',
        ]
        res = host_folders.browse(self.engine, "/tmp/zfsv3/nvme17/13040705017/data", "/tmp/zfsv3/nvme17/13040705017/data")
        self.assertEqual(res["folders"], ["CloudNAS", "Docker", "Media"])
        self.assertEqual(run.call_count, 2)
        first_opts = run.call_args_list[0].kwargs
        second_opts = run.call_args_list[1].kwargs
        self.assertEqual(first_opts["cap_add"], ["DAC_READ_SEARCH"])
        self.assertEqual(first_opts["mounts"][0]["BindOptions"]["Propagation"], "rslave")
        self.assertNotIn("BindOptions", second_opts["mounts"][0])
