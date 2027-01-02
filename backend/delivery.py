"""Notification settings are write-only in the UI, independent per transport."""
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import smtplib
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlsplit

import brand
import requests
from flask import abort, jsonify, render_template, request

CHANNELS = {"telegram": "Telegram", "wecom": "企业微信", "feishu": "飞书", "webhook": "自定义 Webhook"}
EXTRA_CHANNELS = {"dingtalk": "钉钉机器人", "bark": "Bark (iOS)", "ntfy": "ntfy", "smtp": "邮件 (SMTP)"}
ALL_CHANNELS = {**CHANNELS, **EXTRA_CHANNELS}
DEFAULT_TEMPLATE = "{icon} {title}{subject_suffix}\n{message}\n{time} · {app_name}"
POLICY_FILE = "notification-policy.json"
EVENTS = {"available": "发现新版", "complete": "更新成功", "failure": "操作失败", "rollback": "回滚完成", "backup": "备份失败", "cleanup": "空间清理"}

EVENTS["security"] = "账户安全"
DEFAULT_EVENTS = tuple(EVENTS)
METRICS = {"cpu": "CPU", "memory": "内存", "disk": "数据分区"}
ALERTS = {key: label + " 高占用" for key, label in METRICS.items()}
ALERTS["container"] = "容器异常"
EVENTS.update(ALERTS)
EVENTS["recovered"] = "异常恢复"

EVENT_META = {
    "security": {"icon": "🔐", "title": "账户安全", "ntfy_tags": ["lock"]},
    "available": {"icon": "🐳", "title": "镜像更新", "ntfy_tags": ["whale"]},
    "complete": {"icon": "✅", "title": "更新完成", "ntfy_tags": ["white_check_mark"]},
    "failure": {"icon": "❌", "title": "操作失败", "ntfy_tags": ["x", "rotating_light"]},
    "rollback": {"icon": "⏪", "title": "版本回滚", "ntfy_tags": ["rewind"]},
    "backup": {"icon": "🛡️", "title": "备份异常", "ntfy_tags": ["shield", "warning"]},
    "cleanup": {"icon": "🧹", "title": "空间清理", "ntfy_tags": ["broom"]},
    "cpu": {"icon": "🔥", "title": "CPU 告警", "ntfy_tags": ["fire", "warning"]},
    "memory": {"icon": "🧠", "title": "内存告警", "ntfy_tags": ["warning"]},
    "disk": {"icon": "💾", "title": "磁盘告警", "ntfy_tags": ["floppy_disk", "warning"]},
    "container": {"icon": "🚨", "title": "容器异常", "ntfy_tags": ["rotating_light"]},
    "recovered": {"icon": "💚", "title": "异常恢复", "ntfy_tags": ["green_heart"]},
    "test": {"icon": "🔔", "title": "通知测试", "ntfy_tags": ["bell"]},
}

BACKOFF_BASE = 60
BACKOFF_MAX = 3600


def backoff_delay(failures):
    if failures < 2:
        return 0
    return min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (failures - 2)))


def normalize_mute_rules(raw):
    rules = []
    seen = set()
    items = []
    if isinstance(raw, str):
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" in line:
                ch, tgt = line.split(":", 1)
            elif "：" in line:
                ch, tgt = line.split("：", 1)
            else:
                ch, tgt = "*", line
            items.append({"channel": ch.strip().lower(), "target": tgt.strip()})
    elif isinstance(raw, list):
        items = raw
    for item in items:
        if not isinstance(item, dict):
            continue
        ch = str(item.get("channel") or "*").strip().lower()
        if ch != "*" and ch not in ALL_CHANNELS:
            continue
        tgt = str(item.get("target") or "").strip()[:64]
        if not tgt:
            continue
        sig = (ch, tgt.lower())
        if sig in seen:
            continue
        seen.add(sig)
        rules.append({"channel": ch, "target": tgt})
        if len(rules) >= 50:
            break
    return rules


def is_muted_for_channel(policy, channel, message, target=""):
    rules = (policy or {}).get("mute_rules") or []
    if not rules:
        return False
    haystack = f"{target or ''} {message or ''}".lower()
    for rule in rules:
        ch = rule.get("channel", "*")
        if ch not in ("*", channel):
            continue
        needle = str(rule.get("target") or "").strip().lower()
        if needle and needle in haystack:
            return True
    return False


def load_policy(m):
    base = {
        "template": DEFAULT_TEMPLATE,
        "quiet_enabled": False,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
        "allow_critical_in_quiet": True,
        "merge_window_seconds": 0,
        "mute_rules": [],
    }
    data_dir = getattr(m, "data", None)
    if not data_dir:
        return base
    path = data_dir / POLICY_FILE
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            tpl = str(raw.get("template") or "").strip()
            if tpl:
                base["template"] = tpl[:500]
            base["quiet_enabled"] = bool(raw.get("quiet_enabled", False))
            for k in ("quiet_start", "quiet_end"):
                val = str(raw.get(k) or "").strip()
                if len(val) == 5 and val[2] == ":" and val[:2].isdigit() and val[3:].isdigit():
                    base[k] = val
            base["allow_critical_in_quiet"] = bool(raw.get("allow_critical_in_quiet", True))
            base["merge_window_seconds"] = max(0, min(600, int(raw.get("merge_window_seconds", 0) or 0)))
            base["mute_rules"] = normalize_mute_rules(raw.get("mute_rules"))
    except (OSError, ValueError, TypeError):
        pass
    return base


def save_policy(m, payload):
    cur = load_policy(m)
    merged = dict(cur)
    if "template" in payload:
        tpl = str(payload.get("template") or "").strip()
        merged["template"] = tpl[:500] if tpl else DEFAULT_TEMPLATE
    if "quiet_enabled" in payload:
        merged["quiet_enabled"] = bool(payload["quiet_enabled"])
    for k in ("quiet_start", "quiet_end"):
        val = str(payload.get(k) or "").strip()
        if len(val) == 5 and val[2] == ":" and val[:2].isdigit() and val[3:].isdigit():
            merged[k] = val
    if "allow_critical_in_quiet" in payload:
        merged["allow_critical_in_quiet"] = bool(payload["allow_critical_in_quiet"])
    if "merge_window_seconds" in payload:
        merged["merge_window_seconds"] = max(0, min(600, int(payload["merge_window_seconds"] or 0)))
    if "mute_rules" in payload:
        merged["mute_rules"] = normalize_mute_rules(payload["mute_rules"])
    path = m.data / POLICY_FILE
    with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(merged, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)
    return merged


def in_quiet_hours(policy, now_ts=None):
    if not (policy or {}).get("quiet_enabled"):
        return False
    ts = time.time() if now_ts is None else now_ts
    tm = time.gmtime(ts + 28800)
    cur = tm.tm_hour * 60 + tm.tm_min
    sh, sm = map(int, (policy.get("quiet_start") or "23:00").split(":"))
    eh, em = map(int, (policy.get("quiet_end") or "07:00").split(":"))
    s_m, e_m = sh * 60 + sm, eh * 60 + em
    return (s_m <= cur <= e_m) if s_m <= e_m else (cur >= s_m or cur <= e_m)


_merge_cache = {}
DEDUP_FILE = "push-dedup.json"


def _load_merge_cache(m, now, max_age=600):
    data_dir = getattr(m, "data", None)
    if not data_dir:
        return dict(_merge_cache)
    path = Path(data_dir) / DEDUP_FILE
    merged = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, ts in raw.items():
                    if isinstance(ts, (int, float)) and now - float(ts) < max_age:
                        merged[str(k)] = float(ts)
        except (OSError, ValueError, TypeError):
            pass
    for k, ts in _merge_cache.items():
        if now - float(ts) < max_age and float(ts) > merged.get(k, 0):
            merged[k] = float(ts)
    return merged


def _save_merge_cache(m, cache, now, max_age=600):
    pruned = {k: float(ts) for k, ts in cache.items() if now - float(ts) < max_age}
    _merge_cache.clear()
    _merge_cache.update(pruned)
    data_dir = getattr(m, "data", None)
    if not data_dir:
        return
    path = Path(data_dir) / DEDUP_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(pruned, tmp, ensure_ascii=False)
    os.replace(tmp.name, path)


def settings(m, key):
    path = m.data / ("push-" + key + ".json")
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _validate_https_url(url, required_domain=None):
    u = urlsplit(str(url or "").strip())
    if u.scheme != "https" or not u.hostname or u.username or "\\" in str(url):
        raise ValueError("请填写合法的 HTTPS 地址（不能包含内嵌凭据）")
    if required_domain and u.hostname != required_domain:
        raise ValueError(f"请填写对应平台的 HTTPS 地址（{required_domain}）")
    return u.geturl()


def _validate_panel_url(url):
    u = urlsplit(str(url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname or u.username or "\\" in str(url):
        raise ValueError("面板访问地址需为合法的 http:// 或 https:// 地址")
    return u.geturl().rstrip("/")


def _event_panel_path(event):
    if event in ("available", "complete", "failure", "rollback"):
        return "/update-center"
    if event == "backup":
        return "/docker/protection"
    if event == "cleanup":
        return "/docker/cleanup"
    if event == "container":
        return "/docker/containers"
    if event in ("cpu", "memory", "disk", "recovered"):
        return "/docker/dashboard"
    return "/notifications"


def _event_level(event):
    if event in ("failure", "backup", "container"):
        return "error"
    if event in ("cpu", "memory", "disk"):
        return "warn"
    if event in ("complete", "rollback", "cleanup", "recovered"):
        return "success"
    return "info"


def panel_inbox_settings(m):
    cfg = settings(m, "panel")
    enabled = bool(cfg.get("enabled", True))
    raw_events = cfg.get("events")
    if isinstance(raw_events, list):
        ev = [e for e in raw_events if e in EVENTS]
    else:
        ev = list(EVENTS.keys())
    return {"enabled": enabled, "events": ev}


def save_panel_inbox_settings(m, enabled, events):
    cfg = {
        "enabled": bool(enabled),
        "events": [e for e in (events or []) if e in EVENTS],
    }
    path = m.data / "push-panel.json"
    with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(cfg, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)
    return cfg


def _ensure_inbox_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS panel_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            link TEXT NOT NULL DEFAULT '',
            read INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        )
    """)


def record_panel_notification(m, event, message, title=None, level=None, link=None, now_ts=None):
    ev = str(event or "system")
    msg = str(message or "").strip()
    if not msg:
        return None
    ts = time.time() if now_ts is None else float(now_ts)
    if title:
        ttl = str(title)[:96]
    else:
        meta = EVENT_META.get(ev, {"icon": "🔔", "title": EVENTS.get(ev, "系统通知")})
        subj = _extract_subject(ev, msg)
        ttl = f"{meta['icon']} {meta['title']}" + (f" {subj}" if subj else "")
        ttl = ttl[:96]
    lvl = str(level or _event_level(ev))
    lnk = str(link if link is not None else _event_panel_path(ev))[:200]
    try:
        with closing(m.status_db()) as conn:
            _ensure_inbox_table(conn)
            cur = conn.execute(
                "INSERT INTO panel_notifications(event,level,title,message,link,read,created_at) VALUES(?,?,?,?,?,0,?)",
                (ev, lvl, ttl, msg[:1000], lnk, ts),
            )
            nid = cur.lastrowid
            conn.execute(
                "DELETE FROM panel_notifications WHERE id NOT IN (SELECT id FROM panel_notifications ORDER BY id DESC LIMIT 200)"
            )
            conn.commit()
            return nid
    except (sqlite3.Error, AttributeError):
        return None


def unread_panel_count(m):
    try:
        with closing(m.status_db()) as conn:
            _ensure_inbox_table(conn)
            row = conn.execute("SELECT COUNT(*) FROM panel_notifications WHERE read=0").fetchone()
            return int(row[0] if row else 0)
    except (sqlite3.Error, AttributeError):
        return 0


def list_panel_notifications(m, limit=30, unread_only=False):
    lim = max(1, min(100, int(limit or 30)))
    try:
        with closing(m.status_db()) as conn:
            _ensure_inbox_table(conn)
            sql = "SELECT id,event,level,title,message,link,read,created_at FROM panel_notifications"
            if unread_only:
                sql += " WHERE read=0"
            sql += " ORDER BY id DESC LIMIT ?"
            rows = conn.execute(sql, (lim,)).fetchall()
            unread = int(conn.execute("SELECT COUNT(*) FROM panel_notifications WHERE read=0").fetchone()[0])
    except (sqlite3.Error, AttributeError):
        return [], 0
    items = []
    for nid, ev, lvl, ttl, msg, lnk, rd, ts in rows:
        items.append({
            "id": nid,
            "event": ev,
            "event_label": EVENTS.get(ev, "系统通知"),
            "level": lvl,
            "title": ttl,
            "message": msg,
            "link": lnk or "/notifications",
            "read": bool(rd),
            "created_at": ts,
            "time": time.strftime("%m-%d %H:%M", time.gmtime(ts + 28800)),
        })
    return items, unread


def mark_panel_notifications_read(m, nid=None):
    try:
        with closing(m.status_db()) as conn:
            _ensure_inbox_table(conn)
            if nid is not None:
                conn.execute("UPDATE panel_notifications SET read=1 WHERE id=?", (int(nid),))
            else:
                conn.execute("UPDATE panel_notifications SET read=1 WHERE read=0")
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM panel_notifications WHERE read=0").fetchone()
            return int(row[0] if row else 0)
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        return 0


def clear_panel_notifications(m, all_items=False):
    try:
        with closing(m.status_db()) as conn:
            _ensure_inbox_table(conn)
            if all_items:
                conn.execute("DELETE FROM panel_notifications")
            else:
                conn.execute("DELETE FROM panel_notifications WHERE read=1")
            conn.commit()
            row = conn.execute("SELECT COUNT(*) FROM panel_notifications WHERE read=0").fetchone()
            return int(row[0] if row else 0)
    except (sqlite3.Error, AttributeError):
        return 0


_wecom_token_cache = {}


class DeliveryError(RuntimeError):
    """Controlled, credential-safe error message surfaced directly to the user."""


def _wecom_err_msg(errcode, errmsg=""):
    code = int(errcode or 0)
    msg = str(errmsg or "")
    if code == 60020:
        m = re.search(r"from ip:\s*([0-9a-fA-F.:]+)", msg)
        ip_hint = f" ({m.group(1)})" if m else ""
        return f"企业微信拒绝访问 (60020)：服务器出口 IP{ip_hint} 未在自建应用「企业可信IP」白名单中，请前往企业微信后台添加该 IP 或填写已加白名单的代理地址"
    if code == 40001:
        return "企业微信应用 Secret 无效 (40001)，请重新填写自建应用的 Secret"
    if code == 40013:
        return "企业微信 CorpID 无效 (40013)，请核对企业 ID"
    if code in (301002, 40056):
        return f"企业微信 AgentID 无效或无权限 ({code})，请核对应用 ID"
    if code in (60011, 81013, 81014):
        return f"企业微信推送用户无效或不在应用可见范围 ({code})，请检查 ToUser 及应用「可见范围」"
    if code in (40014, 42001):
        return f"企业微信 Token 已失效 ({code})，已自动清理缓存，请重新点击测试"
    return f"企业微信接口拒绝请求 (errcode {code})，请检查应用配置、可见范围与可信 IP"


def _get_wecom_access_token(cfg):
    corpid = str(cfg.get("corpid") or "").strip()
    corpsecret = str(cfg.get("corpsecret") or "").strip()
    agentid = int(str(cfg.get("agentid") or "0").strip())
    proxy = (str(cfg.get("proxy_url") or "https://qyapi.weixin.qq.com").strip()).rstrip("/")
    if not (corpid and corpsecret and agentid):
        raise ValueError("请填写完整的企业 ID、企业密钥和应用 ID")

    cache_key = (proxy, corpid, hashlib.sha256(corpsecret.encode()).hexdigest()[:12])
    cached = _wecom_token_cache.get(cache_key)
    now = time.time()
    if cached and cached[1] > now:
        return cached[0], proxy, agentid
    tr = requests.get(
        f"{proxy}/cgi-bin/gettoken",
        params={"corpid": corpid, "corpsecret": corpsecret},
        timeout=8,
        allow_redirects=False,
    )
    if not 200 <= tr.status_code < 300:
        raise requests.HTTPError(response=tr)
    tdata = tr.json()
    if tdata.get("errcode", 0) != 0 or not tdata.get("access_token"):
        raise DeliveryError(_wecom_err_msg(tdata.get("errcode"), tdata.get("errmsg")))
    access_token = tdata["access_token"]
    expires = max(60, int(tdata.get("expires_in", 7200)) - 120)
    _wecom_token_cache[cache_key] = (access_token, now + expires)
    return access_token, proxy, agentid


def _send_wecom_app(cfg, text, event=None):
    corpid = str(cfg.get("corpid") or "").strip()
    corpsecret = str(cfg.get("corpsecret") or "").strip()
    touser = str(cfg.get("touser") or "@all").strip() or "@all"
    msgtype = str(cfg.get("msgtype") or "text").strip().lower()
    panel_url = str(cfg.get("panel_url") or "").strip().rstrip("/")
    access_token, proxy, agentid = _get_wecom_access_token(cfg)
    cache_key = (proxy, corpid, hashlib.sha256(corpsecret.encode()).hexdigest()[:12])

    if msgtype == "textcard":
        lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
        title = (lines[0] if lines else f"{brand.APP_NAME} 通知")[:128]
        rest = lines[1:]
        if len(rest) >= 2:
            body_html = "<div class=\"normal\">" + "<br>".join(html.escape(x) for x in rest[:-1]) + "</div>"
            time_html = f"<div class=\"gray\">{html.escape(rest[-1])}</div>"
            desc = f"{time_html}{body_html}"
        elif len(rest) == 1:
            desc = f"<div class=\"normal\">{html.escape(rest[0])}</div>"
        else:
            desc = f"<div class=\"normal\">{html.escape(title)}</div>"
        desc = desc.encode("utf-8")[:512].decode("utf-8", errors="ignore")
        card_url = f"{panel_url}{_event_panel_path(event)}" if panel_url else "https://work.weixin.qq.com"
        body = {
            "touser": touser,
            "msgtype": "textcard",
            "agentid": agentid,
            "textcard": {
                "title": title,
                "description": desc,
                "url": card_url,
                "btntxt": "打开面板" if panel_url else "查看详情",
            },
        }
    else:
        body = {
            "touser": touser,
            "msgtype": "text",
            "agentid": agentid,
            "text": {"content": text.encode()[:2000].decode(errors="ignore")},
        }

    sr = requests.post(
        f"{proxy}/cgi-bin/message/send",
        params={"access_token": access_token},
        json=body,
        timeout=8,
        allow_redirects=False,
    )
    if not 200 <= sr.status_code < 300:
        raise requests.HTTPError(response=sr)
    sdata = sr.json()
    if sdata.get("errcode", 0) != 0:
        if sdata.get("errcode") in (40014, 42001):
            _wecom_token_cache.pop(cache_key, None)
        raise DeliveryError(_wecom_err_msg(sdata.get("errcode"), sdata.get("errmsg")))
    if touser != "@all" and sdata.get("invaliduser") and not sdata.get("msgid"):
        raise DeliveryError("企业微信提示推送用户无效，请确认 ToUser 成员账号拼写并在应用「可见范围」内")
    return True


def endpoint(m, key, config):
    cfg = config or {}
    if key == "telegram":
        return bool((cfg.get("token") and cfg.get("chat")) or m.telegram_config())
    if key == "wecom":
        mode = cfg.get("mode") or ("app" if cfg.get("corpid") else "webhook")
        if mode == "app":
            if cfg.get("corpid") and cfg.get("corpsecret") and cfg.get("agentid"):
                return f"wecom-app://{cfg['corpid']}/{cfg['agentid']}"
            return None
        return cfg.get("url")
    if key == "bark":
        if cfg.get("device_key"):
            srv = (cfg.get("server") or "https://api.day.app").rstrip("/")
            return f"{srv}/{cfg['device_key']}"
        return cfg.get("url")
    if key == "ntfy":
        if cfg.get("topic"):
            srv = (cfg.get("server") or "https://ntfy.sh").rstrip("/")
            return f"{srv}/{cfg['topic']}"
        return None
    if key == "smtp":
        if cfg.get("host") and cfg.get("username") and cfg.get("password") and cfg.get("to"):
            return f"smtp://{cfg['host']}:{cfg.get('port', 465)}"
        return None
    return (os.getenv("UPDATE_WEBHOOK") if key == "webhook" else None) or cfg.get("url")


def _feishu_sign(secret, timestamp):
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _dingtalk_signed_url(url, secret):
    ts = str(int(time.time() * 1000))
    to_sign = f"{ts}\n{secret}".encode("utf-8")
    sign = quote_plus(base64.b64encode(hmac.new(secret.encode("utf-8"), to_sign, digestmod=hashlib.sha256).digest()).decode("utf-8"))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={sign}"


def _send_smtp(cfg, text):
    host = cfg["host"]
    port = int(cfg.get("port") or 465)
    username = cfg["username"]
    password = cfg["password"]
    recipients = [x.strip() for x in str(cfg.get("to") or "").replace(";", ",").split(",") if x.strip()]
    if not recipients:
        raise ValueError("未配置收件人邮箱")
    lines = text.splitlines()
    subject = lines[0][:120] if lines else f"{brand.APP_NAME} 通知"
    msg = EmailMessage()
    msg["From"] = cfg.get("from_addr") or username
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(text)
    mode = str(cfg.get("tls") or ("ssl" if port == 465 else "starttls")).lower()
    if mode == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=10) as server:
            server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls()
            server.login(username, password)
            server.send_message(msg)
    return True


def _ntfy_root(server, topic):
    root = _validate_panel_url(server)
    u = urlsplit(root)
    if u.query or u.fragment:
        raise ValueError("ntfy 地址不能包含查询参数或片段")
    if topic and u.path == "/" + topic:
        return f"{u.scheme}://{u.netloc}"
    if u.hostname == "ntfy.sh" and u.path:
        raise ValueError("请使用 https://ntfy.sh 并单独填写相同的订阅主题")
    return root


def emit(m, key, target, text, config=None, event=None):
    cfg = config if isinstance(config, dict) else settings(m, key)
    if key == "telegram":
        # Custom API proxy or explicit form-test token/chat
        api_base = (cfg.get("api_base") or "").strip().rstrip("/")
        thread_id = str(cfg.get("thread_id") or "").strip()
        if api_base or thread_id or (cfg.get("token") and cfg.get("chat")):
            base_token, base_chat = (cfg.get("token"), cfg.get("chat"))
            if not (base_token and base_chat):
                existing = m.telegram_config()
                if not existing:
                    raise RuntimeError("Telegram 凭据未配置")
                base_token, base_chat = existing
            base_url = api_base or "https://api.telegram.org"
            body = {"chat_id": base_chat, "text": text[:3900]}
            if thread_id.isdigit():
                body["message_thread_id"] = int(thread_id)
            resp = requests.post(f"{base_url}/bot{base_token}/sendMessage", json=body, timeout=10, allow_redirects=False)
            if not 200 <= resp.status_code < 300:
                raise requests.HTTPError(response=resp)
            if not resp.json().get("ok"):
                raise RuntimeError("delivery rejected")
            return True
        return m.send_telegram(text[:3900])

    if key == "smtp":
        return _send_smtp(cfg, text)

    headers = {}
    post_url = target
    payload = {"text": text}

    if key == "wecom":
        if (cfg.get("mode") == "app" or (target and str(target).startswith("wecom-app://"))):
            return _send_wecom_app(cfg, text, event=event)
        body_text = {"content": text.encode()[:2000].decode(errors="ignore")}
        mobiles = [x.strip() for x in str(cfg.get("mentioned_mobile") or "").replace("，", ",").split(",") if x.strip()]
        if mobiles:
            body_text["mentioned_mobile_list"] = mobiles
        payload = {"msgtype": "text", "text": body_text}

    elif key == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
        if cfg.get("secret"):
            ts = str(int(time.time()))
            payload["timestamp"] = ts
            payload["sign"] = _feishu_sign(cfg["secret"], ts)

    elif key == "dingtalk":
        mobiles = [x.strip() for x in str(cfg.get("at_mobiles") or "").replace("，", ",").split(",") if x.strip()]
        payload = {
            "msgtype": "text",
            "text": {"content": text[:4000]},
            "at": {"atMobiles": [x for x in mobiles if x != "@all"], "isAtAll": "@all" in mobiles},
        }
        if cfg.get("secret"):
            post_url = _dingtalk_signed_url(target, cfg["secret"])

    elif key == "bark":
        lines = text.splitlines()
        payload = {
            "title": lines[0] if lines else brand.APP_NAME,
            "body": "\n".join(lines[1:]) or text,
            "group": cfg.get("group") or brand.APP_NAME,
        }
        if cfg.get("sound"):
            payload["sound"] = cfg["sound"]
        if cfg.get("level") in ("active", "timeSensitive", "passive"):
            payload["level"] = cfg["level"]

    elif key == "ntfy":
        topic = str(cfg.get("topic") or "").strip()
        srv = (str(cfg.get("server") or "https://ntfy.sh").strip()).rstrip("/")
        if not topic:
            raise ValueError("请填写 ntfy 订阅主题 (Topic)")
        post_url = _ntfy_root(srv, topic) + "/"
        lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
        title = (lines[0] if lines else f"{brand.APP_NAME} 通知")[:160]
        body_msg = "\n".join(lines[1:]) if len(lines) > 1 else (str(text or "") or title)
        raw_prio = str(cfg.get("priority") or "auto").strip().lower()
        is_alert_ev = event in ("failure", "backup", "container", "cpu", "memory", "disk")
        if raw_prio in ("1", "2", "3", "4", "5"):
            prio = int(raw_prio)
        else:
            prio = 4 if is_alert_ev else 3
        tags = [t.strip() for t in str(cfg.get("tags") or "").replace("，", ",").split(",") if t.strip()]
        auto_tagged = False
        if not tags:
            meta = EVENT_META.get(event or "", {})
            tags = list(meta.get("ntfy_tags") or (["rotating_light"] if is_alert_ev else ["whale"]))
            auto_tagged = True
        # Avoid rendering duplicate leading emoji in ntfy when auto tags already prepend the matching icon
        if auto_tagged:
            icon = (EVENT_META.get(event or "") or {}).get("icon") or ""
            if icon and title.startswith(icon):
                title = title[len(icon):].lstrip()
        payload = {
            "topic": topic,
            "title": title,
            "message": body_msg[:4000],
            "priority": prio,
            "tags": tags[:10],
        }
        click_base = str(cfg.get("click_url") or "").strip().rstrip("/")
        if click_base:
            payload["click"] = f"{click_base}{_event_panel_path(event)}"
        tok = str(cfg.get("token") or "").strip()
        if tok:
            if tok.startswith(("Bearer ", "Basic ")):
                headers["Authorization"] = tok
            elif ":" in tok and not tok.startswith("tk_"):
                b64 = base64.b64encode(tok.encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {b64}"
            else:
                headers["Authorization"] = f"Bearer {tok}"

    elif key == "webhook":
        if cfg.get("auth_header"):
            headers["Authorization"] = cfg["auth_header"]

    if key == "webhook":
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        if cfg.get("secret"):
            sig = hmac.new(cfg["secret"].encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            headers["X-DM-Signature-256"] = f"sha256={sig}"
        response = requests.post(post_url, data=raw_body, headers=headers, timeout=8, allow_redirects=False)
    else:
        response = requests.post(post_url, json=payload, headers=headers or None, timeout=8, allow_redirects=False)
    if not 200 <= response.status_code < 300:
        if key == "bark":
            bark_msg = ""
            try:
                bark_msg = str((response.json() or {}).get("message") or "").strip()
            except Exception:
                pass
            if bark_msg:
                raise DeliveryError(f"Bark 返回 HTTP {response.status_code}（{bark_msg}），请核对 22 位 Device Key 与服务器地址")
        raise requests.HTTPError(response=response)
    if key == "bark":
        result = response.json()
        if result.get("code") not in (200, 0, None):
            raise RuntimeError("delivery rejected")
    elif key == "ntfy":
        try:
            result = response.json()
        except ValueError:
            raise DeliveryError("ntfy 未返回 JSON，请检查服务器地址和反向代理") from None
        if (not isinstance(result, dict) or result.get("error") or not result.get("id")
                or result.get("event") != "message" or result.get("topic") != topic):
            raise DeliveryError("ntfy 未确认目标主题的消息，请核对服务器地址和 Topic")
    elif key != "webhook":
        result = response.json()
        if result.get("errcode", result.get("code", result.get("StatusCode"))) != 0:
            raise RuntimeError("delivery rejected")
    return True


def failure_reason(exc):
    if isinstance(exc, DeliveryError):
        return str(exc)
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, HTTPError):
        code = exc.code
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "SMTP 认证失败，请检查邮箱账号与授权码"
    if isinstance(exc, smtplib.SMTPException):
        return f"SMTP 发送失败: {type(exc).__name__}"
    if code == 429:
        return "通道限流，请稍后重试"
    if code in (401, 403):
        return "认证被拒绝，请检查凭据、加签密钥和权限"
    if isinstance(code, int):
        return f"HTTP {code}，请检查通道地址及服务状态"
    if isinstance(exc, (requests.Timeout, TimeoutError)) or isinstance(getattr(exc, "reason", None), TimeoutError):
        return "连接超时，请检查网络或代理"
    if isinstance(exc, (requests.ConnectionError, URLError)):
        return "连接失败，请检查网络与代理"
    return "通道未确认接收，请检查机器人配置或加签密钥"


def attempt_detail(m, key, dest, event, text, config=None):
    # Only persist controlled metadata. Provider responses may contain credentials.
    try:
        ok = bool(emit(m, key, dest, text, config=config, event=event) if config is not None else emit(m, key, dest, text, event=event))
        reason = "" if ok else "通道未确认接收"
    except Exception as exc:
        ok, reason = False, failure_reason(exc)
    _record_delivery(m, key, event, ok, reason)
    return ok, reason


def _record_delivery(m, key, event, ok, reason):
    # NULL is a policy skip, excluded from failure counters.
    try:
        with closing(brand.connect_db(m.data / "delivery.sqlite", timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY, stamp INTEGER, channel TEXT, event TEXT, ok INTEGER, reason TEXT)""")
            db.execute("INSERT INTO attempts(stamp,channel,event,ok,reason) VALUES(?,?,?,?,?)",
                       (int(time.time()), key if key in ALL_CHANNELS else "unknown",
                        event if event in EVENTS else "test", ok, reason))
            db.execute("DELETE FROM attempts WHERE id <= (SELECT max(id)-100 FROM attempts)")
    except (sqlite3.Error, OSError):
        logging.warning("Cannot record notification result")


def attempt(m, key, dest, event, text):
    ok, _ = attempt_detail(m, key, dest, event, text)
    return ok


def recent(m):
    path = m.data / "delivery.sqlite"
    if not path.exists():
        return []
    with closing(brand.connect_db(path, timeout=2)) as db:
        rows = db.execute("SELECT stamp,channel,event,ok,reason FROM attempts ORDER BY id DESC LIMIT 100")
        return [dict(time=time.strftime("%m-%d %H:%M:%S", time.gmtime(stamp + 28800)),
                     channel=key, title=ALL_CHANNELS.get(key, "其他"), event=EVENTS.get(event, "测试通知"),
                     ok=bool(ok), skipped=ok is None, reason=reason) for stamp, key, event, ok, reason in rows]


def _read_alert_state(m, key):
    path = m.data / ("alerts-" + key + ".json")
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def _write_alert_state(m, key, state):
    path = m.data / ("alerts-" + key + ".json")
    with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf8") as tmp:
        json.dump(state, tmp)
    os.replace(tmp.name, path)


def clear_backoff(m, key):
    state = _read_alert_state(m, key)
    if "_backoff" in state:
        state.pop("_backoff", None)
        _write_alert_state(m, key, state)


def failure_summary(m, now=None):
    ts = int(time.time() if now is None else now)
    counts = {}
    path = m.data / "delivery.sqlite"
    if path.exists():
        try:
            with closing(brand.connect_db(path, timeout=2)) as db:
                for key, cnt in db.execute(
                    "SELECT channel, COUNT(*) FROM attempts WHERE ok=0 AND stamp>=? GROUP BY channel",
                    (ts - 86400,),
                ):
                    counts[key] = cnt
        except sqlite3.Error:
            pass
    out = []
    for key, title in ALL_CHANNELS.items():
        bo = (_read_alert_state(m, key) or {}).get("_backoff") or {}
        recent_fails = counts.get(key, 0)
        failures = int(bo.get("failures", 0) or 0)
        suppressed = int(bo.get("suppressed", 0) or 0)
        next_retry = int(bo.get("next_retry", 0) or 0)
        if recent_fails or failures or suppressed:
            out.append({
                "channel": key,
                "title": title,
                "recent_failures": recent_fails,
                "consecutive_failures": failures,
                "suppressed": suppressed,
                "next_retry_in": max(0, next_retry - ts) if next_retry > ts else 0,
                "last_reason": bo.get("last_error", ""),
            })
    return out


def _extract_subject(event, message):
    """Extract a concise contextual subject (image ref, project/container name, reclaimed size, metric %) for headlines."""
    text = str(message or "").strip()
    if not text:
        return ""
    if event == "available":
        m_img = re.search(r"([a-z0-9][a-z0-9._-]+(?:/[a-z0-9._-]+)+(?::[A-Za-z0-9._-]+)?)", text)
        if m_img:
            return m_img.group(1)[:72]
        m_kv = re.search(r"(?:当前|容器|镜像)\s+([^\s\n]+)", text)
        if m_kv:
            return m_kv.group(1)[:64]
    if event in ("complete", "failure", "rollback", "backup"):
        m_proj = re.search(r"(?:项目|容器)\s+([^\s\n：:]+)", text)
        if m_proj:
            return m_proj.group(1)[:48]
        m_colon = re.match(r"^([A-Za-z0-9_.\u4e00-\u9fff-]{1,40})[：:]", text)
        if m_colon:
            return m_colon.group(1)
    if event == "cleanup":
        m_rel = re.search(r"释放(?:磁盘空间)?\s*([0-9.]+\s*(?:[KMGT]i?B|B))", text)
        if m_rel:
            return f"已释放 {m_rel.group(1)}"
    if event in ("cpu", "memory", "disk"):
        m_pct = re.search(r"当前\s*([0-9.]+%)", text)
        if m_pct:
            return f"当前 {m_pct.group(1)}"
    if event in ("container", "recovered"):
        first_line = text.splitlines()[0].strip()
        m_c = re.match(r"^([^\s·，,]+)", first_line)
        if m_c:
            return m_c.group(1)[:48]
    if event == "test":
        m_ch = re.search(r"通道测试\s*·\s*([^\n]+)", text)
        if m_ch:
            return m_ch.group(1).strip()[:32]
    return ""


def format_message(event, message, policy=None):
    now = time.strftime("%Y/%m/%d %H:%M", time.gmtime(time.time() + 28800))
    meta = EVENT_META.get(event, {"icon": "🔔", "title": EVENTS.get(event, "通知测试")})
    icon = meta["icon"]
    title = meta["title"]
    subject = _extract_subject(event, message)
    subject_suffix = f" {subject}" if subject else ""
    tpl = (policy or {}).get("template") or DEFAULT_TEMPLATE
    # Upgrade untouched legacy default template automatically to the richer v2.5 format
    if tpl == f"{brand.APP_NAME} · {{title}}\n{{message}}\n{{time}} (UTC+8)":
        tpl = DEFAULT_TEMPLATE
    try:
        return tpl.format(
            icon=icon,
            title=title,
            subject=subject,
            subject_suffix=subject_suffix,
            event=event,
            message=message,
            time=now,
            app_name=brand.APP_NAME,
        )
    except Exception:
        return f"{icon} {title}{subject_suffix}\n{message}\n{now} · {brand.APP_NAME}"


def send(m, event, message, only=None, now_ts=None):
    # Always record into built-in in-panel system notification inbox (unaffected by external quiet hours)
    if only is None and event != "test":
        pcfg = panel_inbox_settings(m)
        if pcfg.get("enabled", True) and event in pcfg.get("events", ()):
            record_panel_notification(m, event, message, now_ts=now_ts)

    policy = load_policy(m)
    skip = ""
    win = 0
    sig = ""
    now = 0.0
    cache = {}
    if only is None and event != "test":
        if in_quiet_hours(policy, now_ts=now_ts):
            is_critical = event in ("failure", "backup", "container", "security")
            if not (is_critical and policy.get("allow_critical_in_quiet", True)):
                skip = "静默时段"
        win = int(policy.get("merge_window_seconds", 0) or 0)
        if win > 0 and not skip:
            sig = f"{event}:{message[:120]}"
            now = time.time() if now_ts is None else float(now_ts)
            cache = _load_merge_cache(m, now, max_age=max(600, win))

    text = format_message(event, message, policy=policy)
    results = {}
    # Resolve credentials through endpoint() for every channel, including topic-based ntfy.
    targets = (only,) if only else ALL_CHANNELS
    for key in targets:
        if key not in ALL_CHANNELS:
            continue
        cfg = settings(m, key)
        dest = endpoint(m, key, cfg)
        if not dest:
            continue
        if not cfg.get("enabled", True):
            _record_delivery(m, key, event, None, "已跳过 · 通道已关闭")
            continue
        if skip:
            _record_delivery(m, key, event, None, "已跳过 · " + skip)
            continue
        if only is None and event not in cfg.get("events", DEFAULT_EVENTS):
            if event in DEFAULT_EVENTS:
                _record_delivery(m, key, event, None, "已跳过 · 未订阅此事件")
            continue
        if only is None and event != "test" and is_muted_for_channel(policy, key, message):
            _record_delivery(m, key, event, None, "已跳过 · 通道静默规则")
            continue
        stamp_key = ""
        if win > 0:
            stamp_key = key + ":" + hashlib.sha256(sig.encode()).hexdigest()
            if stamp_key in cache and now - cache[stamp_key] < win:
                _record_delivery(m, key, event, None, "已跳过 · 重复事件")
                continue
        send_text = text
        if key == "wecom" and (cfg.get("mode") == "app" or (dest and str(dest).startswith("wecom-app://"))):
            try:
                import wecom_bot
                send_text = wecom_bot.enrich_wecom_notification(m, cfg, event, message, text)
            except Exception:
                pass
        results[key] = attempt(m, key, dest, event, send_text)
        if win > 0 and results[key]:
            cache[stamp_key] = now
    if win > 0 and any(results.values()):
        _save_merge_cache(m, cache, now, max_age=max(600, win))
    return results


def _merge_form_into_cfg(key, base_cfg, form):
    """Apply channel-specific form fields onto a copy of cfg without mutating secrets if left blank."""
    cfg = dict(base_cfg or {})
    if key == "telegram":
        if form.get("token", "").strip():
            cfg["token"] = form.get("token", "").strip()
        if form.get("chat", "").strip():
            cfg["chat"] = form.get("chat", "").strip()
        if "api_base" in form:
            ab = form.get("api_base", "").strip()
            cfg["api_base"] = _validate_https_url(ab) if ab else ""
        if "thread_id" in form:
            tid = form.get("thread_id", "").strip()
            if tid and not tid.isdigit():
                raise ValueError("Topic Thread ID 必须为纯数字")
            cfg["thread_id"] = tid
    elif key == "wecom":
        mode = form.get("mode", "").strip().lower()
        if mode in ("app", "webhook"):
            cfg["mode"] = mode
        elif form.get("corpid", "").strip():
            cfg["mode"] = "app"
        elif form.get("url", "").strip():
            cfg["mode"] = "webhook"
        if "corpid" in form and form.get("corpid", "").strip():
            cfg["corpid"] = form.get("corpid", "").strip()[:80]
        if form.get("corpsecret", "").strip():
            cfg["corpsecret"] = form.get("corpsecret", "").strip()
        if "agentid" in form and form.get("agentid", "").strip():
            aid = form.get("agentid", "").strip()
            if not aid.isdigit():
                raise ValueError("应用 ID (AgentID) 必须为纯数字")
            cfg["agentid"] = aid
        if "proxy_url" in form:
            pu = form.get("proxy_url", "").strip() or "https://qyapi.weixin.qq.com"
            cfg["proxy_url"] = _validate_https_url(pu).rstrip("/")
        if "touser" in form:
            cfg["touser"] = (form.get("touser", "").strip() or "@all")[:160]
        if "msgtype" in form:
            mt = form.get("msgtype", "").strip().lower()
            cfg["msgtype"] = "textcard" if mt == "textcard" else "text"
        if "panel_url" in form:
            purl = form.get("panel_url", "").strip()
            cfg["panel_url"] = _validate_panel_url(purl) if purl else ""
        if "interactive_enabled" in form or "interactive_present" in form:
            cfg["interactive_enabled"] = form.get("interactive_enabled") in ("1", "on", "true", "True")
        if form.get("callback_token", "").strip():
            cfg["callback_token"] = form.get("callback_token", "").strip()[:128]
        if form.get("encoding_aes_key", "").strip():
            aes = form.get("encoding_aes_key", "").strip()
            if len(aes) != 43:
                raise ValueError("EncodingAESKey 必须为 43 位字符")
            cfg["encoding_aes_key"] = aes
        if "allowed_users" in form:
            cfg["allowed_users"] = form.get("allowed_users", "").strip()[:300]
        if form.get("url", "").strip():
            cfg["url"] = _validate_https_url(form.get("url"), "qyapi.weixin.qq.com")
        if "mentioned_mobile" in form:
            cfg["mentioned_mobile"] = form.get("mentioned_mobile", "").strip()[:200]
    elif key == "feishu":
        if form.get("url", "").strip():
            cfg["url"] = _validate_https_url(form.get("url"), "open.feishu.cn")
        if form.get("secret", "").strip():
            cfg["secret"] = form.get("secret", "").strip()
    elif key == "dingtalk":
        if form.get("url", "").strip():
            cfg["url"] = _validate_https_url(form.get("url"), "oapi.dingtalk.com")
        if form.get("secret", "").strip():
            cfg["secret"] = form.get("secret", "").strip()
        if "at_mobiles" in form:
            cfg["at_mobiles"] = form.get("at_mobiles", "").strip()[:200]
    elif key == "bark":
        raw_srv = form.get("server", "").strip() if "server" in form else ""
        raw_dk = form.get("device_key", "").strip() if "device_key" in form else ""
        # Smart-split if user pasted full Bark URL (e.g. https://bark.example.com/22charKey) into device_key or server
        if raw_dk.lower().startswith(("http://", "https://")):
            valid_full = _validate_https_url(raw_dk).rstrip("/")
            u = urlsplit(valid_full)
            segs = [s for s in u.path.split("/") if s]
            if segs:
                raw_dk = segs[0]
                if not raw_srv or raw_srv == "https://api.day.app":
                    raw_srv = f"{u.scheme}://{u.netloc}"
        if "server" in form:
            srv = _validate_https_url(raw_srv or "https://api.day.app").rstrip("/")
            u = urlsplit(srv)
            segs = [s for s in u.path.split("/") if s]
            if not raw_dk and len(segs) == 1:
                raw_dk = segs[0]
                srv = f"{u.scheme}://{u.netloc}"
            cfg["server"] = srv
        if raw_dk.strip("/"):
            cfg["device_key"] = raw_dk.strip("/")
        if form.get("url", "").strip():
            cfg["url"] = _validate_https_url(form.get("url"))
        if "group" in form:
            cfg["group"] = (form.get("group", "").strip() or brand.APP_NAME)[:40]
        if "sound" in form:
            cfg["sound"] = form.get("sound", "").strip()[:40]
        if "level" in form:
            lv = form.get("level", "").strip()
            cfg["level"] = lv if lv in ("active", "timeSensitive", "passive") else "active"
    elif key == "ntfy":
        raw_srv = form.get("server", "").strip() if "server" in form else ""
        raw_topic = form.get("topic", "").strip().strip("/") if "topic" in form else ""
        if "server" in form:
            srv_in = raw_srv or "https://ntfy.sh"
            valid_srv = _validate_panel_url(srv_in).rstrip("/")
            u = urlsplit(valid_srv)
            # If user pasted full topic URL (e.g. https://ntfy.sh/my-topic) without filling topic separately, split it smartly
            if not raw_topic and u.path and u.path != "/" and "/" not in u.path.strip("/"):
                raw_topic = u.path.strip("/")
                valid_srv = f"{u.scheme}://{u.netloc}"
            cfg["server"] = _ntfy_root(valid_srv, raw_topic or cfg.get("topic"))
        if raw_topic:
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", raw_topic):
                raise ValueError("ntfy 主题 (Topic) 仅支持字母、数字、下划线、点或连字符")
            cfg["topic"] = raw_topic
        if form.get("token", "").strip():
            cfg["token"] = form.get("token", "").strip()
        if "priority" in form:
            pr = form.get("priority", "auto").strip().lower()
            cfg["priority"] = pr if pr in ("auto", "1", "2", "3", "4", "5") else "auto"
        if "tags" in form:
            cfg["tags"] = form.get("tags", "").strip()[:120]
        if "click_url" in form:
            curl = form.get("click_url", "").strip()
            cfg["click_url"] = _validate_panel_url(curl) if curl else ""
    elif key == "smtp":
        if "host" in form:
            h = form.get("host", "").strip()
            if h:
                cfg["host"] = h[:120]
        if "port" in form and form.get("port", "").strip():
            p = int(form.get("port", "465").strip())
            if not 1 <= p <= 65535:
                raise ValueError("SMTP 端口需在 1–65535 之间")
            cfg["port"] = p
        if "tls" in form:
            cfg["tls"] = "starttls" if form.get("tls") == "starttls" else "ssl"
        if "username" in form and form.get("username", "").strip():
            cfg["username"] = form.get("username", "").strip()[:120]
        if form.get("password", "").strip():
            cfg["password"] = form.get("password", "").strip()
        if "from_addr" in form:
            cfg["from_addr"] = form.get("from_addr", "").strip()[:120]
        if "to" in form and form.get("to", "").strip():
            cfg["to"] = form.get("to", "").strip()[:300]
    elif key == "webhook":
        if form.get("url", "").strip():
            cfg["url"] = _validate_https_url(form.get("url"))
        if form.get("auth_header", "").strip():
            cfg["auth_header"] = form.get("auth_header", "").strip()
        if form.get("secret", "").strip():
            cfg["secret"] = form.get("secret", "").strip()
    return cfg


def _public_fields(key, cfg):
    """Non-secret display metadata so the UI shows configured non-sensitive fields clearly."""
    c = cfg or {}
    return {
        "api_base": c.get("api_base", ""),
        "thread_id": c.get("thread_id", ""),
        "wecom_mode": c.get("mode") or ("app" if c.get("corpid") else "app"),
        "corpid": c.get("corpid", ""),
        "corpsecret": c.get("corpsecret", ""),
        "has_corpsecret": bool(c.get("corpsecret")),
        "agentid": c.get("agentid", ""),
        "proxy_url": c.get("proxy_url", "https://qyapi.weixin.qq.com"),
        "touser": c.get("touser", "@all"),
        "wecom_msgtype": c.get("msgtype", "text"),
        "panel_url": c.get("panel_url", ""),
        "wecom_interactive_enabled": bool(c.get("interactive_enabled", False)),
        "callback_token": c.get("callback_token", ""),
        "encoding_aes_key": c.get("encoding_aes_key", ""),
        "has_callback_token": bool(c.get("callback_token")),
        "has_encoding_aes_key": bool(c.get("encoding_aes_key")),
        "wecom_allowed_users": c.get("allowed_users", ""),
        "mentioned_mobile": c.get("mentioned_mobile", ""),
        "at_mobiles": c.get("at_mobiles", ""),
        "has_secret": bool(c.get("secret")),
        "has_auth": bool(c.get("auth_header")),
        "server": c.get("server", "https://ntfy.sh" if key == "ntfy" else "https://api.day.app"),
        "ntfy_topic": c.get("topic", ""),
        "ntfy_has_token": bool(c.get("token")),
        "ntfy_priority": c.get("priority", "auto"),
        "ntfy_tags": c.get("tags", ""),
        "ntfy_click_url": c.get("click_url", ""),
        "group": c.get("group", brand.APP_NAME),
        "sound": c.get("sound", ""),
        "level": c.get("level", "active"),
        "host": c.get("host", ""),
        "port": c.get("port", 465),
        "tls": c.get("tls", "ssl"),
        "username": c.get("username", ""),
        "from_addr": c.get("from_addr", ""),
        "to": c.get("to", ""),
    }


def register(m):
    m.notify_channels = lambda event, message: send(m, event, message)

    @m.app.get("/notifications/history")
    def delivery_history():
        return jsonify(records=recent(m), summary=failure_summary(m))

    @m.app.get("/notifications/policy")
    def get_notification_policy():
        return jsonify(load_policy(m))

    @m.app.post("/notifications/policy")
    def update_notification_policy():
        payload = {
            "template": request.form.get("template", ""),
            "quiet_enabled": request.form.get("quiet_enabled") in ("1", "true", "on"),
            "quiet_start": request.form.get("quiet_start", "23:00"),
            "quiet_end": request.form.get("quiet_end", "07:00"),
            "allow_critical_in_quiet": request.form.get("allow_critical_in_quiet") in ("1", "true", "on"),
            "merge_window_seconds": request.form.get("merge_window_seconds", 0),
            "mute_rules": request.form.get("mute_rules_text", ""),
        }
        saved = save_policy(m, payload)
        return jsonify(policy=saved, message="通知模板与静默策略已保存")

    @m.app.post("/notifications/retry")
    @m.app.post("/notifications/retry/<key>")
    def retry_channel(key=None):
        key = key or request.form.get("channel", "").strip()
        if key not in ALL_CHANNELS:
            abort(404)
        if not settings(m, key).get("enabled", True):
            return jsonify(ok=False, message="通道已关闭，请先启用"), 409
        clear_backoff(m, key)
        ok = bool(send(m, "test", "手动重试 · " + ALL_CHANNELS[key], key).get(key))
        return jsonify(ok=ok, message="已解除退避并发送重试测试" if ok else "重试测试未送达"), (200 if ok else 409)

    @m.app.post("/notifications/test-all")
    def test_all_channels():
        policy = load_policy(m)
        results = []
        for key, title in ALL_CHANNELS.items():
            cfg = settings(m, key)
            if not cfg.get("enabled", True):
                continue
            dest = endpoint(m, key, cfg)
            if not dest:
                continue
            t0 = time.monotonic()
            text = format_message("test", f"全通道连通性测试 · {title}", policy=policy)
            ok, reason = attempt_detail(m, key, dest, "test", text, config=cfg)
            if ok:
                clear_backoff(m, key)
            results.append({
                "channel": key,
                "title": title,
                "ok": ok,
                "reason": reason,
                "latency_ms": int((time.monotonic() - t0) * 1000),
            })
        if not results:
            return jsonify(ok=False, results=[], message="尚未配置任何通知通道，请先在下方填写并保存至少一个通道"), 400
        passed = sum(1 for r in results if r["ok"])
        return jsonify(
            ok=passed == len(results),
            results=results,
            message=f"已完成 {len(results)} 个已启用通道测试：{passed} 个成功，{len(results) - passed} 个失败",
        )

    @m.app.get("/notifications/inbox")
    def notifications_inbox():
        limit = request.args.get("limit", "30")
        unread_only = request.args.get("unread_only") in ("1", "true")
        items, unread = list_panel_notifications(m, limit=limit, unread_only=unread_only)
        pcfg = panel_inbox_settings(m)
        return jsonify(ok=True, unread=unread, items=items, enabled=pcfg["enabled"])

    @m.app.post("/notifications/inbox/read")
    def notifications_inbox_read():
        raw_id = (request.form.get("id") or "").strip()
        nid = int(raw_id) if raw_id.isdigit() else None
        unread = mark_panel_notifications_read(m, nid=nid)
        return jsonify(ok=True, unread=unread)

    @m.app.post("/notifications/inbox/clear")
    def notifications_inbox_clear():
        all_items = request.form.get("all") in ("1", "true", "on")
        unread = clear_panel_notifications(m, all_items=all_items)
        return jsonify(ok=True, unread=unread)

    @m.app.post("/notifications/panel")
    def configure_panel_inbox():
        action = (request.form.get("action") or "save").strip()
        if action == "test":
            nid = record_panel_notification(
                m,
                "test",
                "这是一条站内系统测试通知：镜像更新、空间清理、备份与主机告警将同步展示在仪表盘与顶栏通知铃铛中。",
                title="站内系统通知测试",
                level="info",
                link="/notifications",
            )
            unread = unread_panel_count(m)
            return jsonify(ok=bool(nid), id=nid, unread=unread, message="已发送站内测试通知，请查看右上角通知铃铛或仪表盘")
        if action != "save":
            abort(400)
        enabled = request.form.get("enabled") in ("1", "true", "on")
        events = [k for k in request.form.getlist("events") if k in EVENTS]
        cfg = save_panel_inbox_settings(m, enabled, events)
        return jsonify(ok=True, config=cfg, message="站内系统通知设置已保存")

    @m.app.get("/notifications")
    def notifications():
        rows = []
        for key, title in ALL_CHANNELS.items():
            cfg = settings(m, key)
            env = (key == "telegram" and bool(os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))) or (
                key == "webhook" and bool(os.getenv("UPDATE_WEBHOOK")))
            configured = bool(endpoint(m, key, cfg))
            rows.append(dict(
                key=key,
                title=title,
                env=env,
                configured=configured,
                active=configured and cfg.get("enabled", True),
                events=cfg.get("events", DEFAULT_EVENTS),
                meta=_public_fields(key, cfg),
            ))
        examples = {
            "available": "docker.stirlingpdf.com/stirlingtools/stirling-pdf:latest 有新版本（可选 v0.45.0），容器 stirling-pdf 可前往「镜像更新中心」查看是否需要更新（LyDeck 镜像监测）",
            "complete": "项目 moviepilot 已完成更新（#28 · 耗时 32 秒）\n镜像变更：example/web:1.2.0 → 1.3.0\n已自动保留回滚点，可随时在「镜像更新中心」一键回滚",
            "failure": "项目 moviepilot 更新失败（#29 · 耗时 20 秒）：查询镜像仓库超时\n目标变更：jxxghp/moviepilot-v2:2.2.0 → 2.2.1，原容器未受影响",
            "rollback": "项目 moviepilot 已安全回滚至上一版本（#30 · 耗时 16 秒）\n版本变更：2.2.1 → 2.2.0，服务已恢复运行",
            "backup": "项目 vaultwarden 定时备份失败，请检查挂载目录权限与磁盘剩余空间",
            "cleanup": "后台空间清理已完成（处理 12 / 12 项），共释放磁盘空间 486.20 MiB",
            "cpu": "主机 CPU 使用率持续高于阈值 90%（当前 94.2%），请关注高负载容器",
            "memory": "主机内存使用率持续高于阈值 90%（当前 92.5%），建议排查高内存占用容器",
            "disk": "数据分区 (/data) 空间使用率达到阈值 90%（当前 91.8%），建议前往「空间清理」释放磁盘空间",
            "container": "vaultwarden 健康检查失败，请及时前往「容器实例」查看实时日志",
            "recovered": "vaultwarden 健康检查失败已解除，服务已恢复正常运行",
        }
        policy = load_policy(m)
        panel_cfg = panel_inbox_settings(m)
        inbox_unread = unread_panel_count(m)
        return render_template(
            "notifications.html",
            rows=rows,
            events=EVENTS,
            revision=m.panel_revision,
            policy=policy,
            panel_cfg=panel_cfg,
            inbox_unread=inbox_unread,
            previews={k: format_message(k, v, policy=policy) for k, v in examples.items()},
        )

    def _save_channel(path, cfg):
        with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf-8") as tmp:
            json.dump(cfg, tmp, ensure_ascii=False, indent=2)
        os.replace(tmp.name, path)

    @m.app.post("/notifications/<key>")
    def configure(key):
        if key not in ALL_CHANNELS:
            abort(404)
        action = request.form.get("action")
        if action == "test":
            # Support testing newly entered unsaved form values OR saved config seamlessly
            base_cfg = settings(m, key)
            try:
                test_cfg = _merge_form_into_cfg(key, base_cfg, request.form)
            except ValueError as exc:
                return jsonify(message=str(exc)), 400
            dest = endpoint(m, key, test_cfg)
            if not dest:
                return jsonify(message="请先填写该通道必填凭据后再发送测试通知"), 400
            t0 = time.monotonic()
            text = format_message("test", f"通道测试 · {ALL_CHANNELS[key]}", policy=load_policy(m))
            ok, reason = attempt_detail(m, key, dest, "test", text, config=test_cfg)
            if not ok:
                abort(409, reason or "未送达，请检查地址、密钥、机器人权限和网络。")
            clear_backoff(m, key)
            ms = int((time.monotonic() - t0) * 1000)
            if key == "ntfy":
                saved = base_cfg.get("events", DEFAULT_EVENTS)
                labels = "、".join(EVENTS[e] for e in DEFAULT_EVENTS if e in saved) or "无"
                changed = any(test_cfg.get(k) != base_cfg.get(k) for k in ("server", "topic", "token"))
                changed |= "topic" in request.form and set(request.form.getlist("events")) != set(saved)
                hint = "当前表单与已保存配置不同，请保存配置。" if changed else ""
                if not base_cfg.get("enabled", True):
                    hint += "自动推送已关闭。"
                if any(r.get("channel", "*") in ("*", key) for r in load_policy(m).get("mute_rules", [])):
                    hint += "存在适用的静默规则，请核对关键字。"
                return jsonify(message=f"ntfy 服务器已接收（{ms}ms）。{hint}已保存的运维订阅：{labels}。")
            return jsonify(message=f"测试消息已送达（{ms}ms）")

        path = m.data / ("push-" + key + ".json")
        if action in ("pause", "resume"):
            cfg = settings(m, key)
            if not endpoint(m, key, cfg):
                abort(400, "请先保存通道配置")
            cfg["enabled"] = action == "resume"
            _save_channel(path, cfg)
            return jsonify(message="通道已启用" if cfg["enabled"] else "通道已关闭，已保留配置")
        if action == "disable":
            if key == "telegram":
                result = m.telegram_settings()
                path.unlink(missing_ok=True)
                return result
            if key == "webhook" and os.getenv("UPDATE_WEBHOOK"):
                abort(409, "该通道由环境变量管理，可取消全部订阅")
            path.unlink(missing_ok=True)
            return jsonify(message="已移除通道")
        if action != "save":
            abort(400)

        cfg = settings(m, key)
        cfg["events"] = [k for k in request.form.getlist("events") if k in EVENTS]
        if key == "telegram" and (request.form.get("token") or request.form.get("chat")):
            m.telegram_settings()
        try:
            cfg = _merge_form_into_cfg(key, cfg, request.form)
        except ValueError as exc:
            abort(400, str(exc))
        # Do not duplicate telegram secrets in push-telegram.json (handled by m.telegram_settings())
        if key == "telegram":
            cfg.pop("token", None)
            cfg.pop("chat", None)
        if not endpoint(m, key, cfg):
            abort(400, "请先填写完整的通道凭据")
        _save_channel(path, cfg)
        if key == "wecom" and cfg.get("mode") == "app" and cfg.get("interactive_enabled") and not m.app.config.get("TESTING"):
            try:
                import threading as _th
                import wecom_bot as _wb
                _th.Thread(target=_wb.sync_wecom_menu, args=(dict(cfg),), daemon=True, name="wecom-menu-sync").start()
            except Exception:
                pass
        return jsonify(message="配置已保存")


def _container_error_tail(client, cid):
    """Fetch the last informative sanitized log line from an unhealthy/crashed container."""
    try:
        raw = client.api.logs(cid, tail=8, stdout=True, stderr=True)
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return ""
        picked = next((ln for ln in reversed(lines) if any(k in ln.lower() for k in ("error", "fatal", "panic", "oom", "killed", "exception", "failed", "errno", "denied"))), lines[-1])
        import runtime_logs
        safe = runtime_logs._safe(picked)
        if not safe or any(tag in safe for tag in ("[敏感内容已隐藏]", "[已隐藏]", "[令牌已隐藏]", "[私钥已隐藏]")):
            return ""
        return safe[:120]
    except Exception:
        return ""


def observations(snapshot, containers, data_dir=None, log_tails=None):
    """Missing data is unknown, never a recovery."""
    observed = {}
    if snapshot and snapshot["now"] - snapshot["time"] < 15:
        limits = snapshot.get("thresholds") or {}
        for (key, label), value in zip(METRICS.items(), snapshot["percent"]):
            if value is None:
                continue
            limit = int(limits.get(key, 90))
            if value < limit:
                observed[key] = {}
            elif any(line.startswith(label) for line in snapshot["alerts"]):
                if key == "disk":
                    observed[key] = {key: f"数据分区 (/data) 空间使用率达到阈值 {limit}%（当前 {value:.1f}%），建议前往「空间清理」释放空间"}
                else:
                    observed[key] = {key: f"主机{label}使用率持续高于阈值 {limit}%（当前 {value:.1f}%），请关注高负载容器"}
    if containers is not None:
        import monitor
        meta_map = {}
        if data_dir:
            try:
                import container_meta
                meta_map = container_meta.load_meta(data_dir)
            except Exception:
                meta_map = {}
        tails = log_tails if isinstance(log_tails, dict) else {}
        c_alerts = {}
        for item in monitor.fleet(containers)["alerts"]:
            cname = item["name"]
            info = meta_map.get(cname.lstrip("/")) or {}
            alias = info.get("alias", "")
            note = info.get("note", "")
            label = f"{alias}（{cname}）" if alias else cname
            tail_hint = str(tails.get(item["id"]) or "").strip()
            detail = (
                f"{label} {item['reason']}"
                + (f"（{note}）" if note else "")
                + (f" · 最近日志：{tail_hint}" if tail_hint else "")
                + "，请前往「容器实例」查看实时日志"
            )
            c_alerts[item["id"]] = detail
        observed["container"] = c_alerts
    return observed


def reconcile(m, key, cfg, current, now=None):
    if not cfg.get("enabled", True):
        return
    ts = int(time.time() if now is None else now)
    before = _read_alert_state(m, key)
    state = dict(before)
    events = cfg.get("events", DEFAULT_EVENTS)
    target = endpoint(m, key, cfg)
    policy = load_policy(m)
    bo = dict(before.get("_backoff") or {})
    next_retry = int(bo.get("next_retry", 0) or 0)
    cooling = next_retry > ts

    def deliver(event, detail):
        nonlocal bo, cooling
        if is_muted_for_channel(policy, key, detail):
            return False
        if cooling:
            bo["suppressed"] = int(bo.get("suppressed", 0) or 0) + 1
            state["_backoff"] = bo
            return False
        formatted = format_message(event, detail)
        if key == "wecom" and (cfg.get("mode") == "app" or (target and str(target).startswith("wecom-app://"))):
            try:
                import wecom_bot
                formatted = wecom_bot.enrich_wecom_notification(m, cfg, event, detail, formatted)
            except Exception:
                pass
        ok, reason = attempt_detail(m, key, target, event, formatted)
        if ok:
            bo = {}
            state.pop("_backoff", None)
            return True
        failures = int(bo.get("failures", 0) or 0) + 1
        delay = backoff_delay(failures)
        bo = {
            "failures": failures,
            "next_retry": ts + delay if delay else 0,
            "suppressed": int(bo.get("suppressed", 0) or 0),
            "last_error": reason,
        }
        state["_backoff"] = bo
        if delay > 0:
            cooling = True
        return False

    for kind in ALERTS:
        if kind not in events or not target:
            state.pop(kind, None)
            continue
        if kind not in current:
            continue
        active = current[kind]
        known = dict(before.get(kind, {}))
        for identity, detail in active.items():
            if identity in known and (kind != "container" or known[identity] == detail):
                continue
            if deliver(kind, detail):
                known[identity] = detail
        for identity in known.keys() - active.keys():
            detail = known[identity] if kind == "container" else ALERTS[kind]
            if "recovered" not in events or deliver("recovered", detail + "已解除"):
                del known[identity]
        state[kind] = known
    if state != before:
        _write_alert_state(m, key, state)


def monitor_loop(m):
    while True:
        time.sleep(30)
        try:
            configs = {}
            for key in ALL_CHANNELS:
                cfg = settings(m, key)
                if cfg.get("enabled", True) and (key in CHANNELS or endpoint(m, key, cfg)):
                    configs[key] = cfg
            if not any(set(cfg.get("events", ())).intersection(ALERTS) for cfg in configs.values()):
                for key in configs:
                    (m.data / ("alerts-" + key + ".json")).unlink(missing_ok=True)
                continue
            containers = None
            log_tails = {}
            if any("container" in cfg.get("events", ()) for cfg in configs.values()):
                try:
                    with closing(m.docker.from_env(timeout=6)) as client:
                        containers = client.api.containers(all=True)
                        import monitor
                        for alert_item in monitor.fleet(containers)["alerts"][:8]:
                            tail_line = _container_error_tail(client, alert_item["id"])
                            if tail_line:
                                log_tails[alert_item["id"]] = tail_line
                except (m.docker.errors.DockerException, OSError):
                    logging.warning("Container alert check unavailable")
            current = observations(m.app.extensions["monitor"].snapshot("live"), containers, data_dir=m.data, log_tails=log_tails)
            for key, cfg in configs.items():
                try:
                    reconcile(m, key, cfg, current)
                except Exception:
                    logging.warning("Monitor notification failed for %s", key)
        except Exception:
            logging.warning("Monitor notification scan failed")
