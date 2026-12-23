"""LyDeck Cloud Relay — Standalone Membership Acceleration & OCI Registry v2 Pull-Through Gateway.

Provides:
1. License Key / Membership management (SQLite + built-in /admin console) with expiry & daily quotas.
2. POST /relay/v1/inspect  — Fast cached multi-registry manifest/config digest & tag discovery.
3. GET  /relay/v1/fetch    — Allowlisted cached GitHub/Store/Release metadata proxy (anti-SSRF).
4. GET  /v2/*              — Single-domain OCI Registry v2 pull-through proxy for docker.io, ghcr.io,
                             quay.io, lscr.io, registry.k8s.io, gcr.io with server-side CDN streaming.
"""

from base64 import b64decode
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import parse_http_list, parse_keqv_list

from flask import Flask, Response, jsonify, redirect, render_template_string, request, session, stream_with_context
import requests

RELAY_VERSION = "2.1.4"
DATA_DIR = Path(os.getenv("RELAY_DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "relay.sqlite"
ADMIN_SECRET = (os.getenv("RELAY_ADMIN_SECRET") or "").strip()

ALLOWED_REGISTRIES = {
    "registry.kspeeder.com": "registry.kspeeder.com",
    "docker.io": "registry-1.docker.io",
    "registry-1.docker.io": "registry-1.docker.io",
    "index.docker.io": "registry-1.docker.io",
    "ghcr.io": "ghcr.io",
    "quay.io": "quay.io",
    "lscr.io": "lscr.io",
    "registry.k8s.io": "registry.k8s.io",
    "gcr.io": "gcr.io",
}
ALLOWED_FETCH_HOSTS = {
    "api.github.com",
    "raw.githubusercontent.com",
    "github.com",
    "objects.githubusercontent.com",
    "hub.docker.com",
    "ghcr.io",
}
PLAN_PRESETS = {
    "free": {"label": "免费版（每日3次）", "days": 0, "daily_inspect_limit": 3, "daily_pull_mb_limit": 200, "desc": "零门槛免费体验，每日 3 次检测 + 200 MB 镜像拉取加速"},
    "trial": {"label": "体验卡（1天）", "days": 1, "daily_inspect_limit": 30, "daily_pull_mb_limit": 1024, "desc": "1 天全速体验，每日 30 次检测 + 1 GB 镜像拉取加速"},
    "monthly": {"label": "月度会员（1个月）", "days": 30, "daily_inspect_limit": 300, "daily_pull_mb_limit": 3072, "desc": "30 天高频检测，每日 300 次检测 + 3 GB 镜像拉取加速"},
    "yearly": {"label": "年度会员（1年）", "days": 365, "daily_inspect_limit": 3000, "daily_pull_mb_limit": 6144, "desc": "365 天超值年付，每日 3,000 次检测 + 6 GB 镜像拉取加速"},
    "lifetime": {"label": "永久会员（终身）", "days": 0, "daily_inspect_limit": 0, "daily_pull_mb_limit": 10240, "desc": "一次赞助终身有效，检测不限次 + 每日 10 GB 公平拉取加速"},
    "pro": {"label": "Pro 会员", "days": 30, "daily_inspect_limit": 300, "daily_pull_mb_limit": 3072, "desc": "标准 Pro 会员"},
    "vip": {"label": "VIP 旗舰版", "days": 365, "daily_inspect_limit": 3000, "daily_pull_mb_limit": 6144, "desc": "旗舰 VIP 会员"},
}
PLAN_LABELS = {k: v["label"] for k, v in PLAN_PRESETS.items()}
DEFAULT_PRICE_TIERS = [
    {"min_amount": 98.0, "tier": "lifetime"},
    {"min_amount": 68.0, "tier": "yearly"},
    {"min_amount": 9.9, "tier": "monthly"},
    {"min_amount": 1.9, "tier": "trial"},
]
MANIFEST_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

app = Flask(__name__)
app.secret_key = os.getenv("RELAY_SESSION_SECRET") or secrets.token_hex(32)

_cache_lock = threading.RLock()
_inspect_cache = {}
_fetch_cache = {}
_upstream_token_cache = {}
_stats = {"inspect_hits": 0, "inspect_misses": 0, "fetch_hits": 0, "fetch_misses": 0}
_upstream_session = requests.Session()
_upstream_adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=64, max_retries=1)
_upstream_session.mount("https://", _upstream_adapter)
_upstream_session.mount("http://", _upstream_adapter)


def _today_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _key_hash(raw_key):
    return hashlib.sha256(str(raw_key or "").strip().encode("utf-8")).hexdigest()


def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS licenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_hash TEXT UNIQUE NOT NULL,
            key_mask TEXT NOT NULL,
            plan TEXT NOT NULL DEFAULT 'pro',
            label TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            scopes TEXT NOT NULL DEFAULT 'inspect,store,pull',
            expires_at INTEGER NOT NULL DEFAULT 0,
            daily_inspect_limit INTEGER NOT NULL DEFAULT 300,
            daily_pull_mb_limit INTEGER NOT NULL DEFAULT 3072,
            usage_day TEXT NOT NULL DEFAULT '',
            inspect_today INTEGER NOT NULL DEFAULT 0,
            pull_bytes_today INTEGER NOT NULL DEFAULT 0,
            total_inspects INTEGER NOT NULL DEFAULT 0,
            total_pull_bytes INTEGER NOT NULL DEFAULT 0,
            last_seen INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS relay_settings (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS free_claims (
            device_id TEXT PRIMARY KEY,
            license_id INTEGER NOT NULL,
            ip TEXT NOT NULL DEFAULT '',
            claim_day TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS afdian_orders (
            out_trade_no TEXT PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT '',
            plan_id TEXT NOT NULL DEFAULT '',
            plan_title TEXT NOT NULL DEFAULT '',
            total_amount REAL NOT NULL DEFAULT 0,
            tier TEXT NOT NULL DEFAULT '',
            days INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'paid_pending',
            license_id INTEGER NOT NULL DEFAULT 0,
            license_mask TEXT NOT NULL DEFAULT '',
            claimed_by TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0
        )"""
    )
    return conn


def _get_setting(key, env_name="", default=""):
    try:
        with _db() as conn:
            row = conn.execute("SELECT v FROM relay_settings WHERE k=?", (key,)).fetchone()
            if row and str(row["v"]).strip():
                return str(row["v"]).strip()
    except Exception:
        pass
    if env_name:
        ev = (os.getenv(env_name) or "").strip()
        if ev:
            return ev
    return default


def _set_setting(key, value):
    with _db() as conn:
        conn.execute(
            "INSERT INTO relay_settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, str(value or "").strip()),
        )


def _afdian_config():
    plan_map_raw = _get_setting("afdian_plan_map", "AFDIAN_PLAN_MAP", "{}")
    try:
        plan_map = json.loads(plan_map_raw)
        if not isinstance(plan_map, dict):
            plan_map = {}
    except Exception:
        plan_map = {}
    price_raw = _get_setting("afdian_price_tiers", "AFDIAN_PRICE_TIERS", "")
    price_tiers = list(DEFAULT_PRICE_TIERS)
    if price_raw:
        try:
            parsed = json.loads(price_raw)
            if isinstance(parsed, list) and parsed:
                price_tiers = sorted(
                    [{"min_amount": float(x["min_amount"]), "tier": str(x["tier"]).strip().lower()}
                     for x in parsed if isinstance(x, dict) and str(x.get("tier", "")).strip().lower() in PLAN_PRESETS],
                    key=lambda item: item["min_amount"],
                    reverse=True,
                ) or list(DEFAULT_PRICE_TIERS)
        except Exception:
            pass
    try:
        free_limit = max(1, int(_get_setting("free_daily_limit", "RELAY_FREE_DAILY_LIMIT", "3")))
    except ValueError:
        free_limit = 3
    try:
        free_pull_mb = max(0, int(_get_setting("free_pull_mb_limit", "RELAY_FREE_PULL_MB_LIMIT", "200")))
    except ValueError:
        free_pull_mb = 200
    return {
        "user_id": _get_setting("afdian_user_id", "AFDIAN_USER_ID", ""),
        "token": _get_setting("afdian_token", "AFDIAN_TOKEN", ""),
        "sponsor_url": _get_setting("afdian_sponsor_url", "AFDIAN_SPONSOR_URL", ""),
        "webhook_secret": _get_setting("afdian_webhook_secret", "AFDIAN_WEBHOOK_SECRET", ""),
        "plan_map": plan_map,
        "price_tiers": price_tiers,
        "free_daily_limit": free_limit,
        "free_pull_mb_limit": free_pull_mb,
    }


def _afdian_sign(user_id, token, params_json, ts):
    raw = f"{token}params{params_json}ts{ts}user_id{user_id}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _afdian_query_order(out_trade_no):
    cfg = _afdian_config()
    if not cfg["user_id"] or not cfg["token"]:
        raise RuntimeError("云加速服务端尚未配置爱发电 API 凭据（user_id / token）")
    params_json = json.dumps({"out_trade_no": str(out_trade_no).strip()}, separators=(",", ":"), ensure_ascii=False)
    ts = int(time.time())
    sign = _afdian_sign(cfg["user_id"], cfg["token"], params_json, ts)
    resp = requests.post(
        "https://afdian.com/api/open/query-order",
        json={"user_id": cfg["user_id"], "params": params_json, "ts": ts, "sign": sign},
        headers={"User-Agent": "LyDeck-Cloud-Relay/2.0"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"爱发电接口返回 HTTP {resp.status_code}")
    data = resp.json()
    if int(data.get("ec", -1)) != 200:
        raise RuntimeError(data.get("em") or f"爱发电校验失败 (ec={data.get('ec')})")
    orders = ((data.get("data") or {}).get("list")) or []
    for item in orders:
        if str(item.get("out_trade_no") or "").strip() == str(out_trade_no).strip():
            return item
    return None


def _resolve_afdian_tier(plan_id, total_amount, month_count=1):
    cfg = _afdian_config()
    pid = str(plan_id or "").strip()
    tier = ""
    if pid and pid in cfg["plan_map"]:
        cand = str(cfg["plan_map"][pid]).strip().lower()
        if cand in PLAN_PRESETS:
            tier = cand
    try:
        amt = float(total_amount or 0)
    except (TypeError, ValueError):
        amt = 0.0
    if not tier:
        for rule in cfg["price_tiers"]:
            if amt >= float(rule["min_amount"]):
                tier = rule["tier"]
                break
    if not tier or tier not in PLAN_PRESETS:
        return "", 0
    preset = PLAN_PRESETS[tier]
    base_days = int(preset["days"])
    mult = max(1, int(month_count or 1)) if tier == "monthly" else 1
    return tier, (0 if base_days == 0 else base_days * mult)


def _grant_or_upgrade_license(tier, days, label, existing_key=""):
    preset = PLAN_PRESETS.get(tier, PLAN_PRESETS["monthly"])
    now = int(time.time())
    if existing_key:
        kh = _key_hash(existing_key)
        with _db() as conn:
            row = conn.execute("SELECT * FROM licenses WHERE key_hash=?", (kh,)).fetchone()
            if row and row["status"] == "active":
                cur_exp = int(row["expires_at"] or 0)
                if tier == "lifetime" or days == 0:
                    new_exp = 0
                else:
                    # Free licenses had expires_at=0, reset base to now when upgrading from free
                    base = now if row["plan"] == "free" else max(now, cur_exp)
                    new_exp = base + int(days) * 86400
                new_inspect_lim = int(preset["daily_inspect_limit"])
                new_pull_lim = int(preset["daily_pull_mb_limit"])
                conn.execute(
                    """UPDATE licenses
                       SET plan=?, expires_at=?, daily_inspect_limit=?, daily_pull_mb_limit=?, status='active',
                           label=CASE WHEN label='' THEN ? ELSE label END
                       WHERE id=?""",
                    (tier, new_exp, new_inspect_lim, new_pull_lim, str(label or "")[:64], row["id"]),
                )
                return {
                    "id": row["id"],
                    "license_key": existing_key.strip(),
                    "key_mask": row["key_mask"],
                    "plan": tier,
                    "expires_at": new_exp,
                    "upgraded": True,
                }
    res = create_license(
        plan=tier,
        days=days,
        label=label,
        daily_inspect_limit=preset["daily_inspect_limit"],
        daily_pull_mb_limit=preset["daily_pull_mb_limit"],
    )
    res["upgraded"] = False
    return res


def create_license(plan="pro", days=30, label="", daily_inspect_limit=300, daily_pull_mb_limit=3072, scopes="inspect,store,pull", custom_key=""):
    plan_clean = str(plan or "pro").strip().lower()
    if plan_clean not in PLAN_LABELS:
        plan_clean = "pro"
    if custom_key:
        raw_key = str(custom_key).strip()
        if len(raw_key) < 12:
            raise ValueError("自定义授权 Key 长度至少 12 位")
    else:
        prefix = f"LYD-{plan_clean.upper()[:3]}"
        raw_key = f"{prefix}-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}"
    mask = f"{raw_key[:8]}••••{raw_key[-4:]}"
    now = int(time.time())
    exp = 0 if int(days or 0) <= 0 else now + int(days) * 86400
    clean_scopes = ",".join([s for s in str(scopes or "inspect,store,pull").split(",") if s in ("inspect", "store", "pull")]) or "inspect,store,pull"
    with _db() as conn:
        cur = conn.execute(
            """INSERT INTO licenses
               (key_hash, key_mask, plan, label, status, scopes, expires_at, daily_inspect_limit, daily_pull_mb_limit, usage_day, created_at)
               VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            (
                _key_hash(raw_key), mask, plan_clean, str(label or "")[:64],
                clean_scopes, exp, max(0, int(daily_inspect_limit)), max(0, int(daily_pull_mb_limit)),
                _today_str(), now,
            ),
        )
        lid = cur.lastrowid
    return {"id": lid, "license_key": raw_key, "key_mask": mask, "plan": plan_clean, "expires_at": exp, "scopes": clean_scopes.split(",")}


def _extract_client_key():
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if auth.lower().startswith("basic "):
        try:
            decoded = b64decode(auth[6:].strip()).decode("utf-8", errors="ignore")
            if ":" in decoded:
                _user, pwd = decoded.split(":", 1)
                return pwd.strip()
        except Exception:
            return ""
    return (request.headers.get("X-LyDeck-Key") or "").strip()


def _authenticate_license(required_scope=None, consume_inspect=False, check_pull=False):
    raw_key = _extract_client_key()
    if not raw_key:
        return None, (jsonify(ok=False, message="缺少会员授权 Key"), 401)
    kh = _key_hash(raw_key)
    now = int(time.time())
    today = _today_str()
    with _db() as conn:
        row = conn.execute("SELECT * FROM licenses WHERE key_hash=?", (kh,)).fetchone()
        if not row:
            return None, (jsonify(ok=False, message="会员授权 Key 无效"), 401)
        lic = dict(row)
        if lic["status"] != "active":
            return None, (jsonify(ok=False, message="该会员授权已被停用或吊销"), 403)
        if lic["expires_at"] and now > int(lic["expires_at"]):
            return None, (jsonify(ok=False, message="会员授权已过期，请续期后继续使用"), 403)
        scopes = [s.strip() for s in (lic.get("scopes") or "").split(",") if s.strip()]
        if required_scope and required_scope not in scopes:
            return None, (jsonify(ok=False, message=f"当前套餐未开通 {required_scope} 加速权限"), 403)

        inspect_today = int(lic["inspect_today"])
        pull_bytes_today = int(lic["pull_bytes_today"])
        if lic["usage_day"] != today:
            inspect_today = 0
            pull_bytes_today = 0
            conn.execute(
                "UPDATE licenses SET usage_day=?, inspect_today=0, pull_bytes_today=0 WHERE id=?",
                (today, lic["id"]),
            )

        if consume_inspect:
            lim = int(lic["daily_inspect_limit"])
            if lim > 0 and inspect_today >= lim:
                return None, (jsonify(ok=False, code="inspect_quota_exhausted", message=f"今日云端检测配额已达上限 ({lim})"), 429)
            inspect_today += 1
            conn.execute(
                "UPDATE licenses SET inspect_today=?, total_inspects=total_inspects+1, last_seen=? WHERE id=?",
                (inspect_today, now, lic["id"]),
            )
        elif check_pull:
            mb_lim = int(lic["daily_pull_mb_limit"])
            if mb_lim > 0 and pull_bytes_today >= mb_lim * 1024 * 1024:
                return None, (jsonify(ok=False, message=f"今日镜像拉取加速流量已达上限 ({mb_lim} MB)"), 429)
            conn.execute("UPDATE licenses SET last_seen=? WHERE id=?", (now, lic["id"]))
        else:
            conn.execute("UPDATE licenses SET last_seen=? WHERE id=?", (now, lic["id"]))

        lic["inspect_today"] = inspect_today
        lic["pull_bytes_today"] = pull_bytes_today
        lic["scopes_list"] = scopes
        return lic, None


def _add_pull_bytes(lic_id, nbytes):
    if not nbytes or nbytes <= 0:
        return
    try:
        with _db() as conn:
            conn.execute(
                "UPDATE licenses SET pull_bytes_today=pull_bytes_today+?, total_pull_bytes=total_pull_bytes+? WHERE id=?",
                (int(nbytes), int(nbytes), int(lic_id)),
            )
    except Exception:
        pass


def _split_ref(reference):
    ref = str(reference or "").strip()
    if "@" in ref:
        repo_part, digest_ref = ref.split("@", 1)
        last_part = repo_part.rsplit("/", 1)[-1]
        if ":" in last_part:
            repo_part = repo_part.rsplit(":", 1)[0]
        tag = digest_ref.strip()
    else:
        last_part = ref.rsplit("/", 1)[-1]
        if ":" in last_part:
            repo_part, tag = ref.rsplit(":", 1)
        else:
            repo_part, tag = ref, "latest"
    parts = repo_part.split("/")
    if len(parts) == 1:
        return "docker.io", f"library/{parts[0]}", tag
    first = parts[0].lower()
    if first in ("docker.io", "registry-1.docker.io", "index.docker.io", "hub.docker.com"):
        rest = "/".join(parts[1:])
        return "docker.io", (rest if "/" in rest else f"library/{rest}"), tag
    if "." in first or ":" in first or first == "localhost":
        return first, "/".join(parts[1:]), tag
    return "docker.io", repo_part, tag


def custom_hosts():
    try:
        return (DATA_DIR / "registries.txt").read_text(encoding="utf8").splitlines()
    except FileNotFoundError:
        return []


def public_address(host):
    import socket
    import ipaddress
    if len(host) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
        return False
    try:
        ips = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, 443)]
        if ips and all(ip.is_global and not ip.is_multicast for ip in ips):
            return str(ips[0])
        return None
    except (OSError, ValueError):
        return False


def upstream_for(host):
    if host in ALLOWED_REGISTRIES:
        return ALLOWED_REGISTRIES[host]
    if host in custom_hosts() and public_address(host):
        return host


@app.get("/relay/v1/registries")
def registry_list():
    _, err = _authenticate_license()
    if err:
        return err
    return jsonify(registries=sorted(set(ALLOWED_REGISTRIES) | set(custom_hosts())))


@app.post("/admin/registries")
def save_registries():
    if not _require_admin() or not session.get("registry_csrf") or not hmac.compare_digest(
            session["registry_csrf"].encode(), request.form.get("csrf", "").encode()):
        return "Forbidden", 403
    hosts = sorted(set(request.form.get("hosts", "").lower().split()) - set(ALLOWED_REGISTRIES))
    if len(hosts) > 20 or not all(public_address(h) for h in hosts):
        return "仅允许最多 20 个可解析的公网域名，不能包含协议、端口或路径", 400
    tmp = DATA_DIR / ("registries-" + secrets.token_hex(8))
    tmp.write_text("\n".join(hosts), encoding="utf8")
    tmp.replace(DATA_DIR / "registries.txt")
    session["last_admin_msg"] = "仓库白名单已更新"
    return redirect("/admin")


def _registry_request(upstream_host, path, method="GET", accept=None, stream=False, timeout=15):
    url = f"https://{upstream_host}{path}"
    if upstream_host not in ALLOWED_REGISTRIES.values() or upstream_host == "registry.kspeeder.com":
        # Public Registry v2 endpoints only. Never forward client credentials or follow arbitrary realms.
        if not re.fullmatch(r"/v2/[a-z0-9_][a-z0-9._/-]*/(?:(?:blobs|manifests)/[A-Za-z0-9_.:-]+|tags/list(?:\?n=\d+)?)", path) or any(
                p in (".", "..", "") for p in path.split("/")[1:]):
            raise ValueError("Invalid registry path")
        if upstream_host != "registry.kspeeder.com":
            # Connect to the validated address, keeping the original TLS identity.
            from urllib3 import HTTPSConnectionPool
            from urllib3.exceptions import HTTPError
            ip = public_address(upstream_host)
            if not ip:
                raise ValueError("Invalid public address")
            pool = HTTPSConnectionPool(ip, port=443, server_hostname=upstream_host,
                                       assert_hostname=upstream_host, cert_reqs="CERT_REQUIRED")
            try:
                raw = pool.urlopen(method, path, headers={"Host": upstream_host, "Accept": accept or "*/*",
                                   "Accept-Encoding": "identity", "Connection": "close"},
                                   preload_content=False, timeout=timeout, redirect=False, retries=False)
            except HTTPError as exc:
                raise RuntimeError("Public registry unavailable") from exc
            response = requests.adapters.HTTPAdapter().build_response(requests.Request(method, url).prepare(), raw)
            if 300 <= response.status_code < 400:
                response.close()
                raise RuntimeError("Registry redirect refused")
            return response
        with requests.Session() as direct:
            direct.trust_env = False
            response = direct.request(method, url, headers={"Accept": accept or "*/*", "Accept-Encoding":"identity"},
                                      stream=stream, timeout=timeout, allow_redirects=False)
            if 300 <= response.status_code < 400:
                response.close()
                raise RuntimeError("仓库要求跳转，请使用直连")
            return response
    cache_key = (upstream_host, path.split("/manifests/")[0].split("/blobs/")[0].split("/tags/")[0])
    hdrs = {"User-Agent": "LyDeck-Cloud-Relay/" + RELAY_VERSION, "Accept-Encoding": "identity"}
    if accept:
        hdrs["Accept"] = accept

    tok = ""
    with _cache_lock:
        entry = _upstream_token_cache.get(cache_key)
        if entry and entry[0] > time.time():
            tok = entry[1]
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"

    resp = _upstream_session.request(method, url, headers=hdrs, stream=stream, timeout=timeout, allow_redirects=True)
    if resp.status_code != 401:
        return resp

    challenge = resp.headers.get("WWW-Authenticate", "")
    resp.close()
    scheme, _, rest = challenge.partition(" ")
    if scheme.lower() != "bearer":
        return resp
    parts = parse_keqv_list(parse_http_list(rest))
    realm = parts.get("realm", "")
    if not realm.startswith("https://"):
        raise RuntimeError("Upstream token realm must be HTTPS")
    q = {}
    if parts.get("service"):
        q["service"] = parts["service"]
    if parts.get("scope"):
        q["scope"] = parts["scope"]
    token_url = realm + ("&" if "?" in realm else "?") + urlencode(q)
    tr = _upstream_session.get(token_url, timeout=10, headers={"User-Agent": "LyDeck-Cloud-Relay/2.0"})
    if tr.status_code != 200:
        raise RuntimeError(f"Upstream auth failed (HTTP {tr.status_code})")
    tdata = tr.json()
    tok = tdata.get("token") or tdata.get("access_token") or ""
    exp = int(tdata.get("expires_in") or 240)
    if tok:
        with _cache_lock:
            if len(_upstream_token_cache) > 512:
                _upstream_token_cache.clear()
            _upstream_token_cache[cache_key] = (time.time() + max(30, min(exp - 15, 300)), tok)
        hdrs["Authorization"] = f"Bearer {tok}"
    return _upstream_session.request(method, url, headers=hdrs, stream=stream, timeout=timeout, allow_redirects=True)


def _match_platform(entry_plat, want_plat):
    if not want_plat:
        return True
    want_os = (want_plat.get("os") or "linux").lower()
    want_arch = (want_plat.get("architecture") or "").lower()
    want_var = (want_plat.get("variant") or ("v8" if want_arch == "arm64" else "")).lower()
    ep = entry_plat or {}
    eos = (ep.get("os") or "").lower()
    earch = (ep.get("architecture") or "").lower()
    evar = (ep.get("variant") or ("v8" if earch == "arm64" else "")).lower()
    if want_os and eos != want_os:
        return False
    if want_arch and earch != want_arch:
        return False
    if want_arch == "arm" and want_var and evar != want_var:
        return False
    return True


def inspect_upstream_image(reference, platform=None, need_tags=False, fresh=False):
    reg, repo, tag = _split_ref(reference)
    upstream = upstream_for(reg)
    if not upstream or not repo:
        raise ValueError(f"不支持或无效的镜像仓库: {reg}")

    plat_key = json.dumps(platform or {}, sort_keys=True)
    ck = (upstream, repo, tag, plat_key, bool(need_tags))
    now = time.time()
    with _cache_lock:
        hit = _inspect_cache.get(ck)
        if not fresh and hit and hit[0] > now:
            _stats["inspect_hits"] += 1
            return {**hit[1], "cached": True}
        _stats["inspect_misses"] += 1

    manifest_digest = ""
    config_digest = ""
    mr = _registry_request(upstream, f"/v2/{repo}/manifests/{tag}", accept=MANIFEST_ACCEPT, timeout=15)
    if mr.status_code == 200:
        manifest_digest = (mr.headers.get("Docker-Content-Digest") or "").strip()
        mdata = mr.json()
        manifests = mdata.get("manifests")
        if isinstance(manifests, list) and manifests:
            chosen = None
            for entry in manifests:
                plat = entry.get("platform") or {}
                if plat.get("os") == "unknown" or plat.get("architecture") == "unknown":
                    continue
                if _match_platform(plat, platform):
                    chosen = entry
                    break
            if chosen is None and platform and platform.get("architecture"):
                raise ValueError("镜像未提供匹配的系统架构")
            if chosen is None:
                chosen = next((e for e in manifests if (e.get("platform") or {}).get("os") != "unknown"), manifests[0])
            sub_digest = str(chosen.get("digest") or "").strip()
            if sub_digest:
                manifest_digest = sub_digest
                sr = _registry_request(upstream, f"/v2/{repo}/manifests/{sub_digest}", accept=MANIFEST_ACCEPT, timeout=15)
                if sr.status_code == 200:
                    sdata = sr.json()
                    config_digest = str((sdata.get("config") or {}).get("digest") or "").strip()
        else:
            config_digest = str((mdata.get("config") or {}).get("digest") or "").strip()
    elif not need_tags:
        raise RuntimeError(f"Upstream registry returned HTTP {mr.status_code}")

    tags_list = None
    if need_tags:
        tags_list = []
        tr = _registry_request(upstream, f"/v2/{repo}/tags/list?n=500", accept="application/json", timeout=15)
        if tr.status_code == 200:
            tags_list = [str(t) for t in (tr.json().get("tags") or []) if isinstance(t, str)]

    res = {
        "ok": True,
        "registry": reg,
        "repository": repo,
        "tag": tag,
        "manifest_digest": manifest_digest,
        "config_digest": config_digest,
        "cached": False,
    }
    if tags_list is not None:
        res["tags"] = tags_list

    with _cache_lock:
        if len(_inspect_cache) > 1000:
            _inspect_cache.clear()
        _inspect_cache[ck] = (now + 600, res)
    return res


@app.get("/health")
def health():
    return jsonify(ok=True, service="lydeck-cloud-relay", version=RELAY_VERSION)


@app.get("/relay/v1/plans")
def relay_v1_plans():
    cfg = _afdian_config()
    tier_price = {}
    for item in cfg.get("price_tiers") or DEFAULT_PRICE_TIERS:
        t = str(item.get("tier") or "").strip().lower()
        if t and t not in tier_price:
            tier_price[t] = float(item.get("min_amount") or 0)
    plans_out = []
    for code in ("free", "trial", "monthly", "yearly", "lifetime"):
        p = dict(PLAN_PRESETS[code])
        if code == "free":
            p["daily_inspect_limit"] = cfg["free_daily_limit"]
            p["daily_pull_mb_limit"] = cfg["free_pull_mb_limit"]
            p["label"] = f"免费版（每日{cfg['free_daily_limit']}次）"
            p["price"] = 0.0
        else:
            p["price"] = tier_price.get(code, 0.0)
        plans_out.append({"code": code, **p})
    return jsonify(
        ok=True,
        version=RELAY_VERSION,
        afdian_enabled=bool(cfg["user_id"] and cfg["token"]),
        sponsor_url=cfg["sponsor_url"],
        free_daily_limit=cfg["free_daily_limit"],
        price_tiers=cfg.get("price_tiers") or DEFAULT_PRICE_TIERS,
        plans=plans_out,
    )


@app.post("/relay/v1/free-claim")
def relay_v1_free_claim():
    cfg = _afdian_config()
    body = request.get_json(silent=True) or {}
    device_id = re.sub(r"[^A-Za-z0-9_.-]", "", str(body.get("device_id") or "").strip())[:64]
    if len(device_id) < 8:
        return jsonify(ok=False, message="缺少有效的实例设备标识 (device_id)"), 400
    client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()[:64]
    today = _today_str()
    now = int(time.time())
    with _db() as conn:
        existing = conn.execute("SELECT fc.*, l.status, l.key_mask FROM free_claims fc LEFT JOIN licenses l ON l.id=fc.license_id WHERE fc.device_id=?", (device_id,)).fetchone()
        if existing and existing["status"] == "active":
            return jsonify(
                ok=False,
                already_claimed=True,
                key_mask=existing["key_mask"],
                message=f"本设备已领取过免费授权（{existing['key_mask']}），请直接使用已保存 Key 或通过爱发电升级会员",
            ), 409
        ip_cnt = conn.execute("SELECT COUNT(*) FROM free_claims WHERE ip=? AND claim_day=?", (client_ip, today)).fetchone()[0]
        if ip_cnt >= 5:
            return jsonify(ok=False, message="当前 IP 今日免费领取次数已达上限，请明天再试或开通会员"), 429

    res = create_license(
        plan="free",
        days=0,
        label=f"免费体验 · {device_id[:10]}",
        daily_inspect_limit=cfg["free_daily_limit"],
        daily_pull_mb_limit=cfg["free_pull_mb_limit"],
    )
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO free_claims(device_id, license_id, ip, claim_day, created_at) VALUES(?,?,?,?,?)",
            (device_id, res["id"], client_ip, today, now),
        )
    return jsonify(
        ok=True,
        license_key=res["license_key"],
        key_mask=res["key_mask"],
        plan="free",
        plan_label=f"免费版（每日{cfg['free_daily_limit']}次）",
        daily_inspect_limit=cfg["free_daily_limit"],
        daily_pull_mb_limit=cfg["free_pull_mb_limit"],
        expires_iso="永久有效（每日限次）",
        message=f"免费授权已自动签发（每日 {cfg['free_daily_limit']} 次云端加速机会）",
    )


@app.post("/relay/v1/afdian/redeem")
def relay_v1_afdian_redeem():
    body = request.get_json(silent=True) or {}
    out_trade_no = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("out_trade_no") or "").strip())[:64]
    device_id = re.sub(r"[^A-Za-z0-9_.-]", "", str(body.get("device_id") or "").strip())[:64]
    existing_key = str(body.get("existing_key") or "").strip()
    if len(out_trade_no) < 8:
        return jsonify(ok=False, message="请输入有效的爱发电订单号（out_trade_no）"), 400
    now = int(time.time())
    with _db() as conn:
        cached_order = conn.execute("SELECT * FROM afdian_orders WHERE out_trade_no=?", (out_trade_no,)).fetchone()
        if cached_order and cached_order["status"] == "redeemed":
            return jsonify(
                ok=False,
                already_redeemed=True,
                key_mask=cached_order["license_mask"],
                message=f"该爱发电订单已于此前核销激活（授权 {cached_order['license_mask']}），请勿重复提交",
            ), 409

    order_info = None
    if cached_order and cached_order["status"] == "paid_pending":
        tier = cached_order["tier"]
        days = int(cached_order["days"])
        plan_title = cached_order["plan_title"] or PLAN_LABELS.get(tier, tier)
        total_amount = float(cached_order["total_amount"] or 0)
        buyer_uid = cached_order["user_id"]
        plan_id = cached_order["plan_id"]
    else:
        try:
            order_info = _afdian_query_order(out_trade_no)
        except Exception as exc:
            return jsonify(ok=False, message=f"爱发电订单核验失败：{exc}"), 502
        if not order_info:
            return jsonify(ok=False, message="未在爱发电查询到该订单号，请核对订单号是否完整或稍候 10 秒重试"), 404
        if int(order_info.get("status") or 0) != 2:
            return jsonify(ok=False, message="该爱发电订单尚未支付完成，请完成支付后再验证"), 409
        plan_id = str(order_info.get("plan_id") or "").strip()
        plan_title = str(order_info.get("plan_title") or "").strip()
        total_amount = float(order_info.get("total_amount") or 0)
        buyer_uid = str(order_info.get("user_id") or "").strip()
        month_count = int(order_info.get("month") or 1)
        tier, days = _resolve_afdian_tier(plan_id, total_amount, month_count=month_count)
        if not tier:
            return jsonify(ok=False, message=f"该订单金额（¥{total_amount:.2f}）未匹配到有效会员档位，请联系管理员核对"), 400

    label = f"爱发电 {plan_title or PLAN_LABELS.get(tier, tier)} ({out_trade_no[-6:]})"
    granted = _grant_or_upgrade_license(tier, days, label=label, existing_key=existing_key)
    with _db() as conn:
        conn.execute(
            """INSERT INTO afdian_orders
               (out_trade_no, user_id, plan_id, plan_title, total_amount, tier, days, status, license_id, license_mask, claimed_by, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,'redeemed',?,?,?,?,?)
               ON CONFLICT(out_trade_no) DO UPDATE SET
                 tier=excluded.tier, days=excluded.days, status='redeemed',
                 license_id=excluded.license_id, license_mask=excluded.license_mask,
                 claimed_by=excluded.claimed_by, updated_at=excluded.updated_at""",
            (out_trade_no, buyer_uid, plan_id, plan_title, total_amount, tier, days,
             granted["id"], granted["key_mask"], device_id or "client", now, now),
        )
    exp = int(granted["expires_at"] or 0)
    exp_iso = datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%d") if exp else "永久有效"
    action_txt = "已自动续期/升级现有会员" if granted.get("upgraded") else "已自动签发新会员授权 Key"
    return jsonify(
        ok=True,
        license_key=granted["license_key"],
        key_mask=granted["key_mask"],
        plan=tier,
        plan_label=PLAN_LABELS.get(tier, tier),
        days_added=days,
        expires_at=exp,
        expires_iso=exp_iso,
        upgraded=bool(granted.get("upgraded")),
        message=f"爱发电订单核验成功，{action_txt}（{PLAN_LABELS.get(tier, tier)} · 有效期至 {exp_iso}）",
    )


@app.post("/afdian/webhook")
@app.post("/afdian/webhook/")
@app.post("/afdian/webhook/<path_secret>")
@app.post("/afdian/webhook/<path_secret>/")
def afdian_webhook(path_secret=""):
    cfg = _afdian_config()
    if cfg["webhook_secret"]:
        got = (path_secret or request.args.get("secret") or request.headers.get("X-Afdian-Secret") or "").strip()
        if not got or not hmac.compare_digest(got, cfg["webhook_secret"]):
            app.logger.warning("afdian webhook 403: path=%s has_qs=%s got_len=%d", request.path, bool(request.query_string), len(got))
            return jsonify(ec=403, em="invalid webhook secret"), 403
    payload = request.get_json(silent=True) or {}
    order = ((payload.get("data") or {}).get("order")) or {}
    out_trade_no = re.sub(r"[^A-Za-z0-9_-]", "", str(order.get("out_trade_no") or "").strip())[:64]
    if not out_trade_no:
        return jsonify(ec=200, em="")
    if int(order.get("status") or 0) == 2:
        plan_id = str(order.get("plan_id") or "").strip()
        plan_title = str(order.get("plan_title") or "").strip()
        # Ignore Afdian's built-in sample test webhook so dummy order IDs cannot be redeemed
        if out_trade_no == "202106232138371083454010626" or plan_title == "测试webhook":
            return jsonify(ec=200, em="")
        try:
            total_amount = float(order.get("total_amount") or 0)
        except (TypeError, ValueError):
            total_amount = 0.0
        month_count = int(order.get("month") or 1)
        buyer_uid = str(order.get("user_id") or "").strip()
        tier, days = _resolve_afdian_tier(plan_id, total_amount, month_count=month_count)
        if tier:
            now = int(time.time())
            with _db() as conn:
                exists = conn.execute("SELECT status FROM afdian_orders WHERE out_trade_no=?", (out_trade_no,)).fetchone()
                if not exists:
                    conn.execute(
                        """INSERT INTO afdian_orders
                           (out_trade_no, user_id, plan_id, plan_title, total_amount, tier, days, status, created_at, updated_at)
                           VALUES(?,?,?,?,?,?,?,'paid_pending',?,?)""",
                        (out_trade_no, buyer_uid, plan_id, plan_title, total_amount, tier, days, now, now),
                    )
    return jsonify(ec=200, em="")


@app.get("/relay/v1/status")
def relay_v1_status():
    lic, err = _authenticate_license()
    if err:
        return err
    exp = int(lic["expires_at"] or 0)
    days_left = None if exp == 0 else max(0, int((exp - time.time()) // 86400))
    return jsonify(
        ok=True,
        version=RELAY_VERSION,
        plan=lic["plan"],
        plan_label=PLAN_LABELS.get(lic["plan"], lic["plan"]),
        label=lic["label"],
        scopes=lic["scopes_list"],
        expires_at=exp,
        expires_iso=datetime.fromtimestamp(exp, timezone.utc).strftime("%Y-%m-%d") if exp else "永久有效",
        days_left=days_left,
        inspect_today=lic["inspect_today"],
        daily_inspect_limit=lic["daily_inspect_limit"],
        pull_mb_today=round(lic["pull_bytes_today"] / (1024 * 1024), 2),
        daily_pull_mb_limit=lic["daily_pull_mb_limit"],
        message="云加速会员通道已连通",
    )


@app.post("/relay/v1/inspect")
def relay_v1_inspect():
    lic, err = _authenticate_license(required_scope="inspect", consume_inspect=True)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    ref = str(body.get("reference") or "").strip()
    if not ref:
        return jsonify(ok=False, message="缺少镜像引用 reference"), 400
    try:
        res = inspect_upstream_image(ref, platform=body.get("platform"), need_tags=bool(body.get("need_tags")),
                                     fresh=body.get("fresh") is True)
        return jsonify(res)
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 400
    except Exception as exc:
        return jsonify(ok=False, message=f"上游镜像查询失败: {exc}"), 502


@app.get("/relay/v1/fetch")
def relay_v1_fetch():
    target = str(request.args.get("url") or "").strip()
    parsed = urlsplit(target)
    host = (parsed.hostname or "").lower()
    req_scope = "inspect" if host in ("hub.docker.com", "ghcr.io") else "store"
    lic, err = _authenticate_license(required_scope=req_scope, consume_inspect=True)
    if err:
        return err
    if parsed.scheme != "https" or host not in ALLOWED_FETCH_HOSTS:
        return jsonify(ok=False, message="目标域名不在云加速允许列表中"), 403
    now = time.time()
    with _cache_lock:
        hit = _fetch_cache.get(target)
        if hit and hit[0] > now:
            _stats["fetch_hits"] += 1
            return Response(hit[1], status=200, content_type=hit[2], headers={"X-Relay-Cache": "HIT"})
        _stats["fetch_misses"] += 1
    try:
        r = requests.get(target, timeout=20, headers={"User-Agent": "LyDeck-Cloud-Relay/1.0"})
        if not 200 <= r.status_code < 300:
            return Response(r.content[:4096], status=r.status_code, content_type=r.headers.get("Content-Type", "text/plain"))
        content = r.content[:8 * 1024 * 1024]
        ct = r.headers.get("Content-Type", "application/octet-stream")
        with _cache_lock:
            if len(_fetch_cache) > 256:
                _fetch_cache.clear()
            _fetch_cache[target] = (now + 300, content, ct)
        return Response(content, status=200, content_type=ct, headers={"X-Relay-Cache": "MISS"})
    except Exception as exc:
        return jsonify(ok=False, message=f"上游拉取失败: {type(exc).__name__}"), 502


# --- OCI / Docker Registry v2 Pull-Through Reverse Proxy ---

def _v2_auth_required():
    return Response(
        json.dumps({"errors": [{"code": "UNAUTHORIZED", "message": "LyDeck Cloud Relay license key required"}]}),
        status=401,
        content_type="application/json",
        headers={
            "Docker-Distribution-Api-Version": "registry/2.0",
            "WWW-Authenticate": 'Basic realm="LyDeck Cloud Relay"',
        },
    )


@app.route("/v2/", methods=["GET", "HEAD"])
def v2_ping():
    lic, err = _authenticate_license(required_scope="pull", check_pull=True)
    if err:
        return _v2_auth_required()
    return Response("{}", status=200, content_type="application/json", headers={"Docker-Distribution-Api-Version": "registry/2.0"})


@app.route("/v2/<registry_key>/<path:tail>", methods=["GET", "HEAD"])
def v2_proxy(registry_key, tail):
    lic, err = _authenticate_license(required_scope="pull", check_pull=True)
    if err:
        return _v2_auth_required()
    upstream = upstream_for(registry_key.lower())
    if not upstream:
        return jsonify(errors=[{"code": "NAME_UNKNOWN", "message": f"Unsupported registry: {registry_key}"}]), 404
    m = re.match(r"^(.+?)/(manifests|blobs)/([^/]+)$", tail)
    if not m:
        return jsonify(errors=[{"code": "UNSUPPORTED", "message": "Only manifest and blob pull operations are supported"}]), 404
    repo, kind, ref = m.group(1), m.group(2), m.group(3)
    if upstream == "registry-1.docker.io" and "/" not in repo:
        repo = f"library/{repo}"
    accept = None
    if kind == "manifests":
        accept = request.headers.get("Accept", "").strip()
        # GHCR rejects wildcard requests for multi-platform OCI indexes.
        if not accept or accept == "*/*":
            accept = MANIFEST_ACCEPT
    try:
        # Retry only before any bytes have been sent to Docker.
        for attempt in range(2):
            try:
                up_resp = _registry_request(upstream, f"/v2/{repo}/{kind}/{ref}", method=request.method,
                                            accept=accept, stream=True, timeout=60)
            except requests.exceptions.SSLError:
                raise
            except (requests.Timeout, requests.ConnectionError):
                if attempt:
                    raise
            else:
                if attempt or up_resp.status_code not in (502, 503, 504):
                    break
                up_resp.close()
            time.sleep(1)
    except ValueError:
        return jsonify(errors=[{"code":"NAME_INVALID", "message":"Invalid registry path"}]), 400
    except (requests.RequestException, RuntimeError):
        return jsonify(errors=[{"code":"UNKNOWN", "message":"Upstream registry connection failed"}]), 502
    resp_headers = {"Docker-Distribution-Api-Version": "registry/2.0", "X-Accel-Buffering": "no"}
    for h in ("Content-Type", "Content-Length", "Docker-Content-Digest", "Etag"):
        if up_resp.headers.get(h):
            resp_headers[h] = up_resp.headers[h]

    if request.method == "HEAD" or up_resp.status_code >= 400:
        body = b"" if request.method == "HEAD" else up_resp.content[:16384]
        up_resp.close()
        response = Response(body, status=up_resp.status_code, headers=resp_headers)
        if request.method == "HEAD" and up_resp.headers.get("Content-Length", "").isdigit():
            response.headers["Content-Length"] = up_resp.headers["Content-Length"]
        return response

    lic_id = lic["id"]

    def _stream():
        sent = 0
        try:
            for chunk in up_resp.iter_content(chunk_size=262144):
                if chunk:
                    sent += len(chunk)
                    yield chunk
        finally:
            up_resp.close()
            _add_pull_bytes(lic_id, sent)

    return Response(stream_with_context(_stream()), status=up_resp.status_code, headers=resp_headers)


# --- Built-in Membership Admin Console (/admin) ---

def _require_admin():
    if not ADMIN_SECRET:
        return False
    if session.get("relay_admin") is True:
        return True
    hdr = (request.headers.get("X-Admin-Secret") or "").strip()
    if hdr and hmac.compare_digest(hdr, ADMIN_SECRET):
        return True
    return False


_ADMIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LyDeck Cloud Relay · 会员加速网关后台</title>
<style>
body{margin:0;font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;color:#0f172a}
.wrap{max-width:1040px;margin:0 auto;padding:28px 20px;display:grid;gap:18px}
.card{background:#fff;border:1px solid #e2e8f0;border-radius:14px;padding:18px 20px;box-shadow:0 2px 8px rgba(15,23,42,.04)}
.head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
h1,h2{margin:0} h1{font-size:22px} h2{font-size:16px;margin-bottom:12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.kpi{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:14px 16px}
.kpi small{color:#64748b;font-size:12px;display:block} .kpi strong{font-size:22px;display:block;margin-top:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}
label{display:grid;gap:5px;font-size:12.5px;color:#475569}
input,select{padding:8px 10px;border-radius:8px;border:1px solid #cbd5e1;font-size:13.5px}
button{padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#fff;cursor:pointer;font-weight:600;font-size:13px}
button.primary{background:#0f766e;border-color:#0f766e;color:#fff}
button.danger{color:#dc2626;border-color:#fecaca}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 8px;border-bottom:1px solid #e2e8f0;text-align:left}
.pill{padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:600}
.ok{background:#ecfdf5;color:#047857} .off{background:#fef2f2;color:#b91c1c}
.keybox{padding:12px 14px;border-radius:10px;background:#ecfdf5;border:1px solid #a7f3d0;color:#065f46;font-family:monospace;font-size:14px;word-break:break-all}
</style></head><body><div class="wrap">
{% if not authed %}
  <div class="card" style="max-width:420px;margin:80px auto;width:100%">
    <h1>LyDeck 云加速会员网关</h1>
    <p style="color:#64748b;font-size:13px">请输入环境变量 <code>RELAY_ADMIN_SECRET</code> 登录管理后台。</p>
    {% if err %}<p style="color:#dc2626;font-size:13px">{{err}}</p>{% endif %}
    <form method="post" action="/admin/login" style="display:grid;gap:12px">
      <label>管理员密钥<input type="password" name="secret" required autofocus></label>
      <button class="primary">登录后台</button>
    </form>
  </div>
{% else %}
  <div class="head">
    <div><h1>🚀 LyDeck 云加速会员网关</h1><small style="color:#64748b">版本 v{{ver}} · 支持镜像检测缓存、GitHub/商店加速与单域名 OCI Registry v2 拉取代理</small></div>
    <form method="post" action="/admin/logout"><button>退出登录</button></form>
  </div>
  <div class="kpis">
    <div class="kpi"><small>有效会员数</small><strong>{{active_cnt}} / {{rows|length}}</strong></div>
    <div class="kpi"><small>今日云端检测</small><strong>{{today_inspects}} 次</strong></div>
    <div class="kpi"><small>今日加速拉取流量</small><strong>{{today_pull_mb}} MB</strong></div>
    <div class="kpi"><small>检测缓存命中率</small><strong>{{hit_rate}}</strong></div>
  </div>
  {% if new_key %}<div class="keybox">✅ 新会员授权 Key 已签发（仅展示一次，请立即复制）：<br><strong>{{new_key}}</strong></div>{% endif %}
  <div class="card">
    <h2>镜像仓库白名单</h2>
    <p>已内置 registry.kspeeder.com。其他公开 HTTPS 仓库每行一个域名，所有获授权会员均可使用。仅添加受信任的域名，不支持跨站跳转或私有认证。</p>
    <form method="post" action="/admin/registries">
      <input type="hidden" name="csrf" value="{{registry_csrf}}">
      <textarea name="hosts" rows="3" style="width:100%" placeholder="registry.example.com">{{extra_hosts}}</textarea>
      <button>保存仓库白名单</button>
    </form>
  </div>
  {% if admin_msg %}<div class="keybox" style="background:#f0fdfa;border-color:#99f6e4;color:#115e59">{{admin_msg}}</div>{% endif %}
  <div class="card">
    <h2>签发新会员授权 Key</h2>
    <form method="post" action="/admin/create" style="display:grid;gap:12px">
      <div class="grid">
        <label>套餐等级
          <select name="plan" id="plan-sel" onchange="applyPlanPreset(this.value)">
            <option value="free">免费版（每日3次）</option>
            <option value="trial">体验卡（1天）</option>
            <option value="monthly" selected>月度会员（1个月）</option>
            <option value="yearly">年度会员（1年）</option>
            <option value="lifetime">永久会员（终身）</option>
          </select>
        </label>
        <label>有效天数（0=永久）<input type="number" id="in-days" name="days" value="30" min="0" max="3650"></label>
        <label>每日检测上限（0=不限）<input type="number" id="in-insp" name="daily_inspect_limit" value="300" min="0"></label>
        <label>每日拉取流量 MB（0=不限）<input type="number" id="in-pull" name="daily_pull_mb_limit" value="3072" min="0"></label>
        <label>备注 / 用户名<input name="label" placeholder="例如 极空间主NAS / 好友A"></label>
      </div>
      <div><button class="primary">＋ 立即签发授权 Key</button></div>
    </form>
  </div>
  <div class="card">
    <h2>⚡ 爱发电自动验单发卡 &amp; 免费额度配置</h2>
    <form method="post" action="/admin/afdian-settings" style="display:grid;gap:12px">
      <div class="grid">
        <label>爱发电 User ID<input name="afdian_user_id" value="{{afd.user_id}}" placeholder="爱发电开发者后台 user_id"></label>
        <label>爱发电 API Token<input type="password" name="afdian_token" placeholder="{{'已配置（留空保持不变）' if afd.token else '爱发电开发者后台 API Token'}}"></label>
        <label>赞助主页链接（展示在客户端）<input name="afdian_sponsor_url" value="{{afd.sponsor_url}}" placeholder="https://afdian.com/a/你的主页"></label>
        <label>Webhook 校验密钥（可选）<input name="afdian_webhook_secret" value="{{afd.webhook_secret}}" placeholder="留空则不校验 ?secret="></label>
        <label>免费版每日可用次数<input type="number" name="free_daily_limit" value="{{afd.free_daily_limit}}" min="1" max="100"></label>
        <label>免费版每日拉取 MB<input type="number" name="free_pull_mb_limit" value="{{afd.free_pull_mb_limit}}" min="0" max="10240"></label>
      </div>
      <div class="grid">
        <label>爱发电方案 ID 映射 JSON（可选）<input name="afdian_plan_map" value="{{afd_plan_map_json}}" placeholder='{"plan_id_1":"trial","plan_id_2":"monthly","plan_id_3":"yearly","plan_id_4":"lifetime"}'></label>
        <label>金额阶梯兜底 JSON（元→档位）<input name="afdian_price_tiers" value="{{afd_price_tiers_json}}"></label>
      </div>
      <div style="font-size:12px;color:#64748b">爱发电 Webhook 回调地址：<code>{{webhook_url}}</code>（即使不配 Webhook，用户也可直接在 LyDeck 输入订单号实时核验发授权）</div>
      <div><button class="primary">保存爱发电与免费额度配置</button></div>
    </form>
  </div>
  <div class="card">
    <h2>会员授权列表</h2>
    <table><thead><tr><th>ID</th><th>Key 掩码</th><th>套餐 / 备注</th><th>状态</th><th>到期时间</th><th>今日用量</th><th>操作</th></tr></thead><tbody>
    {% for r in rows %}
      <tr>
        <td>#{{r.id}}</td>
        <td><code>{{r.key_mask}}</code></td>
        <td><strong>{{plans.get(r.plan, r.plan)}}</strong>{% if r.label %}<br><small style="color:#64748b">{{r.label}}</small>{% endif %}</td>
        <td><span class="pill {{'ok' if r.status=='active' else 'off'}}">{{'正常' if r.status=='active' else '已停用'}}</span></td>
        <td>{{r.expires_str}}</td>
        <td>检测 {{r.inspect_today}}/{{r.daily_inspect_limit or '∞'}}<br>拉取 {{r.pull_mb}} MB / {{r.daily_pull_mb_limit or '∞'}} MB</td>
        <td style="display:flex;gap:6px;flex-wrap:wrap">
          <form method="post" action="/admin/renew/{{r.id}}"><input type="hidden" name="days" value="1"><button>+1天</button></form>
          <form method="post" action="/admin/renew/{{r.id}}"><input type="hidden" name="days" value="30"><button>+30天</button></form>
          <form method="post" action="/admin/renew/{{r.id}}"><input type="hidden" name="days" value="365"><button>+1年</button></form>
          <form method="post" action="/admin/toggle/{{r.id}}"><button>{{'停用' if r.status=='active' else '启用'}}</button></form>
          <form method="post" action="/admin/delete/{{r.id}}" onsubmit="return confirm('确认删除该授权 Key？')"><button class="danger">删除</button></form>
        </td>
      </tr>
    {% else %}
      <tr><td colspan="7" style="text-align:center;color:#64748b">暂未签发任何授权 Key</td></tr>
    {% endfor %}
    </tbody></table>
  </div>
  <div class="card">
    <h2>爱发电订单核销记录（最近 50 笔）</h2>
    <table><thead><tr><th>订单号</th><th>方案 / 金额</th><th>匹配档位</th><th>状态</th><th>签发 Key</th><th>更新时间</th></tr></thead><tbody>
    {% for o in orders %}
      <tr>
        <td><code>{{o.out_trade_no}}</code></td>
        <td>{{o.plan_title or '赞助'}} · ¥{{'%.2f'|format(o.total_amount)}}</td>
        <td>{{plans.get(o.tier, o.tier)}} ({{'永久' if o.days==0 else (o.days|string + '天')}})</td>
        <td><span class="pill {{'ok' if o.status=='redeemed' else 'off'}}">{{'已自动发码' if o.status=='redeemed' else '待核销'}}</span></td>
        <td><code>{{o.license_mask or '—'}}</code></td>
        <td>{{o.updated_str}}</td>
      </tr>
    {% else %}
      <tr><td colspan="6" style="text-align:center;color:#64748b">暂无爱发电订单记录</td></tr>
    {% endfor %}
    </tbody></table>
  </div>
  <script>
  const PRESETS = {{presets_json|safe}};
  function applyPlanPreset(code){
    const p = PRESETS[code];
    if(!p) return;
    document.getElementById('in-days').value = p.days;
    document.getElementById('in-insp').value = p.daily_inspect_limit;
    document.getElementById('in-pull').value = p.daily_pull_mb_limit;
  }
  </script>
{% endif %}
</div></body></html>"""


@app.get("/admin")
def admin_home():
    if not _require_admin():
        return render_template_string(_ADMIN_HTML, authed=False, err="")
    today = _today_str()
    with _db() as conn:
        raw = [dict(r) for r in conn.execute("SELECT * FROM licenses ORDER BY id DESC").fetchall()]
        orders = [dict(r) for r in conn.execute("SELECT * FROM afdian_orders ORDER BY updated_at DESC LIMIT 50").fetchall()]
    for r in raw:
        if r["usage_day"] != today:
            r["inspect_today"] = 0
            r["pull_bytes_today"] = 0
        r["pull_mb"] = round(r["pull_bytes_today"] / (1024 * 1024), 1)
        r["expires_str"] = datetime.fromtimestamp(r["expires_at"], timezone.utc).strftime("%Y-%m-%d") if r["expires_at"] else "永久"
    for o in orders:
        o["updated_str"] = datetime.fromtimestamp(o["updated_at"], timezone.utc).strftime("%Y-%m-%d %H:%M") if o["updated_at"] else "—"
    active_cnt = sum(1 for r in raw if r["status"] == "active")
    today_inspects = sum(r["inspect_today"] for r in raw)
    today_pull_mb = round(sum(r["pull_bytes_today"] for r in raw) / (1024 * 1024), 1)
    total_q = _stats["inspect_hits"] + _stats["inspect_misses"]
    hit_rate = f"{int(_stats['inspect_hits'] * 100 / total_q)}%" if total_q else "—"
    new_key = session.pop("last_created_key", "")
    admin_msg = session.pop("last_admin_msg", "")
    afd = _afdian_config()
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()
    base_url = f"{proto}://{host}" if host else request.url_root.rstrip("/")
    webhook_url = f"{base_url}/afdian/webhook" + (f"?secret={afd['webhook_secret']}" if afd["webhook_secret"] else "")
    return render_template_string(
        _ADMIN_HTML, authed=True, ver=RELAY_VERSION, rows=raw, orders=orders, plans=PLAN_LABELS,
        active_cnt=active_cnt, today_inspects=today_inspects, today_pull_mb=today_pull_mb,
        registry_csrf=session.setdefault("registry_csrf", secrets.token_hex(24)), extra_hosts="\n".join(custom_hosts()),
        hit_rate=hit_rate, new_key=new_key, admin_msg=admin_msg, afd=afd,
        afd_plan_map_json=json.dumps(afd["plan_map"], ensure_ascii=False),
        afd_price_tiers_json=json.dumps(afd["price_tiers"], ensure_ascii=False),
        presets_json=json.dumps(PLAN_PRESETS, ensure_ascii=False),
        webhook_url=webhook_url,
    )


@app.post("/admin/afdian-settings")
def admin_afdian_settings():
    if not _require_admin():
        return redirect("/admin")
    _set_setting("afdian_user_id", request.form.get("afdian_user_id", ""))
    tok = (request.form.get("afdian_token") or "").strip()
    if tok:
        _set_setting("afdian_token", tok)
    _set_setting("afdian_sponsor_url", request.form.get("afdian_sponsor_url", ""))
    _set_setting("afdian_webhook_secret", request.form.get("afdian_webhook_secret", ""))
    _set_setting("free_daily_limit", request.form.get("free_daily_limit", "3"))
    _set_setting("free_pull_mb_limit", request.form.get("free_pull_mb_limit", "200"))
    pm_raw = (request.form.get("afdian_plan_map") or "").strip()
    if pm_raw:
        try:
            json.loads(pm_raw)
            _set_setting("afdian_plan_map", pm_raw)
        except Exception:
            pass
    pt_raw = (request.form.get("afdian_price_tiers") or "").strip()
    if pt_raw:
        try:
            json.loads(pt_raw)
            _set_setting("afdian_price_tiers", pt_raw)
        except Exception:
            pass
    session["last_admin_msg"] = "✅ 爱发电自动发卡与免费额度配置已保存并立即生效"
    return redirect("/admin")


@app.post("/admin/login")
def admin_login():
    sec = (request.form.get("secret") or "").strip()
    if ADMIN_SECRET and hmac.compare_digest(sec, ADMIN_SECRET):
        session["relay_admin"] = True
        return redirect("/admin")
    return render_template_string(_ADMIN_HTML, authed=False, err="管理员密钥错误或服务端未设置 RELAY_ADMIN_SECRET"), 403


@app.post("/admin/logout")
def admin_logout():
    session.clear()
    return redirect("/admin")


@app.post("/admin/create")
def admin_create():
    if not _require_admin():
        return redirect("/admin")
    res = create_license(
        plan=request.form.get("plan", "pro"),
        days=int(request.form.get("days") or 30),
        label=request.form.get("label", ""),
        daily_inspect_limit=int(request.form.get("daily_inspect_limit") or 300),
        daily_pull_mb_limit=int(request.form.get("daily_pull_mb_limit") or 3072),
    )
    session["last_created_key"] = res["license_key"]
    return redirect("/admin")


@app.post("/admin/toggle/<int:lid>")
def admin_toggle(lid):
    if not _require_admin():
        return redirect("/admin")
    with _db() as conn:
        row = conn.execute("SELECT status FROM licenses WHERE id=?", (lid,)).fetchone()
        if row:
            nxt = "disabled" if row["status"] == "active" else "active"
            conn.execute("UPDATE licenses SET status=? WHERE id=?", (nxt, lid))
    return redirect("/admin")


@app.post("/admin/renew/<int:lid>")
def admin_renew(lid):
    if not _require_admin():
        return redirect("/admin")
    try:
        add_days = max(1, min(3650, int(request.form.get("days") or 30)))
    except ValueError:
        add_days = 30
    now = int(time.time())
    with _db() as conn:
        row = conn.execute("SELECT expires_at FROM licenses WHERE id=?", (lid,)).fetchone()
        if row:
            base = max(now, int(row["expires_at"] or 0))
            conn.execute("UPDATE licenses SET expires_at=?, status='active' WHERE id=?", (base + add_days * 86400, lid))
    return redirect("/admin")


@app.post("/admin/delete/<int:lid>")
def admin_delete(lid):
    if not _require_admin():
        return redirect("/admin")
    with _db() as conn:
        conn.execute("DELETE FROM licenses WHERE id=?", (lid,))
    return redirect("/admin")


@app.post("/admin/api/licenses")
def admin_api_create():
    if not _require_admin():
        return jsonify(ok=False, message="unauthorized"), 401
    body = request.get_json(silent=True) or {}
    res = create_license(
        plan=body.get("plan", "pro"),
        days=int(body.get("days", 30)),
        label=body.get("label", ""),
        daily_inspect_limit=int(body.get("daily_inspect_limit", 300)),
        daily_pull_mb_limit=int(body.get("daily_pull_mb_limit", 3072)),
        scopes=body.get("scopes", "inspect,store,pull"),
        custom_key=body.get("custom_key", ""),
    )
    return jsonify(ok=True, **res)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("RELAY_PORT", "18095")))
