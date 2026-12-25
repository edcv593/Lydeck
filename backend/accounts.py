"""Single administrator sign-in with revocable browser sessions."""
import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from datetime import timedelta
from urllib.parse import urlsplit

from flask import g, abort, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
import brand

DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


def register(app, data, initial, revision):
    path = data / "account.sqlite"
    with closing(brand.connect_db(path)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY, secret BLOB, password TEXT);
        CREATE TABLE IF NOT EXISTS sessions (digest TEXT PRIMARY KEY, expires INTEGER);
        """)
        db.execute("INSERT OR IGNORE INTO account VALUES(1,?,NULL)", (secrets.token_bytes(32),))
        app.secret_key = db.execute("SELECT secret FROM account WHERE id=1").fetchone()[0]
    path.chmod(0o600)
    app.config.update(SESSION_COOKIE_NAME="dm_session", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SECURE=os.getenv("DM_SECURE_COOKIE")=="1",
                      SESSION_REFRESH_EACH_REQUEST=False, PERMANENT_SESSION_LIFETIME=timedelta(days=30))
    failures = {}
    gate = threading.Lock()

    def digest():
        return hashlib.sha256(session.get("sid","").encode()).hexdigest()

    def totp_state(uname=None):
        reader = app.config.get("DM_TOTP_STATE")
        if not reader:
            return {"enabled": False}
        target = str(uname or session.get("username", "admin") or "admin").strip().lower()
        try:
            return reader(target)
        except TypeError:
            return reader()

    def any_totp_enabled():
        checker = app.config.get("DM_ANY_TOTP_ENABLED")
        if checker:
            return bool(checker())
        return bool(totp_state("admin").get("enabled"))

    def admin_account_enabled():
        checker = app.config.get("DM_ADMIN_ENABLED")
        return bool(checker()) if checker else True

    def set_admin_password(new_password):
        hashed = generate_password_hash(new_password, method="scrypt:32768:8:1")
        with closing(brand.connect_db(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE account SET password=? WHERE id=1", (hashed,))
            db.execute("DELETE FROM sessions WHERE digest != ?", (digest(),))

    def factor_generation(state):
        if not state.get("enabled"):
            return None
        return hmac.new(app.secret_key, ("totp:" + state["secret"]).encode(), hashlib.sha256).hexdigest()

    def mark_factor_verified(state):
        generation = factor_generation(state)
        if generation:
            session["factor_generation"] = generation
        else:
            session.pop("factor_generation", None)

    def revoke_other_sessions():
        with closing(brand.connect_db(path)) as db, db:
            db.execute("DELETE FROM sessions WHERE digest != ?", (digest(),))

    app.config["DM_MARK_FACTOR_VERIFIED"] = mark_factor_verified
    app.config["DM_REVOKE_OTHER_SESSIONS"] = revoke_other_sessions
    app.config["DM_SET_ADMIN_PASSWORD"] = set_admin_password

    def valid_session():
        if not session.get("sid"):
            return False
        uname = session.get("username", "admin")
        if uname == "admin":
            if not admin_account_enabled():
                return False
        else:
            lookup = app.config.get("DM_SUBUSER_LOOKUP")
            sub = lookup(uname) if lookup else None
            if not sub or not sub.get("enabled", True):
                return False
            session["role"] = sub.get("role", "viewer")
        generation = factor_generation(totp_state(uname))
        if generation is not None and not hmac.compare_digest(session.get("factor_generation", ""), generation):
            return False
        with closing(brand.connect_db(path)) as db:
            return bool(db.execute("SELECT 1 FROM sessions WHERE digest=? AND expires>?",
                                   (digest(),time.time())).fetchone())

    def verify(name, value, code=""):
        with gate, closing(brand.connect_db(path)) as db:
            now = time.monotonic()
            ip = request.remote_addr
            if len(failures)>=512:
                for k in list(failures):
                    if not failures[k] or failures[k][-1]<=now-60:
                        failures.pop(k)
                if len(failures)>=512 and ip not in failures:
                    return 429
            recent = failures.setdefault(ip,deque())
            while recent and recent[0]<=now-60:
                recent.popleft()
            if len(recent)>=8:
                return 429
            uname = str(name or "").strip().lower()
            stored = db.execute("SELECT password FROM account WHERE id=1").fetchone()[0]
            if uname=="admin" and admin_account_enabled() and len(value)<=4096 and (
                    check_password_hash(stored,value) if stored else
                    hmac.compare_digest(value.encode(),initial.encode())):
                state = totp_state("admin")
                if not state.get("enabled") or app.config["DM_VERIFY_TOTP"](state["secret"], code):
                    g.verified_hash=stored
                    g.verified_factor=state
                    g.verified_user={"username": "admin", "role": "admin"}
                    failures.pop(ip,None)
                    return 200
            elif uname and uname!="admin" and len(value)<=4096:
                sub_auth = app.config.get("DM_AUTH_SUBUSER")
                sub = sub_auth(uname, value) if sub_auth else None
                if sub:
                    state = totp_state(uname)
                    if not state.get("enabled") or app.config["DM_VERIFY_TOTP"](state["secret"], code):
                        g.verified_hash=None
                        g.verified_factor=state
                        g.verified_user=sub
                        failures.pop(ip,None)
                        return 200
            recent.append(now)
            return 401

    def csrf():
        session.setdefault("csrf",secrets.token_hex(32))
        if request.method=="POST":
            token = request.form.get("csrf", "") or request.headers.get("X-CSRF-Token", "")
            if not token and request.is_json:
                body = request.get_json(silent=True)
                if isinstance(body, dict) and isinstance(body.get("csrf"), str):
                    token = body["csrf"]
            if not hmac.compare_digest(token.encode(), session["csrf"].encode()):
                abort(403)

    @app.before_request
    def authenticate():
        if request.endpoint in ("static", "api_agent_install", "api_agent_register", "wecom_callback"):
            return
        if request.endpoint in ("login", "recover_account"):
            csrf()
            return
        logged=valid_session()
        if not logged:
            # Keep scripted clients working without browser Basic challenges.
            auth=request.authorization
            if auth and auth.type=="basic" and not request.headers.get("Sec-Fetch-Mode") and request.endpoint not in ("account","logout"):
                auth_user = str(auth.username or "").strip().lower()
                if totp_state(auth_user).get("enabled"):
                    return {"message":"已开启两步验证，请从登录页登录。"},401
                status=verify(auth.username,auth.password or "")
                if status!=200:
                    return {"message":"认证失败或请求过于频繁"},status
                g.current_user = g.verified_user["username"]
                g.current_role = g.verified_user["role"]
            elif request.method=="GET" and "text/html" in request.headers.get("Accept","") and request.headers.get("X-Requested-With")!="XMLHttpRequest":
                return redirect(url_for("login",next=request.full_path.rstrip("?")))
            else:
                return {"message":"登录已过期，请重新登录。"},401
        csrf()

    @app.after_request
    def private(response):
        if request.endpoint!="static":
            response.headers["Cache-Control"]="no-store"
            response.headers["X-Frame-Options"]="DENY"
            response.headers["X-Content-Type-Options"]="nosniff"
            response.headers["Referrer-Policy"]="same-origin"
            response.headers.setdefault("Content-Security-Policy", DEFAULT_CSP)
        return response

    def screen(mode, message="", code=200):
        uname = session.get("username", "admin")
        return render_template("account.html", mode=mode, message=message, panel_revision=revision,
                               username=uname,
                               role=session.get("role", "admin"),
                               totp_required=mode == "login" and any_totp_enabled(),
                               user_totp_enabled=mode != "login" and totp_state(uname).get("enabled", False)),code

    @app.route("/login",methods=["GET","POST"])
    def login():
        target=request.args.get("next") or "/"
        if (not target.startswith("/") or target.startswith("//") or "\\" in target
                or not target.isprintable() or urlsplit(target).netloc):
            target="/"
        if valid_session():
            return redirect(target)
        if request.method=="GET":
            return screen("login")
        status=verify(request.form.get("username"),request.form.get("password",""),request.form.get("otp",""))
        if status!=200:
            return screen("login","尝试次数过多，请稍后再试。" if status==429 else "用户名、密码或动态验证码有误，请重试。",status)
        remember=request.form.get("remember")=="1"
        session.clear()
        session.permanent=remember
        session.update(sid=secrets.token_urlsafe(32),csrf=secrets.token_hex(32),
                       username=g.verified_user["username"],role=g.verified_user["role"])
        mark_factor_verified(g.verified_factor)
        with closing(brand.connect_db(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if g.verified_user["username"]=="admin" and db.execute("SELECT password FROM account WHERE id=1").fetchone()[0]!=g.verified_hash:
                session.clear()
                return redirect(url_for("login"),303)
            if (totp_state(g.verified_user["username"]) != g.verified_factor or
                    (g.verified_user["username"] != "admin" and not app.config["DM_AUTH_SUBUSER"](
                        g.verified_user["username"], request.form.get("password","")))):
                session.clear()
                return redirect(url_for("login"),303)
            db.execute("DELETE FROM sessions WHERE expires<=?",(time.time(),))
            db.execute("INSERT INTO sessions VALUES(?,?)",(digest(),int(time.time())+(2592000 if remember else 43200)))
        return redirect(target,303)

    @app.post("/logout")
    def logout():
        with closing(brand.connect_db(path)) as db, db:
            db.execute("DELETE FROM sessions WHERE digest=?",(digest(),))
        session.clear()
        return redirect(url_for("login"),303)

    @app.route("/account",methods=["GET","POST"])
    def account():
        if request.method=="GET":
            return screen("account")
        uname = session.get("username", "admin")
        role = session.get("role", "admin")
        if role != "admin":
            return screen("account","仅系统管理员可在此修改密码，请联系管理员在「安全与权限」页调整密码。",403)
        old=request.form.get("current","")
        new=request.form.get("new","")
        min_len = 12 if uname == "admin" else 8
        if not min_len<=len(new)<=256 or new==old or not new.strip():
            return screen("account",f"请使用 {min_len} 至 256 个字符的新密码，与当前密码不同。",400)
        if new!=request.form.get("confirm"):
            return screen("account","两次输入的新密码不一致。",400)
        if uname == "admin":
            status=verify("admin",old,request.form.get("otp",""))
            if status!=200:
                return screen("account","尝试次数过多，请稍后再试。" if status==429 else "当前密码或动态验证码有误。",status)
            hashed=generate_password_hash(new,method="scrypt:32768:8:1")
            with closing(brand.connect_db(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM sessions WHERE digest=? AND expires>?",(digest(),time.time())).fetchone():
                    abort(403)
                db.execute("UPDATE account SET password=? WHERE id=1",(hashed,))
                db.execute("DELETE FROM sessions")
        else:
            sub_auth = app.config.get("DM_AUTH_SUBUSER")
            if not (sub_auth and sub_auth(uname, old)):
                return screen("account","当前密码有误。",401)
            setter = app.config.get("DM_SET_SUBUSER_PASSWORD")
            if not setter:
                return screen("account","当前环境不支持修改子账户密码。",500)
            setter(uname, new)
            with closing(brand.connect_db(path)) as db, db:
                db.execute("DELETE FROM sessions")
        session.clear()
        return redirect(url_for("login",changed=1),303)

