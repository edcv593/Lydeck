"""Automation ops: Cron task center, container auto-recovery, unified & remote backups (WebDAV/S3), and audit log."""
from contextlib import closing
from datetime import datetime, timezone
import brand
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from flask import abort, jsonify, render_template, request, session

TASKS_FILE = "scheduled-tasks.json"
RECOVERY_FILE = "auto-recovery.json"
REMOTE_BACKUPS_FILE = "remote-backups.json"
AUDIT_DB = "audit.sqlite"
_TASK_LOCK = threading.RLock()
_RUNNING_TASKS = set()

TASK_TYPES = {
    "image_scan": "镜像更新检测",
    "store_sync": "应用商店目录同步",
    "backup_run": "统一备份任务",
    "container_health": "容器健康巡检与恢复",
    "cleanup_scan": "空间清理扫描",
}

AUDIT_CATEGORIES = {
    "task": "定时任务",
    "recovery": "自动恢复",
    "backup": "备份中心",
    "notification": "消息推送",
    "system": "系统事件",
}


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


# ---------- R68: Cron Parsing & Scheduled Task Center ----------

_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _cron_values(field, low, high):
    values = set()
    for part in field.split(","):
        match = re.fullmatch(r"(\*|[0-9]{1,2}(?:-[0-9]{1,2})?)(?:/([0-9]{1,2}))?", part)
        if not match:
            raise ValueError(f"Cron 字段无效：{field}")
        base, raw_step = match.groups()
        step = int(raw_step) if raw_step is not None else 1
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = map(int, base.split("-"))
        else:
            start, end = int(base), high if raw_step is not None else int(base)
        if not (low <= start <= end <= high and step > 0):
            raise ValueError(f"Cron 字段范围无效：{field}")
        values.update(range(start, end + 1, step))
    return values


def validate_cron(expr):
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须包含 5 段（分 时 日 月 周），例如 0 3 * * *")
    for part, bounds in zip(parts, _CRON_RANGES):
        _cron_values(part, *bounds)
    return " ".join(parts)


def cron_matches(expr, dt=None):
    parts = validate_cron(expr).split()
    dt = dt or datetime.now()
    minute, hour, day, month, weekday = (_cron_values(p, *bounds) for p, bounds in zip(parts, _CRON_RANGES))
    dow = (dt.weekday() + 1) % 7
    dom_ok = dt.day in day
    dow_ok = dow in weekday or (dow == 0 and 7 in weekday)
    days_ok = (dom_ok and dow_ok) if any(x.startswith("*") for x in (parts[2], parts[4])) else (dom_ok or dow_ok)
    return dt.minute in minute and dt.hour in hour and dt.month in month and days_ok


def cron_describe(expr):
    try:
        parts = validate_cron(expr).split()
    except ValueError:
        return "无效表达式"
    m, h, dom, mon, dow = parts
    if m.startswith("*/") and h == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"每 {m[2:]} 分钟执行"
    if h.startswith("*/") and dom == "*" and mon == "*" and dow == "*":
        return f"每 {h[2:]} 小时第 {m} 分执行"
    if dom == "*" and mon == "*" and dow == "*" and h.isdigit() and m.isdigit():
        return f"每天 {int(h):02d}:{int(m):02d} 执行"
    if dom == "*" and mon == "*" and dow.isdigit() and h.isdigit() and m.isdigit():
        names = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"]
        return f"每{names[int(dow) % 7]} {int(h):02d}:{int(m):02d} 执行"
    return f"自定义计划 ({' '.join(parts)})"


def load_tasks(data_dir):
    path = Path(data_dir) / TASKS_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def save_tasks(data_dir, tasks):
    _atomic_write_json(Path(data_dir) / TASKS_FILE, tasks)
    return tasks


def upsert_task(data_dir, name, task_type, cron_expr, target="", enabled=True, task_id="", remote_target=""):
    name = str(name or "").strip()
    if not name:
        raise ValueError("任务名称不能为空")
    if task_type not in TASK_TYPES:
        raise ValueError("不支持的任务类型")
    cron_clean = validate_cron(cron_expr)
    tasks = load_tasks(data_dir)
    tid = str(task_id or "").strip() or uuid.uuid4().hex[:12]
    existing = next((t for t in tasks if t.get("id") == tid), None)
    record = {
        "id": tid,
        "name": name[:80],
        "type": task_type,
        "type_label": TASK_TYPES[task_type],
        "cron": cron_clean,
        "schedule_text": cron_describe(cron_clean),
        "target": str(target or "").strip()[:120],
        "enabled": bool(enabled),
        "schedule_confirmed": bool(enabled),
        "remote_target": str(remote_target or "").strip()[:120],
        "last_scheduled_minute": existing.get("last_scheduled_minute", -1) if existing else -1,
        "last_run": existing.get("last_run", 0) if existing else 0,
        "last_status": existing.get("last_status", "未执行") if existing else "未执行",
        "last_message": existing.get("last_message", "") if existing else "",
    }
    tasks = [t for t in tasks if t.get("id") != tid]
    tasks.append(record)
    save_tasks(data_dir, tasks)
    return record


# ---------- R69: Container Anomaly Detection & Auto-Recovery ----------

def default_recovery_policy():
    return {
        "enabled": False,
        "cooldown_seconds": 300,
        "max_retries_per_hour": 3,
        "recover_unhealthy": True,
        "recover_exited": True,
        "exclude": [],
        "history": {},
    }


def load_recovery_policy(data_dir):
    path = Path(data_dir) / RECOVERY_FILE
    base = default_recovery_policy()
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base["enabled"] = bool(raw.get("enabled", False))
            base["cooldown_seconds"] = max(60, min(3600, int(raw.get("cooldown_seconds", 300) or 300)))
            base["max_retries_per_hour"] = max(1, min(12, int(raw.get("max_retries_per_hour", 3) or 3)))
            base["recover_unhealthy"] = bool(raw.get("recover_unhealthy", True))
            base["recover_exited"] = bool(raw.get("recover_exited", True))
            base["exclude"] = [str(x).strip() for x in (raw.get("exclude") or []) if str(x).strip()]
            if isinstance(raw.get("history"), dict):
                base["history"] = raw["history"]
    except (OSError, ValueError, TypeError):
        pass
    return base


def save_recovery_policy(data_dir, payload):
    cur = load_recovery_policy(data_dir)
    merged = dict(cur)
    for k in ("enabled", "recover_unhealthy", "recover_exited"):
        if k in payload:
            merged[k] = bool(payload[k])
    if "cooldown_seconds" in payload:
        merged["cooldown_seconds"] = max(60, min(3600, int(payload["cooldown_seconds"])))
    if "max_retries_per_hour" in payload:
        merged["max_retries_per_hour"] = max(1, min(12, int(payload["max_retries_per_hour"])))
    if "exclude" in payload and isinstance(payload["exclude"], list):
        merged["exclude"] = list(dict.fromkeys(str(x).strip() for x in payload["exclude"] if str(x).strip()))
    if "history" in payload and isinstance(payload["history"], dict):
        merged["history"] = payload["history"]
    _atomic_write_json(Path(data_dir) / RECOVERY_FILE, merged)
    return merged


def business_grants(data_dir):
    path = Path(data_dir) / "business_health.sqlite"
    if not path.is_file():
        return set()
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        return {r[0] for r in db.execute("SELECT cid FROM grants")}


def evaluate_and_recover(engine, data_dir, now=None, dry_run=False):
    """Detect unhealthy/dead/exited containers and restart eligible ones within cooldown/retry limits."""
    ts = int(time.time() if now is None else now)
    policy = load_recovery_policy(data_dir)
    exclude = set(policy.get("exclude") or [])
    reserved = business_grants(data_dir) if policy["enabled"] and not dry_run else set()
    self_host = socket.gethostname()
    history = dict(policy.get("history") or {})
    findings = []
    recovered = []
    changed = False

    for c in engine.containers.list(all=True):
        name = c.name
        cid = c.id
        if cid.startswith(self_host) or name.startswith("dm-rescue-") or name in exclude:
            continue
        state_obj = (c.attrs or {}).get("State") or {}
        health = (state_obj.get("Health") or {}).get("Status", "")
        exit_code = int(state_obj.get("ExitCode", 0) or 0)
        reason = ""
        if c.status == "running" and health == "unhealthy" and policy["recover_unhealthy"]:
            reason = "健康检查异常 (unhealthy)"
        elif c.status in ("dead", "exited") and exit_code != 0 and policy["recover_exited"]:
            reason = f"异常退出 (ExitCode {exit_code})"
        elif c.status == "restarting":
            reason = "反复重启中"
        if not reason:
            continue

        item = {"id": cid[:12], "name": name, "status": c.status, "reason": reason, "action": "仅告警"}
        if policy["enabled"] and not dry_run:
            recent_ts = [t for t in history.get(name, []) if ts - t < 3600]
            last_ts = recent_ts[-1] if recent_ts else 0
            if cid in reserved:
                item["action"] = "由业务巡检独占，跳过全局恢复"
            elif len(recent_ts) >= policy["max_retries_per_hour"]:
                item["action"] = "达到每小时重试上限，已跳过"
            elif ts - last_ts < policy["cooldown_seconds"]:
                item["action"] = "冷却期中，暂不重启"
            else:
                try:
                    c.restart(timeout=15)
                    recent_ts.append(ts)
                    history[name] = recent_ts
                    changed = True
                    item["action"] = "已自动重启恢复"
                    recovered.append(name)
                    record_audit(data_dir, "system", "recovery", "自动重启容器", name, "ok", reason)
                except Exception as exc:
                    item["action"] = f"自动重启失败: {exc}"
                    record_audit(data_dir, "system", "recovery", "自动重启容器", name, "error", str(exc)[:180])
        if policy["enabled"] and not dry_run and name not in recovered and not item["action"].startswith("自动重启失败"):
            record_audit(data_dir,"system","recovery","跳过全局重启",name,"warn",item["action"])
        findings.append(item)

    if changed:
        policy["history"] = history
        save_recovery_policy(data_dir, policy)
    return {"enabled": policy["enabled"], "findings": findings, "recovered": recovered}


# ---------- R70 & R71: Unified Backup Center & Remote Backups (WebDAV / S3) ----------

def unified_backup_inventory(data_dir):
    """Aggregate local backup bundles across projects, volumes, databases, and compose exports."""
    root = Path(data_dir) / "backups"
    items = []
    if root.is_dir():
        for entry in sorted(root.rglob("*")):
            if not entry.is_file():
                continue
            name = entry.name
            if not name.endswith((".tar.gz", ".tgz", ".sql", ".sql.gz", ".zip", ".yml", ".yaml", ".json")):
                continue
            stat = entry.stat()
            kind = "数据库" if ".sql" in name else "Compose/配置" if name.endswith((".yml", ".yaml", ".json")) else "数据卷/目录"
            rel = entry.relative_to(root)
            project = rel.parts[0] if len(rel.parts) > 1 else "全局"
            items.append({
                "project": project,
                "name": name,
                "kind": kind,
                "size": stat.st_size,
                "modified": int(stat.st_mtime),
                "modified_text": time.strftime("%Y-%m-%d %H:%M", time.gmtime(stat.st_mtime + 28800)),
            })
    items.sort(key=lambda x: x["modified"], reverse=True)
    return items[:200]


def _load_remote_targets_raw(data_dir):
    path = Path(data_dir) / REMOTE_BACKUPS_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def list_remote_targets(data_dir):
    """Return remote backup targets with secrets redacted."""
    safe = []
    for item in _load_remote_targets_raw(data_dir):
        safe.append({
            "id": item.get("id", ""),
            "name": item.get("name", ""),
            "type": item.get("type", "webdav"),
            "endpoint": item.get("endpoint", ""),
            "bucket": item.get("bucket", ""),
            "region": item.get("region", "us-east-1"),
            "prefix": item.get("prefix", ""),
            "username": item.get("username", ""),
            "has_secret": bool(item.get("secret")),
            "last_test": item.get("last_test", ""),
        })
    return safe


def _validate_https_endpoint(url):
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("远程存储地址必须为有效的 HTTPS 地址（不要在 URL 中嵌入凭据）")
    return parsed.geturl().rstrip("/")


def save_remote_target(data_dir, payload):
    name = str(payload.get("name") or "").strip()
    rtype = str(payload.get("type") or "").strip().lower()
    if not name:
        raise ValueError("存储目标名称不能为空")
    if rtype not in ("webdav", "s3"):
        raise ValueError("仅支持 webdav 或 s3 兼容对象存储")
    endpoint = _validate_https_endpoint(payload.get("endpoint"))
    bucket = str(payload.get("bucket") or "").strip()
    if rtype == "s3" and not bucket:
        raise ValueError("S3 存储必须填写 Bucket 名称")
    items = _load_remote_targets_raw(data_dir)
    tid = str(payload.get("id") or "").strip() or uuid.uuid4().hex[:12]
    existing = next((x for x in items if x.get("id") == tid), None)
    secret = str(payload.get("secret") or "").strip() or (existing.get("secret", "") if existing else "")
    record = {
        "id": tid,
        "name": name[:64],
        "type": rtype,
        "endpoint": endpoint,
        "bucket": bucket[:64],
        "region": str(payload.get("region") or "us-east-1").strip()[:32],
        "prefix": str(payload.get("prefix") or "docker-manger").strip("/ ")[:80],
        "username": str(payload.get("username") or "").strip()[:128],
        "secret": secret,
        "last_test": existing.get("last_test", "") if existing else "",
    }
    items = [x for x in items if x.get("id") != tid]
    items.append(record)
    _atomic_write_json(Path(data_dir) / REMOTE_BACKUPS_FILE, items)
    return next(x for x in list_remote_targets(data_dir) if x["id"] == tid)


def delete_remote_target(data_dir, tid):
    items = _load_remote_targets_raw(data_dir)
    kept = [x for x in items if x.get("id") != tid]
    _atomic_write_json(Path(data_dir) / REMOTE_BACKUPS_FILE, kept)
    return len(kept) < len(items)


def _data_sha256(payload):
    if not hasattr(payload, "read"):
        return hashlib.sha256(payload).hexdigest()
    offset = payload.tell()
    digest = hashlib.sha256()
    try:
        for chunk in iter(lambda: payload.read(1024 * 1024), b""):
            digest.update(chunk)
    finally:
        payload.seek(offset)
    return digest.hexdigest()


def _s3_signed_headers(method, endpoint, bucket, key, region, access_key, secret_key, payload_bytes=b""):
    parsed = urlsplit(endpoint)
    host = parsed.netloc
    now_utc = datetime.now(timezone.utc)
    amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_utc.strftime("%Y%m%d")
    canonical_uri = f"/{quote(bucket, safe='')}/{quote(key.lstrip('/'), safe='/')}" if key else f"/{quote(bucket, safe='')}"
    payload_hash = _data_sha256(payload_bytes)
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{hashlib.sha256(canonical_request.encode()).hexdigest()}"

    def _sign(k, msg):
        return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth = f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, SignedHeaders={signed_headers}, Signature={signature}"
    return {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": auth,
    }, f"{endpoint}{canonical_uri}"


def test_remote_target(data_dir, tid):
    items = _load_remote_targets_raw(data_dir)
    target = next((x for x in items if x.get("id") == tid), None)
    if not target:
        raise ValueError("未找到指定的远程存储目标")
    try:
        if target["type"] == "webdav":
            auth = (target["username"], target["secret"]) if target.get("username") else None
            resp = requests.request("PROPFIND", target["endpoint"], headers={"Depth": "0"}, auth=auth, timeout=8, allow_redirects=False)
            ok = resp.status_code in (200, 204, 207)
            msg = f"WebDAV 连接正常 (HTTP {resp.status_code})" if ok else f"WebDAV 返回 HTTP {resp.status_code}"
        else:
            headers, url = _s3_signed_headers(
                "HEAD", target["endpoint"], target["bucket"], "",
                target.get("region") or "us-east-1", target.get("username", ""), target.get("secret", ""),
            )
            resp = requests.head(url, headers=headers, timeout=8, allow_redirects=False)
            ok = 200 <= resp.status_code < 300
            msg = f"S3 Bucket 连接正常 (HTTP {resp.status_code})" if ok else f"S3 返回 HTTP {resp.status_code}"
    except Exception as exc:
        ok = False
        msg = f"连接失败: {type(exc).__name__}"
    target["last_test"] = msg
    _atomic_write_json(Path(data_dir) / REMOTE_BACKUPS_FILE, items)
    return ok, msg


def upload_to_remote(data_dir, tid, filename, payload_bytes):
    items = _load_remote_targets_raw(data_dir)
    target = next((x for x in items if x.get("id") == tid), None)
    if not target:
        raise ValueError("未找到远程存储目标")
    clean_name = Path(filename).name
    prefix = target.get("prefix") or "docker-manger"
    rel_key = f"{prefix}/{clean_name}"
    if target["type"] == "webdav":
        auth = (target["username"], target["secret"]) if target.get("username") else None
        url = f"{target['endpoint']}/{quote(rel_key, safe='/')}"
        resp = requests.put(url, data=payload_bytes, auth=auth, timeout=30, allow_redirects=False)
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(f"WebDAV 上传失败 (HTTP {resp.status_code})")
        return url
    headers, url = _s3_signed_headers(
        "PUT", target["endpoint"], target["bucket"], rel_key,
        target.get("region") or "us-east-1", target.get("username", ""), target.get("secret", ""),
        payload_bytes=payload_bytes,
    )
    resp = requests.put(url, data=payload_bytes, headers=headers, timeout=30, allow_redirects=False)
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(f"S3 上传失败 (HTTP {resp.status_code})")
    return url


# ---------- R74: Audit Log & System Events ----------

def _audit_conn(data_dir):
    path = Path(data_dir) / AUDIT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    db = brand.connect_db(path, timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS audit_events(
        id INTEGER PRIMARY KEY,
        stamp INTEGER NOT NULL,
        actor TEXT NOT NULL,
        category TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL
    )""")
    return db


def record_audit(data_dir, actor, category, action, target="", status="ok", detail=""):
    try:
        with closing(_audit_conn(data_dir)) as db, db:
            db.execute(
                "INSERT INTO audit_events(stamp,actor,category,action,target,status,detail) VALUES(?,?,?,?,?,?,?)",
                (
                    int(time.time()),
                    str(actor or "admin")[:40],
                    category if category in AUDIT_CATEGORIES else "system",
                    str(action or "")[:80],
                    str(target or "")[:120],
                    "error" if status == "error" else "warn" if status == "warn" else "ok",
                    str(detail or "")[:240],
                ),
            )
            db.execute("DELETE FROM audit_events WHERE id <= (SELECT max(id)-2000 FROM audit_events)")
    except (sqlite3.Error, OSError):
        pass


def query_audit(data_dir, category="", status="", query="", limit=100):
    path = Path(data_dir) / AUDIT_DB
    if not path.is_file():
        return []
    limit = max(1, min(500, int(limit or 100)))
    clauses, params = [], []
    if category and category in AUDIT_CATEGORIES:
        clauses.append("category=?")
        params.append(category)
    if status in ("ok", "warn", "error"):
        clauses.append("status=?")
        params.append(status)
    if query:
        like = f"%{query.strip()}%"
        clauses.append("(action LIKE ? OR target LIKE ? OR detail LIKE ?)")
        params.extend([like, like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with closing(_audit_conn(data_dir)) as db:
        rows = db.execute(
            f"SELECT id,stamp,actor,category,action,target,status,detail FROM audit_events{where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    return [
        {
            "id": r[0],
            "stamp": r[1],
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r[1] + 28800)),
            "actor": r[2],
            "category": r[3],
            "category_label": AUDIT_CATEGORIES.get(r[3], "系统事件"),
            "action": r[4],
            "target": r[5],
            "status": r[6],
            "detail": r[7],
        }
        for r in rows
    ]


def _timezone(data_dir):
    from system_admin import load_global_settings
    try:
        return ZoneInfo(load_global_settings(data_dir)["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Shanghai")


def _create_project_backup(m, task):
    project = task.get("target", "")
    target_id = task.get("remote_target", "")
    if not project:
        raise ValueError("请先为备份任务选择受管项目")
    # Export under the project operation lock so retention or a restore cannot
    # remove the snapshot while its signed bundle is being read.
    with tempfile.TemporaryFile(dir=m.data) as bundle:
        with m.operations, m.status_db() as conn:
            managed = conn.execute(
                "SELECT project,port,spec FROM managed WHERE project=?", (project,)
            ).fetchone()
            if not managed:
                raise ValueError("所选项目不再受管")
            if target_id and not any(t["id"] == target_id for t in list_remote_targets(m.data)):
                raise ValueError("所选远程存储已不存在")
            with closing(m.docker.from_env()) as engine:
                key = m.make_backup(conn, engine, managed, "自动化任务")
            if target_id:
                try:
                    m.export_bundle(m.backup_root(project), key, project, m.bundle_secret(), bundle)
                    if bundle.tell() > m.BACKUP_BUNDLE_LIMIT:
                        raise ValueError("备份包超过导入大小限制")
                    bundle.seek(0)
                except Exception:
                    return "失败", f"本地快照 {key} 已保留，远程备份打包失败"
        if target_id:
            try:
                upload_to_remote(m.data, target_id, f"{project}-{key}.tar", bundle)
            except Exception:
                return "失败", f"本地快照 {key} 已保留，远程上传失败"
    return "成功", f"已创建本地快照 {key}" + ("，并上传到远程存储" if target_id else "")


def run_task(m, task_id, *, scheduled_at=None, actor="系统"):
    with _TASK_LOCK:
        task = next((t for t in load_tasks(m.data) if t.get("id") == task_id), None)
        if task is None:
            return None
        lock_key = (m.data, task_id)
        now = int(time.time())
        minute = scheduled_at // 60 if scheduled_at is not None else now // 60
        if lock_key in _RUNNING_TASKS:
            return None
        if scheduled_at is not None and (
            not task.get("enabled") or not task.get("schedule_confirmed")
            or task.get("last_scheduled_minute", -1) >= minute
            or task.get("last_run", 0) // 60 >= minute
            or not cron_matches(task["cron"], datetime.fromtimestamp(scheduled_at, _timezone(m.data)))
        ):
            return None
        task = dict(task)
        tasks = load_tasks(m.data)
        saved = next(t for t in tasks if t.get("id") == task_id)
        saved.update(last_run=scheduled_at if scheduled_at is not None else now,
                     last_status="运行中", last_message="")
        if scheduled_at is not None:
            saved["last_scheduled_minute"] = minute
        save_tasks(m.data, tasks)
        _RUNNING_TASKS.add(lock_key)
    status, message = "失败", "任务未完成，请查看容器日志"
    kind = task.get("type")
    try:
        if kind == "container_health":
            with m.operations, closing(m.docker.from_env()) as engine:
                res = evaluate_and_recover(engine, m.data)
            failures = sum(f.get("action") == "error" for f in res["findings"])
            status = "失败" if failures else "成功"
            message = f"巡检完成：异常 {len(res['findings'])} 项，自动恢复 {len(res['recovered'])} 项"
        elif kind == "image_scan":
            import discovery
            discovery.wake.set()
            status, message = "成功", "已请求镜像检测，结果请查看镜像更新中心"
        elif kind == "store_sync":
            res = m.sync_all_store_catalogs(actor=actor)
            status = "成功" if res.get("ok") else "失败"
            message = res.get("message") or "商店目录同步完成"
        elif kind == "backup_run":
            status, message = _create_project_backup(m, task)
        elif kind == "cleanup_scan":
            import shutil
            usage = shutil.disk_usage(m.data)
            status, message = "成功", f"数据盘剩余 {usage.free / 1024**3:.1f} GiB，未删除任何文件"
        else:
            message = "不支持的任务类型"
    except ValueError as exc:
        message = str(exc)[:160]
    except Exception as exc:
        m.app.logger.warning("自动化任务失败：%s (%s)", kind, type(exc).__name__)
    finally:
        with _TASK_LOCK:
            try:
                tasks = load_tasks(m.data)
                found = next((t for t in tasks if t.get("id") == task_id), None)
                if found is not None:
                    found.update(last_status=status, last_message=message)
                    save_tasks(m.data, tasks)
            finally:
                _RUNNING_TASKS.discard(lock_key)
    record_audit(m.data, actor, "task",
                 "按计划执行任务" if scheduled_at is not None else "手动执行任务",
                 task["name"], "ok" if status == "成功" else "error", message)
    return found or {**task, "last_status": status, "last_message": message}


def run_due_tasks(m, now=None):
    now = int(time.time()) if now is None else int(now)
    ran = []
    for task in load_tasks(m.data):
        try:
            result = run_task(m, task["id"], scheduled_at=now)
            if result is not None:
                ran.append(result)
        except (ValueError, KeyError, TypeError, ZoneInfoNotFoundError):
            m.app.logger.warning("无法读取自动化 Cron 或时区配置")
    return ran


def scheduler_loop(m):
    while True:
        try:
            run_due_tasks(m)
        except Exception:
            m.app.logger.exception("自动化任务调度失败")
        time.sleep(5)


# ---------- Flask Routes Registration ----------

def register(m):
    app = m.app

    def managed_projects():
        with m.status_db() as conn:
            return [p for p, in conn.execute("SELECT project FROM managed ORDER BY project")]

    @app.get("/automation")
    def automation_page():
        return render_template(
            "automation.html",
            panel_revision=m.panel_revision,
            task_types=TASK_TYPES,
            audit_categories=AUDIT_CATEGORIES,
            tasks=load_tasks(m.data),
            managed_projects=managed_projects(),
            task_timezone=str(_timezone(m.data)),
            recovery=load_recovery_policy(m.data),
            remote_targets=list_remote_targets(m.data),
            local_backups=unified_backup_inventory(m.data),
            audit_events=query_audit(m.data, limit=50),
        )

    @app.get("/automation/tasks")
    def api_list_tasks():
        return jsonify(tasks=load_tasks(m.data))

    @app.post("/automation/tasks")
    def api_save_task():
        try:
            kind = request.form.get("type", "")
            target = request.form.get("target", "") if kind == "backup_run" else ""
            remote = request.form.get("remote_target", "") if kind == "backup_run" else ""
            if kind == "backup_run" and target not in managed_projects():
                raise ValueError("请先选择一个受管项目")
            if remote and not any(r["id"] == remote for r in list_remote_targets(m.data)):
                raise ValueError("所选远程存储不存在")
            with _TASK_LOCK:
                task = upsert_task(
                    m.data, name=request.form.get("name", ""), task_type=kind,
                    cron_expr=request.form.get("cron", ""), target=target, remote_target=remote,
                    enabled=request.form.get("enabled", "0") in ("1", "true", "on", "yes"),
                    task_id=request.form.get("id", ""),
                )
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        record_audit(m.data, session.get("user", "admin"), "task", "保存定时任务", task["name"], "ok", f"{task['type_label']} · {task['cron']}")
        return jsonify(task=task, message="定时任务已保存")

    @app.post("/automation/tasks/<task_id>/toggle")
    def api_toggle_task(task_id):
        with _TASK_LOCK:
            tasks = load_tasks(m.data)
            found = next((t for t in tasks if t.get("id") == task_id), None)
            if not found:
                abort(404)
            enabling = not (bool(found.get("enabled")) and bool(found.get("schedule_confirmed")))
            if enabling and found.get("type") == "backup_run" and found.get("target") not in managed_projects():
                return jsonify(message="请先编辑任务并选择要备份的受管项目"), 400
            found["enabled"] = enabling
            found["schedule_confirmed"] = enabling
            save_tasks(m.data, tasks)
        record_audit(m.data, session.get("user", "admin"), "task", "切换任务状态", found["name"], "ok", "已启用" if found["enabled"] else "已暂停")
        return jsonify(task=found, message="已启用" if found["enabled"] else "已暂停")

    @app.post("/automation/tasks/<task_id>/delete")
    def api_delete_task(task_id):
        with _TASK_LOCK:
            tasks = load_tasks(m.data)
            kept = [t for t in tasks if t.get("id") != task_id]
            if len(kept) == len(tasks):
                abort(404)
            save_tasks(m.data, kept)
        record_audit(m.data, session.get("user", "admin"), "task", "删除定时任务", task_id, "ok")
        return jsonify(message="任务已删除")

    @app.post("/automation/tasks/<task_id>/run")
    def api_run_task(task_id):
        if not any(t.get("id") == task_id for t in load_tasks(m.data)):
            abort(404)
        found = run_task(m, task_id, actor=session.get("user", "admin"))
        if found is None:
            return jsonify(message="任务正在运行或已移除"), 409
        return jsonify(task=found, message=found["last_message"]), (200 if found["last_status"] == "成功" else 409)

    @app.get("/automation/recovery")
    def api_get_recovery():
        return jsonify(load_recovery_policy(m.data))

    @app.post("/automation/recovery")
    def api_save_recovery():
        form = request.form
        payload = {
            "enabled": form.get("enabled", "0") in ("1", "true", "on", "yes"),
            "cooldown_seconds": int(form.get("cooldown_seconds", 300) or 300),
            "max_retries_per_hour": int(form.get("max_retries_per_hour", 3) or 3),
            "recover_unhealthy": form.get("recover_unhealthy", "1") in ("1", "true", "on", "yes"),
            "recover_exited": form.get("recover_exited", "1") in ("1", "true", "on", "yes"),
            "exclude": [x.strip() for x in form.get("exclude", "").replace("，", ",").split(",") if x.strip()],
        }
        saved = save_recovery_policy(m.data, payload)
        record_audit(m.data, session.get("user", "admin"), "recovery", "更新自动恢复策略", "全局", "ok", "已启用" if saved["enabled"] else "已关闭")
        return jsonify(policy=saved, message="自动恢复策略已保存")

    @app.post("/automation/recovery/check")
    def api_check_recovery():
        engine = m.docker.from_env()
        try:
            res = evaluate_and_recover(engine, m.data)
        finally:
            engine.close()
        return jsonify(res)

    @app.get("/automation/backups")
    def api_unified_backups():
        return jsonify(local=unified_backup_inventory(m.data), remote=list_remote_targets(m.data))

    @app.post("/automation/remote-backups")
    def api_save_remote_backup():
        try:
            saved = save_remote_target(m.data, request.form)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        record_audit(m.data, session.get("user", "admin"), "backup", "保存远程存储目标", saved["name"], "ok", saved["type"].upper())
        return jsonify(target=saved, message="远程存储配置已保存")

    @app.post("/automation/remote-backups/<tid>/test")
    def api_test_remote_backup(tid):
        try:
            ok, msg = test_remote_target(m.data, tid)
        except ValueError as exc:
            return jsonify(message=str(exc)), 404
        record_audit(m.data, session.get("user", "admin"), "backup", "测试远程存储连通性", tid, "ok" if ok else "error", msg)
        return jsonify(ok=ok, message=msg), (200 if ok else 409)

    @app.post("/automation/remote-backups/<tid>/delete")
    def api_delete_remote_backup(tid):
        if not delete_remote_target(m.data, tid):
            abort(404)
        record_audit(m.data, session.get("user", "admin"), "backup", "删除远程存储目标", tid, "ok")
        return jsonify(message="远程存储目标已删除")

    @app.get("/automation/audit")
    def api_query_audit():
        events = query_audit(
            m.data,
            category=request.args.get("category", "").strip(),
            status=request.args.get("status", "").strip(),
            query=request.args.get("q", "").strip(),
            limit=request.args.get("limit", 100),
        )
        return jsonify(events=events)
