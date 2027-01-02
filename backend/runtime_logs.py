"""Admin-only, bounded runtime journal and read-only views over existing records."""
from contextlib import closing
import csv
import io
import json
import logging
import os
from pathlib import Path
import platform
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

from flask import Response, abort, g, jsonify, render_template, request, session

import automation_ops
import delivery
import log_diagnostics

JOURNAL = "runtime-logs.sqlite"
POLICY_FILE = "runtime-logs-policy.json"
ALLOWED_RETENTION_DAYS = (7, 14, 30, 90, 180, 365)
ALLOWED_MAX_ENTRIES = (500, 1000, 2000, 5000, 10000, 20000)
DEFAULT_POLICY = {"retention_days": 30, "max_entries": 5000}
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
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN\b.*$", re.I)
_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)(?P<k>\b(?:proxy-)?authorization|\b(?:set-)?cookie)[\"']?\s*[:=：]\s*.*$"
)
_BEARER_BASIC_RE = re.compile(r"(?i)\b(?P<scheme>bearer|basic)\s+(?!\[已隐藏\])\S+")
_KNOWN_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza|tk_)[\w-]{8,}", re.I)
_SENSITIVE_KV_RE = re.compile(
    r"(?i)(?P<k>(?:access[-_]?token|refresh[-_]?token|api[-_]?key|client[-_]?secret|"
    r"auth[-_]?key|private[-_]?key|password|passwd|passphrase|pwd|secret|token|key|"
    r"credentials?|signature|session(?:[-_]?id)?|csrf(?:[-_]?token)?|"
    r"密钥|密码|令牌|私钥|凭据)[\"']?\s*[:=：]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s;,}]+)"
)
_SENSITIVE_FALLBACK = re.compile(
    r"(?i)\b(?:proxy-)?authorization\b(?!\"?\s*[:=：]\s*\[已隐藏\])"
    r"|\b(?:set-)?cookie\b(?!\"?\s*[:=：]\s*\[已隐藏\])"
    r"|\b(?:bearer|basic)\s+(?!\[已隐藏\])"
    r"|(?:password|passwd|passphrase|pwd|secret|token|key|credentials?|signature|session|csrf|"
    r"密钥|密码|令牌|私钥|凭据)[\"']?\s*[:=： ](?!\s*\[(?:已隐藏|令牌已隐藏|私钥已隐藏)\])"
    r"|-----BEGIN"
    r"|(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza|tk_)[\w-]{8,}"
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_REDOS_RE = re.compile(r"\([^)]*[*+][^)]*\)\s*[*+{]|\\[1-9]|\(\?(?!:)")
_CSV_DANGER = ("=", "+", "-", "@", "\t", "\r")
_ACTIVE_VERSION = ""
_MAX_REGEX_LEN = 128
_MAX_EXPORT_ROWS = 2000
_MAX_REPORT_EXCERPTS = 200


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
    if not line:
        return ""
    line = _PRIVATE_KEY_RE.sub("[私钥已隐藏]", line)
    line = _SENSITIVE_HEADER_RE.sub(lambda m: f"{m.group('k')}: [已隐藏]", line)
    line = _BEARER_BASIC_RE.sub(lambda m: f"{m.group('scheme')} [已隐藏]", line)
    line = _KNOWN_TOKEN_RE.sub("[令牌已隐藏]", line)
    line = _URL.sub("[地址已隐藏]", line)
    line = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group('k')}[已隐藏]", line)
    if _SENSITIVE_FALLBACK.search(line):
        return "[敏感内容已隐藏]"
    return re.sub(r"[a-zA-Z0-9_+=-]{32,}", "[已隐藏]", line)[:480]


def load_policy(data):
    """Load persisted log retention policy, falling back cleanly to defaults."""
    path = Path(data) / POLICY_FILE
    policy = dict(DEFAULT_POLICY)
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                days = int(raw.get("retention_days") or DEFAULT_POLICY["retention_days"])
                cap = int(raw.get("max_entries") or DEFAULT_POLICY["max_entries"])
                if days in ALLOWED_RETENTION_DAYS:
                    policy["retention_days"] = days
                if cap in ALLOWED_MAX_ENTRIES:
                    policy["max_entries"] = cap
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_POLICY)
    return policy


def save_policy(data, retention_days, max_entries):
    """Validate and atomically persist log retention days and entry capacity."""
    try:
        days = int(retention_days)
        cap = int(max_entries)
    except (TypeError, ValueError):
        raise ValueError("保留天数或容量上限参数无效")
    if days not in ALLOWED_RETENTION_DAYS:
        raise ValueError(f"保留天数仅支持 {', '.join(str(x) for x in ALLOWED_RETENTION_DAYS)} 天")
    if cap not in ALLOWED_MAX_ENTRIES:
        raise ValueError(f"容量上限仅支持 {', '.join(str(x) for x in ALLOWED_MAX_ENTRIES)} 条")
    policy = {"retention_days": days, "max_entries": cap}
    root = Path(data)
    root.mkdir(parents=True, exist_ok=True)
    target = root / POLICY_FILE
    tmp = root / f".{POLICY_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(policy, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return policy


def _enforce_retention(db, policy, now=None, *, enforce_age=True):
    removed_age = 0
    if enforce_age:
        ts = int(now if now is not None else time.time())
        cutoff = ts - int(policy["retention_days"]) * 86400
        removed_age = max(0, db.execute("DELETE FROM entries WHERE stamp < ?", (cutoff,)).rowcount)
    cap = max(1, int(policy["max_entries"]))
    removed_cap = max(0, db.execute(
        "DELETE FROM entries WHERE id NOT IN (SELECT id FROM entries ORDER BY id DESC LIMIT ?)",
        (cap,),
    ).rowcount)
    return removed_age, removed_cap


def apply_retention(data, policy=None):
    """Prune runtime journal entries according to configured retention days and cap."""
    cfg = policy if isinstance(policy, dict) else load_policy(data)
    path = Path(data) / JOURNAL
    if not path.is_file():
        return {"removed": 0, "removed_by_age": 0, "removed_by_cap": 0, "remaining": 0}
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        _ensure_schema(db)
        by_age, by_cap = _enforce_retention(db, cfg, enforce_age=True)
        remaining = int(db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] or 0)
    return {
        "removed": by_age + by_cap,
        "removed_by_age": by_age,
        "removed_by_cap": by_cap,
        "remaining": remaining,
    }


def journal_stats(data):
    """Return read-only storage telemetry for runtime-logs.sqlite."""
    path = Path(data) / JOURNAL
    if not path.is_file():
        return {"entries": 0, "size_bytes": 0, "oldest_stamp": 0, "newest_stamp": 0}
    try:
        size = int(path.stat().st_size)
    except OSError:
        size = 0
    try:
        db = _open_ro(data, JOURNAL)
        if db is None:
            return {"entries": 0, "size_bytes": size, "oldest_stamp": 0, "newest_stamp": 0}
        with closing(db):
            if not _table_exists(db, "entries"):
                return {"entries": 0, "size_bytes": size, "oldest_stamp": 0, "newest_stamp": 0}
            row = db.execute("SELECT COUNT(*), MIN(stamp), MAX(stamp) FROM entries").fetchone()
            return {
                "entries": int(row[0] or 0),
                "size_bytes": size,
                "oldest_stamp": int(row[1] or 0),
                "newest_stamp": int(row[2] or 0),
            }
    except (sqlite3.Error, OSError):
        return {"entries": 0, "size_bytes": size, "oldest_stamp": 0, "newest_stamp": 0}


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
        policy = load_policy(data)
        with closing(sqlite3.connect(Path(data) / JOURNAL, timeout=.25)) as db, db:
            _ensure_schema(db)
            cur = db.execute("""INSERT INTO entries(
                          stamp,source,level,title,detail,started,action,failures,
                          app_version,diag_code,category)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                       (stamp, source, level, _safe(title), _safe(detail),
                        started, action, failures, ver, str(code or ""), cat))
            row_id = int(cur.lastrowid or 0)
            _enforce_retention(db, policy, now=stamp, enforce_age=(row_id > 0 and row_id % 200 == 0))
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


def _read_health_summary(data):
    """Read-only summary of latest system health check and schedule config."""
    try:
        import system_health
        cfg = system_health.load_schedule(data)
        hist = system_health.load_history(data, limit=1)
    except Exception:
        return {"available": False, "schedule": {}, "latest_run": None}
    latest = None
    if hist:
        item = hist[0]
        latest = {
            "stamp": int(item.get("stamp") or 0),
            "trigger": str(item.get("trigger") or ""),
            "issues_count": int(item.get("issues_count") or 0),
            "issue_keys": _safe(item.get("issue_keys") or ""),
            "summary": _safe(item.get("summary") or ""),
            "disk_pct": item.get("disk_pct"),
            "containers_running": int(item.get("containers_running") or 0),
            "containers_total": int(item.get("containers_total") or 0),
            "problems_count": int(item.get("problems_count") or 0),
            "nodes_offline": int(item.get("nodes_offline") or 0),
        }
    return {
        "available": bool(latest is not None),
        "schedule": {
            "enabled": bool(cfg.get("enabled", True)),
            "interval_hours": int(cfg.get("interval_hours") or 6),
            "cooldown_hours": int(cfg.get("cooldown_hours") or 24),
        },
        "latest_run": latest,
    }


def _read_business_summary(data, now=None):
    """Read-only summary of business health probes and 1/7/30-day availability windows."""
    empty = {
        "available": False,
        "tracked": 0,
        "healthy": 0,
        "unhealthy": 0,
        "degraded": 0,
        "stopped": 0,
        "issues": [],
        "windows": [],
    }
    try:
        db = _open_ro(data, "business_health.sqlite")
        if db is None:
            return empty
        ts = int(now if now is not None else time.time())
        with closing(db):
            tracked = healthy = unhealthy = degraded = stopped = 0
            issues = []
            if _table_exists(db, "current"):
                for name, stamp, payload in db.execute(
                        "SELECT name,stamp,payload FROM current ORDER BY stamp DESC LIMIT 200"):
                    try:
                        info = json.loads(payload) if payload else {}
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(info, dict):
                        continue
                    tracked += 1
                    running = info.get("running", True)
                    is_unhealthy = bool(info.get("unhealthy"))
                    ok_flag = info.get("ok")
                    if running is False:
                        stopped += 1
                    elif is_unhealthy:
                        unhealthy += 1
                    elif ok_flag is False:
                        degraded += 1
                    else:
                        healthy += 1
                    if running is False or is_unhealthy or ok_flag is False:
                        if len(issues) < 20:
                            issues.append({
                                "name": _safe(name),
                                "stamp": int(stamp or 0),
                                "running": bool(running),
                                "unhealthy": is_unhealthy,
                                "ok": bool(ok_flag) if ok_flag is not None else None,
                                "note": _safe(info.get("note") or info.get("cause") or info.get("hold") or ""),
                            })
            windows = []
            has_samples = _table_exists(db, "samples")
            has_attempts = _table_exists(db, "attempts")
            if has_samples or has_attempts:
                for days in (1, 7, 30):
                    start = ts - days * 86400
                    n, rate = (0, None)
                    if has_samples:
                        n, rate = db.execute(
                            "SELECT count(*), avg(ok) FROM samples WHERE stamp>=?", (start,)
                        ).fetchone()
                    results = {}
                    if has_attempts:
                        results = dict(db.execute(
                            "SELECT result, count(*) FROM attempts WHERE stamp>=? GROUP BY result",
                            (start,),
                        ))
                    windows.append({
                        "days": days,
                        "samples": int(n or 0),
                        "availability_pct": round(float(rate) * 100.0, 2) if rate is not None else None,
                        "attempts": sum(int(v or 0) for v in results.values()),
                        "verified": int(results.get("verified") or 0),
                    })
            return {
                "available": True,
                "tracked": tracked,
                "healthy": healthy,
                "unhealthy": unhealthy,
                "degraded": degraded,
                "stopped": stopped,
                "issues": issues,
                "windows": windows,
            }
    except (sqlite3.Error, OSError):
        return empty


def _read_nodes_summary(data):
    """Read-only redacted fleet status summary (excludes endpoints and tokens)."""
    try:
        import multi_host
        raw_nodes = multi_host.list_nodes(data)
    except Exception:
        return {"available": False, "total_remote": 0, "online": 0, "offline": 0, "pending": 0, "items": []}
    remote = [n for n in raw_nodes if not n.get("is_local")]
    online = sum(1 for n in remote if n.get("status") == "online")
    offline = sum(1 for n in remote if n.get("status") in ("offline", "timeout", "error", "unauthorized"))
    pending = len(remote) - online - offline
    items = []
    for n in raw_nodes[:50]:
        summary = n.get("summary") if isinstance(n.get("summary"), dict) else {}
        items.append({
            "name": _safe(n.get("name") or n.get("id") or "node"),
            "is_local": bool(n.get("is_local")),
            "enabled": bool(n.get("enabled", True)),
            "status": str(n.get("status") or "unknown"),
            "last_seen": int(n.get("last_seen") or 0),
            "arch": _safe(summary.get("arch") or ""),
            "agent_version": _safe(summary.get("agent_version") or ""),
            "remote_update_supported": bool(n.get("remote_update_supported", False)),
        })
    return {
        "available": True,
        "total_remote": len(remote),
        "online": online,
        "offline": offline,
        "pending": pending,
        "items": items,
    }


def _clean_issue(item):
    out = {
        "fingerprint": str(item.get("fingerprint") or ""),
        "code": str(item.get("code") or ""),
        "label": str(item.get("label") or ""),
        "severity": str(item.get("severity") or ""),
        "status": str(item.get("status") or "active"),
        "count": int(item.get("count") or 0),
        "first_seen": int(item.get("first_seen") or 0),
        "last_seen": int(item.get("last_seen") or 0),
        "sample_title": _safe(item.get("sample_title") or ""),
        "sources": list(item.get("sources") or ()),
        "versions": list(item.get("versions") or ()),
        "root_cause": str(item.get("root_cause") or ""),
        "suggestions": list(item.get("suggestions") or ()),
        "actions": [dict(a) for a in (item.get("actions") or ())],
        "resolved_at": int(item.get("resolved_at") or 0),
        "resolved_by": _safe(item.get("resolved_by") or ""),
    }
    if "estimated_recovery_text" in item:
        out["retry_after_seconds"] = int(item.get("retry_after_seconds") or 0)
        out["estimated_recovery_at"] = int(item.get("estimated_recovery_at") or 0)
        out["estimated_recovery_text"] = str(item.get("estimated_recovery_text") or "")
    return out


def build_diagnostic_report(data, *, active_ver=None, filters=None, excerpt_limit=50):
    """Build a secret-safe diagnostic snapshot combining logs, health, probes, and nodes."""
    ver = current_version(active_ver)
    now = int(time.time())
    flt = dict(filters or {})
    rows, unavailable = collect(data, app_version=ver)
    filtered = filter_rows(rows, **flt)
    active_issues, archived_issues = log_diagnostics.split_issue_lifecycle(filtered, all_rows=rows)
    cap = max(1, min(_MAX_REPORT_EXCERPTS, int(excerpt_limit or 50)))
    panel_ver = ver
    try:
        import release_hardening
        panel_ver = str(getattr(release_hardening, "PANEL_VERSION", ver) or ver)
    except Exception:
        pass
    level_counts = {"error": 0, "warn": 0, "ok": 0}
    for row in filtered:
        lvl = row.get("level")
        if lvl in level_counts:
            level_counts[lvl] += 1
    safe_filters = {
        k: (_safe(v) if k == "query" else v)
        for k, v in flt.items()
        if v not in ("", 0, False, None)
    }
    excerpts = []
    for row in filtered[:cap]:
        excerpts.append({
            "stamp": int(row.get("stamp") or 0),
            "source": str(row.get("source") or ""),
            "category": str(row.get("category") or ""),
            "level": str(row.get("level") or ""),
            "app_version": str(row.get("app_version") or ""),
            "diag_code": str(row.get("diag_code") or ""),
            "diag_label": str(row.get("diag_label") or ""),
            "fingerprint": str(row.get("fingerprint") or ""),
            "title": _safe(row.get("title") or ""),
            "detail": _safe(row.get("detail") or ""),
        })
    return {
        "schema_version": "1.0",
        "generated_stamp": now,
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "app_version": ver,
            "panel_version": panel_ver,
            "python_version": sys.version.split()[0],
            "platform": platform.system(),
            "architecture": platform.machine(),
        },
        "filters": safe_filters,
        "log_summary": {
            "raw_total": len(rows),
            "filtered_total": len(filtered),
            "error_count": level_counts["error"],
            "warn_count": level_counts["warn"],
            "ok_count": level_counts["ok"],
            "version_counts": _version_counts(filtered),
            "unavailable_sources": list(unavailable),
            "journal_stats": journal_stats(data),
            "policy": load_policy(data),
        },
        "diagnostics": {
            "active_count": len(active_issues),
            "archived_count": len(archived_issues),
            "active": [_clean_issue(i) for i in active_issues],
            "archived": [_clean_issue(i) for i in archived_issues],
        },
        "health_summary": _read_health_summary(data),
        "business_probes": _read_business_summary(data, now=now),
        "nodes": _read_nodes_summary(data),
        "log_excerpts": excerpts,
    }


def _fmt_utc(stamp):
    ts = int(stamp or 0)
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render_diagnostic_markdown(report):
    """Render a diagnostic report dictionary into clean, redacted Markdown."""
    env = report.get("environment") or {}
    ls = report.get("log_summary") or {}
    diag = report.get("diagnostics") or {}
    hs = report.get("health_summary") or {}
    bp = report.get("business_probes") or {}
    nd = report.get("nodes") or {}
    vc = ls.get("version_counts") or {}
    pol = ls.get("policy") or {}
    st = ls.get("journal_stats") or {}

    lines = [
        "# LyDeck 脱敏诊断报告",
        "",
        f"- **生成时间**：{report.get('generated_at', '-')}",
        f"- **应用版本**：`{env.get('app_version', 'unknown')}`（面板基线 `{env.get('panel_version', 'unknown')}`）",
        f"- **运行环境**：Python `{env.get('python_version', '-')}` · `{env.get('platform', '-')}` / `{env.get('architecture', '-')}`",
        "",
        "## 1. 日志概览与保留策略",
        "",
        f"- 聚合总计：**{ls.get('raw_total', 0)}** 条 · 当前筛选：**{ls.get('filtered_total', 0)}** 条"
        f"（错误 {ls.get('error_count', 0)} / 提醒 {ls.get('warn_count', 0)} / 正常 {ls.get('ok_count', 0)}）",
        f"- 版本分布：当前版 {vc.get('current', 0)} · 历史版 {vc.get('history', 0)} · 未标记 {vc.get('untracked', 0)}",
        f"- 保留策略：**{pol.get('retention_days', 30)} 天** / 上限 **{pol.get('max_entries', 5000)} 条**"
        f"（当前日志库 {st.get('entries', 0)} 条，{st.get('size_bytes', 0)} 字节）",
    ]
    if ls.get("unavailable_sources"):
        lines.append(f"- 暂不可用数据源：{'、'.join(ls['unavailable_sources'])}")

    lines.extend(["", f"## 2. 异常归因（活跃 {diag.get('active_count', 0)} 项 · 已归档 {diag.get('archived_count', 0)} 项）", ""])
    active = diag.get("active") or []
    if not active:
        lines.append("当前筛选范围内无活跃异常。")
    else:
        for item in active:
            sev = "错误" if item.get("severity") == "error" else "提醒"
            lines.append(
                f"### [{sev}] {item.get('label', '')} (`{item.get('code', '')}` · 指纹 `{item.get('fingerprint', '')}`)"
            )
            lines.append(
                f"- 累计 **{item.get('count', 0)}** 次 · 首次 `{_fmt_utc(item.get('first_seen'))}`"
                f" · 最近 `{_fmt_utc(item.get('last_seen'))}` · 来源：{', '.join(item.get('sources') or []) or '-'}"
            )
            if item.get("sample_title"):
                lines.append(f"- 示例事件：{item['sample_title']}")
            if item.get("estimated_recovery_text"):
                lines.append(f"- 退避估算：{item['estimated_recovery_text']}")
            lines.append(f"- 根因分析：{item.get('root_cause', '-')}")
            for s in item.get("suggestions") or []:
                lines.append(f"  - 建议：{s}")
            lines.append("")

    archived = diag.get("archived") or []
    if archived:
        lines.append("### 已恢复并自动归档")
        lines.append("")
        lines.append("| 异常类型 | 指纹 | 历史次数 | 最近异常 | 恢复时间 | 恢复依据 |")
        lines.append("| :--- | :--- | ---: | :--- | :--- | :--- |")
        for item in archived:
            lines.append(
                f"| {item.get('label', '')} | `{item.get('fingerprint', '')}` | {item.get('count', 0)} "
                f"| {_fmt_utc(item.get('last_seen'))} | {_fmt_utc(item.get('resolved_at'))} "
                f"| {item.get('resolved_by') or '-'} |"
            )
        lines.append("")

    lines.extend(["## 3. 系统体检摘要", ""])
    latest = hs.get("latest_run")
    sched = hs.get("schedule") or {}
    if latest:
        lines.append(
            f"- 定时体检：{'已启用' if sched.get('enabled') else '已暂停'}"
            f"（每 {sched.get('interval_hours', 6)} 小时，冷却 {sched.get('cooldown_hours', 24)} 小时）"
        )
        lines.append(
            f"- 最近一次：`{_fmt_utc(latest.get('stamp'))}` · 异常项 **{latest.get('issues_count', 0)}**"
            f" · 运行中容器 {latest.get('containers_running', 0)}/{latest.get('containers_total', 0)}"
            f" · 磁盘占用 {latest.get('disk_pct') if latest.get('disk_pct') is not None else '-'}%"
            f" · 离线节点 {latest.get('nodes_offline', 0)}"
        )
        if latest.get("summary"):
            lines.append(f"- 摘要：{latest['summary']}")
    else:
        lines.append("暂无本地体检历史记录。")

    lines.extend(["", "## 4. 业务探针概览", ""])
    if bp.get("available"):
        lines.append(
            f"- 受监控服务：**{bp.get('tracked', 0)}**（健康 {bp.get('healthy', 0)} / 不健康 {bp.get('unhealthy', 0)}"
            f" / 降级 {bp.get('degraded', 0)} / 停止 {bp.get('stopped', 0)}）"
        )
        if bp.get("windows"):
            parts = []
            for w in bp["windows"]:
                pct = f"{w['availability_pct']}%" if w.get("availability_pct") is not None else "无样本"
                parts.append(f"{w['days']}天可用率 {pct}（采样 {w['samples']}，验证 {w['verified']}/{w['attempts']}）")
            lines.append("- 可用率窗口：" + " · ".join(parts))
        for issue in bp.get("issues") or []:
            lines.append(f"  - 异常服务 `{issue.get('name', '-')}`：{issue.get('note') or '状态异常'}")
    else:
        lines.append("暂未发现业务探针数据。")

    lines.extend(["", "## 5. 多主机节点状态（已脱敏）", ""])
    if nd.get("available"):
        lines.append(
            f"- 远程节点：**{nd.get('total_remote', 0)}**（在线 {nd.get('online', 0)}"
            f" / 离线 {nd.get('offline', 0)} / 待探测 {nd.get('pending', 0)}）"
        )
        if nd.get("items"):
            lines.append("")
            lines.append("| 节点 | 类型 | 状态 | 架构 | Agent | 支持远程更新 |")
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
            for node in nd["items"]:
                kind = "本机" if node.get("is_local") else "远程"
                lines.append(
                    f"| {node.get('name', '-')} | {kind} | {node.get('status', 'unknown')} "
                    f"| {node.get('arch') or '-'} | {node.get('agent_version') or '-'} "
                    f"| {'是' if node.get('remote_update_supported') else '否'} |"
                )
    else:
        lines.append("暂无多主机节点数据。")

    lines.extend(["", "## 6. 脱敏日志片段", ""])
    excerpts = report.get("log_excerpts") or []
    if not excerpts:
        lines.append("当前筛选范围内无日志片段。")
    else:
        lines.append("```text")
        for r in excerpts:
            ver_tag = f"[{r['app_version']}]" if r.get("app_version") else "[-]"
            diag_tag = f"[{r['diag_code']}]" if r.get("diag_code") else ""
            lines.append(
                f"{_fmt_utc(r.get('stamp'))} [{r.get('level', '')}] [{r.get('source', '')}] {ver_tag}{diag_tag} "
                f"{r.get('title', '')} :: {r.get('detail', '')}"
            )
        lines.append("```")
    lines.append("")
    lines.append("> 注：本报告已自动移除密码、Token、Cookie、私钥与完整地址；外发前仍建议人工复核项目名称。")
    return "\n".join(lines) + "\n"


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
            policy=load_policy(m.data),
            allowed_retention_days=ALLOWED_RETENTION_DAYS,
            allowed_max_entries=ALLOWED_MAX_ENTRIES,
            stats=journal_stats(m.data),
        )

    @app.get("/runtime-logs/entries")
    def runtime_entries():
        admin()
        active_ver = current_version(getattr(m, "APP_VERSION", None))
        try:
            filters, limit = _parse_filter_params(request.args)
            dedupe = str(request.args.get("dedupe") or "").strip().lower() in ("1", "true", "yes")
            rows, unavailable = collect(m.data, app_version=active_ver)
            filtered = filter_rows(rows, **filters)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        raw_total = len(filtered)
        all_diagnostics = log_diagnostics.summarize_issues(filtered, all_rows=rows)
        active_diagnostics = [item for item in all_diagnostics if item.get("status") != "archived"]
        archived_diagnostics = [item for item in all_diagnostics if item.get("status") == "archived"]
        display_rows = log_diagnostics.collapse_rows(filtered, all_diagnostics) if dedupe else filtered
        total = len(display_rows)
        truncated = bool(limit and total > limit)
        if limit:
            display_rows = display_rows[:limit]
        return jsonify(
            rows=display_rows,
            unavailable=unavailable,
            current_version=active_ver,
            sources=SOURCES,
            categories=CATEGORIES,
            total=total,
            raw_total=raw_total,
            deduped=dedupe,
            truncated=truncated,
            version_counts=_version_counts(filtered),
            diagnostics=all_diagnostics,
            active_diagnostics=active_diagnostics,
            archived_diagnostics=archived_diagnostics,
            policy=load_policy(m.data),
            stats=journal_stats(m.data),
        )

    @app.route("/runtime-logs/policy", methods=["GET", "POST"])
    def runtime_policy():
        admin()
        if request.method == "GET":
            return jsonify(
                policy=load_policy(m.data),
                stats=journal_stats(m.data),
                allowed_retention_days=list(ALLOWED_RETENTION_DAYS),
                allowed_max_entries=list(ALLOWED_MAX_ENTRIES),
            )
        days = request.form.get("retention_days")
        cap = request.form.get("max_entries")
        apply_now = str(request.form.get("apply_now", "1")).strip().lower() not in ("0", "false", "no")
        try:
            policy = save_policy(m.data, days, cap)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        applied = {"removed": 0, "removed_by_age": 0, "removed_by_cap": 0, "remaining": journal_stats(m.data)["entries"]}
        if apply_now:
            try:
                applied = apply_retention(m.data, policy)
            except sqlite3.Error:
                return jsonify(message="策略已保存，但日志库暂不可用，请稍后重试"), 503
        actor = getattr(g, "current_user", None) or session.get("username", "admin")
        automation_ops.record_audit(
            m.data, actor, "system", "更新日志保留策略",
            detail=f"保留 {policy['retention_days']} 天 / 上限 {policy['max_entries']} 条，立即清理 {applied['removed']} 条",
        )
        msg = f"保留策略已保存（{policy['retention_days']} 天 / {policy['max_entries']} 条）"
        if apply_now and applied["removed"]:
            msg += f"，已清理 {applied['removed']} 条"
        return jsonify(ok=True, policy=policy, applied=applied, stats=journal_stats(m.data), message=msg)

    @app.get("/runtime-logs/diagnostic-report")
    def runtime_diagnostic_report():
        admin()
        active_ver = current_version(getattr(m, "APP_VERSION", None))
        fmt = str(request.args.get("format") or "markdown").strip().lower()
        if fmt == "md":
            fmt = "markdown"
        if fmt not in ("markdown", "json"):
            return jsonify(message="诊断报告仅支持 markdown 或 json 格式"), 400
        download = str(request.args.get("download") or "").strip().lower() in ("1", "true", "yes")
        try:
            filters, limit = _parse_filter_params(request.args)
            report = build_diagnostic_report(
                m.data, active_ver=active_ver, filters=filters, excerpt_limit=limit or 50,
            )
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        stamp = report["generated_stamp"]
        if fmt == "json":
            body = json.dumps(report, ensure_ascii=False, indent=2)
            mime = "application/json; charset=utf-8"
            ext = "json"
        else:
            body = render_diagnostic_markdown(report)
            mime = "text/markdown; charset=utf-8"
            ext = "md"
        headers = {}
        if download:
            headers["Content-Disposition"] = f'attachment; filename="lydeck-diagnostic-{stamp}.{ext}"'
        return Response(body, mimetype=mime, headers=headers)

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
        allowed = {str(d) for d in ALLOWED_RETENTION_DAYS}
        if days not in allowed or request.form.get("confirm") != "cleanup":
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
