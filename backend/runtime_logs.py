"""Admin-only, bounded runtime journal and read-only views over existing records."""
from contextlib import closing
import logging
from pathlib import Path
import re
import sqlite3
import time

from flask import abort, g, jsonify, render_template, request, session

import automation_ops
import delivery

JOURNAL = "runtime-logs.sqlite"
SOURCES = {"system": "系统运行", "docker": "Docker 操作", "pull": "镜像拉取",
           "schedule": "定时任务", "delivery": "通知投递", "audit": "操作审计"}
_SENSITIVE = re.compile(
    r"authorization|cookie|bearer\s|basic\s|(?:password|passwd|passphrase|secret|token|key|"
    r"credentials?|signature|session|csrf|密钥|密码|令牌|私钥|凭据)[\"']?\s*[:=： ]"
    r"|-----BEGIN|(?:gh[pousr]_|github_pat_|tk_)[\w-]{8,}", re.I)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")


def _safe(value):
    line = " ".join(str(value or "").split())
    if _SENSITIVE.search(line):
        return "[敏感内容已隐藏]"
    line = _URL.sub("[地址已隐藏]", line)
    return re.sub(r"[a-zA-Z0-9_+=-]{32,}", "[已隐藏]", line)[:480]


def _record(data, source, level, title, detail, *, started=0, action="", failures=0):
    """Recording must never abort an operation, or log recursively on failure."""
    try:
        stamp = int(time.time())
        with closing(sqlite3.connect(Path(data) / JOURNAL, timeout=.25)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS entries(
                id INTEGER PRIMARY KEY, stamp INTEGER, source TEXT, level TEXT,
                title TEXT, detail TEXT, started INTEGER, action TEXT, failures INTEGER)""")
            db.execute("""INSERT INTO entries(stamp,source,level,title,detail,started,action,failures)
                          VALUES(?,?,?,?,?,?,?,?)""",
                       (stamp, source, level, _safe(title), _safe(detail), started, action, failures))
            db.execute("DELETE FROM entries WHERE id <= (SELECT max(id)-5000 FROM entries)")
    except (sqlite3.Error, OSError):
        pass


def record_schedule(data, action, started, failures, result):
    title = "定时更新检查" if action == "scheduled" else "周期镜像检查"
    level = "error" if failures or "未完成" in result else "ok"
    _record(data, "schedule", level, title, result, started=int(started), action=action, failures=failures)


def _read(data, filename, sql):
    path = Path(data) / filename
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
        return db.execute(sql).fetchall()


def latest_schedule(data):
    try:
        rows = _read(data, JOURNAL, """SELECT started,stamp,action,failures,detail
                       FROM entries WHERE source='schedule' ORDER BY id DESC LIMIT 1""")
    except (sqlite3.Error, OSError):
        return {}
    return dict(zip(("started", "stamp", "action", "failures", "result"), rows[0])) if rows else {}


class _JournalHandler(logging.Handler):
    def __init__(self, module):
        super().__init__(level=logging.INFO)
        self.module = module

    def emit(self, record):
        try:
            if record.name != self.module.app.logger.name:
                if record.name != "root" or record.module not in {"delivery", "monitor", "storage"}:
                    return
            level = "error" if record.levelno >= logging.ERROR else "warn" if record.levelno >= logging.WARNING else "ok"
            # Never persist stack traces, request bodies or raw exception strings.
            if isinstance(record.args, tuple) and any(isinstance(arg, BaseException) for arg in record.args):
                args = tuple(type(arg).__name__ if isinstance(arg, BaseException) else arg for arg in record.args)
                message = (str(record.msg) % args).partition("\n")[0]
            else:
                message = record.getMessage().partition("\n")[0]
            if record.exc_info and record.exc_info[0]:
                message += " · " + record.exc_info[0].__name__
            _record(self.module.data, "system", level, record.module, message)
        except Exception:
            pass


def collect(data):
    rows, unavailable = [], []

    def read(filename, sql, label):
        try:
            return _read(data, filename, sql)
        except (sqlite3.Error, OSError):
            unavailable.append(label)
            return []

    def add(stamp, source, level, title, detail):
        rows.append(dict(stamp=int(stamp or 0), source=source, level=level,
                         title=_safe(title), detail=_safe(detail)))

    for stamp, source, level, title, detail, started in read(
            JOURNAL, "SELECT stamp,source,level,title,detail,started FROM entries ORDER BY id DESC LIMIT 500", "运行记录"):
        if started:
            detail += f" · 耗时 {max(0, stamp-started)} 秒"
        add(stamp, source, level, title, detail)
    for stamp, action, project, status, message, job in read(
            "update-jobs.sqlite", "SELECT started,action,project,status,message,id FROM jobs ORDER BY id DESC LIMIT 300",
            "镜像任务"):
        level = "error" if status == "失败" else "ok" if status in ("成功", "无需更新") else "warn"
        summary, _, trace = str(message or "").partition(" · 拉取路径 ")
        title = f"#{job} {action} · {project}"
        add(stamp, "docker", level, title, f"{status} · {summary}")
        if trace:
            add(stamp, "pull", "ok" if trace.endswith("成功") else "warn", title, trace)
    for stamp, channel, event, ok, reason in read(
            "delivery.sqlite", "SELECT stamp,channel,event,ok,reason FROM attempts ORDER BY id DESC LIMIT 100", "通知投递"):
        title = delivery.ALL_CHANNELS.get(channel, "其他") + " · " + delivery.EVENTS.get(event, "测试通知")
        add(stamp, "delivery", "warn" if ok is None else "ok" if ok else "error",
            title, reason or ("已跳过" if ok is None else "已接受" if ok else "失败"))
    for stamp, category, action, target, status, detail in read(
            "audit.sqlite", "SELECT stamp,category,action,target,status,detail FROM audit_events ORDER BY id DESC LIMIT 300",
            "操作审计"):
        source = "schedule" if category == "task" else "audit"
        add(stamp, source, status, action, " · ".join(filter(None, [target, detail])))
    rows.sort(key=lambda row: row["stamp"], reverse=True)
    return rows, unavailable


def register(m):
    app = m.app
    if not app.testing:
        root = logging.getLogger()
        for old in tuple(root.handlers):
            if isinstance(old, _JournalHandler):
                root.removeHandler(old)
        handler = _JournalHandler(m)
        root.addHandler(handler)
        if not app.logger.propagate:
            app.logger.addHandler(handler)

    def admin():
        if (getattr(g, "current_role", None) or session.get("role")) != "admin":
            abort(403)

    @app.after_request
    def record_operation(response):
        if not app.testing and (getattr(g, "current_role", None) or session.get("role")) == "admin":
            route = request.url_rule
            if request.path.startswith(("/docker/", "/workbench/", "/containers/", "/container/")):
                if response.status_code >= 400 or request.method in ("POST", "DELETE", "PATCH", "PUT"):
                    # Store the route template only, never user-supplied path parameters.
                    _record(m.data, "docker", "error" if response.status_code >= 400 else "ok",
                            request.method + " " + (route.rule if route else "未匹配的路由"),
                            f"HTTP {response.status_code}")
        return response

    @app.get("/runtime-logs")
    def runtime_logs():
        admin()
        return render_template("runtime_logs.html", panel_revision=m.panel_revision, sources=SOURCES)

    @app.get("/runtime-logs/entries")
    def runtime_entries():
        admin()
        rows, unavailable = collect(m.data)
        return jsonify(rows=rows, unavailable=unavailable)

    @app.post("/runtime-logs/cleanup")
    def runtime_cleanup():
        admin()
        days = request.form.get("days")
        if days not in ("7", "14", "30", "90") or request.form.get("confirm") != "cleanup":
            return jsonify(message="请选择保留天数并确认清理"), 400
        count = 0
        path = m.data / JOURNAL
        if path.is_file():
            try:
                with closing(sqlite3.connect(path, timeout=2)) as db, db:
                    count = db.execute("DELETE FROM entries WHERE stamp < ?",
                                       (int(time.time()) - int(days)*86400,)).rowcount
            except sqlite3.Error:
                return jsonify(message="日志暂不可用，请稍后重试"), 503
        actor = getattr(g, "current_user", None) or session.get("username", "admin")
        automation_ops.record_audit(m.data, actor, "system",
                                    "清理运行日志", detail=f"保留 {days} 天，清理 {count} 条")
        return jsonify(removed=count, message=f"已清理 {count} 条运行日志")
