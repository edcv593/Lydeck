"""10-class intelligent log anomaly recognition and diagnostic engine.

All classifications are pure, deterministic, and secret-safe: outputs contain
only static diagnostic metadata, valid internal navigation links, integer
backoff estimates, and a short SHA-1 fingerprint (never raw tokens or URLs).
"""
from datetime import datetime, timezone
import hashlib
import re

_RETRY_AFTER_RE = re.compile(
    r"(?:retry[-_\s]?after|重试等待|短暂退避|退避|等待)\s*[:=：]?\s*"
    r"(\d{1,6})\s*(秒|分钟|分|小时|时|s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?)?",
    re.I,
)
_UNIT_SECONDS = {
    "": 1,
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1, "秒": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60, "分": 60, "分钟": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600, "时": 3600, "小时": 3600,
}

# Ordered most-specific first so e.g. sqlite3.OperationalError: database is locked
# maps to db_locked instead of generic python_exception.
RULES = (
    {
        "code": "db_locked",
        "label": "数据库锁定",
        "severity": "error",
        "pattern": re.compile(
            r"database\s+(?:table\s+)?is\s+locked|sqlite_busy|sqlite3\.operationalerror|"
            r"数据库锁定|数据库忙|日志暂不可用|disk\s+i/o\s+error",
            re.I,
        ),
        "root_cause": "SQLite 数据文件存在并发写入冲突、锁等待超时或存储 I/O 阻塞。",
        "suggestions": (
            "确认没有重复启动多个面板进程同时挂载同一数据目录。",
            "检查宿主机磁盘空间、I/O 延迟及数据卷是否位于高延迟网络文件系统。",
            "如持续复现，可在低峰期重启面板并先备份数据目录。",
        ),
        "actions": (
            {"label": "系统诊断", "href": "/diagnostics"},
            {"label": "备份与保护", "href": "/docker/protection"},
        ),
    },
    {
        "code": "http_rate_limit",
        "label": "HTTP 429 限流/配额耗尽",
        "severity": "warn",
        "pattern": re.compile(
            r"\b(?:http\s*429|status\s*429|429\s+too\s+many)\b|\b429\b|"
            r"too\s+many\s+requests|rate\s*limit(?:ed|ing)?|retry[-_\s]?after|"
            r"配额已(?:达|用)|额度用完|短暂退避",
            re.I,
        ),
        "root_cause": "上游镜像仓库、GitHub API 或云加速中继触发了速率限制或日配额上限。",
        "suggestions": (
            "等待退避窗口结束后再重试，避免频繁手动刷新触发连续限流。",
            "如使用 Docker Hub/GHCR，可在设置中配置登录凭据或切换云加速/镜像加速源。",
            "检查定时更新检查频率，适当拉长检查间隔以降低请求次数。",
        ),
        "actions": (
            {"label": "云加速与代理", "href": "/settings/advanced"},
            {"label": "镜像更新中心", "href": "/update-center"},
        ),
    },
    {
        "code": "http_auth",
        "label": "HTTP 401/403 鉴权或权限拒绝",
        "severity": "error",
        "pattern": re.compile(
            r"\b(?:http\s*(?:401|403)|status\s*(?:401|403)|(?:401|403)\s+(?:unauthorized|forbidden))\b|"
            r"授权失败|unauthorized|forbidden|invalid\s+credentials|authorization\s+failed|"
            r"key\s*无效|已失效|已到期或被禁用|access\s+denied",
            re.I,
        ),
        "root_cause": "目标镜像仓库、云加速网关或外部接口的凭据缺失、过期、权限不足或授权被禁用。",
        "suggestions": (
            "核对私有镜像仓库账号、PAT Token（如 read:packages）是否有效且未过期。",
            "若使用云加速服务，检查会员授权 Key 状态与允许作用域。",
            "确认面板管理员角色与目标资源访问权限匹配。",
        ),
        "actions": (
            {"label": "网络与云加速", "href": "/settings/advanced"},
            {"label": "镜像仓库配置", "href": "/registries"},
        ),
    },
    {
        "code": "tls_timeout",
        "label": "TLS 握手或连接超时",
        "severity": "warn",
        "pattern": re.compile(
            r"tls\s*handshake\s*timeout|tls\s*握手超时|tls\s*timeout|ssl[a-z]*error|"
            r"certificate\s+(?:has\s+expired|verify\s+failed|invalid)|x509:|"
            r"connection\s+timed\s+out|read\s+timed\s+out|connecttimeout|readtimeout|"
            r"连接超时|连接中断\s*eof/reset|网关超时",
            re.I,
        ),
        "root_cause": "与上游仓库、云中继或外部 API 建立 TLS 连接超时、连接中断或证书校验失败。",
        "suggestions": (
            "检查宿主机出网连通性、DNS 解析、代理配置以及系统时间是否准确。",
            "在网络设置中执行连通性探测，必要时启用云加速网关或备用镜像源。",
            "如提示证书异常，请检查自签证书信任链或中间代理拦截设置。",
        ),
        "actions": (
            {"label": "网络加速设置", "href": "/settings/advanced"},
            {"label": "系统诊断", "href": "/diagnostics"},
        ),
    },
    {
        "code": "digest_mismatch",
        "label": "镜像摘要不一致",
        "severity": "error",
        "pattern": re.compile(
            r"digest\s+mismatch|摘要不一致|摘要校验|摘要已变化|sha256[:\s].*mismatch|"
            r"checksum\s+mismatch|manifest\s+mismatch|content\s+digest|镜像摘要.*(?:不匹配|失败|错误)",
            re.I,
        ),
        "root_cause": "拉取或校验后的镜像 Manifest/Content Digest 与预期摘要不一致，可能存在标签漂移或缓存不一致。",
        "suggestions": (
            "避免仅依赖可变标签判断版本，刷新远程镜像信息后重新核对摘要。",
            "检查镜像加速源或代理缓存是否返回了过期镜像层，必要时切换直连校验。",
            "若该摘要已被隔离，先在系统体检确认变更安全后再解除隔离。",
        ),
        "actions": (
            {"label": "镜像更新中心", "href": "/update-center"},
            {"label": "本地镜像", "href": "/docker/images"},
        ),
    },
    {
        "code": "oom",
        "label": "OOM 内存不足",
        "severity": "error",
        "pattern": re.compile(
            r"\boom\b|oomkilled|out\s+of\s+memory|cannot\s+allocate\s+memory|"
            r"exit\s*code\s*137|退出码\s*137|内存不足",
            re.I,
        ),
        "root_cause": "容器或宿主进程超出可用内存或 cgroup 内存上限，被内核 OOM Killer 终止。",
        "suggestions": (
            "检查容器内存限制与近期峰值占用，适当调高 mem_limit 或释放宿主机内存。",
            "排查应用是否存在内存泄漏、缓存无上限增长或并发任务过多。",
            "如为数据库或索引服务，优先核对缓冲池与工作线程配置。",
        ),
        "actions": (
            {"label": "容器实例", "href": "/docker/containers"},
            {"label": "系统体检", "href": "/health"},
        ),
    },
    {
        "code": "adoption_drift",
        "label": "接管身份漂移",
        "severity": "warn",
        "pattern": re.compile(
            r"接管.*(?:漂移|不一致|变化|失效)|身份(?:已)?(?:漂移|变化)|"
            r"基线.*(?:漂移|不一致|变化)|adoption.*(?:drift|mismatch)|"
            r"启动时间已变化|baseline\s*mismatch|identity\s*drift|cid\s*mismatch",
            re.I,
        ),
        "root_cause": "容器被外部重建、重启或变更配置，导致实际容器 ID、启动时间或基线签名与接管记录不一致。",
        "suggestions": (
            "确认该变更是否为预期运维操作（如手动 Compose 重建或升级）。",
            "在系统体检中核对接管基线差异，确认安全后重新固化基线。",
            "避免在自动更新与人工变更同时执行，防止身份锁冲突。",
        ),
        "actions": (
            {"label": "系统体检", "href": "/health"},
            {"label": "容器实例", "href": "/docker/containers"},
        ),
    },
    {
        "code": "mount_failure",
        "label": "挂载失败",
        "severity": "error",
        "pattern": re.compile(
            r"挂载失败|mount\s+failed|failed\s+to\s+mount|error\s+mounting|"
            r"invalid\s+mount|bind\s+source\s+path\s+does\s+not\s+exist|"
            r"read-only\s+file\s+system|卷挂载.*失败|"
            r"no\s+such\s+file\s+or\s+directory.*(?:mount|volume|bind)|"
            r"permission\s+denied.*(?:mount|volume|bind|/data|/var|/etc)",
            re.I,
        ),
        "root_cause": "宿主机挂载路径不存在、文件/目录类型冲突、只读文件系统限制或容器运行用户无读写权限。",
        "suggestions": (
            "确认宿主机源目录已创建且路径拼写正确，未被误删或移动。",
            "排查将文件挂载为目录（或反之）的类型冲突及只读挂载标记。",
            "核对宿主机目录属主/权限（UID/GID）与容器进程要求是否一致。",
        ),
        "actions": (
            {"label": "数据卷", "href": "/docker/volumes"},
            {"label": "容器实例", "href": "/docker/containers"},
        ),
    },
    {
        "code": "delivery_failure",
        "label": "通知投递失败",
        "severity": "warn",
        "pattern": re.compile(
            r"通知.*失败|投递.*失败|webhook.*fail|smtp.*(?:error|fail)|"
            r"delivery.*fail|巡检通知失败|发送通知失败",
            re.I,
        ),
        "root_cause": "告警通知通道（Webhook/企业微信/Bark/ntfy/SMTP）连接异常、鉴权失效或对方接口拒收。",
        "suggestions": (
            "在告警与通知页面发送测试消息，确认通道地址与鉴权参数有效。",
            "检查对方服务限流策略、代理设置或 SMTP 端口连通性。",
            "配置备用通知通道以免关键异常告警漏发。",
        ),
        "actions": (
            {"label": "告警与通知", "href": "/notifications"},
            {"label": "投递历史", "href": "/notifications/history"},
        ),
    },
    {
        "code": "python_exception",
        "label": "Python 运行异常",
        "severity": "error",
        "pattern": re.compile(
            r"\btraceback\b|"
            r"\b(?:RuntimeError|ValueError|TypeError|KeyError|AttributeError|IndexError|"
            r"ZeroDivisionError|ImportError|ModuleNotFoundError|FileNotFoundError|"
            r"PermissionError|JSONDecodeError|NameError|UnboundLocalError|AssertionError|"
            r"OSError|UnicodeDecodeError|UnicodeEncodeError|ConnectionError|TimeoutError|"
            r"HTTPError|RequestException)\b|"
            r"python\s*异常|未处理异常|定时检查未完成\s*·",
            re.I,
        ),
        "root_cause": "后台任务或接口处理过程中触发了未预期的 Python 异常，可能源于配置异常或外部返回格式变化。",
        "suggestions": (
            "结合相邻时间的系统运行日志定位触发模块与前置操作。",
            "核对环境变量、Compose 模板和配置文件格式是否正确。",
            "若持续复现，导出脱敏诊断报告并反馈对应异常类型与版本号。",
        ),
        "actions": (
            {"label": "系统诊断", "href": "/diagnostics"},
            {"label": "运行日志", "href": "/runtime-logs"},
        ),
    },
)

RULE_MAP = {rule["code"]: rule for rule in RULES}
DIAGNOSTIC_CODES = tuple(rule["code"] for rule in RULES)

_HEX_ID_RE = re.compile(r"\b[a-f0-9]{12,64}\b", re.I)
_JOB_NUM_RE = re.compile(r"#\d+")
_NUM_RE = re.compile(r"\b\d+\b")
_SPACE_RE = re.compile(r"\s+")
_RECOVERY_TEXT_RE = re.compile(
    r"恢复验证通过|已恢复|recovered|verified|请求成功|无需更新|已完成|完成|成功|ok\b|基线记录",
    re.I,
)
_TARGET_SOURCES = frozenset({"container", "recovery", "docker", "scan"})


def _extract_subject(source, title):
    """Extract a normalized target/subject key for grouping recovery events."""
    raw = str(title or "").strip()
    if "·" in raw:
        left, right = raw.split("·", 1)
        if source == "delivery":
            return left.strip().lower()[:64]
        subject = right.strip()
    else:
        subject = raw
    subject = _JOB_NUM_RE.sub("", subject)
    subject = _SPACE_RE.sub(" ", subject).strip().lower()[:80]
    return subject


def _subject_compatible(issue_sources, issue_subject, row_source, row_subject):
    if not issue_subject or not row_subject or issue_subject != row_subject:
        return False
    if row_source in issue_sources:
        return True
    if row_source in _TARGET_SOURCES and any(s in _TARGET_SOURCES for s in issue_sources):
        return True
    return False


def _find_recovery(entry, ok_events):
    """Return the latest qualifying recovery row after an issue's last_seen, or None."""
    last_seen = int(entry.get("last_seen") or 0)
    if not last_seen:
        return None
    subject = entry.get("subject") or ""
    issue_sources = set(entry.get("sources") or ())
    best = None
    for ev in ok_events:
        ev_stamp = int(ev.get("stamp") or 0)
        if ev_stamp <= last_seen:
            continue
        if not _subject_compatible(issue_sources, subject, ev.get("source"), ev.get("subject")):
            continue
        ev_text = f"{ev.get('title', '')} {ev.get('detail', '')}"
        if ev.get("source") == "container" or _RECOVERY_TEXT_RE.search(ev_text):
            if best is None or ev_stamp >= best["stamp"]:
                best = ev
    return best


def summarize_issues(rows, all_rows=None):
    """Aggregate diagnosed entries by fingerprint with occurrence bounds and auto-archiving."""
    groups = {}
    for row in rows:
        diag = row.get("diagnostic")
        if not diag:
            continue
        fp = diag["fingerprint"]
        stamp = int(row.get("stamp") or 0)
        title = str(row.get("title") or "")[:160]
        src = str(row.get("source") or "")
        ver = str(row.get("app_version") or "").strip()
        entry = groups.get(fp)
        if entry is None:
            entry = {
                "fingerprint": fp,
                "code": diag["code"],
                "label": diag["label"],
                "severity": diag["severity"],
                "root_cause": diag["root_cause"],
                "suggestions": list(diag["suggestions"]),
                "actions": [dict(a) for a in diag["actions"]],
                "count": 0,
                "first_seen": stamp,
                "last_seen": stamp,
                "sample_title": title,
                "subject": _extract_subject(src, title),
                "sources": [],
                "versions": [],
                "status": "active",
                "resolved_at": 0,
                "resolved_by": "",
            }
            if "estimated_recovery_text" in diag:
                entry["retry_after_seconds"] = diag["retry_after_seconds"]
                entry["estimated_recovery_at"] = diag["estimated_recovery_at"]
                entry["estimated_recovery_text"] = diag["estimated_recovery_text"]
            groups[fp] = entry
        entry["count"] += 1
        if stamp and (not entry["first_seen"] or stamp < entry["first_seen"]):
            entry["first_seen"] = stamp
        if stamp >= entry["last_seen"]:
            entry["last_seen"] = stamp
            entry["sample_title"] = title
            if "estimated_recovery_text" in diag:
                entry["retry_after_seconds"] = diag["retry_after_seconds"]
                entry["estimated_recovery_at"] = diag["estimated_recovery_at"]
                entry["estimated_recovery_text"] = diag["estimated_recovery_text"]
        if src and src not in entry["sources"]:
            entry["sources"].append(src)
        if ver and ver not in entry["versions"]:
            entry["versions"].append(ver)

    ref_rows = rows if all_rows is None else all_rows
    ok_events = []
    for row in ref_rows:
        if row.get("level") == "ok" and not row.get("diagnostic"):
            ok_events.append({
                "stamp": int(row.get("stamp") or 0),
                "source": str(row.get("source") or ""),
                "title": str(row.get("title") or "")[:160],
                "detail": str(row.get("detail") or "")[:160],
                "subject": _extract_subject(row.get("source"), row.get("title")),
            })
    for entry in groups.values():
        rec = _find_recovery(entry, ok_events)
        if rec is not None:
            entry["status"] = "archived"
            entry["resolved_at"] = rec["stamp"]
            entry["resolved_by"] = rec["title"]

    status_rank = {"active": 0, "archived": 1}
    sev_rank = {"error": 0, "warn": 1}
    return sorted(
        groups.values(),
        key=lambda item: (
            status_rank.get(item["status"], 9),
            sev_rank.get(item["severity"], 9),
            -item["last_seen"],
            -item["count"],
        ),
    )


def split_issue_lifecycle(rows, all_rows=None):
    """Return (active_issues, archived_issues) derived from diagnosed log rows."""
    issues = summarize_issues(rows, all_rows=all_rows)
    active = [item for item in issues if item.get("status") != "archived"]
    archived = [item for item in issues if item.get("status") == "archived"]
    return active, archived


def collapse_rows(rows, issues=None):
    """Deduplicate diagnosed entries sharing a fingerprint while preserving non-diagnosed rows."""
    issue_map = {item["fingerprint"]: item for item in (issues or ())}
    grouped = {}
    out = []
    for row in rows:
        fp = str(row.get("fingerprint") or "")
        stamp = int(row.get("stamp") or 0)
        if not fp:
            copy = dict(row)
            copy["repeat_count"] = 1
            copy["first_seen"] = stamp
            copy["last_seen"] = stamp
            copy["merged_sources"] = [row["source"]] if row.get("source") else []
            copy["issue_status"] = ""
            copy["resolved_at"] = 0
            copy["resolved_by"] = ""
            out.append(copy)
            continue
        existing = grouped.get(fp)
        if existing is None:
            copy = dict(row)
            issue = issue_map.get(fp)
            copy["repeat_count"] = 1
            copy["first_seen"] = stamp
            copy["last_seen"] = stamp
            copy["merged_sources"] = [row["source"]] if row.get("source") else []
            copy["versions"] = [row["app_version"]] if row.get("app_version") else []
            copy["issue_status"] = issue["status"] if issue else "active"
            copy["resolved_at"] = issue["resolved_at"] if issue else 0
            copy["resolved_by"] = issue["resolved_by"] if issue else ""
            grouped[fp] = copy
            out.append(copy)
            continue
        existing["repeat_count"] += 1
        if stamp and (not existing["first_seen"] or stamp < existing["first_seen"]):
            existing["first_seen"] = stamp
        if stamp > existing["last_seen"]:
            existing["last_seen"] = stamp
            existing["stamp"] = stamp
            existing["title"] = row.get("title", existing["title"])
            existing["detail"] = row.get("detail", existing["detail"])
            existing["level"] = row.get("level", existing["level"])
            existing["diagnostic"] = row.get("diagnostic", existing.get("diagnostic"))
        src = row.get("source")
        if src and src not in existing["merged_sources"]:
            existing["merged_sources"].append(src)
        ver = row.get("app_version")
        if ver and ver not in existing["versions"]:
            existing["versions"].append(ver)
    out.sort(key=lambda item: int(item.get("last_seen") or item.get("stamp") or 0), reverse=True)
    return out


def make_fingerprint(code, title):
    """Build a short deterministic fingerprint for grouping recurring anomalies."""
    norm = str(title or "").lower()
    norm = _JOB_NUM_RE.sub("#n", norm)
    norm = _HEX_ID_RE.sub("<id>", norm)
    norm = _NUM_RE.sub("<n>", norm)
    norm = _SPACE_RE.sub(" ", norm).strip()[:160]
    return hashlib.sha1(f"{code}|{norm}".encode("utf-8")).hexdigest()[:12]


def _format_duration(seconds):
    seconds = max(1, int(seconds))
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds >= 3600:
        hours, rem = divmod(seconds, 3600)
        mins = rem // 60
        return f"{hours} 小时 {mins} 分钟" if mins else f"{hours} 小时"
    if seconds >= 60:
        mins, rem = divmod(seconds, 60)
        return f"{mins} 分钟 {rem} 秒" if rem else f"{mins} 分钟"
    return f"{seconds} 秒"


def estimate_rate_limit_backoff(text, stamp=0):
    """Estimate retry backoff seconds and recovery timestamp for HTTP 429 errors."""
    raw = str(text or "")
    seconds = 0
    match = _RETRY_AFTER_RE.search(raw)
    if match:
        qty = int(match.group(1))
        unit = (match.group(2) or "").lower()
        seconds = qty * _UNIT_SECONDS.get(unit, 1)
    elif re.search(r"配额已|额度用完|quota", raw, re.I):
        seconds = 900
    elif "短暂退避" in raw:
        seconds = 45
    else:
        seconds = 60
    seconds = max(5, min(86400, int(seconds)))
    dur = _format_duration(seconds)
    result = {"retry_after_seconds": seconds}
    if stamp and int(stamp) > 0:
        target = int(stamp) + seconds
        utc_text = datetime.fromtimestamp(target, tz=timezone.utc).strftime("%H:%M:%S UTC")
        result["estimated_recovery_at"] = target
        result["estimated_recovery_text"] = f"预计退避 {dur} 后重试（约 {utc_text}）"
    else:
        result["estimated_recovery_at"] = 0
        result["estimated_recovery_text"] = f"建议退避约 {dur} 后重试"
    return result


def _build_match(rule, title, detail, stamp=0):
    payload = {
        "code": rule["code"],
        "label": rule["label"],
        "severity": rule["severity"],
        "root_cause": rule["root_cause"],
        "suggestions": list(rule["suggestions"]),
        "actions": [dict(a) for a in rule["actions"]],
        "fingerprint": make_fingerprint(rule["code"], title),
    }
    if rule["code"] == "http_rate_limit":
        payload.update(estimate_rate_limit_backoff(f"{title} {detail}", stamp=stamp))
    return payload


def classify(title, detail="", *, source="", level="", stamp=0, hint_code=""):
    """Classify a single log entry into one of the 10 anomaly categories or None."""
    if level == "ok":
        return None
    if hint_code and hint_code in RULE_MAP:
        return _build_match(RULE_MAP[hint_code], title, detail, stamp=stamp)
    text = f"{title or ''} {detail or ''}"
    for rule in RULES:
        if rule["pattern"].search(text):
            return _build_match(rule, title, detail, stamp=stamp)
    if source == "delivery" and level == "error":
        return _build_match(RULE_MAP["delivery_failure"], title, detail, stamp=stamp)
    return None


def classify_code(title, detail="", *, source="", level=""):
    """Return only the static diagnostic code (safe to store prior to redaction)."""
    hit = classify(title, detail, source=source, level=level)
    return hit["code"] if hit else ""



