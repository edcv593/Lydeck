"""Update policies, version locking, pre-release classification, and panel self-update guidance."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time

POLICY_FILENAME = "update-policies.json"
PRERELEASE_RE = re.compile(r"(?:^|[-_.])(alpha|beta|rc|dev|nightly|preview|snapshot|canary|pre)(?:[-_.]?\d*)?(?:$|[-_.])", re.I)


def default_policy():
    return {
        "auto_update_enabled": False,
        "auto_managed": True,
        "auto_adopted": False,
        "observe_hours": 0, "min_free_mb": 512, "scan_workers": 3,
        "protect_databases": True,
        "database_images": [],
        "schedule_cron": "0 3 * * *",
        "maintenance_window": {"enabled": False, "start": "02:00", "end": "05:00"},
        "allow_prerelease": False,
        "allowlist": [],
        "blocklist": [],
        "locked_containers": {},
        "ignored_versions": {},
        "tag_locks": {},
    }


def _policy_path(data_dir):
    return Path(data_dir) / POLICY_FILENAME


def _clean_list(values):
    if not isinstance(values, list):
        return []
    seen = set()
    cleaned = []
    for item in values:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


def _valid_hhmm(value, fallback):
    text = str(value or "").strip()
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        return text
    return fallback


def normalize_policy(raw):
    base = default_policy()
    if not isinstance(raw, dict):
        return base
    for key, low, high in (("observe_hours", 0, 72), ("min_free_mb", 0, 1048576), ("scan_workers", 1, 6)):
        try:
            base[key] = max(low, min(high, int(raw.get(key, base[key]))))
        except (TypeError, ValueError, OverflowError):
            pass
    base["database_images"] = _clean_list(raw.get("database_images"))
    base["protect_databases"] = raw.get("protect_databases") is not False
    base["auto_adopted"] = raw.get("auto_adopted") is True
    base["auto_managed"] = bool(raw.get("auto_managed", True))
    base["auto_update_enabled"] = bool(raw.get("auto_update_enabled", False))
    cron = str(raw.get("schedule_cron") or "0 3 * * *").strip()
    if len(cron.split()) == 5:
        base["schedule_cron"] = cron
    mw = raw.get("maintenance_window") or {}
    if isinstance(mw, dict):
        base["maintenance_window"] = {
            "enabled": bool(mw.get("enabled", False)),
            "start": _valid_hhmm(mw.get("start"), "02:00"),
            "end": _valid_hhmm(mw.get("end"), "05:00"),
        }
    base["allow_prerelease"] = bool(raw.get("allow_prerelease", False))
    base["allowlist"] = _clean_list(raw.get("allowlist"))
    base["blocklist"] = _clean_list(raw.get("blocklist"))
    locked = {}
    if isinstance(raw.get("locked_containers"), dict):
        for k, v in raw["locked_containers"].items():
            name = str(k or "").strip()
            if name and isinstance(v, dict):
                locked[name] = {
                    "locked_at": int(v.get("locked_at") or time.time()),
                    "ref": str(v.get("ref") or ""),
                    "reason": str(v.get("reason") or "手动锁定"),
                }
            elif name and v:
                locked[name] = {"locked_at": int(time.time()), "ref": "", "reason": "手动锁定"}
    base["locked_containers"] = locked
    ignored = {}
    if isinstance(raw.get("ignored_versions"), dict):
        for k, v in raw["ignored_versions"].items():
            name = str(k or "").strip()
            tags = _clean_list(v)
            if name and tags:
                ignored[name] = tags
    base["ignored_versions"] = ignored
    tag_locks = {}
    if isinstance(raw.get("tag_locks"), dict):
        for k, v in raw["tag_locks"].items():
            name = str(k or "").strip()
            if not name or not isinstance(v, dict):
                continue
            mode = str(v.get("mode") or "minor").strip().lower()
            if mode not in ("major", "minor", "patch", "regex"):
                mode = "minor"
            pattern = str(v.get("pattern") or "").strip()[:120]
            if mode == "regex":
                if not pattern:
                    continue
                try:
                    re.compile(pattern)
                except re.error:
                    continue
            tag_locks[name] = {"mode": mode, "pattern": pattern}
    base["tag_locks"] = tag_locks
    return base


def load_policy(data_dir):
    path = _policy_path(data_dir)
    if not path.is_file():
        return default_policy()
    try:
        return normalize_policy(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return default_policy()


def save_policy(data_dir, payload):
    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    normalized = normalize_policy(payload)
    target = _policy_path(data_dir)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return normalized


def is_prerelease(tag):
    text = str(tag or "").strip()
    if not text:
        return False
    return bool(PRERELEASE_RE.search(text))


def classify_tags(tags):
    return [
        {"tag": t, "channel": "prerelease" if is_prerelease(t) else "stable"}
        for t in (tags or [])
    ]


def panel_now(data_dir):
    from automation_ops import _timezone
    return datetime.now(_timezone(data_dir))


def cron_due(expr, now):
    from automation_ops import cron_matches
    return cron_matches(expr, now)


def next_run(expr, now):
    from datetime import timedelta
    from automation_ops import _cron_values, _CRON_RANGES, validate_cron
    from itertools import product
    parts = validate_cron(expr).split()
    minutes, hours, days, months, weekdays = [
        sorted(_cron_values(field, *bounds)) for field, bounds in zip(parts, _CRON_RANGES)]
    for offset in range(1462):
        day = now + timedelta(days=offset)
        if day.month not in months:
            continue
        dow = (day.weekday()+1)%7
        matches = (day.day in days, dow in weekdays or (dow == 0 and 7 in weekdays))
        if not (all(matches) if any(x.startswith("*") for x in (parts[2], parts[4])) else any(matches)):
            continue
        for hour, minute in product(hours, minutes):
            dt = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt > now:
                return dt.isoformat(timespec="minutes")
    return ""


def in_maintenance_window(policy, now_dt=None):
    mw = (policy or {}).get("maintenance_window") or {}
    if not mw.get("enabled"):
        return True
    now_dt = now_dt or datetime.now()
    cur = now_dt.hour * 60 + now_dt.minute
    sh, sm = map(int, _valid_hhmm(mw.get("start"), "02:00").split(":"))
    eh, em = map(int, _valid_hhmm(mw.get("end"), "05:00").split(":"))
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m <= end_m:
        return start_m <= cur <= end_m
    return cur >= start_m or cur <= end_m


def is_locked(policy, conn, container_name, project_name=""):
    if container_name and container_name in (policy or {}).get("locked_containers", {}):
        return True
    if conn is not None:
        if container_name and conn.execute("SELECT 1 FROM policies WHERE name=? AND mode='locked'", (container_name,)).fetchone():
            return True
        if project_name and conn.execute("SELECT 1 FROM stack_updates WHERE project=? AND mode='locked'", (project_name,)).fetchone():
            return True
    return False


def set_container_lock(data_dir, conn, container_name, locked, ref="", reason="手动锁定"):
    policy = load_policy(data_dir)
    if locked:
        policy["locked_containers"][container_name] = {
            "locked_at": int(time.time()),
            "ref": str(ref or ""),
            "reason": str(reason or "手动锁定"),
        }
        if conn is not None:
            conn.execute("INSERT OR REPLACE INTO policies(name, mode) VALUES(?, 'locked')", (container_name,))
    else:
        policy["locked_containers"].pop(container_name, None)
        if conn is not None:
            conn.execute("DELETE FROM policies WHERE name=? AND mode='locked'", (container_name,))
    return save_policy(data_dir, policy)


def toggle_ignored_version(data_dir, container_name, tag, ignore=True):
    policy = load_policy(data_dir)
    tag = str(tag or "").strip()
    if not container_name or not tag:
        return policy
    existing = list(policy["ignored_versions"].get(container_name) or [])
    if ignore:
        if tag not in existing:
            existing.append(tag)
        policy["ignored_versions"][container_name] = existing
    else:
        existing = [t for t in existing if t != tag]
        if existing:
            policy["ignored_versions"][container_name] = existing
        else:
            policy["ignored_versions"].pop(container_name, None)
    return save_policy(data_dir, policy)


def is_ignored(policy, container_name, tag):
    if not container_name or not tag:
        return False
    return tag in ((policy or {}).get("ignored_versions", {}).get(container_name) or [])



_SEMVER_PARTS_RE = re.compile(r"^[^0-9]*?([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?")


def _extract_tag_from_ref(ref):
    text = str(ref or "").strip()
    if not text:
        return ""
    last = text.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else "latest"


def tag_allowed_by_lock(rule, current_tag, target_tag):
    """Evaluate a tag_locks rule (major/minor/patch/regex) against current and target tags."""
    if not isinstance(rule, dict):
        return True, ""
    mode = str(rule.get("mode") or "").strip().lower()
    cur = str(current_tag or "").strip()
    tgt = str(target_tag or "").strip()
    if not tgt or (cur and tgt == cur):
        return True, ""
    if mode == "regex":
        pattern = str(rule.get("pattern") or "").strip()
        if not pattern:
            return True, ""
        try:
            if re.search(pattern, tgt):
                return True, ""
        except re.error:
            return True, ""
        return False, f"目标标签 {tgt} 不匹配正则规则 /{pattern}/"
    cm = _SEMVER_PARTS_RE.match(cur)
    tm = _SEMVER_PARTS_RE.match(tgt)
    if not cm or not tm:
        return True, ""
    if mode == "major" and cm.group(1) != tm.group(1):
        return False, f"已锁定主版本 {cm.group(1)}.x，跳过 {tgt}"
    if mode == "minor" and (cm.group(1), cm.group(2) or "0") != (tm.group(1), tm.group(2) or "0"):
        return False, f"已锁定次版本 {cm.group(1)}.{cm.group(2) or '0'}.x，跳过 {tgt}"
    if mode == "patch" and (cm.group(1), cm.group(2) or "0", cm.group(3) or "0") != (tm.group(1), tm.group(2) or "0", tm.group(3) or "0"):
        return False, f"已锁定补丁版本 {cur}，跳过 {tgt}"
    return True, ""


def filter_tags_by_lock(policy, name, project, current_ref, tags):
    rules = (policy or {}).get("tag_locks") or {}
    rule = rules.get(name) or (rules.get(project) if project else None)
    if not rule:
        return list(tags or [])
    cur_tag = _extract_tag_from_ref(current_ref)
    return [t for t in (tags or []) if tag_allowed_by_lock(rule, cur_tag, t)[0]]


def _repository(ref):
    repo = str(ref or "").strip().lower().split("@", 1)[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    return repo.removeprefix("docker.io/").removeprefix("index.docker.io/")


def database_image(ref, custom=()):
    repo = _repository(ref)
    image = repo.rsplit("/", 1)[-1]
    for pattern in custom or ():
        key = _repository(pattern)
        if key and key in (repo, image):
            return True
    return image in {"postgres", "mysql", "mariadb", "mongo", "mongodb", "postgresql",
                     "timescaledb", "postgis", "percona", "cockroach", "clickhouse-server",
                     "redis", "valkey", "influxdb", "mssql-server", "neo4j", "cassandra",
                     "mariadb-galera", "postgresql-repmgr", "pgvector", "mysql-server",
                     "percona-server", "elasticsearch", "opensearch", "mongodb-community-server"}


def can_auto_update(policy, conn, name, project="", current_ref="", target_tag="", update_kind="same", now_dt=None):
    if is_locked(policy, conn, name, project):
        if update_kind == "upgrade":
            return False, "版本已锁定，禁止跨版本自动升级"
        return False, "容器已锁定，跳过自动更新"
    if not (policy or {}).get("auto_update_enabled"):
        return False, "自动更新策略未开启"
    if policy.get("protect_databases", True) and database_image(current_ref, policy.get("database_images")):
        return False, "数据库保护开启，请备份后手动更新"
    if target_tag and is_ignored(policy, name, target_tag):
        return False, f"版本 {target_tag} 已被忽略"
    blocklist = set(policy.get("blocklist") or [])
    if name in blocklist or (project and project in blocklist):
        return False, "容器或项目在黑名单中"
    allowlist = set(policy.get("allowlist") or [])
    if allowlist and name not in allowlist and (not project or project not in allowlist):
        return False, "容器或项目不在白名单中"
    if not in_maintenance_window(policy, now_dt):
        return False, "当前不在维护窗口内"
    if target_tag and is_prerelease(target_tag) and not policy.get("allow_prerelease"):
        return False, f"测试版 {target_tag} 未开启自动升级"
    rules = (policy or {}).get("tag_locks") or {}
    rule = rules.get(name) or (rules.get(project) if project else None)
    if rule and target_tag:
        ok_tag, tag_reason = tag_allowed_by_lock(rule, _extract_tag_from_ref(current_ref), target_tag)
        if not ok_tag:
            return False, tag_reason
    return True, "允许自动更新"


def verify_container_health(container, timeout=20, poll_interval=0.5):
    """Verify a recreated container stays running and passes Docker healthcheck if configured."""
    deadline = time.monotonic() + max(1, timeout)
    initial_restarts = container.attrs.get("RestartCount", 0)
    while True:
        container.reload()
        state = container.attrs.get("State") or {}
        if container.status != "running":
            raise RuntimeError("exited")
        if container.attrs.get("RestartCount", 0) > initial_restarts:
            raise RuntimeError("exited")
        health = (state.get("Health") or {}).get("Status", "")
        if health == "unhealthy":
            raise RuntimeError("unhealthy")
        if health in ("", "healthy"):
            return True
        if time.monotonic() >= deadline:
            raise RuntimeError("healthcheck timeout")
        time.sleep(poll_interval)


_PANEL_VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.?(\d+)?)?$", re.I)
_PRE_RANK = {"alpha": 1, "beta": 2, "rc": 3}


def _panel_ver_key(tag):
    m = _PANEL_VER_RE.fullmatch(str(tag or "").strip())
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = (m.group(4) or "").lower()
    if not pre:
        return (major, minor, patch, 1, 0, 0)
    return (major, minor, patch, 0, _PRE_RANK.get(pre, 0), int(m.group(5) or 0))


release_key = _panel_ver_key


def pick_latest_panel_tag(tags):
    best = ""
    best_key = None
    for t in (tags or []):
        s = str(t or "").strip()
        if not s or s.lower().startswith("sha-"):
            continue
        k = _panel_ver_key(s)
        if k is not None and (best_key is None or k > best_key):
            best_key = k
            best = s
    return best


def panel_update_info(current_version, revision, latest_tag="", check_error="", image_ref="ghcr.io/edcv593/lydeck"):
    clean_cur = str(current_version or "v0.30.0-beta.1").strip()
    clean_latest = str(latest_tag or "").strip()
    cur_key = _panel_ver_key(clean_cur)
    latest_key = _panel_ver_key(clean_latest)
    if clean_latest.lower().startswith("sha-") or latest_key is None:
        has_update = False
        effective_latest = clean_cur
    elif cur_key is not None:
        has_update = latest_key > cur_key
        effective_latest = clean_latest if has_update else clean_cur
    else:
        has_update = bool(clean_latest and clean_latest != clean_cur)
        effective_latest = clean_latest or clean_cur
    return {
        "current_version": clean_cur,
        "revision": str(revision or "")[:12],
        "latest_version": effective_latest,
        "has_update": has_update,
        "check_error": check_error,
        "image_ref": image_ref,
        "safe_upgrade_cmd": f"docker compose pull center && docker compose up -d center",
        "rollback_cmd": f"IMAGE_TAG={clean_cur} docker compose up -d center",
        "note": "面板以单 Worker 模式运行，为避免自我销毁导致中断，请在宿主机执行升级或回退命令。",
    }
