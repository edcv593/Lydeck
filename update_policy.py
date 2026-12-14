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
        "schedule_cron": "0 3 * * *",
        "maintenance_window": {"enabled": False, "start": "02:00", "end": "05:00"},
        "allow_prerelease": False,
        "allowlist": [],
        "blocklist": [],
        "locked_containers": {},
        "ignored_versions": {},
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


def can_auto_update(policy, conn, name, project="", current_ref="", target_tag="", update_kind="same", now_dt=None):
    if is_locked(policy, conn, name, project):
        if update_kind == "upgrade":
            return False, "版本已锁定，禁止跨版本自动升级"
        return False, "容器已锁定，跳过自动更新"
    if not (policy or {}).get("auto_update_enabled"):
        return False, "自动更新策略未开启"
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


def release_key(tag):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)\.?(\d+))?", tag)
    if not match: return ()
    return (*map(int, match.groups()[:3]), {"alpha":0,"beta":1,"rc":2,None:3}[match[4]], int(match[5] or 0))


def panel_update_info(current_version, revision, latest_tag="", check_error="", image_ref="ghcr.io/edcv593/docker-manger"):
    clean_cur = str(current_version or "v0.31.0-beta.1").strip()
    clean_latest = str(latest_tag or "").strip()
    has_update = bool(release_key(clean_cur) and release_key(clean_latest)>release_key(clean_cur))
    return {
        "current_version": clean_cur,
        "revision": str(revision or "")[:12],
        "latest_version": clean_latest or "尚未核验",
        "has_update": has_update,
        "check_error": check_error,
        "image_ref": image_ref,
        "safe_upgrade_cmd": "先备份 compose.yaml、.env 和面板数据卷，修改 center 镜像标签，再执行 docker compose pull center && docker compose up -d --no-deps center",
        "rollback_cmd": f"在宿主机还原升级前的 compose.yaml 和 .env，执行 docker compose up -d center --no-deps --pull never",
        "note": "面板以单 Worker 模式运行，为避免自我销毁导致中断，请在宿主机执行升级或回退命令。",
    }


def cron_due(expression, now=None):
    """Numeric five-field Cron, including lists, ranges, steps and Sunday 0/7."""
    now = now or datetime.now()
    fields = str(expression).split()
    if len(fields)!=5:
        raise ValueError("Cron 需要分、时、日、月、星期五项")
    hits = []
    for field, value, low, high in zip(fields,
            (now.minute,now.hour,now.day,now.month,now.isoweekday()),(0,0,1,1,0),(59,23,31,12,7)):
        allowed=set()
        for part in field.split(","):
            base,slash,step = part.partition("/")
            if slash and (not step.isdigit() or not 1<=int(step)<=high+1):
                raise ValueError("Cron 步长无效")
            if base=="*":
                start,end=low,high
            elif re.fullmatch("[0-9]+(-[0-9]+)?",base):
                left,sep,right=base.partition("-")
                start=int(left)
                end=int(right) if sep else (high if slash else start)
            else:
                raise ValueError("Cron 请使用数字、星号、范围、逗号或步长")
            if not low<=start<=end<=high:
                raise ValueError("Cron 数值或范围无效")
            allowed.update(range(start,end+1,int(step or "1")))
        hits.append(value in allowed or (high==7 and value==7 and 0 in allowed))
    days = (hits[2] or hits[4]) if "*" not in (fields[2],fields[4]) else (hits[2] and hits[4])
    return hits[0] and hits[1] and hits[3] and days
