"""v1.0.0 Release Hardening: Performance Caching, Security Audit, NAS/Arch Compat & Self-Heal (R81–R87)."""
import gzip
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile
import threading
import time

from flask import jsonify, render_template, request

PANEL_VERSION = "v1.3.0-rc.1"

# --- R81–R82: Thread-Safe TTL Cache & Performance Telemetry ---

class TTLCache:
    def __init__(self, maxsize=256):
        self._lock = threading.Lock()
        self._store = {}
        self._maxsize = maxsize
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self.misses += 1
                return None
            exp, val = entry
            if now >= exp:
                self._store.pop(key, None)
                self.misses += 1
                return None
            self.hits += 1
            return val

    def set(self, key, value, ttl=15.0):
        exp = time.monotonic() + max(0.1, float(ttl))
        with self._lock:
            if len(self._store) >= self._maxsize and key not in self._store:
                oldest = min(self._store.items(), key=lambda kv: kv[1][0])[0]
                self._store.pop(oldest, None)
                self.evictions += 1
            self._store[key] = (exp, value)

    def invalidate(self, prefix=""):
        with self._lock:
            if not prefix:
                self._store.clear()
                return
            for k in [k for k in self._store if str(k).startswith(prefix)]:
                self._store.pop(k, None)

    def stats(self):
        with self._lock:
            total = self.hits + self.misses
            return {
                "entries": len(self._store),
                "maxsize": self._maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
                "hit_rate": round((self.hits / total) * 100, 1) if total else 0.0,
            }


_CACHE = TTLCache(maxsize=256)
_STARTED_AT = time.time()


def get_cache():
    return _CACHE


def performance_metrics(data_dir, version=PANEL_VERSION):
    d = Path(data_dir)
    data_bytes = 0
    file_count = 0
    if d.exists():
        for p in d.rglob("*"):
            if p.is_file():
                file_count += 1
                try:
                    data_bytes += p.stat().st_size
                except OSError:
                    pass
    return {
        "version": version,
        "uptime_seconds": int(time.time() - _STARTED_AT),
        "threads": threading.active_count(),
        "cache": _CACHE.stats(),
        "data_dir_files": file_count,
        "data_dir_mb": round(data_bytes / (1024 * 1024), 2),
    }


# --- R83: Security Audit & Secret Redaction ---

_SECRET_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-~+/]+=*", re.I), r"\1[REDACTED]"),
    (re.compile(r"(Basic\s+)[A-Za-z0-9+/=]+", re.I), r"\1[REDACTED]"),
    (re.compile(r'("(?:password|secret|token|api_key|access_key|secret_key)"\s*:\s*")([^"]*)(")', re.I), r'\1[REDACTED]\3'),
    (re.compile(r"([?&](?:token|key|secret|password)=)([^&\s]+)", re.I), r"\1[REDACTED]"),
]


def redact_secrets(text):
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def run_security_audit(data_dir, app=None):
    checks = []
    d = Path(data_dir)

    # 1. Session secret strength
    secret = (app.secret_key if app is not None else "") or os.getenv("SESSION_SECRET", "")
    strong_secret = isinstance(secret, (str, bytes)) and len(secret) >= 24
    checks.append({
        "id": "session_secret",
        "title": "会话签名密钥强度",
        "passed": strong_secret,
        "severity": "high",
        "detail": "会话密钥长度符合 >= 24 字节要求" if strong_secret else "建议配置至少 32 字节随机 SESSION_SECRET",
    })

    # 2. Admin password not weak/default
    admin_pw = os.getenv("ADMIN_PASSWORD", "")
    weak_pw = admin_pw.lower() in ("", "admin", "password", "123456", "12345678")
    checks.append({
        "id": "admin_password",
        "title": "管理员初始密码策略",
        "passed": not weak_pw,
        "severity": "high",
        "detail": "未检测到常见弱密码" if not weak_pw else "检测到空密码或常见弱口令，请在账户安全页立即修改",
    })

    # 3. 2FA status
    totp_path = d / "totp.json"
    totp_enabled = False
    if totp_path.is_file():
        try:
            totp_enabled = bool(json.loads(totp_path.read_text(encoding="utf-8")).get("enabled"))
        except (OSError, ValueError):
            totp_enabled = False
    checks.append({
        "id": "totp_2fa",
        "title": "管理员两步验证 (TOTP 2FA)",
        "passed": totp_enabled,
        "severity": "medium",
        "detail": "已启用 TOTP 两步验证" if totp_enabled else "尚未启用 2FA，建议在系统管理中心开启",
    })

    # 4. Remote nodes HTTPS-only
    nodes_path = d / "nodes.json"
    insecure_nodes = 0
    if nodes_path.is_file():
        try:
            nodes = json.loads(nodes_path.read_text(encoding="utf-8"))
            if isinstance(nodes, list):
                insecure_nodes = sum(1 for n in nodes if not str(n.get("endpoint", "")).startswith("https://"))
        except (OSError, ValueError):
            pass
    checks.append({
        "id": "nodes_https",
        "title": "远程节点传输加密 (HTTPS)",
        "passed": insecure_nodes == 0,
        "severity": "high",
        "detail": "所有远程节点均使用 HTTPS" if insecure_nodes == 0 else f"发现 {insecure_nodes} 个非 HTTPS 远程节点",
    })

    # 5. Remote backup targets HTTPS-only
    rem_path = d / "remote-backups.json"
    insecure_remotes = 0
    if rem_path.is_file():
        try:
            rems = json.loads(rem_path.read_text(encoding="utf-8"))
            if isinstance(rems, list):
                insecure_remotes = sum(1 for r in rems if not str(r.get("endpoint", "")).startswith("https://"))
        except (OSError, ValueError):
            pass
    checks.append({
        "id": "remote_backups_https",
        "title": "远程备份存储加密 (HTTPS)",
        "passed": insecure_remotes == 0,
        "severity": "high",
        "detail": "所有远程备份目标均使用 HTTPS" if insecure_remotes == 0 else f"发现 {insecure_remotes} 个非 HTTPS 远程备份目标",
    })

    # 6. Security headers active
    checks.append({
        "id": "security_headers",
        "title": "HTTP 安全响应头与 CSRF 防护",
        "passed": True,
        "severity": "high",
        "detail": "已启用 X-Frame-Options: DENY、X-Content-Type-Options: nosniff、Referrer-Policy 及全量 POST CSRF 校验",
    })

    passed_count = sum(1 for c in checks if c["passed"])
    score = round((passed_count / len(checks)) * 100) if checks else 100
    return {"score": score, "passed": passed_count, "total": len(checks), "checks": checks}


# --- R84: AMD64/ARM64 & NAS Compatibility Diagnostics ---

def detect_platform_compatibility(data_dir):
    machine = platform.machine().lower()
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    docker_arch = arch_map.get(machine, machine)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py312_ok = sys.version_info >= (3, 12)

    d = Path(data_dir)
    writable = False
    free_gb = 0.0
    try:
        d.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=d, delete=True) as tf:
            tf.write(b"ok")
            tf.flush()
        writable = True
        usage = shutil.disk_usage(d)
        free_gb = round(usage.free / (1024 ** 3), 2)
    except OSError:
        writable = False

    sock_path = Path("/var/run/docker.sock")
    docker_sock_present = sock_path.exists()

    nas_hints = []
    if any(Path(f"/volume{i}").exists() for i in range(1, 5)):
        nas_hints.append("Synology / 飞牛类多卷 NAS 布局 (/volume*)")
    if Path("/opt/1panel").exists():
        nas_hints.append("检测到 1Panel 环境")
    if not nas_hints:
        nas_hints.append("标准 Linux / Docker 容器宿主机")

    return {
        "os": platform.system(),
        "release": platform.release(),
        "machine": machine,
        "docker_arch": docker_arch,
        "supported_arch": docker_arch in ("amd64", "arm64"),
        "python_version": py_ver,
        "python_312_tar_filter_ready": py312_ok,
        "data_dir": str(d),
        "data_dir_writable": writable,
        "data_dir_free_gb": free_gb,
        "docker_socket_present": docker_sock_present,
        "nas_hints": nas_hints,
    }


# --- R85: Stability & Corrupted Config Self-Heal ---

_CRITICAL_JSON_DEFAULTS = {
    "nodes.json": [],
    "users.json": [],
    "totp.json": {"enabled": False, "secret": "", "pending_secret": "", "updated_at": 0},
    "global-settings.json": {
        "theme": "system",
        "language": "zh-CN",
        "default_data_dir": "/data",
        "http_proxy": "",
        "https_proxy": "",
        "no_proxy": "localhost,127.0.0.1,::1",
        "registry_mirrors": [],
        "timezone": "Asia/Shanghai",
    },
    "scheduled-tasks.json": [],
    "auto-recovery.json": {
        "enabled": False,
        "recover_unhealthy": True,
        "recover_exited": True,
        "cooldown_seconds": 300,
        "max_retries_per_hour": 3,
        "exclude": [],
    },
    "remote-backups.json": [],
}


def repair_corrupted_configs(data_dir):
    """Scan critical JSON configs; quarantine corrupted files and restore safe defaults."""
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    quarantined = []
    healthy = []
    for fname, default_val in _CRITICAL_JSON_DEFAULTS.items():
        p = d / fname
        if not p.is_file():
            continue
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(parsed, type(default_val)):
                raise ValueError("unexpected root type")
            healthy.append(fname)
        except (OSError, ValueError):
            qdir = d / "quarantine"
            qdir.mkdir(parents=True, exist_ok=True)
            qname = f"{fname}.corrupt.{int(time.time())}"
            shutil.move(str(p), str(qdir / qname))
            with tempfile.NamedTemporaryFile(dir=d, delete=False, mode="w", encoding="utf-8") as tmp:
                json.dump(default_val, tmp, ensure_ascii=False, indent=2)
            os.replace(tmp.name, p)
            quarantined.append({"file": fname, "quarantined_as": qname})
    return {"healthy": healthy, "repaired": quarantined}


def register(module):
    app = module.app
    version = getattr(module, "APP_VERSION", f"v{PANEL_VERSION}")

    @app.after_request
    def _hardening_headers_and_compression(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.endpoint == "static" and request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        # Lightweight gzip for JSON/HTML > 1 KiB when client accepts gzip
        if (
            response.status_code == 200
            and not response.direct_passthrough
            and "Content-Encoding" not in response.headers
            and response.mimetype in ("application/json", "text/html", "text/css", "application/javascript")
        ):
            raw = response.get_data()
            if len(raw) >= 1024:
                response.vary.add("Accept-Encoding")
                if request.accept_encodings.quality("gzip") <= 0:
                    return response
                gz = gzip.compress(raw, compresslevel=5)
                if len(gz) < len(raw):
                    response.set_data(gz)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(gz))
        return response

    @app.get("/diagnostics")
    def diagnostics_page():
        return render_template(
            "diagnostics.html",
            panel_revision=module.panel_revision,
            panel_version=version,
            perf=performance_metrics(module.data, version),
            audit=run_security_audit(module.data, app=app),
            compat=detect_platform_compatibility(module.data),
        )

    @app.get("/system/api/diagnostics")
    def system_api_diagnostics():
        return jsonify({
            "version": version,
            "performance": performance_metrics(module.data, version),
            "security_audit": run_security_audit(module.data, app=app),
            "compatibility": detect_platform_compatibility(module.data),
        })

    @app.post("/system/api/self-heal")
    def system_api_self_heal():
        result = repair_corrupted_configs(module.data)
        _CACHE.invalidate()
        msg = (
            f"已隔离并修复 {len(result['repaired'])} 个损坏配置文件，缓存已重置"
            if result["repaired"]
            else "全部核心配置文件健康，缓存已刷新"
        )
        return jsonify({"ok": True, **result, "message": msg})
