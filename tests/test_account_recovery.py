import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from flask import Flask
import accounts
import recovery
import system_admin as users


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Flask(__name__, root_path=str(Path(__file__).resolve().parents[1]))
        app.testing = True
        self.m = SimpleNamespace(app=app, data=Path(tmp.name), password="initial-admin", panel_revision="test")
        accounts.register(app, self.m.data, self.m.password, "test")
        app.add_url_rule("/", "home", lambda: "ok")
        users.register(self.m)
        recovery.register(self.m)
        self.browser = app.test_client()
        self.browser.get("/login")
        self.assertEqual(self.post("/login", username="admin", password=self.m.password).status_code, 303)
        send = patch("recovery.delivery.send")
        self.send = send.start()
        self.addCleanup(send.stop)
        self.key = self.post("/system/api/2fa/setup").json["secret"]
        self.codes = self.post("/system/api/2fa/enable", code=users.totp_code(self.key)).json["recovery_codes"]

    def post(self, url, **params):
        with self.browser.session_transaction() as s:
            params["csrf"] = s["csrf"]
        return self.browser.post(url, data=params)

    def credentials(self):
        return dict(username="admin", code=self.codes[0], otp=users.totp_code(self.key),
                    password="replacement-123", repeat="replacement-123")

    def test_password_recovery_and_replay(self):
        self.assertEqual(len(set(self.codes)), 8)
        self.assertEqual(self.browser.get("/recover").headers["Cache-Control"], "no-store")
        other = self.m.app.test_client()
        other.get("/recover")
        with other.session_transaction() as s:
            csrf = s["csrf"]
        data = self.credentials()
        self.assertEqual(other.post("/recover", data=data).status_code, 403)
        self.assertEqual(other.post("/recover", data=dict(data, csrf=csrf, otp="bad")).status_code, 400)
        self.assertEqual(other.post("/recover", data=dict(data, csrf=csrf)).status_code, 303)
        self.assertEqual(self.browser.get("/").status_code, 401)
        self.assertEqual(self.post("/recover", **data).status_code, 400)
        self.assertEqual(self.post("/login", username="admin", password=data["password"]).status_code, 401)
        self.assertEqual(self.post("/login", username="admin", password=data["password"],
                                   otp=users.totp_code(self.key)).status_code, 303)
        self.assertEqual(self.send.call_args.args[1], "security")
        self.assertNotIn(self.codes[0], str(self.send.call_args))
        self.assertTrue(recovery.automation_ops.query_audit(self.m.data))

    def test_rotate_and_lost_phone(self):
        url = "/system/api/2fa/recovery-codes"
        self.assertEqual(self.post(url, code=users.totp_code(self.key)).status_code, 400)
        new = self.post(url, code=users.totp_code(self.key), password=self.m.password).json["recovery_codes"]
        self.assertEqual(self.post("/recover", **self.credentials()).status_code, 400)
        url = "/recover?mode=factor"
        self.assertEqual(self.post(url, username="admin", code=new[0], password="wrong").status_code, 400)
        self.assertEqual(self.post(url, username="admin", code=new[0], password=self.m.password).status_code, 303)
        self.assertFalse(users.load_totp_state(self.m.data)["enabled"])
        with recovery.transaction(self.m.data) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_codes").fetchone()[0], 0)

    def test_rate_limit(self):
        for _ in range(8):
            self.assertEqual(self.post("/recover", username="unknown").status_code, 400)
        self.assertEqual(self.post("/recover", username="unknown").status_code, 429)

    def test_concurrent_and_scoped(self):
        data = self.credentials()
        self.assertFalse(recovery.recover(self.m, "bob", "password", data))
        with recovery.transaction(self.m.data) as db:
            self.assertNotIn(self.codes[0], str(db.execute("SELECT * FROM recovery_codes").fetchall()))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: recovery.recover(self.m, "admin", "password", data), range(2)))
        self.assertCountEqual(results, [True, False])

    def test_subuser_recovery_preserves_role(self):
        users.upsert_user(self.m.data, "alice", "viewer", "previous-secret")
        state = dict(enabled=True, secret=users.generate_totp_secret())
        users.save_totp_state(self.m.data, state, "alice")
        codes = recovery.on_enable(self.m.data, "alice", state["secret"])
        data = dict(self.credentials(), username="alice", otp=users.totp_code(state["secret"]))
        self.assertEqual(self.post("/recover", **data).status_code, 400)
        self.assertEqual(self.post("/recover", **dict(data, code=codes[0])).status_code, 303)
        self.assertEqual(users.authenticate_subuser(self.m.data, "alice", data["password"])["role"], "viewer")

    def test_local_commands(self):
        import os
        import sys
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, DATA_DIR=str(self.m.data)))
            stack.enter_context(patch.dict(sys.modules, {"app": self.m}))
            stack.enter_context(patch("sys.stdin.isatty", return_value=True))
            stack.enter_context(patch("sys.stdout.isatty", return_value=True))
            stack.enter_context(patch("builtins.print"))
            with patch.object(sys, "argv", ["recovery", "reset-password"]), patch(
                    "recovery.getpass", return_value="temporary-password"):
                recovery.main()
            self.assertTrue(users.load_totp_state(self.m.data)["enabled"])
            with patch.object(sys, "argv", ["recovery", "reset-2fa"]), patch(
                    "builtins.input", return_value="RESET admin"):
                recovery.main()
            self.assertFalse(users.load_totp_state(self.m.data)["enabled"])
        self.assertEqual(self.post("/login", username="admin", password="temporary-password").status_code, 303)

    def test_disabled_user(self):
        users.upsert_user(self.m.data, "alice", "admin", "supersecret")
        users.set_admin_enabled(self.m.data, False)
        self.assertFalse(recovery.recover(self.m, "admin", "password", self.credentials()))

    def test_host_password_preserves_factor(self):
        with recovery.transaction(self.m.data) as db:
            recovery.change(self.m, db, "admin", "password", "changed-password")
        self.assertEqual(self.browser.get("/").status_code, 401)
        self.assertTrue(users.load_totp_state(self.m.data)["enabled"])
        self.assertEqual(self.post("/login", username="admin", password="changed-password",
                                   otp=users.totp_code(self.key)).status_code, 303)
