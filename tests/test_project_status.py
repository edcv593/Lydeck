import json
import tempfile
import unittest
from pathlib import Path

import project_status as status
from tests.test_web import center


class Protection(unittest.TestCase):
    def test_health(self):
        self.assertEqual(status.health([]), "未发现容器")
        self.assertEqual(status.health([("running", "unhealthy")]), "健康异常")
        self.assertEqual(status.health([("running", None)]), "无健康检查")
        self.assertEqual(status.health([("running", "healthy"), ("running", None)]), "1/2 健康")

    def test_diff(self):
        self.assertEqual(status.diff_summary("--- old\n+++ new\n@@\n-old\n+new\n+extra"),
                         {"added": 2, "removed": 1})

    def test_missing_latest_and_config_only(self):
        name = "round-six-fixture"
        with tempfile.TemporaryDirectory() as tmp, center.status_db() as conn:
            root = Path(tmp)
            conn.execute("SAVEPOINT protection")
            try:
                conn.execute("INSERT INTO managed VALUES(?,?,?)", (name, 18081, "original"))
                conn.execute("INSERT INTO backup_settings VALUES(?,?,?,?,?)", (name,"","",1,""))
                def read():
                    return status.overview(conn,root,{name:[("running","healthy")]})[name]
                self.assertTrue(read()["alert"])
                for i in range(3):
                    key = str(i)*32
                    folder = root/"backups"/name/key
                    folder.mkdir(parents=True)
                    mounts = [] if i == 1 else [{"file":"mount-0.tar.gz"}]
                    (folder/"manifest.json").write_text(json.dumps(dict(mounts=mounts,database=None)))
                    if not i:
                        (folder/"mount-0.tar.gz").write_bytes(b"fixture")
                    conn.execute("INSERT INTO backups VALUES(?,?,?,?)",(name,key,i,"manual"))
                    if i < 2:
                        self.assertFalse(read()["alert"])
                row = read()
                self.assertEqual(row["points"],1)
                self.assertEqual(row["missing"],1)
                self.assertEqual(row["latest"]["key"],"0"*32)
                self.assertTrue(row["alert"])
            finally:
                conn.execute("ROLLBACK TO protection")
                conn.execute("RELEASE protection")
