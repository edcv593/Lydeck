"""Multi-user RBAC, RFC 6238 TOTP 2FA, global settings, and portable config migration (R78–R80)."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import struct
import tempfile
import time
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import brand
import qrcode_svg
from flask import g, jsonify, render_template, request, session, Response
from werkzeug.security import check_password_hash, generate_password_hash

USERS_FILE = "users.json"
TOTP_FILE = "totp.json"
GLOBAL_SETTINGS_FILE = "global-settings.json"
VALID_ROLES = {"admin", "operator", "viewer"}
ROLE_LABELS = {"admin": "系统管理员", "operator": "运维操作员", "viewer": "只读审计员"}

DEFAULT_GLOBAL_SETTINGS = {
    "theme": "system",
    "language": "zh-CN",
    "default_data_dir": "/data",
    "http_proxy": "",
    "https_proxy": "",
    "no_proxy": "localhost,127.0.0.1,::1",
    "registry_mirrors": [],
    "timezone": "Asia/Shanghai",
    "cloud_relay_enabled": False,
    "cloud_relay_url": "",
    "cloud_relay_key": "",
    "cloud_relay_scopes": ["inspect", "store", "pull"],
}


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def _read_json(path, default):
    p = Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# --- R78: Pure-Python RFC 6238 TOTP 2FA ---

def generate_totp_secret(nbytes=20):
    return base64.b32encode(secrets.token_bytes(nbytes)).decode("ascii").rstrip("=")


def _b32decode(secret):
    clean = str(secret or "").strip().replace(" ", "").upper()
    pad = (-len(clean)) % 8
    return base64.b32decode(clean + ("=" * pad), casefold=True)


def totp_code(secret, for_time=None, step=30, digits=6):
    t = int(time.time() if for_time is None else for_time)
    counter = t // step
    key = _b32decode(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


def verify_totp(secret, code, for_time=None, window=1, step=30):
    clean = str(code or "").strip().replace(" ", "")
    if not clean.isdigit() or len(clean) != 6 or not secret:
        return False
    now = int(time.time() if for_time is None else for_time)
    for delta in range(-window, window + 1):
        expected = totp_code(secret, for_time=now + delta * step, step=step)
        if hmac.compare_digest(expected, clean):
            return True
    return False


def otpauth_uri(secret, account="admin", issuer=None):
    issuer = issuer or brand.APP_NAME
    label = quote(f"{issuer}:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits=6&period=30"


def load_totp_state(data_dir, username="admin"):
    uname = str(username or "admin").strip().lower()
    raw = _read_json(Path(data_dir) / TOTP_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    if uname == "admin":
        src = raw
    else:
        users_map = raw.get("users") if isinstance(raw.get("users"), dict) else {}
        src = users_map.get(uname) if isinstance(users_map.get(uname), dict) else {}
    return {
        "enabled": bool(src.get("enabled", False)),
        "secret": str(src.get("secret") or ""),
        "pending_secret": str(src.get("pending_secret") or ""),
        "updated_at": int(src.get("updated_at") or 0),
    }


def save_totp_state(data_dir, state, username="admin"):
    uname = str(username or "admin").strip().lower()
    raw = _read_json(Path(data_dir) / TOTP_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    clean = {
        "enabled": bool(state.get("enabled", False)),
        "secret": str(state.get("secret") or ""),
        "pending_secret": str(state.get("pending_secret") or ""),
        "updated_at": int(state.get("updated_at") or 0),
    }
    if uname == "admin":
        raw.update(clean)
    else:
        users_map = dict(raw.get("users") or {}) if isinstance(raw.get("users"), dict) else {}
        users_map[uname] = clean
        raw["users"] = users_map
    _atomic_write(Path(data_dir) / TOTP_FILE, raw)


def any_totp_enabled(data_dir):
    raw = _read_json(Path(data_dir) / TOTP_FILE, {})
    if not isinstance(raw, dict):
        return False
    if raw.get("enabled"):
        return True
    users_map = raw.get("users")
    if isinstance(users_map, dict):
        return any(isinstance(v, dict) and v.get("enabled") for v in users_map.values())
    return False


def is_admin_enabled(data_dir):
    cfg = load_global_settings(data_dir)
    if not cfg.get("admin_disabled", False):
        return True
    # Safety fallback: if no other enabled admin exists, keep built-in admin enabled
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    other_admin = any(isinstance(u, dict) and u.get("role") == "admin" and u.get("enabled", True) for u in (raw if isinstance(raw, list) else []))
    return not other_admin


def set_admin_enabled(data_dir, enabled):
    if not enabled:
        raw = _read_json(Path(data_dir) / USERS_FILE, [])
        other_admin = any(isinstance(u, dict) and u.get("role") == "admin" and u.get("enabled", True) for u in (raw if isinstance(raw, list) else []))
        if not other_admin:
            raise ValueError("必须至少保留一个启用的系统管理员账户，无法停用内置 admin")
    cur = load_global_settings(data_dir)
    cur["admin_disabled"] = not bool(enabled)
    _atomic_write(Path(data_dir) / GLOBAL_SETTINGS_FILE, cur)
    return bool(enabled)


def set_subuser_password(data_dir, username, new_password):
    uname = str(username or "").strip().lower()
    if len(str(new_password or "")) < 8:
        raise ValueError("用户密码长度不能少于 8 位")
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    if not isinstance(raw, list):
        raise ValueError("未找到用户")
    found = False
    for u in raw:
        if isinstance(u, dict) and u.get("username") == uname:
            u["password_hash"] = generate_password_hash(new_password)
            found = True
            break
    if not found:
        raise ValueError("未找到用户")
    _atomic_write(Path(data_dir) / USERS_FILE, raw)
    return True


# --- R78: Multi-user RBAC ---

def role_allows(role, action="read"):
    r = str(role or "admin").lower()
    if r == "admin":
        return True
    if r == "operator":
        return action in {"read", "operate"}
    if r == "viewer":
        return action == "read"
    return False


def list_users(data_dir):
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    if not isinstance(raw, list):
        raw = []
    admin_on = is_admin_enabled(data_dir)
    out = [
        {
            "username": "admin",
            "role": "admin",
            "role_label": ROLE_LABELS["admin"],
            "enabled": admin_on,
            "totp_enabled": load_totp_state(data_dir, "admin")["enabled"],
            "builtin": True,
            "created_at": 0,
        }
    ]
    for u in raw:
        role = u.get("role", "viewer")
        if role not in VALID_ROLES:
            role = "viewer"
        uname = u.get("username", "")
        out.append({
            "username": uname,
            "role": role,
            "role_label": ROLE_LABELS[role],
            "enabled": bool(u.get("enabled", True)),
            "totp_enabled": load_totp_state(data_dir, uname)["enabled"],
            "builtin": False,
            "created_at": int(u.get("created_at") or 0),
        })
    return out


def upsert_user(data_dir, username, role="viewer", password="", enabled=True):
    uname = str(username or "").strip().lower()
    if not uname or len(uname) < 2 or len(uname) > 32 or not all(c.isalnum() or c in "._-" for c in uname):
        raise ValueError("用户名需为 2-32 位字母、数字或 ._-")
    if uname == "admin":
        raise ValueError("内置主管理员请在账户安全页修改")
    role = str(role or "viewer").strip().lower()
    if role not in VALID_ROLES:
        raise ValueError("无效的角色，仅支持 admin / operator / viewer")
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    if not isinstance(raw, list):
        raw = []
    existing = next((u for u in raw if u.get("username") == uname), None)
    pw_hash = existing.get("password_hash", "") if existing else ""
    if password:
        if len(password) < 8:
            raise ValueError("用户密码长度不能少于 8 位")
        pw_hash = generate_password_hash(password)
    if not pw_hash:
        raise ValueError("新建用户必须设置至少 8 位密码")
    rec = {
        "username": uname,
        "role": role,
        "password_hash": pw_hash,
        "enabled": bool(enabled),
        "created_at": existing.get("created_at", int(time.time())) if existing else int(time.time()),
    }
    raw = [u for u in raw if u.get("username") != uname]
    raw.append(rec)
    _atomic_write(Path(data_dir) / USERS_FILE, raw)
    return next(u for u in list_users(data_dir) if u["username"] == uname)


def delete_user(data_dir, username):
    uname = str(username or "").strip().lower()
    if uname == "admin":
        raise ValueError("不能删除内置主管理员")
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    kept = [u for u in raw if u.get("username") != uname]
    _atomic_write(Path(data_dir) / USERS_FILE, kept)
    return len(kept) < len(raw)


def authenticate_subuser(data_dir, username, password):
    uname = str(username or "").strip().lower()
    raw = _read_json(Path(data_dir) / USERS_FILE, [])
    for u in raw:
        if u.get("username") == uname and u.get("enabled", True):
            if check_password_hash(u.get("password_hash", ""), str(password or "")):
                return {"username": uname, "role": u.get("role", "viewer")}
    return None


# --- R79: Global Settings ---

def _clean_proxy(url):
    val = str(url or "").strip()
    if not val:
        return ""
    parsed = urlsplit(val)
    if parsed.scheme not in ("http", "https", "socks5", "socks5h") or not parsed.hostname:
        raise ValueError(f"无效的代理地址: {val}")
    return val


def _clean_mirrors(mirrors):
    if isinstance(mirrors, str):
        items = [line.strip() for line in mirrors.replace(",", "\n").splitlines() if line.strip()]
    elif isinstance(mirrors, list):
        items = [str(x).strip() for x in mirrors if str(x).strip()]
    else:
        items = []
    cleaned = []
    for m in items[:12]:
        prefix = ""
        url = m
        if "=" in m and not m.lower().startswith(("http://", "https://")):
            left, right = m.split("=", 1)
            host_key = left.strip().lower()
            if host_key != "*" and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,120}", host_key):
                raise ValueError(f"镜像加速器仓库前缀不合法: {m}")
            prefix = f"{host_key}="
            url = right.strip()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"镜像加速器必须使用 HTTPS 地址: {m}")
        cleaned.append(prefix + parsed.geturl().rstrip("/"))
    return cleaned


def _clean_relay_url(url):
    val = str(url or "").strip()
    if not val:
        return ""
    parsed = urlsplit(val)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
        raise ValueError("云加速网关地址须为合法的 https:// 地址")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("云加速网关必须使用 HTTPS 地址")
    return parsed.geturl().rstrip("/")


def _clean_relay_scopes(raw, fallback):
    if raw is None:
        return list(fallback or ["inspect", "store", "pull"])
    if isinstance(raw, str):
        items = [x.strip().lower() for x in raw.replace("，", ",").split(",") if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip().lower() for x in raw if str(x).strip()]
    else:
        items = []
    valid = [x for x in items if x in ("inspect", "store", "pull")]
    return valid or ["inspect"]


def public_global_settings(data_dir):
    """Return global settings with cloud_relay_key redacted for API/UI consumption."""
    import net_accel
    st = load_global_settings(data_dir)
    key = str(st.get("cloud_relay_key") or "").strip()
    out = dict(st)
    out["cloud_relay_key"] = ""
    out["cloud_relay_key_configured"] = bool(key)
    out["cloud_relay_key_mask"] = net_accel.mask_license_key(key)
    return out


def load_global_settings(data_dir):
    raw = _read_json(Path(data_dir) / GLOBAL_SETTINGS_FILE, {})
    merged = dict(DEFAULT_GLOBAL_SETTINGS)
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def save_global_settings(data_dir, payload):
    import net_accel
    cur = load_global_settings(data_dir)
    theme = str(payload.get("theme", cur["theme"])).strip()
    if theme not in ("system", "light", "dark"):
        theme = "system"
    lang = str(payload.get("language", cur["language"])).strip()
    if lang not in ("zh-CN", "en-US"):
        lang = "zh-CN"
    data_path = str(payload.get("default_data_dir", cur["default_data_dir"])).strip() or "/data"
    if not data_path.startswith("/") or ".." in data_path:
        raise ValueError("默认数据目录必须为合法绝对路径且不含 ..")
    tz = str(payload.get("timezone", cur["timezone"])).strip() or "Asia/Shanghai"
    if len(tz) > 64 or any(c in tz for c in " \n\r;"):
        raise ValueError("时区格式不合法")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("时区须为有效的 IANA 名称，例如 Asia/Shanghai") from None

    relay_enabled_raw = payload.get("cloud_relay_enabled", cur.get("cloud_relay_enabled", False))
    if isinstance(relay_enabled_raw, str):
        relay_enabled = relay_enabled_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        relay_enabled = bool(relay_enabled_raw)
    relay_url = _clean_relay_url(payload.get("cloud_relay_url", cur.get("cloud_relay_url", "")))
    if payload.get("clear_cloud_relay_key"):
        relay_key = ""
    else:
        new_key = str(payload.get("cloud_relay_key") or "").strip()
        relay_key = new_key[:160] if new_key else str(cur.get("cloud_relay_key") or "")
    relay_scopes = _clean_relay_scopes(
        payload.get("cloud_relay_scopes") if "cloud_relay_scopes" in payload else None,
        cur.get("cloud_relay_scopes"),
    )
    if relay_enabled and (not relay_url or not relay_key):
        raise ValueError("启用云加速会员通道前，请填写云加速网关地址和授权 Key")

    updated = {
        "theme": theme,
        "language": lang,
        "default_data_dir": data_path,
        "http_proxy": _clean_proxy(payload.get("http_proxy", cur["http_proxy"])),
        "https_proxy": _clean_proxy(payload.get("https_proxy", cur["https_proxy"])),
        "no_proxy": str(payload.get("no_proxy", cur["no_proxy"])).strip()[:256],
        "registry_mirrors": _clean_mirrors(payload.get("registry_mirrors", cur["registry_mirrors"])),
        "timezone": tz,
        "cloud_relay_enabled": relay_enabled,
        "cloud_relay_url": relay_url,
        "cloud_relay_key": relay_key,
        "cloud_relay_scopes": relay_scopes,
    }
    _atomic_write(Path(data_dir) / GLOBAL_SETTINGS_FILE, updated)
    net_accel.configure_data_dir(data_dir)
    return updated


# --- R80: Config Export / Import & Migration Wizard ---

def _canonical_checksum(sections):
    encoded = json.dumps(sections, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def export_system_bundle(data_dir):
    d = Path(data_dir)
    nodes_raw = _read_json(d / "nodes.json", [])
    safe_nodes = [
        {
            "id": n.get("id", ""),
            "name": n.get("name", ""),
            "endpoint": n.get("endpoint", ""),
            "tags": list(n.get("tags") or []),
            "enabled": bool(n.get("enabled", True)),
        }
        for n in (nodes_raw if isinstance(nodes_raw, list) else [])
    ]
    remotes_raw = _read_json(d / "remote-backups.json", [])
    safe_remotes = [
        {
            "id": r.get("id", ""),
            "name": r.get("name", ""),
            "type": r.get("type", "webdav"),
            "endpoint": r.get("endpoint", ""),
            "bucket": r.get("bucket", ""),
            "region": r.get("region", ""),
            "prefix": r.get("prefix", ""),
            "username": r.get("username", ""),
        }
        for r in (remotes_raw if isinstance(remotes_raw, list) else [])
    ]
    users_safe = [
        {"username": u["username"], "role": u["role"], "enabled": u["enabled"]}
        for u in list_users(data_dir) if not u.get("builtin")
    ]
    sections = {
        "global_settings": public_global_settings(data_dir),
        "automation_tasks": _read_json(d / "automation-tasks.json", []),
        "auto_recovery": _read_json(d / "auto-recovery.json", {}),
        "nodes": safe_nodes,
        "remote_backups": safe_remotes,
        "users": users_safe,
    }
    return {
        "schema": "docker-manger-config/v1",
        "exported_at": int(time.time()),
        "secrets_redacted": True,
        "sections": sections,
        "checksum": _canonical_checksum(sections),
    }


def verify_import_bundle(bundle):
    if not isinstance(bundle, dict):
        raise ValueError("配置包必须为 JSON 对象")
    if bundle.get("schema") != "docker-manger-config/v1":
        raise ValueError("不支持的配置包版本（仅支持 docker-manger-config/v1）")
    sections = bundle.get("sections")
    if not isinstance(sections, dict):
        raise ValueError("配置包缺少 sections 字段")
    expected = _canonical_checksum(sections)
    provided = str(bundle.get("checksum") or "")
    if not hmac.compare_digest(expected, provided):
        raise ValueError("配置包校验和 (SHA-256) 不匹配，文件可能已损坏或被篡改")
    summary = {
        "global_settings": bool(sections.get("global_settings")),
        "automation_tasks": len(sections.get("automation_tasks") or []),
        "auto_recovery": bool(sections.get("auto_recovery")),
        "nodes": len(sections.get("nodes") or []),
        "remote_backups": len(sections.get("remote_backups") or []),
        "users": len(sections.get("users") or []),
    }
    warnings = []
    if summary["nodes"] > 0 or summary["remote_backups"] > 0 or summary["users"] > 0:
        warnings.append("导出包已自动脱敏，迁移后需重新填写远程节点 Token、对象存储密钥及子用户密码。")
    return {"valid": True, "exported_at": bundle.get("exported_at", 0), "summary": summary, "warnings": warnings}


def _normalize_path_map(path_map):
    if not path_map:
        return []
    pairs = []
    items = path_map.items() if isinstance(path_map, dict) else (
        ((x.get("from"), x.get("to")) for x in path_map if isinstance(x, dict))
        if isinstance(path_map, list) else ()
    )
    for src, dst in items:
        s = str(src or "").strip().rstrip("/")
        d = str(dst or "").strip().rstrip("/")
        if not s or not d:
            continue
        if not s.startswith("/") or not d.startswith("/") or ".." in s or ".." in d:
            raise ValueError(f"路径映射必须为合法绝对路径且不含 ..：{s} -> {d}")
        pairs.append((s, d))
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def _rewrite_path(value, rules):
    text = str(value or "")
    for src, dst in rules:
        if text == src:
            return dst, True
        if text.startswith(src + "/"):
            return dst + text[len(src):], True
    return text, False


def _collect_path_mappings(sections, rules):
    if not rules:
        return []
    mapped = []
    gs = sections.get("global_settings")
    if isinstance(gs, dict) and gs.get("default_data_dir"):
        new_p, changed = _rewrite_path(gs["default_data_dir"], rules)
        if changed:
            mapped.append({"section": "global_settings", "field": "default_data_dir", "from": gs["default_data_dir"], "to": new_p})
    for t in (sections.get("automation_tasks") or []):
        if isinstance(t, dict) and str(t.get("target") or "").startswith("/"):
            new_p, changed = _rewrite_path(t["target"], rules)
            if changed:
                mapped.append({"section": "automation_tasks", "field": t.get("name") or t.get("id") or "target", "from": t["target"], "to": new_p})
    for r in (sections.get("remote_backups") or []):
        if isinstance(r, dict) and str(r.get("prefix") or "").startswith("/"):
            new_p, changed = _rewrite_path(r["prefix"], rules)
            if changed:
                mapped.append({"section": "remote_backups", "field": r.get("name") or r.get("id") or "prefix", "from": r["prefix"], "to": new_p})
    return mapped


def preview_import_bundle(data_dir, bundle, path_map=None):
    base = verify_import_bundle(bundle)
    rules = _normalize_path_map(path_map)
    d = Path(data_dir)
    sections = bundle["sections"]
    conflicts = []

    if isinstance(sections.get("global_settings"), dict):
        cur_gs = load_global_settings(d)
        diff_keys = [k for k, v in sections["global_settings"].items() if k in cur_gs and cur_gs[k] != v]
        if diff_keys:
            conflicts.append({"section": "global_settings", "key": ",".join(diff_keys), "reason": "全局设置项将被覆盖"})

    cur_nodes = {n.get("id"): n for n in _read_json(d / "nodes.json", []) if isinstance(n, dict)}
    for n in (sections.get("nodes") or []):
        if isinstance(n, dict) and n.get("id") in cur_nodes:
            conflicts.append({"section": "nodes", "key": n["id"], "reason": "同 ID 节点已存在（将保留现有 Token）"})

    cur_tasks = {t.get("id"): t for t in _read_json(d / "automation-tasks.json", []) if isinstance(t, dict)}
    for t in (sections.get("automation_tasks") or []):
        if isinstance(t, dict) and t.get("id") in cur_tasks:
            conflicts.append({"section": "automation_tasks", "key": t["id"], "reason": "同 ID 定时任务将被覆盖"})

    cur_remotes = {r.get("id"): r for r in _read_json(d / "remote-backups.json", []) if isinstance(r, dict)}
    for r in (sections.get("remote_backups") or []):
        if isinstance(r, dict) and r.get("id") in cur_remotes:
            conflicts.append({"section": "remote_backups", "key": r["id"], "reason": "同 ID 远端备份目标已存在（将保留现有密钥）"})

    cur_users = {u["username"]: u for u in list_users(d) if not u.get("builtin")}
    for u in (sections.get("users") or []):
        if isinstance(u, dict) and u.get("username") in cur_users:
            conflicts.append({"section": "users", "key": u["username"], "reason": "同名子用户已存在（将保留现有密码哈希）"})

    return {
        **base,
        "conflicts": conflicts,
        "path_mappings": _collect_path_mappings(sections, rules),
    }


def apply_import_bundle(data_dir, bundle, selected_sections=None, path_map=None):
    verify_import_bundle(bundle)
    rules = _normalize_path_map(path_map)
    d = Path(data_dir)
    # Create pre-import rollback snapshot
    snap_dir = d / "migration-snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_path = snap_dir / f"pre-import-{int(time.time())}-{secrets.token_hex(3)}.json"
    _atomic_write(snap_path, export_system_bundle(data_dir))

    managed_files = [
        d / GLOBAL_SETTINGS_FILE,
        d / "automation-tasks.json",
        d / "auto-recovery.json",
        d / "nodes.json",
        d / "remote-backups.json",
        d / USERS_FILE,
    ]
    raw_backup = {p: (p.read_bytes() if p.exists() else None) for p in managed_files}

    sections = bundle["sections"]
    allow = set(selected_sections) if selected_sections else set(sections.keys())
    applied = []
    mapped_paths = _collect_path_mappings(sections, rules)

    try:
        if "global_settings" in allow and isinstance(sections.get("global_settings"), dict):
            gs = dict(sections["global_settings"])
            if rules and gs.get("default_data_dir"):
                gs["default_data_dir"], _ = _rewrite_path(gs["default_data_dir"], rules)
            save_global_settings(data_dir, gs)
            applied.append("global_settings")

        if "automation_tasks" in allow and isinstance(sections.get("automation_tasks"), list):
            tasks_out = []
            for item in sections["automation_tasks"]:
                if not isinstance(item, dict):
                    raise ValueError("automation_tasks 条目格式无效")
                t = dict(item)
                if rules and str(t.get("target") or "").startswith("/"):
                    t["target"], _ = _rewrite_path(t["target"], rules)
                tasks_out.append(t)
            _atomic_write(d / "automation-tasks.json", tasks_out)
            applied.append("automation_tasks")

        if "auto_recovery" in allow and isinstance(sections.get("auto_recovery"), dict):
            _atomic_write(d / "auto-recovery.json", sections["auto_recovery"])
            applied.append("auto_recovery")

        if "nodes" in allow and isinstance(sections.get("nodes"), list):
            existing_nodes = {n.get("id"): n for n in _read_json(d / "nodes.json", []) if isinstance(n, dict)}
            merged_nodes = []
            for n in sections["nodes"]:
                if not isinstance(n, dict):
                    raise ValueError("nodes 条目格式无效")
                nid = n.get("id")
                if not nid or nid == "local":
                    continue
                prev = existing_nodes.get(nid, {})
                merged_nodes.append({
                    "id": nid,
                    "name": str(n.get("name") or nid)[:64],
                    "endpoint": str(n.get("endpoint") or ""),
                    "token": prev.get("token", ""),
                    "token_fingerprint": prev.get("token_fingerprint", ""),
                    "tags": list(n.get("tags") or []),
                    "enabled": bool(n.get("enabled", True)),
                    "status": prev.get("status", "unknown"),
                    "last_seen": prev.get("last_seen", 0),
                    "summary": prev.get("summary", {}),
                })
            _atomic_write(d / "nodes.json", merged_nodes)
            applied.append("nodes")

        if "remote_backups" in allow and isinstance(sections.get("remote_backups"), list):
            existing_remotes = {r.get("id"): r for r in _read_json(d / "remote-backups.json", []) if isinstance(r, dict)}
            merged_remotes = []
            for r in sections["remote_backups"]:
                if not isinstance(r, dict):
                    raise ValueError("remote_backups 条目格式无效")
                rid = r.get("id")
                if not rid:
                    continue
                prev = existing_remotes.get(rid, {})
                prefix = str(r.get("prefix") or "")
                if rules and prefix.startswith("/"):
                    prefix, _ = _rewrite_path(prefix, rules)
                entry = {
                    "id": rid,
                    "name": str(r.get("name") or rid)[:64],
                    "type": str(r.get("type") or "webdav"),
                    "endpoint": str(r.get("endpoint") or ""),
                    "bucket": str(r.get("bucket") or ""),
                    "region": str(r.get("region") or ""),
                    "prefix": prefix,
                    "username": str(r.get("username") or ""),
                }
                for secret_key in ("password", "access_key", "secret_key"):
                    if prev.get(secret_key):
                        entry[secret_key] = prev[secret_key]
                merged_remotes.append(entry)
            _atomic_write(d / "remote-backups.json", merged_remotes)
            applied.append("remote_backups")

        if "users" in allow and isinstance(sections.get("users"), list):
            raw_users = _read_json(d / USERS_FILE, [])
            existing_users = {u.get("username"): u for u in (raw_users if isinstance(raw_users, list) else []) if isinstance(u, dict)}
            merged_users = []
            for u in sections["users"]:
                if not isinstance(u, dict):
                    raise ValueError("users 条目格式无效")
                uname = str(u.get("username") or "").strip().lower()
                if not uname or uname == "admin":
                    continue
                role = str(u.get("role") or "viewer")
                if role not in VALID_ROLES:
                    role = "viewer"
                prev = existing_users.get(uname, {})
                merged_users.append({
                    "username": uname,
                    "role": role,
                    "enabled": bool(u.get("enabled", True)),
                    "password_hash": prev.get("password_hash", ""),
                    "created_at": prev.get("created_at") or int(time.time()),
                })
            _atomic_write(d / USERS_FILE, merged_users)
            applied.append("users")
    except Exception:
        for path_obj, orig_bytes in raw_backup.items():
            if orig_bytes is None:
                path_obj.unlink(missing_ok=True)
            else:
                path_obj.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=path_obj.parent, delete=False, mode="wb") as tmp:
                    tmp.write(orig_bytes)
                os.replace(tmp.name, path_obj)
        raise

    return {"applied": applied, "snapshot": snap_path.name, "mapped_paths": mapped_paths}


def rollback_import_snapshot(data_dir, snapshot_name):
    d = Path(data_dir)
    clean_name = Path(str(snapshot_name or "")).name
    if not clean_name or clean_name != str(snapshot_name or "") or not clean_name.endswith(".json"):
        raise ValueError("无效的快照文件名")
    snap_path = d / "migration-snapshots" / clean_name
    if not snap_path.is_file():
        raise ValueError("未找到指定的回滚快照")
    bundle = json.loads(snap_path.read_text(encoding="utf-8"))
    return apply_import_bundle(data_dir, bundle)


def register(module):
    app = module.app
    app.config["DM_TOTP_STATE"] = lambda username="admin": load_totp_state(module.data, username)
    app.config["DM_ANY_TOTP_ENABLED"] = lambda: any_totp_enabled(module.data)
    app.config["DM_ADMIN_ENABLED"] = lambda: is_admin_enabled(module.data)
    app.config["DM_SET_SUBUSER_PASSWORD"] = lambda username, new_pw: set_subuser_password(module.data, username, new_pw)
    app.config["DM_VERIFY_TOTP"] = verify_totp
    app.config["DM_AUTH_SUBUSER"] = lambda username, password: authenticate_subuser(module.data, username, password)
    app.config["DM_SUBUSER_LOOKUP"] = lambda username: next(
        (u for u in _read_json(Path(module.data) / USERS_FILE, []) if isinstance(u, dict) and u.get("username") == str(username or "").strip().lower()),
        None,
    )

    ADMIN_ONLY_PREFIXES = (
        "/system/api/network/registry-test",
        "/system/api/users",
        "/system/api/2fa/",
        "/system/api/settings",
        "/system/api/import/",
        "/notifications/",
        "/registries",
        "/settings/advanced",
        "/account",
    )

    @app.before_request
    def _rbac_guard():
        if request.endpoint in ("recover_account", "rotate_recovery_codes"):
            return
        role = getattr(g, "current_role", None) or session.get("role", "admin")
        if role == "viewer" and request.method in ("POST", "PUT", "DELETE", "PATCH"):
            if request.path not in ("/logout", "/login"):
                return jsonify({"ok": False, "message": "只读审计员无权执行修改操作"}), 403
        if role == "operator" and request.method in ("POST", "PUT", "DELETE", "PATCH"):
            if any(request.path.startswith(p) for p in ADMIN_ONLY_PREFIXES):
                return jsonify({"ok": False, "message": "运维操作员无权修改系统安全与全局设置"}), 403
        if request.path == "/system/api/export" and not role_allows(role, "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可导出系统配置"}), 403
        return None

    @app.get("/system")
    def system_center_page():
        uname = session.get("username", "admin")
        totp = load_totp_state(module.data, uname)
        all_users = list_users(module.data)
        enabled_admins = sum(1 for u in all_users if u["role"] == "admin" and u["enabled"])
        return render_template(
            "system_center.html",
            panel_revision=module.panel_revision,
            users=all_users,
            enabled_admins=enabled_admins,
            roles=ROLE_LABELS,
            totp_enabled=totp["enabled"],
            settings=load_global_settings(module.data),
            current_username=uname,
            current_role=session.get("role", "admin"),
        )

    @app.get("/system/api/users")
    def system_api_users():
        return jsonify({"users": list_users(module.data)})

    @app.post("/system/api/users")
    def system_api_upsert_user():
        if not role_allows(session.get("role", "admin"), "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可管理用户"}), 403
        body = request.get_json(silent=True) or request.form
        uname = str(body.get("username", "")).strip().lower()
        new_role = str(body.get("role", "viewer")).strip().lower()
        new_enabled = str(body.get("enabled", "1")).lower() not in ("0", "false", "no")
        cur_user = session.get("username", "admin")
        if uname == cur_user and (not new_enabled or new_role != "admin"):
            return jsonify({"ok": False, "message": "不能停用或降级当前正在登录的管理员账户"}), 400
        if (not new_enabled or new_role != "admin"):
            other_admins = [u for u in list_users(module.data) if u["username"] != uname and u["role"] == "admin" and u["enabled"]]
            if not other_admins:
                return jsonify({"ok": False, "message": "至少需要保留一个启用的系统管理员账户"}), 400
        try:
            user = upsert_user(
                module.data,
                username=uname,
                role=new_role,
                password=body.get("password", ""),
                enabled=new_enabled,
            )
            return jsonify({"ok": True, "user": user, "message": "用户已保存"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/users/admin/password")
    def system_api_admin_password():
        if not role_allows(session.get("role", "admin"), "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可修改内置主管理员密码"}), 403
        body = request.get_json(silent=True) or request.form
        new_pw = str(body.get("password") or "")
        if not 12 <= len(new_pw) <= 256 or not new_pw.strip():
            return jsonify({"ok": False, "message": "内置主管理员密码需为 12 至 256 个字符"}), 400
        setter = app.config.get("DM_SET_ADMIN_PASSWORD")
        if not setter:
            return jsonify({"ok": False, "message": "当前环境不支持重置主管理员密码"}), 500
        setter(new_pw)
        from recovery import audit
        audit(module, "admin", "管理员重置密码", getattr(g, "current_user", None) or session.get("username"))
        return jsonify({"ok": True, "message": "内置主管理员 (admin) 密码已更新"})

    @app.post("/system/api/users/admin/toggle")
    def system_api_admin_toggle():
        if not role_allows(session.get("role", "admin"), "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可启停内置主管理员"}), 403
        body = request.get_json(silent=True) or request.form
        enable = str(body.get("enabled", "1")).lower() not in ("0", "false", "no")
        if not enable and session.get("username", "admin") == "admin":
            return jsonify({"ok": False, "message": "请先切换至其他管理员账户登录后，再停用内置 admin"}), 400
        try:
            state = set_admin_enabled(module.data, enable)
            return jsonify({"ok": True, "enabled": state, "message": "内置 admin 已启用" if state else "内置 admin 已停用（可随时重新启用）"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/users/<username>/reset-2fa")
    def system_api_reset_user_2fa(username):
        if not role_allows(session.get("role", "admin"), "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可重置 2FA"}), 403
        target = str(username or "").strip().lower()
        save_totp_state(module.data, {"enabled": False, "secret": "", "pending_secret": "", "updated_at": int(time.time())}, username=target)
        from recovery import audit, transaction
        with transaction(module.data) as db:
            db.execute("DELETE FROM recovery_codes WHERE owner=?", (target,))
        app.config["DM_REVOKE_OTHER_SESSIONS"]()
        audit(module, target, "管理员重置双因素绑定", getattr(g, "current_user", None) or session.get("username"))
        return jsonify({"ok": True, "message": f"已重置 {target} 的两步验证 (2FA)"})

    @app.post("/system/api/users/<username>/delete")
    def system_api_delete_user(username):
        if not role_allows(session.get("role", "admin"), "admin"):
            return jsonify({"ok": False, "message": "仅系统管理员可删除用户"}), 403
        target = str(username or "").strip().lower()
        if target == session.get("username", "admin"):
            return jsonify({"ok": False, "message": "不能删除当前正在登录的账户"}), 400
        other_admins = [u for u in list_users(module.data) if u["username"] != target and u["role"] == "admin" and u["enabled"]]
        if not other_admins:
            return jsonify({"ok": False, "message": "至少需要保留一个启用的系统管理员账户"}), 400
        try:
            deleted = delete_user(module.data, target)
            if deleted:
                save_totp_state(module.data, {"enabled": False, "secret": "", "pending_secret": "", "updated_at": int(time.time())}, username=target)
            return jsonify({"ok": deleted, "message": "已删除用户" if deleted else "未找到用户"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/2fa/setup")
    def system_api_2fa_setup():
        uname = session.get("username", "admin")
        state = load_totp_state(module.data, uname)
        if state["enabled"]:
            return jsonify({"ok": False, "message": "请先用当前验证码关闭两步验证，再更换密钥"}), 409
        secret = generate_totp_secret()
        state["pending_secret"] = secret
        save_totp_state(module.data, state, username=uname)
        uri = otpauth_uri(secret, account=uname)
        qr_svg = qrcode_svg.render_svg(uri)
        qr_data_uri = qrcode_svg.render_data_uri(uri)
        return jsonify({
            "ok": True,
            "account": uname,
            "secret": secret,
            "otpauth_uri": uri,
            "qr_svg": qr_svg,
            "qr_data_uri": qr_data_uri,
        })

    @app.post("/system/api/2fa/enable")
    def system_api_2fa_enable():
        uname = session.get("username", "admin")
        body = request.get_json(silent=True) or request.form
        code = body.get("code", "")
        state = load_totp_state(module.data, uname)
        pending = state.get("pending_secret") or ""
        if state["enabled"] or not pending or not verify_totp(pending, code):
            return jsonify({"ok": False, "message": "动态验证码无效或已过期"}), 400
        state["enabled"] = True
        state["secret"] = pending
        state["pending_secret"] = ""
        state["updated_at"] = int(time.time())
        save_totp_state(module.data, state, username=uname)
        app.config["DM_REVOKE_OTHER_SESSIONS"]()
        app.config["DM_MARK_FACTOR_VERIFIED"](state)
        from recovery import on_enable
        codes = on_enable(module.data, uname, pending)
        return jsonify({"ok": True, "enabled": True, "recovery_codes": codes, "message": f"{uname} 的两步验证 (2FA) 已启用"})

    @app.post("/system/api/2fa/verify")
    def system_api_2fa_verify():
        uname = session.get("username", "admin")
        body = request.get_json(silent=True) or request.form
        state = load_totp_state(module.data, uname)
        if not state["enabled"]:
            return jsonify({"ok": True, "verified": True, "message": "未开启 2FA"})
        ok = verify_totp(state["secret"], body.get("code", ""))
        return jsonify({"ok": ok, "verified": ok, "message": "验证通过" if ok else "验证码错误"}), (200 if ok else 400)

    @app.post("/system/api/2fa/disable")
    def system_api_2fa_disable():
        uname = session.get("username", "admin")
        body = request.get_json(silent=True) or request.form
        state = load_totp_state(module.data, uname)
        if state["enabled"] and not verify_totp(state["secret"], body.get("code", "")):
            return jsonify({"ok": False, "message": "请提供当前有效的 6 位验证码以关闭 2FA"}), 400
        save_totp_state(module.data, {"enabled": False, "secret": "", "pending_secret": "", "updated_at": int(time.time())}, username=uname)
        from recovery import transaction
        with transaction(module.data) as db:
            db.execute("DELETE FROM recovery_codes WHERE owner=?", (uname,))
        app.config["DM_MARK_FACTOR_VERIFIED"]({"enabled": False})
        return jsonify({"ok": True, "enabled": False, "message": f"{uname} 的两步验证已关闭"})

    @app.get("/system/api/settings")
    def system_api_get_settings():
        return jsonify({"settings": public_global_settings(module.data)})

    @app.post("/system/api/settings")
    def system_api_save_settings():
        body = request.get_json(silent=True) or request.form
        try:
            save_global_settings(module.data, body)
            try:
                import dockerhub as _dh
                _dh.clear()
            except Exception:
                pass
            return jsonify({"ok": True, "settings": public_global_settings(module.data), "message": "全局系统设置已保存"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/network/probe")
    def system_api_network_probe():
        import net_accel
        results = net_accel.probe_connectivity(module.data)
        return jsonify({"ok": True, "results": results})

    @app.post("/system/api/network/registry-test")
    def system_api_registry_test():
        import net_accel
        ok, message = net_accel.test_registry(request.form.get("reference", "").strip(), module.data)
        return jsonify(ok=ok, message=message)

    @app.get("/system/api/network/relay-summary")
    def relay_summary():
        import net_accel
        if (getattr(g, "current_role", None) or session.get("role", "admin")) != "admin":
            return jsonify(ok=False), 403
        if not net_accel.relay_config(data_dir=module.data):
            return jsonify(ok=False), 404
        status = net_accel.relay_status(timeout=5, data_dir=module.data)
        fields = ("ok", "plan_label", "plan", "daily_inspect_limit", "inspect_today",
                  "daily_pull_mb_limit", "pull_mb_today")
        return jsonify({key: status.get(key) for key in fields})

    @app.post("/system/api/network/relay-test")
    def system_api_relay_test():
        import net_accel
        body = request.get_json(silent=True) or request.form or {}
        st = load_global_settings(module.data)
        url = str(body.get("cloud_relay_url") or st.get("cloud_relay_url") or "").strip()
        key = str(body.get("cloud_relay_key") or st.get("cloud_relay_key") or "").strip()
        try:
            url = _clean_relay_url(url)
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        res = net_accel.relay_status(url=url, key=key, timeout=8, data_dir=module.data)
        return jsonify(res), (200 if res.get("ok") else 409)

    @app.post("/system/api/network/relay-plans")
    def system_api_relay_plans():
        import net_accel
        body = request.get_json(silent=True) or request.form or {}
        st = load_global_settings(module.data)
        url = str(body.get("cloud_relay_url") or st.get("cloud_relay_url") or "").strip()
        try:
            url = _clean_relay_url(url)
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        res = net_accel.relay_plans(url=url, timeout=8, data_dir=module.data)
        return jsonify(res), (200 if res.get("ok") else 409)

    @app.post("/system/api/network/relay-claim-free")
    def system_api_relay_claim_free():
        import net_accel
        body = request.get_json(silent=True) or request.form or {}
        st = load_global_settings(module.data)
        url = str(body.get("cloud_relay_url") or st.get("cloud_relay_url") or "").strip()
        try:
            url = _clean_relay_url(url)
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        if not url:
            return jsonify({"ok": False, "message": "请先填写云加速网关地址（如 https://relay.625426.xyz）"}), 400
        res = net_accel.relay_claim_free(url=url, timeout=10, data_dir=module.data)
        if not res.get("ok"):
            return jsonify(res), int(res.get("status_code") or 409)
        save_global_settings(module.data, {
            "cloud_relay_enabled": "1",
            "cloud_relay_url": url,
            "cloud_relay_key": res["license_key"],
            "cloud_relay_scopes": "inspect,store,pull",
        })
        try:
            import dockerhub as _dh
            _dh.clear()
        except Exception:
            pass
        return jsonify({
            **res,
            "settings": public_global_settings(module.data),
        })

    @app.post("/system/api/network/relay-afdian-redeem")
    def system_api_relay_afdian_redeem():
        import net_accel
        body = request.get_json(silent=True) or request.form or {}
        st = load_global_settings(module.data)
        url = str(body.get("cloud_relay_url") or st.get("cloud_relay_url") or "").strip()
        order_no = str(body.get("out_trade_no") or "").strip()
        try:
            url = _clean_relay_url(url)
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        if not url:
            return jsonify({"ok": False, "message": "请先填写云加速网关地址"}), 400
        res = net_accel.relay_redeem_afdian(
            url=url,
            out_trade_no=order_no,
            existing_key=st.get("cloud_relay_key") or "",
            timeout=15,
            data_dir=module.data,
        )
        if not res.get("ok"):
            return jsonify(res), int(res.get("status_code") or 409)
        save_global_settings(module.data, {
            "cloud_relay_enabled": "1",
            "cloud_relay_url": url,
            "cloud_relay_key": res["license_key"],
            "cloud_relay_scopes": "inspect,store,pull",
        })
        try:
            import dockerhub as _dh
            _dh.clear()
        except Exception:
            pass
        return jsonify({
            **res,
            "settings": public_global_settings(module.data),
        })

    @app.post("/system/api/github/bind")
    def system_api_github_bind():
        import net_accel
        body = request.get_json(silent=True) or request.form or {}
        token = str(body.get("token") or "").strip()
        fallback_user = str(body.get("username") or "").strip()
        if not token or len(token) > 8192 or any(ch in token for ch in "\r\n "):
            return jsonify({"ok": False, "message": "请填写有效的 GitHub Personal Access Token（PAT）"}), 400
        if fallback_user and (len(fallback_user) > 200 or any(ch in fallback_user for ch in ":\r\n ")):
            return jsonify({"ok": False, "message": "GitHub 用户名格式无效"}), 400

        gh_info = net_accel.verify_github_token(token, timeout=10, data_dir=module.data)
        if gh_info.get("ok"):
            username = gh_info["login"]
            scope_warn = "" if gh_info.get("has_read_packages") else "（提示：Token 似乎未勾选 read:packages，拉取私有 GHCR 镜像时请确认权限）"
        elif gh_info.get("auth_failed"):
            return jsonify({"ok": False, "message": gh_info["message"]}), 401
        elif fallback_user:
            username = fallback_user
            scope_warn = "（已按填写的 GitHub 用户名直接绑定 GHCR）"
        else:
            return jsonify({"ok": False, "need_username": True, "message": gh_info.get("message") or "无法自动获取 GitHub 用户名，请补充填写 GitHub 用户名后重试"}), 409

        try:
            with module.operations, module.status_db() as conn:
                cfg_dir = module.docker_registry_config()
                module.cli(["login", "--username", username, "--password-stdin", "ghcr.io"], timeout=20, secret_input=token + "\n")
                cfg_file = cfg_dir / "config.json"
                if cfg_dir == module.registry_config and cfg_file.exists():
                    cfg_file.chmod(0o600)
                conn.execute(
                    """INSERT INTO registry_settings VALUES(?,?,?)
                       ON CONFLICT(host) DO UPDATE SET token_host=excluded.token_host,
                          has_login=MAX(registry_settings.has_login, excluded.has_login)""",
                    ("ghcr.io", "", 1),
                )
                import discovery as _disc
                _disc.invalidate(conn, "ghcr.io")
            _disc.wake.set()
        except Exception as exc:
            return jsonify({"ok": False, "message": f"GHCR 登录失败：{module.check_error(exc)}"}), 409

        return jsonify({
            "ok": True,
            "username": username,
            "host": "ghcr.io",
            "message": f"已成功绑定 GitHub 账号 {username} 至 ghcr.io{scope_warn}",
        })

    @app.get("/system/api/export")
    def system_api_export():
        bundle = export_system_bundle(module.data)
        if request.args.get("download") == "1":
            return Response(
                json.dumps(bundle, ensure_ascii=False, indent=2),
                mimetype="application/json",
                headers={"Content-Disposition": f'attachment; filename="{brand.APP_SLUG}-config.json"'},
            )
        return jsonify(bundle)

    @app.post("/system/api/import/preview")
    def system_api_import_preview():
        payload = request.get_json(silent=True)
        path_map = None
        if payload is None:
            raw_text = request.form.get("bundle", "")
            try:
                body = json.loads(raw_text)
            except ValueError:
                return jsonify({"ok": False, "message": "JSON 格式解析失败"}), 400
            pm_raw = request.form.get("path_map", "").strip()
            if pm_raw:
                try:
                    path_map = json.loads(pm_raw)
                except ValueError:
                    return jsonify({"ok": False, "message": "path_map JSON 格式无效"}), 400
        else:
            body = payload.get("bundle") if isinstance(payload, dict) and "bundle" in payload else payload
            path_map = payload.get("path_map") if isinstance(payload, dict) else None
        try:
            res = preview_import_bundle(module.data, body, path_map=path_map)
            return jsonify({"ok": True, **res})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/import/apply")
    def system_api_import_apply():
        payload = request.get_json(silent=True)
        path_map = None
        if payload is None:
            raw_text = request.form.get("bundle", "")
            try:
                bundle = json.loads(raw_text)
            except ValueError:
                return jsonify({"ok": False, "message": "JSON 格式解析失败"}), 400
            sec_raw = request.form.get("sections", "").strip()
            selected = [s.strip() for s in sec_raw.split(",") if s.strip()] if sec_raw else None
            pm_raw = request.form.get("path_map", "").strip()
            if pm_raw:
                try:
                    path_map = json.loads(pm_raw)
                except ValueError:
                    return jsonify({"ok": False, "message": "path_map JSON 格式无效"}), 400
        else:
            bundle = payload.get("bundle") if isinstance(payload, dict) and "bundle" in payload else payload
            selected = payload.get("sections") if isinstance(payload, dict) else None
            path_map = payload.get("path_map") if isinstance(payload, dict) else None
        try:
            res = apply_import_bundle(module.data, bundle, selected_sections=selected, path_map=path_map)
            return jsonify({"ok": True, **res, "message": "配置已导入（已自动生成回滚快照）"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/system/api/import/rollback")
    def system_api_import_rollback():
        payload = request.get_json(silent=True) or {}
        snap = payload.get("snapshot") or request.form.get("snapshot", "")
        try:
            res = rollback_import_snapshot(module.data, snap)
            return jsonify({"ok": True, **res, "message": "已从迁移快照恢复配置"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
