"""Account recovery. Offline codes are scoped to the account and current TOTP key."""
import argparse
from contextlib import closing, contextmanager
from getpass import getpass
import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
import time

from flask import jsonify, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import automation_ops
import brand
import delivery
import system_admin as users


@contextmanager
def transaction(data):
    with closing(brand.connect_db(data / "account.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS recovery_codes(owner TEXT, digest TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS recovery_limits(bucket TEXT PRIMARY KEY, start INTEGER, hits INTEGER)")
        yield db


def digest(name, secret, code):
    normalized = code.strip().upper().replace("-", "").replace(" ", "")
    return hmac.new(secret.encode(), (name + "\0" + normalized).encode(), hashlib.sha256).hexdigest()


def issue(db, name, secret):
    codes = ["-".join(secrets.token_hex(2).upper() for _ in range(6)) for _ in range(8)]
    db.execute("DELETE FROM recovery_codes WHERE owner=?", (name,))
    db.executemany("INSERT INTO recovery_codes VALUES (?,?)",
                   [(name, digest(name, secret, code)) for code in codes])
    return codes


def on_enable(data, name, secret):
    with transaction(data) as db:
        return issue(db, name, secret)


def audit(m, name, action, actor=None):
    automation_ops.record_audit(m.data, actor or name, "system", action, name)
    try:
        delivery.send(m, "security", f"账户 {name} · {action}。如非本人操作，请立即联系管理员。")
    except Exception:
        logging.getLogger(__name__).warning("账户安全通知发送失败")


def limited(data, name, address):
    # Share limits across workers and expire stale buckets after ten minutes.
    now = int(time.time())
    with transaction(data) as db:
        db.execute("DELETE FROM recovery_limits WHERE start<=?", (now-600,))
        for key, maximum in (("ip:"+address, 20), ("user:"+name, 8)):
            bucket = hashlib.sha256(key.encode()).hexdigest()
            if not db.execute("SELECT 1 FROM recovery_limits WHERE bucket=?", (bucket,)).fetchone():
                if db.execute("SELECT count(*) FROM recovery_limits").fetchone()[0] >= 4096:
                    return True
            db.execute("INSERT INTO recovery_limits VALUES(?,?,1) ON CONFLICT(bucket) "
                       "DO UPDATE SET hits=hits+1", (bucket, now))
            if db.execute("SELECT hits FROM recovery_limits WHERE bucket=?", (bucket,)).fetchone()[0] > maximum:
                return True
    return False


def valid_password(value):
    return 12 <= len(value) <= 256 and bool(value.strip())


def password_ok(m, db, name, value):
    if not value or len(value) > 4096:
        return False
    if name != "admin":
        return bool(users.authenticate_subuser(m.data, name, value))
    saved = db.execute("SELECT password FROM account WHERE id=1").fetchone()[0]
    return check_password_hash(saved, value) if saved else hmac.compare_digest(value.encode(), m.password.encode())


def change(m, db, name, method, password=""):
    if method == "password":
        if not valid_password(password):
            raise ValueError("新密码须为 12 至 256 个字符")
        if name == "admin":
            db.execute("UPDATE account SET password=? WHERE id=1", (generate_password_hash(password),))
        else:
            users.set_subuser_password(m.data, name, password)
    elif method == "factor":
        users.save_totp_state(m.data, {"updated_at": int(time.time())}, username=name)
        db.execute("DELETE FROM recovery_codes WHERE owner=?", (name,))
    else:
        raise ValueError("未知操作")
    db.execute("DELETE FROM sessions")


def otp_ok(state, value):
    return bool(state["enabled"] and state["secret"] and re.fullmatch("[0-9]{6}", value)
                and users.verify_totp(state["secret"], value))


def recover(m, name, method, form):
    with transaction(m.data) as db:
        state = users.load_totp_state(m.data, name)
        if not name or not state["enabled"] or not state["secret"]:
            return False
        if not any(u["username"] == name and u["enabled"] for u in users.list_users(m.data)):
            return False
        key = digest(name, state["secret"], form.get("code", "")[:64])
        if not db.execute("SELECT 1 FROM recovery_codes WHERE owner=? AND digest=?", (name, key)).fetchone():
            return False
        password = form.get("password", "")
        if method == "password":
            if not otp_ok(state, form.get("otp", "")) or not valid_password(password) or password != form.get("repeat"):
                return False
        elif method != "factor" or not password_ok(m, db, name, password):
            return False
        db.execute("DELETE FROM recovery_codes WHERE owner=? AND digest=?", (name, key))
        change(m, db, name, method, password)
    return True


def register(m):
    app = m.app

    @app.route("/recover", methods=["GET", "POST"])
    def recover_account():
        method = "factor" if request.args.get("mode") == "factor" else "password"

        def page(message="", status=200):
            return render_template("recover.html", factor=method == "factor", message=message,
                                   panel_revision=m.panel_revision), status
        if request.method == "GET":
            return page()
        name = request.form.get("username", "").strip().lower()[:128]
        if limited(m.data, name, request.remote_addr or "unknown"):
            return page("尝试过多，请 10 分钟后再试。", 429)
        if not recover(m, name, method, request.form):
            return page("恢复信息无效，请核对账户、恢复码及验证信息。", 400)
        session.clear()
        audit(m, name, "恢复码重置密码" if method == "password" else "恢复码解除双因素绑定")
        return redirect("/login?recovered="+method, 303)

    @app.post("/system/api/2fa/recovery-codes")
    def rotate_recovery_codes():
        name = session.get("username")
        if not name or not session.get("sid"):
            return jsonify(ok=False, message="请使用浏览器登录"), 403
        if limited(m.data, name, request.remote_addr or "unknown"):
            return jsonify(ok=False, message="尝试过多，请 10 分钟后再试"), 429
        with transaction(m.data) as db:
            state = users.load_totp_state(m.data, name)
            if not otp_ok(state, request.form.get("code", "")) or not password_ok(
                    m, db, name, request.form.get("password", "")):
                return jsonify(ok=False, message="请核对密码和动态验证码"), 400
            codes = issue(db, name, state["secret"])
        audit(m, name, "重新生成恢复码")
        return jsonify(ok=True, recovery_codes=codes)


def main():
    parser = argparse.ArgumentParser(description="LyDeck 本机管理员恢复工具")
    parser.add_argument("action", choices=["reset-password", "reset-2fa"])
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error("请通过 docker exec -it 在交互终端运行")
    from pathlib import Path
    if not (Path(os.getenv("DATA_DIR", "/data")) / "account.sqlite").is_file():
        parser.error("未找到已初始化的账户数据库，请检查挂载")
    import app as m
    if not users.is_admin_enabled(m.data):
        parser.error("内置 admin 已停用，请通过其他管理员恢复")
    password = ""
    if args.action == "reset-password":
        method, action = "password", "宿主机重置管理员密码"
        password = getpass("新密码（12 至 256 位）: ")
        if not valid_password(password) or password != getpass("再次输入新密码: "):
            parser.error("密码不符合要求或两次输入不一致")
    else:
        method, action = "factor", "宿主机解除管理员双因素绑定"
        if input("将清除 admin 的 2FA 和恢复码，输入 RESET admin 确认: ") != "RESET admin":
            parser.error("已取消")
    with transaction(m.data) as db:
        change(m, db, "admin", method, password)
    audit(m, "admin", action, "docker-cli")
    print(action + "成功，全部浏览器会话已失效。")


if __name__ == "__main__":
    main()
