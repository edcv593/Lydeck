"""Tests for v2.37.0 M1: guarded container file browser, dependencies, and terminal UX."""
import io
import json
import stat
import tarfile
from unittest import TestCase
from unittest.mock import MagicMock, patch

import container_deps
import container_files
from tests.test_web import center


def _make_tar_bytes(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for item in entries:
            name = item["name"]
            data = item.get("data", b"")
            kind = item.get("type", tarfile.REGTYPE)
            info = tarfile.TarInfo(name=name)
            info.type = kind
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            info.mode = item.get("mode", 0o644)
            if "linkname" in item:
                info.linkname = item["linkname"]
            tf.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
    return buf.getvalue()


class ContainerFilesUnitTests(TestCase):
    def test_path_and_filename_validation(self):
        self.assertEqual(container_files.normalize_container_path("/etc/nginx/"), "/etc/nginx")
        self.assertEqual(container_files.normalize_container_path(""), "/")
        for bad in ("relative/path", "//etc/hosts", "/app/../etc/passwd", "/a\x00b", "/a\\b", "/a\nb", "/" + "x" * 1025):
            with self.assertRaises(ValueError):
                container_files.normalize_container_path(bad)

        self.assertEqual(container_files.validate_filename("配置-test.yaml"), "配置-test.yaml")
        for bad in ("", ".", "..", "a/b", "a\\b", "a\x00b", "a\nb", "x" * 256):
            with self.assertRaises(ValueError):
                container_files.validate_filename(bad)

    def test_read_and_upload_policy_guards(self):
        for blocked in ("/proc", "/proc/1/environ", "/sys/kernel", "/dev/sda", "/etc/shadow", "/etc/gshadow"):
            with self.assertRaises(PermissionError):
                container_files.check_read_allowed(blocked)
        container_files.check_read_allowed("/etc/nginx/nginx.conf")

        for bdir, bname in (
            ("/proc", "sys"),
            ("/bin", "sh"),
            ("/usr/sbin", "sshd"),
            ("/etc", "passwd"),
            ("/etc", "shadow"),
            ("/etc/sudoers.d", "admin"),
        ):
            with self.assertRaises(PermissionError):
                container_files.check_upload_allowed(bdir, bname)
        self.assertEqual(container_files.check_upload_allowed("/app/conf", "app.yaml"), "/app/conf/app.yaml")

    def test_decode_archive_stat_go_and_posix_modes(self):
        go_dir = container_files._decode_archive_stat({"name": "app", "mode": (1 << 31) | 0o755, "size": 4096})
        self.assertTrue(go_dir["is_dir"])
        self.assertFalse(go_dir["is_symlink"])

        go_sym = container_files._decode_archive_stat({"name": "lnk", "mode": (1 << 27) | 0o777, "linkTarget": "/etc/passwd"})
        self.assertTrue(go_sym["is_symlink"])

        posix_fifo = container_files._decode_archive_stat({"name": "pipe", "mode": stat.S_IFIFO | 0o644})
        self.assertTrue(posix_fifo["is_special"])

        posix_reg = container_files._decode_archive_stat({"name": "ok.txt", "mode": stat.S_IFREG | 0o644, "size": 12})
        self.assertFalse(posix_reg["is_dir"])
        self.assertFalse(posix_reg["is_symlink"])
        self.assertFalse(posix_reg["is_special"])

    def test_read_bounded_tar_security(self):
        good = _make_tar_bytes([{"name": "hello.txt", "data": b"world"}])
        name, raw = container_files._read_bounded_tar([good], 1024)
        self.assertEqual((name, raw), ("hello.txt", b"world"))

        for bad_entries, err in (
            ([{"name": "a", "data": b"1"}, {"name": "b", "data": b"2"}], ValueError),
            ([{"name": "lnk", "type": tarfile.SYMTYPE, "linkname": "/etc/passwd"}], PermissionError),
            ([{"name": "hl", "type": tarfile.LNKTYPE, "linkname": "other"}], PermissionError),
            ([{"name": "dir", "type": tarfile.DIRTYPE}], ValueError),
            ([{"name": "../escape", "data": b"bad"}], ValueError),
        ):
            payload = _make_tar_bytes(bad_entries)
            with self.assertRaises(err):
                container_files._read_bounded_tar([payload], 1024)

    def test_parse_ls_output(self):
        sample = "\n".join([
            "total 16",
            "drwxr-xr-x 2 0 0 4096 Jan 02 10:00 .",
            "drwxr-xr-x 2 0 0 4096 Jan 02 10:00 ..",
            "drwxr-xr-x 2 0 0 4096 Jan 02 10:01 my configs",
            "-rw-r--r-- 1 1000 1000 123 Jan 02 10:02 app.conf",
            "lrwxrwxrwx 1 0 0 11 Jan 02 10:03 badlink -> /etc/passwd",
        ])
        entries, truncated = container_files._parse_ls_output(sample)
        self.assertFalse(truncated)
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["name"], "my configs")
        self.assertEqual(entries[0]["type"], "dir")
        self.assertEqual(entries[1]["size"], 123)
        self.assertEqual(entries[2]["type"], "symlink")
        self.assertEqual(entries[2]["link_target"], "/etc/passwd")

    def test_list_preview_download_and_upload(self):
        c = MagicMock()
        c.status = "running"
        c.attrs = {"Id": "1111222233334444", "State": {"Status": "running"}, "HostConfig": {"ReadonlyRootfs": False}}
        client = MagicMock()
        client.containers.get.return_value = c

        # 1. JSON directory listing
        payload = {"entries": [{"name": "z.txt", "type": "file", "size": 5, "mode": "-rw-r--r--", "mtime": "2027-01-01 00:00", "owner": "0:0", "link_target": ""},
                               {"name": "app", "type": "dir", "size": 4096, "mode": "drwxr-xr-x", "mtime": "2027-01-01 00:00", "owner": "0:0", "link_target": ""}],
                   "truncated": False}
        c.exec_run.return_value = MagicMock(output=(("__LYDECK_JSON__:" + json.dumps(payload)).encode(), b""))
        listing = container_files.list_directory(client, "1111222233334444", "/")
        self.assertEqual([e["name"] for e in listing["entries"]], ["app", "z.txt"])

        # 2. Preview masks secrets & private keys
        secret_content = (
            "APP_ENV=prod\n"
            "DB_PASSWORD=super-secret-value\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
        ).encode()
        c.exec_run.return_value = MagicMock(output=(b"__LYDECK_REAL__:/app/.env\n__LYDECK_GUARD__:OK\n", b""))
        c.get_archive.return_value = ([_make_tar_bytes([{"name": ".env", "data": secret_content}])], {"name": ".env", "size": len(secret_content), "mode": stat.S_IFREG | 0o600})
        prev = container_files.preview_file(client, "1111222233334444", "/app/.env")
        self.assertTrue(prev["masked"])
        self.assertTrue(prev["sensitive_file"])
        self.assertNotIn("super-secret-value", prev["content"])
        self.assertNotIn("MIIEowIBAAKCAQEA", prev["content"])

        # 3. Binary detection
        c.get_archive.return_value = ([_make_tar_bytes([{"name": "bin.dat", "data": b"\x89PNG\x00\x01\x02"}])], {"name": "bin.dat", "size": 7, "mode": stat.S_IFREG | 0o644})
        bprev = container_files.preview_file(client, "1111222233334444", "/app/bin.dat")
        self.assertTrue(bprev["binary"])
        self.assertEqual(bprev["content"], "")

        # 4. Upload unicode filename into writable dir
        c.exec_run.return_value = MagicMock(output=(b"__LYDECK_REAL__:/app\n__LYDECK_GUARD__:OK\n", b""))
        c.put_archive.return_value = True
        up = container_files.upload_file(client, "1111222233334444", "/app", "说明.txt", b"hello")
        self.assertTrue(up["ok"])
        c.put_archive.assert_called_once()
        sent_dir, sent_tar = c.put_archive.call_args.args
        self.assertEqual(sent_dir, "/app")
        with tarfile.open(fileobj=io.BytesIO(sent_tar), mode="r:*") as tf:
            members = tf.getmembers()
            self.assertEqual(len(members), 1)
            self.assertEqual(members[0].name, "说明.txt")

        # 5. Symlink resolving to /bin is blocked on upload
        c.exec_run.return_value = MagicMock(output=(b"__LYDECK_REAL__:/bin\n__LYDECK_GUARD__:OK\n", b""))
        with self.assertRaises(PermissionError):
            container_files.upload_file(client, "1111222233334444", "/app/shortcut", "evil.sh", b"bad")

        # 6. ReadonlyRootfs blocked on upload
        c.attrs["HostConfig"]["ReadonlyRootfs"] = True
        with self.assertRaises(PermissionError):
            container_files.upload_file(client, "1111222233334444", "/app", "a.txt", b"x")

        # 7. Stopped container returns graceful listing response
        c.status = "exited"
        c.attrs["State"]["Status"] = "exited"
        stopped = container_files.list_directory(client, "1111222233334444", "/")
        self.assertFalse(stopped["running"])
        self.assertEqual(stopped["entries"], [])


class ContainerDepsUnitTests(TestCase):
    def test_parse_depends_on_label(self):
        deps = container_deps.parse_depends_on_label("db:service_healthy:true,redis:service_started:false,cache")
        self.assertEqual(deps, [
            {"service": "db", "condition": "service_healthy", "required": True},
            {"service": "redis", "condition": "service_started", "required": False},
            {"service": "cache", "condition": "service_started", "required": True},
        ])

    def test_build_dependencies_and_no_host_path_leak(self):
        web_attrs = {
            "Id": "aaa1111111111111",
            "Name": "/demo-web",
            "State": {"Status": "running"},
            "Config": {
                "Labels": {
                    "com.docker.compose.project": "demo",
                    "com.docker.compose.service": "web",
                    "com.docker.compose.depends_on": "db:service_healthy:true,ghost:service_started:true",
                }
            },
            "HostConfig": {"NetworkMode": "demo_net", "VolumesFrom": ["sidecar:ro"], "Links": []},
            "NetworkSettings": {"Networks": {"demo_net": {}}},
            "Mounts": [
                {"Type": "volume", "Name": "shared_vol", "Destination": "/data"},
                {"Type": "bind", "Source": "/secret-host/path/config", "Destination": "/etc/app"},
            ],
        }
        all_containers = [
            {
                "Id": "bbb2222222222222",
                "Names": ["/demo-db"],
                "State": "exited",
                "Labels": {"com.docker.compose.project": "demo", "com.docker.compose.service": "db"},
                "HostConfig": {"NetworkMode": "demo_net"},
                "NetworkSettings": {"Networks": {"demo_net": {}}},
                "Mounts": [{"Type": "volume", "Name": "shared_vol", "Destination": "/var/lib/db"}],
            },
            {
                "Id": "ccc3333333333333",
                "Names": ["/proxy"],
                "State": "running",
                "Labels": {},
                "HostConfig": {"NetworkMode": "container:aaa1111111111111"},
                "NetworkSettings": {"Networks": {}},
                "Mounts": [{"Type": "bind", "Source": "/secret-host/path/config", "Destination": "/etc/proxy"}],
            },
            {
                "Id": "ddd4444444444444",
                "Names": ["/sidecar"],
                "State": "running",
                "Labels": {},
                "HostConfig": {"NetworkMode": "bridge"},
                "NetworkSettings": {"Networks": {}},
                "Mounts": [],
            },
        ]
        report = container_deps.build_dependencies(web_attrs, all_containers)
        self.assertEqual([u["name"] for u in report["upstream"]], ["demo-db", "sidecar"])
        self.assertEqual([d["name"] for d in report["downstream"]], ["proxy"])
        self.assertEqual(len(report["missing_refs"]), 1)
        self.assertEqual(report["missing_refs"][0]["target"], "ghost")
        self.assertTrue(report["summary"]["has_warning"])
        self.assertIn("demo-db", report["start_order_hint"])
        self.assertIn("proxy", report["start_order_hint"])
        self.assertNotIn("/secret-host/path/config", json.dumps(report, ensure_ascii=False))


class ContainerM1RouteTests(TestCase):
    def setUp(self):
        center.worker_started = True
        self.client = center.app.test_client()
        self.auth = {"Authorization": "Basic YWRtaW46dGVzdC1vbmx5"}

    def _csrf(self):
        self.client.get("/docker/containers", headers=self.auth)
        with self.client.session_transaction() as sess:
            return sess["csrf"]

    def test_dependencies_and_file_routes(self):
        self.assertEqual(self.client.get("/docker/containers/abc/dependencies").status_code, 401)
        self.assertEqual(self.client.get("/docker/containers/bad$id/dependencies", headers=self.auth).status_code, 400)
        self.assertEqual(self.client.get("/docker/containers/abc/files?path=/proc", headers=self.auth).status_code, 403)
        self.assertEqual(self.client.get("/docker/containers/abc/files/preview?path=/etc/shadow", headers=self.auth).status_code, 403)

        fake = MagicMock()
        c = MagicMock()
        c.status = "running"
        c.attrs = {
            "Id": "1111222233334444",
            "Name": "/demo-web",
            "State": {"Status": "running"},
            "Config": {"Labels": {"com.docker.compose.project": "demo", "com.docker.compose.service": "web"}},
            "HostConfig": {"ReadonlyRootfs": False, "NetworkMode": "bridge"},
            "NetworkSettings": {"Networks": {}},
            "Mounts": [],
        }
        fake.containers.get.return_value = c
        fake.api.containers.return_value = []
        c.exec_run.return_value = MagicMock(output=(b"__LYDECK_REAL__:/app\n__LYDECK_GUARD__:OK\n", b""))
        raw_tar = _make_tar_bytes([{"name": "note.txt", "data": b"API_KEY=xyz999\nhello\n"}])
        c.get_archive.return_value = ([raw_tar], {"name": "note.txt", "size": 21, "mode": stat.S_IFREG | 0o644})
        c.put_archive.return_value = True

        with patch("console_views.docker.from_env", return_value=fake):
            dep_r = self.client.get("/docker/containers/1111222233334444/dependencies", headers=self.auth)
            self.assertEqual(dep_r.status_code, 200)
            self.assertTrue(dep_r.json["ok"])

            prev_r = self.client.get("/docker/containers/1111222233334444/files/preview?path=/app/note.txt", headers=self.auth)
            self.assertEqual(prev_r.status_code, 200)
            self.assertTrue(prev_r.json["masked"])
            self.assertNotIn("xyz999", prev_r.json["content"])

            dl_r = self.client.get("/docker/containers/1111222233334444/files/download?path=/app/note.txt", headers=self.auth)
            self.assertEqual(dl_r.status_code, 200)
            self.assertEqual(dl_r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertIn("attachment;", dl_r.headers.get("Content-Disposition", ""))
            self.assertEqual(dl_r.data, b"API_KEY=xyz999\nhello\n")

            # Upload CSRF enforcement
            no_csrf = self.client.post(
                "/docker/containers/1111222233334444/files/upload",
                headers=self.auth,
                data={"dir": "/app", "file": (io.BytesIO(b"hi"), "ok.txt")},
                content_type="multipart/form-data",
            )
            self.assertEqual(no_csrf.status_code, 403)

            token = self._csrf()
            bad_name = self.client.post(
                "/docker/containers/1111222233334444/files/upload",
                headers={**self.auth, "X-CSRF-Token": token},
                data={"csrf": token, "dir": "/app", "filename": "../evil", "file": (io.BytesIO(b"hi"), "ok.txt")},
                content_type="multipart/form-data",
            )
            self.assertEqual(bad_name.status_code, 400)

            blocked_dir = self.client.post(
                "/docker/containers/1111222233334444/files/upload",
                headers={**self.auth, "X-CSRF-Token": token},
                data={"csrf": token, "dir": "/bin", "file": (io.BytesIO(b"hi"), "sh")},
                content_type="multipart/form-data",
            )
            self.assertEqual(blocked_dir.status_code, 403)

            ok_up = self.client.post(
                "/docker/containers/1111222233334444/files/upload",
                headers={**self.auth, "X-CSRF-Token": token},
                data={"csrf": token, "dir": "/app", "file": (io.BytesIO(b"hello"), "hello.txt")},
                content_type="multipart/form-data",
            )
            self.assertEqual(ok_up.status_code, 200)
            self.assertTrue(ok_up.json["ok"])

            # Protected container blocks file access
            with patch("container_ops.socket.gethostname", return_value="111122223333"):
                prot_r = self.client.get("/docker/containers/1111222233334444/files?path=/", headers=self.auth)
                self.assertEqual(prot_r.status_code, 403)

    def test_terminal_shell_allowlist_and_ui_elements(self):
        with patch("console_views.docker.from_env") as fake_cv:
            fake_cv.return_value.api.containers.return_value = []
            page = self.client.get("/docker/containers", headers=self.auth)
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            for marker in ("fleet-files", "fleet-files-modal", "terminal-shell", "terminal-export", "terminal-timer"):
                self.assertIn(marker, html)

        token = self._csrf()
        with patch("app.docker.from_env") as engine:
            container = engine.return_value.containers.get.return_value
            container.labels = {"com.docker.compose.project": "term-demo"}
            container.status = "running"
            container.short_id = "abcdef123456"
            api = engine.return_value.api
            api.exec_create.return_value = {"Id": "exec-ash"}
            api.exec_start.return_value._sock.recv.return_value = b""

            r_ash = self.client.post("/workbench/project/term-demo/containers/box/terminal", headers=self.auth, data={"csrf": token, "shell": "ash"})
            self.assertEqual(r_ash.status_code, 201)
            self.assertEqual(r_ash.json["shell"], "ash")
            self.assertIn("exec ash -i", api.exec_create.call_args.args[1][2])
            self.client.post("/workbench/terminal/" + r_ash.json["token"], headers=self.auth, data={"csrf": token, "close": "yes"})

            r_evil = self.client.post("/workbench/project/term-demo/containers/box/terminal", headers=self.auth, data={"csrf": token, "shell": "bash;id"})
            self.assertEqual(r_evil.status_code, 201)
            self.assertEqual(r_evil.json["shell"], "auto")
            self.assertNotIn("bash;id", api.exec_create.call_args.args[1][2])
            self.client.post("/workbench/terminal/" + r_evil.json["token"], headers=self.auth, data={"csrf": token, "close": "yes"})
