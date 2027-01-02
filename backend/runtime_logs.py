"""Admin-only, bounded runtime journal and read-only views over existing records."""
from contextlib import closing
import csv
import io
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time

from flask import Response, abort, g, jsonify, render_template, request, session

import automation_ops
import delivery
import log_diagnostics

JOURNAL = "runtime-logs.sqlite"
SOURCES = {
    "system": "系统运行",
    "container": "容器异常",
    "scan": "镜像检测",
    "docker": "Docker 操作",
    "pull": "镜像拉取",
    "recovery": "恢复与探针",
    "relay": "云加速状态",
    "schedule": "定时任务",
    "delivery": "通知投递",
    "audit": "操作审计",
}
CATEGORIES = {
    "runtime": "运行状态",
    "container": "容器与健康",
    "image": "镜像与更新",
    "network": "网络与云加速",
    "automation": "调度与审计",
    "notification": "通知投递",
}
_SOURCE_CATEGORY = {
    "system": "runtime",
    "container": "container",
    "recovery": "container",
    "scan": "image",
    "docker": "image",
    "pull": "image",
    "relay": "network",
    "schedule": "automation",
    "audit": "automation",
    "delivery": "notification",
}
_SENSITIVE = re.compile(
    r"authorization|cookie|bearer\s|basic\s|(?:password|passwd|passphrase|secret|token|key|"
    r"credentials?|signature|session|csrf|密钥|密码|令牌|私钥|凭据)[\"']?\s*[:=： ]"
    r"|-----BEGIN|(?:gh[pousr]_|github_pat_|tk_)[\w-]{8,}", re.I)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_REDOS_RE = re.compile(r"\([^)]*[*+][^)]*\)\s*[*+{]|\\[1-9]|\(\?(?!:)")
_CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")
_ACTIVE_VERSION = ""
_MAX_REGEX_LEN = 128
_MAX_EXPORT_ROWS = 2000


def current_version(explicit=None):
    """Resolve active LyDeck version without importing backend/app.py."""
    if explicit:
        return str(explicit).strip()
    if _ACTIVE_VERSION:
        return _ACTIVE_VERSION
    env_ver = str(os.getenv("APP_VERSION", "") or "").strip()
    if env_ver:
        return env_ver
    try:
        import release_hardening
        ver = str(getattr(release_hardening, "PANEL_VERSION", "") or "").strip()
        if ver:
            return ver
    except Exception:
        pass
    return "unknown"


def _safe(value):
    line = " ".join(str(value or "").split())
    if _SENSITIVE.search(line):
        return "[敏感内容已隐藏]"
    line = _URL.sub("[地址已隐藏]", line)
    return re.sub(r"[a-zA-Z0-9_+=-]{32,}", "[已隐藏]", line)[:480]


def _ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS entries(
        id INTEGER PRIMARY KEY, stamp INTEGER, source TEXT, level TEXT,
        title TEXT, detail TEXT, started INTEGER, action TEXT, failures INTEGER,
        app_version TEXT DEFAULT '', diag_code TEXT DEFAULT '', category TEXT DEFAULT '')""")
    existing = {row[1] for row in db.execute("PRAGMA table_info(entries)").fetchall()}
    for col in ("app_version", "diag_code", "category"):
        if col not in existing:
            db.execute(f"ALTER TABLE entries ADD COLUMN {col} TEXT DEFAULT ''")


def _record(data, source, level, title, detail, *, started=0, action="", failures=0,
            app_version=None, category="", diag_code=None):
    """Recording must never abort an operation, or log recursively on failure."""
    try:
        stamp = int(time.time())
        ver = current_version(app_version)
        cat = category or _SOURCE_CATEGORY.get(source, "runtime")
        code = diag_code if diag_code is not None else log_diagnostics.classify_code(
            title, detail, source=source, level=level)
        with closing(sqlite3.connect(Path(data) / JOURNAL, timeout=.25)) as db, db:
            _ensure_schema(db)
            db.execute("""INSERT INTO entries(
                          stamp,source,level,title,detail,started,action,failures,
                          app_version,diag_code,category)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                       (stamp, source, level, _safe(title), _safe(detail),
                        started, action, failures, ver, str(code or ""), cat))
            db.execute("DELETE FROM entries WHERE id <= (SELECT max(id)-5000 FROM entries)")
    except (sqlite3.Error, OSError):
        pass


def record_schedule(data, action, started, failures, result, *, app_version=None):
    title = "定时更新检查" if action == "scheduled" else "周期镜像检查"
    level = "error" if failures or "未完成" in str(result or "") else "ok"
    cat = "automation" if action == "scheduled" else "image"
    _record(data, "schedule", level, title, result, started=int(started),
            action=action, failures=failures, app_version=app_version, category=cat)


def record_scan(data, target, status, detail="", *, failures=0, app_version=None):
    """Record an image check/scan event under the scan source."""
    level = "error" if failures or "失败" in str(status or "") else "warn" if "跳过" in str(status or "") else "ok"
    title = f"镜像检测 · {target}" if target else "镜像检测"
    body = " · ".join(filter(None, [str(status or ""), str(detail or "")]))
    _record(data, "scan", level, title, body, action="scan", failures=int(failures or 0),
            app_version=app_version, category="image")


def record_container_issue(data, container_name, detail, *, level="error", app_version=None):
    """Record a Docker container abnormal state or health failure."""
    lvl = level if level in ("error", "warn", "ok") else "error"
    title = f"容器异常 · {container_name}" if container_name else "容器异常"
    _record(data, "container", lvl, title, detail, action="container",
            failures=1 if lvl == "error" else 0, app_version=app_version, category="container")


def record_recovery(data, target, result, detail="", *, level="warn", app_version=None):
    """Record an automatic recovery or business probe outcome."""
    lvl = level if level in ("error", "warn", "ok") else "warn"
    title = f"恢复与探针 · {target}" if target else "恢复与探针"
    body = " · ".join(filter(None, [str(result or ""), str(detail or "")]))
    _record(data, "recovery", lvl, title, body, action="recovery",
            failures=1 if lvl == "error" else 0, app_version=app_version, category="container")


def record_relay(data, endpoint, status_code=0, message="", *, ok=None, app_version=None):
    """Record Cloud Relay request status without persisting secrets or full URLs."""
    code_int = int(status_code or 0)
    if ok is True:
        level = "ok"
    elif code_int in (429,) or ok is None:
        level = "warn"
    else:
        level = "error"
    label = str(endpoint or "relay").strip()[:64]
    title = f"Cloud Relay · {label}"
    parts = []
    if code_int:
        parts.append(f"HTTP {code_int}")
    if message:
        parts.append(str(message))
    elif ok is True:
        parts.append("请求成功")
    detail = " · ".join(parts)
    _record(data, "relay", level, title, detail, action="relay",
            failures=1 if level == "error" else 0, app_version=app_version, category="network")


def _open_ro(data, filename):
    path = Path(data) / filename
    if not path.is_file():
        return None
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)


def _read(data, filename, sql):
    db = _open_ro(data, filename)
    if db is None:
        return []
    with closing(db):
        return db.execute(sql).fetchall()


def _table_exists(db, table):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _table_columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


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
            ver = getattr(self.module, "APP_VERSION", None)
            _record(self.module.data, "system", level, record.module, message, app_version=ver)
        except Exception:
            pass


def _version_scope(row_version, active_version):
    rv = str(row_version or "").strip()
    if not rv:
        return "untracked"
    if rv == active_version:
        return "current"
    return "history"


def _make_row(stamp, source, level, title, detail, *, active_version,
              app_version="", category="", diag_code=""):
    src = source if source in SOURCES else "system"
    cat = category if category in CATEGORIES else _SOURCE_CATEGORY.get(src, "runtime")
    safe_title = _safe(title)
    safe_detail = _safe(detail)
    ts = int(stamp or 0)
    ver = str(app_version or "").strip()
    diag = log_diagnostics.classify(
        safe_title, safe_detail, source=src, level=level, stamp=ts, hint_code=diag_code)
    return {
        "stamp": ts,
        "source": src,
        "category": cat,
        "level": level,
        "title": safe_title,
        "detail": safe_detail,
        "app_version": ver,
        "version_scope": _version_scope(ver, active_version),
        "diag_code": diag["code"] if diag else "",
        "diag_label": diag["label"] if diag else "",
        "fingerprint": diag["fingerprint"] if diag else "",
        "diagnostic": diag,
    }


def collect(data, app_version=None):
    """Collect and enrich redacted entries across all local runtime SQLite sources."""
    active_ver = current_version(app_version)
    rows, unavailable = [], []

    def read_db(filename, label, loader):
        try:
            db = _open_ro(data, filename)
            if db is None:
                return
            with closing(db):
                loader(db)
        except (sqlite3.Error, OSError):
            unavailable.append(label)

    def add(stamp, source, level, title, detail, **extra):
        rows.append(_make_row(stamp, source, level, title, detail,
                              active_version=active_ver, **extra))

    def load_journal(db):
        if not _table_exists(db, "entries"):
            return
        cols = _table_columns(db, "entries")
        has_ver = "app_version" in cols
        has_code = "diag_code" in cols
        has_cat = "category" in cols
        sel = [
            "stamp", "source", "level", "title", "detail", "started", "action",
            "app_version" if has_ver else "''",
            "diag_code" if has_code else "''",
            "category" if has_cat else "''",
        ]
        sql = f"SELECT {','.join(sel)} FROM entries ORDER BY id DESC LIMIT 500"
        for stamp, source, level, title, detail, started, action, ver, dcode, cat in db.execute(sql):
            if started:
                detail = f"{detail} · 耗时 {max(0, int(stamp or 0) - int(started))} 秒"
            if not cat and source == "schedule" and action == "check":
                cat = "image"
            add(stamp, source, level, title, detail, app_version=ver, diag_code=dcode, category=cat)

    def load_jobs(db):
        if not _table_exists(db, "jobs"):
            return
        for stamp, action, project, status, message, job in db.execute(
                "SELECT started,action,project,status,message,id FROM jobs ORDER BY id DESC LIMIT 300"):
            level = "error" if status == "失败" else "ok" if status in ("成功", "无需更新") else "warn"
            summary, _, trace = str(message or "").partition(" · 拉取路径 ")
            title = f"#{job} {action} · {project}"
            action_text = str(action or "")
            job_source = "scan" if ("检查" in action_text or "检测" in action_text) else "docker"
            add(stamp, job_source, level, title, f"{status} · {summary}")
            if trace:
                add(stamp, "pull", "ok" if trace.endswith("成功") else "warn", title, trace)

    def load_delivery(db):
        if not _table_exists(db, "attempts"):
            return
        for stamp, channel, event, ok, reason in db.execute(
                "SELECT stamp,channel,event,ok,reason FROM attempts ORDER BY id DESC LIMIT 100"):
            title = delivery.ALL_CHANNELS.get(channel, "其他") + " · " + delivery.EVENTS.get(event, "测试通知")
            add(stamp, "delivery", "warn" if ok is None else "ok" if ok else "error",
                title, reason or ("已跳过" if ok is None else "已接受" if ok else "失败"))

    def load_audit(db):
        if not _table_exists(db, "audit_events"):
            return
        for stamp, category, action, target, status, detail in db.execute(
                "SELECT stamp,category,action,target,status,detail FROM audit_events ORDER BY id DESC LIMIT 300"):
            source = "schedule" if category == "task" else "recovery" if category == "recovery" else "audit"
            add(stamp, source, status, action, " · ".join(filter(None, [target, detail])))

    def load_business_health(db):
        if _table_exists(db, "events"):
            for stamp, name, detail, action in db.execute(
                    "SELECT stamp,name,detail,action FROM events ORDER BY stamp DESC LIMIT 200"):
                act = str(action or "")
                level = "error" if act in ("failure", "timeout") else "ok" if act in ("recovered", "verified") else "warn"
                title = f"业务探针 · {name}" if name else "业务探针"
                add(stamp, "recovery", level, title, " · ".join(filter(None, [act, detail])))
        if _table_exists(db, "current"):
            for name, stamp, payload in db.execute("SELECT name,stamp,payload FROM current ORDER BY stamp DESC LIMIT 200"):
                try:
                    info = json.loads(payload) if payload else {}
                except (TypeError, ValueError):
                    continue
                if not isinstance(info, dict):
                    continue
                running = info.get("running", True)
                unhealthy = bool(info.get("unhealthy"))
                ok_flag = info.get("ok")
                if ok_flag is False or unhealthy or running is False:
                    level = "error" if (unhealthy or running is False) else "warn"
                    parts = [str(info.get("note") or ""), str(info.get("cause") or ""), str(info.get("hold") or "")]
                    add(stamp, "container", level, f"容器异常 · {name}",
                        " · ".join(p for p in parts if p) or "容器健康状态异常")

    def load_update_recovery(db):
        if _table_exists(db, "events"):
            for stamp, name, reason, result in db.execute(
                    "SELECT stamp,name,reason,result FROM events ORDER BY id DESC LIMIT 100"):
                level = "ok" if result == "恢复验证通过" else "error" if reason else "warn"
                title = f"更新恢复 · {name}" if name else "更新恢复"
                add(stamp, "recovery", level, title, " · ".join(filter(None, [reason, result])))

    def load_adoption_history(db):
        if not _table_exists(db, "adoption_history"):
            return
        for name, ref, details_raw, stamp in db.execute(
                "SELECT name,ref,details,stamp FROM adoption_history ORDER BY id DESC LIMIT 50"):
            changed = False
            try:
                items = json.loads(details_raw) if details_raw else []
                if isinstance(items, list):
                    changed = any(isinstance(it, dict) and it.get("changed") for it in items)
            except (TypeError, ValueError):
                changed = False
            level = "warn" if changed else "ok"
            detail = f"检测到接管身份/配置漂移 · {ref}" if changed else str(ref or "基线记录")
            add(stamp, "container", level, f"接管基线 · {name}", detail)

    read_db(JOURNAL, "运行记录", load_journal)
    read_db("update-jobs.sqlite", "镜像任务", load_jobs)
    read_db("delivery.sqlite", "通知投递", load_delivery)
    read_db("audit.sqlite", "操作审计", load_audit)
    read_db("business_health.sqlite", "业务探针", load_business_health)
    read_db("update_recovery.sqlite", "更新恢复", load_update_recovery)
    read_db("center.sqlite", "接管历史", load_adoption_history)

    rows.sort(key=lambda row: row["stamp"], reverse=True)
    return rows, unavailable


def compile_safe_regex(pattern):
    """Compile a bounded search regex while rejecting ReDoS-prone constructs."""
    raw = str(pattern or "")
    if len(raw) > _MAX_REGEX_LEN:
        raise ValueError(f"正则长度不能超过 {_MAX_REGEX_LEN} 个字符")
    if _REDOS_RE.search(raw):
        raise ValueError("正则表达式过于复杂，请简化后重试")
    try:
        return re.compile(raw, re.I)
    except re.error as exc:
        raise ValueError("正则表达式语法错误") from exc


def filter_rows(rows, *, source="", category="", level="", version="", diag="",
                since=0, until=0, query="", use_regex=False):
    """Filter collected rows by source, category, level, version, time, and keyword/regex."""
    sources = {s.strip() for s in str(source or "").split(",") if s.strip()}
    cat = str(category or "").strip()
    lvl = str(level or "").strip()
    ver = str(version or "").strip()
    dcode = str(diag or "").strip()
    since_ts = int(since or 0)
    until_ts = int(until or 0)
    q = str(query or "").strip()
    regex = compile_safe_regex(q) if (use_regex and q) else None
    needle = q.lower() if (q and not use_regex) else ""

    out = []
    for row in rows:
        if sources and row["source"] not in sources:
            continue
        if cat and row["category"] != cat:
            continue
        if lvl and row["level"] != lvl:
            continue
        if ver:
            if ver in ("current", "history", "untracked"):
                if row["version_scope"] != ver:
                    continue
            elif row["app_version"] != ver:
                continue
        if dcode and row["diag_code"] != dcode:
            continue
        if since_ts and row["stamp"] < since_ts:
            continue
        if until_ts and row["stamp"] > until_ts:
            continue
        if regex is not None:
            haystack = f"{row['title']} {row['detail']} {row['diag_label']}"
            if not regex.search(haystack):
                continue
        elif needle:
            haystack = f"{row['title']} {row['detail']} {row['diag_label']}".lower()
            if needle not in haystack:
                continue
        out.append(row)
    return out


def _csv_cell(value):
    text = str(value or "")
    if text and text[0] in _CSV_DANGER:
        return "'" + text
    return text


def _version_counts(rows):
    counts = {"current": 0, "history": 0, "untracked": 0}
    for row in rows:
        scope = row.get("version_scope", "untracked")
        counts[scope] = counts.get(scope, 0) + 1
    return counts


def _parse_filter_params(args):
    since = 0
    until = 0
    raw_days = str(args.get("days") or "").strip()
    if raw_days:
        try:
            days = max(0, min(365, float(raw_days)))
            if days > 0:
                since = int(time.time() - days * 86400)
        except ValueError:
            raise ValueError("days 参数无效")
    for name in ("since", "until"):
        raw = str(args.get(name) or "").strip()
        if raw:
            try:
                val = max(0, int(raw))
            except ValueError:
                raise ValueError(f"{name} 参数无效")
            if name == "since":
                since = max(since, val)
            else:
                until = val
    use_regex = str(args.get("regex") or "").strip().lower() in ("1", "true", "yes")
    limit = 0
    raw_limit = str(args.get("limit") or "").strip()
    if raw_limit:
        try:
            limit = max(1, min(_MAX_EXPORT_ROWS, int(raw_limit)))
        except ValueError:
            raise ValueError("limit 参数无效")
    return {
        "source": args.get("source", ""),
        "category": args.get("category", ""),
        "level": args.get("level", ""),
        "version": args.get("version", ""),
        "diag": args.get("diag", ""),
        "since": since,
        "until": until,
        "query": args.get("q", ""),
        "use_regex": use_regex,
    }, limit


def register(m):
    global _ACTIVE_VERSION
    _ACTIVE_VERSION = str(getattr(m, "APP_VERSION", "") or "").strip()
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
                            f"HTTP {response.status_code}",
                            app_version=getattr(m, "APP_VERSION", None))
        return response

    @app.get("/runtime-logs")
    def runtime_logs():
        admin()
        return render_template(
            "runtime_logs.html",
            panel_revision=m.panel_revision,
            sources=SOURCES,
            categories=CATEGORIES,
            diagnostic_rules=log_diagnostics.RULES,
            active_version=current_version(getattr(m, "APP_VERSION", None)),
        )

    @app.get("/runtime-logs/entries")
    def runtime_entries():
        admin()
        active_ver = current_version(getattr(m, "APP_VERSION", None))
        try:
            filters, limit = _parse_filter_params(request.args)
            rows, unavailable = collect(m.data, app_version=active_ver)
            filtered = filter_rows(rows, **filters)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        total = len(filtered)
        truncated = bool(limit and total > limit)
        if limit:
            filtered = filtered[:limit]
        return jsonify(
            rows=filtered,
            unavailable=unavailable,
            current_version=active_ver,
            sources=SOURCES,
            categories=CATEGORIES,
            total=total,
            truncated=truncated,
            version_counts=_version_counts(filtered),
            diagnostics=log_diagnostics.summarize_issues(filtered),
        )

    @app.get("/runtime-logs/export")
    def runtime_export():
        admin()
        active_ver = current_version(getattr(m, "APP_VERSION", None))
        fmt = str(request.args.get("format") or "json").strip().lower()
        if fmt not in ("json", "ndjson", "csv"):
            return jsonify(message="仅支持 json、ndjson 或 csv 导出"), 400
        try:
            filters, limit = _parse_filter_params(request.args)
            rows, _ = collect(m.data, app_version=active_ver)
            filtered = filter_rows(rows, **filters)[: (limit or _MAX_EXPORT_ROWS)]
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        stamp = int(time.time())
        if fmt == "json":
            body = json.dumps(filtered, ensure_ascii=False, indent=2)
            mime = "application/json; charset=utf-8"
        elif fmt == "ndjson":
            body = "\n".join(json.dumps(r, ensure_ascii=False) for r in filtered)
            mime = "application/x-ndjson; charset=utf-8"
        else:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["stamp", "source", "category", "level", "app_version",
                             "version_scope", "diag_code", "diag_label", "title", "detail"])
            for r in filtered:
                writer.writerow([
                    r["stamp"],
                    _csv_cell(r["source"]),
                    _csv_cell(r["category"]),
                    _csv_cell(r["level"]),
                    _csv_cell(r["app_version"]),
                    _csv_cell(r["version_scope"]),
                    _csv_cell(r["diag_code"]),
                    _csv_cell(r["diag_label"]),
                    _csv_cell(r["title"]),
                    _csv_cell(r["detail"]),
                ])
            body = buf.getvalue()
            mime = "text/csv; charset=utf-8"
        return Response(
            body,
            mimetype=mime,
            headers={"Content-Disposition": f'attachment; filename="lydeck-logs-{stamp}.{fmt}"'},
        )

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
