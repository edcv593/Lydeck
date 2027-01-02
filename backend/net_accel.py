"""Unified outbound network acceleration, proxy, registry mirror, and LyDeck Cloud Relay client."""

from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

import requests

_lock = threading.RLock()
_data_dir = None
_cache_mtime = -1.0
_cache_settings = {}

VALID_RELAY_SCOPES = ("inspect", "store", "pull")
DEFAULT_RELAY_SCOPES = ["inspect", "store", "pull"]
_DOCKER_HUB_HOSTS = {"docker.io", "index.docker.io", "registry-1.docker.io", "hub.docker.com"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configure_data_dir(path):
    global _data_dir, _cache_mtime, _cache_settings
    with _lock:
        _data_dir = Path(path) if path else None
        _cache_mtime = -1.0
        _cache_settings = {}


def invalidate_cache():
    global _cache_mtime, _cache_settings
    with _lock:
        _cache_mtime = -1.0
        _cache_settings = {}


def current_settings(data_dir=None):
    global _cache_mtime, _cache_settings
    with _lock:
        base = Path(data_dir) if data_dir else _data_dir
        if base is None:
            return {}
        p = base / "global-settings.json"
        try:
            st = p.stat()
            if data_dir is None and st.st_mtime == _cache_mtime and _cache_settings:
                return dict(_cache_settings)
            raw = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
            if data_dir is None:
                _cache_mtime = st.st_mtime
                _cache_settings = raw
            return dict(raw)
        except (OSError, ValueError):
            if data_dir is None:
                _cache_mtime = -1.0
                _cache_settings = {}
            return {}


def mask_license_key(key):
    s = str(key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "••••"
    return f"{s[:4]}••••{s[-4:]}"


def proxy_map(data_dir=None):
    st = current_settings(data_dir)
    http_p = str(st.get("http_proxy") or os.getenv("HTTP_PROXY") or os.getenv("http_proxy") or "").strip()
    https_p = str(st.get("https_proxy") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or "").strip()
    out = {}
    if http_p:
        out["http"] = http_p
    if https_p:
        out["https"] = https_p
    elif http_p:
        out["https"] = http_p
    return out


def no_proxy_value(data_dir=None):
    st = current_settings(data_dir)
    return str(st.get("no_proxy") or os.getenv("NO_PROXY") or os.getenv("no_proxy") or "").strip()


def subprocess_proxy_env(env, data_dir=None):
    """Apply panel-configured proxy settings to docker CLI subprocess environment."""
    out = dict(env or {})
    st = current_settings(data_dir)
    http_p = str(st.get("http_proxy") or "").strip()
    https_p = str(st.get("https_proxy") or "").strip() or http_p
    no_p = str(st.get("no_proxy") or "").strip()
    if http_p:
        out["HTTP_PROXY"] = http_p
        out["http_proxy"] = http_p
    if https_p:
        out["HTTPS_PROXY"] = https_p
        out["https_proxy"] = https_p
    if no_p:
        out["NO_PROXY"] = no_p
        out["no_proxy"] = no_p
    return out


def urllib_opener(no_redirect=False, data_dir=None):
    handlers = []
    pm = proxy_map(data_dir)
    if pm:
        handlers.append(ProxyHandler(pm))
    if no_redirect:
        handlers.append(_NoRedirect())
    return build_opener(*handlers)


def relay_config(scope=None, data_dir=None):
    """Return (relay_url, relay_key) if Cloud Relay is enabled and covers the requested scope."""
    st = current_settings(data_dir)
    if not st.get("cloud_relay_enabled"):
        return None
    url = str(st.get("cloud_relay_url") or "").strip().rstrip("/")
    key = str(st.get("cloud_relay_key") or "").strip()
    if not url or not key:
        return None
    scopes = st.get("cloud_relay_scopes")
    if not isinstance(scopes, list) or not scopes:
        scopes = list(DEFAULT_RELAY_SCOPES)
    if scope and scope not in scopes:
        return None
    return url, key


def split_image_ref(reference):
    """Normalize an image reference into (registry_host, repository, tag)."""
    ref = str(reference or "").strip()
    if not ref or ref.startswith("sha256:"):
        return "", "", ""
    no_digest = ref.split("@", 1)[0]
    last_part = no_digest.rsplit("/", 1)[-1]
    if ":" in last_part:
        repo_part, tag = no_digest.rsplit(":", 1)
    else:
        repo_part, tag = no_digest, "latest"
    parts = repo_part.split("/")
    if len(parts) == 1:
        return "docker.io", f"library/{parts[0]}", tag
    first = parts[0].lower()
    if first in _DOCKER_HUB_HOSTS:
        rest = "/".join(parts[1:])
        if "/" not in rest:
            rest = f"library/{rest}"
        return "docker.io", rest, tag
    if "." in first or ":" in first or first == "localhost":
        return first, "/".join(parts[1:]), tag
    return "docker.io", repo_part, tag


def parse_mirror_entries(mirrors):
    """Parse registry_mirrors list supporting both 'https://mirror' and 'ghcr.io=https://mirror'."""
    out = []
    for raw in (mirrors or []):
        s = str(raw or "").strip()
        if not s:
            continue
        target_reg = "docker.io"
        url = s
        if "=" in s and not s.lower().startswith(("http://", "https://")):
            left, right = s.split("=", 1)
            target_reg = left.strip().lower() or "docker.io"
            url = right.strip()
        if target_reg in _DOCKER_HUB_HOSTS:
            target_reg = "docker.io"
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc:
            prefix = parsed.netloc + parsed.path.rstrip("/")
            out.append({"registry": target_reg, "url": parsed.geturl().rstrip("/"), "prefix": prefix})
    return out


_pull_log = threading.local()


def reset_trace():
    _pull_log.entries = []


def pull_error(error):
    text = str(error).lower()
    for words, label in [
        (("unauthorized", "denied", "401", "403"), "授权失败"),
        (("429", "too many requests"), "限流"),
        (("no such host", "name resolution"), "DNS 解析失败"),
        (("tls handshake timeout",), "TLS 握手超时"),
        (("x509", "certificate"), "TLS 证书校验失败"),
        (("tls", "ssl"), "TLS 连接失败"),
        (("502 bad gateway", "503 service", "504 gateway"), "上游暂时不可用"),
        (("eof", "reset by peer"), "连接中断 EOF/reset"),
        (("timeout", "timed out"), "连接超时"),
        (("manifest unknown", "404"), "未找到镜像"),
        (("retag",), "标签写入失败"),
    ]:
        if any(w in text for w in words):
            return label
    return "请求失败"


_relay_until = {}
_private_relay_repos = set()


def local_registry_basic_auth(host):
    """Resolve local Docker config credentials for a registry host as an HTTP Basic header."""
    reg = str(host or "").strip().lower()
    if not reg:
        return ""
    try:
        import docker.auth
        from base64 import b64encode
        cfg = docker.auth.load_config()
        candidates = [reg]
        if reg in _DOCKER_HUB_HOSTS:
            candidates.extend(["https://index.docker.io/v1/", "index.docker.io", "registry-1.docker.io", "docker.io"])
        for cand in candidates:
            cred = cfg.resolve_authconfig(cand) or {}
            user = cred.get("username")
            pwd = cred.get("password")
            if user is not None and pwd is not None and str(pwd):
                raw = f"{user}:{pwd}".encode("utf-8")
                return "Basic " + b64encode(raw).decode("ascii")
    except Exception:
        pass
    return ""


def _is_upstream_auth_message(msg):
    text = str(msg or "").lower()
    if "云加速会员" in text or "授权 key" in text:
        return False
    return any(w in text for w in (
        "upstream auth failed", "returned http 401", "returned http 403",
        "unauthorized", "denied", "forbidden",
    ))


def _remember_private_repo(reg, repo):
    if not reg or not repo:
        return
    with _lock:
        if len(_private_relay_repos) >= 256:
            _private_relay_repos.clear()
        _private_relay_repos.add((reg, repo))


def _relay_pull_session(base, tok, reg, repo, upstream_auth, timeout=15):
    """Request a short-lived, memory-only pull token from Cloud Relay over HTTPS."""
    if not base.startswith("https://") or not upstream_auth:
        return ""
    try:
        with _relay_session() as sess:
            resp = sess.post(
                f"{base}/relay/v1/pull-session",
                json={"registry": reg, "repository": repo},
                headers={
                    "Authorization": f"Bearer {tok}",
                    "X-Upstream-Authorization": upstream_auth,
                    "User-Agent": "LyDeck-Client/2.8",
                },
                timeout=timeout,
                allow_redirects=False,
            )
        if not 200 <= resp.status_code < 300:
            return ""
        data = resp.json() if resp.content else {}
        return str(data.get("pull_token") or "").strip()
    except Exception:
        return ""


def transient_pull(error):
    return pull_error(error) in {"TLS 握手超时", "连接中断 EOF/reset", "连接超时", "上游暂时不可用", "DNS 解析失败"}


def trace_pull(route, error=None, *, status=None):
    entries = getattr(_pull_log, "entries", [])
    entries.append(route + "·" + (status or (pull_error(error) if error is not None else "成功")))
    _pull_log.entries = entries[-10:]


def trace_text():
    return " → ".join(getattr(_pull_log, "entries", []))


def relay_supports(reg, rc):
    if not rc:
        return False
    if reg in ("docker.io", "registry-1.docker.io", "ghcr.io", "quay.io", "lscr.io",
               "registry.k8s.io", "gcr.io", "registry.kspeeder.com"):
        return True
    base, key = rc
    try:
        with _relay_session() as sess:
            resp = sess.get(base + "/relay/v1/registries", headers={"Authorization": "Bearer " + key},
                            timeout=5, allow_redirects=False)
            return resp.status_code == 200 and reg in resp.json().get("registries", [])
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return False


def test_registry(reference, data_dir):
    rc = relay_config(scope="pull", data_dir=data_dir)
    if not rc:
        return False, "请先保存并启用云中继和镜像拉取加速"
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?:/[a-z0-9][a-z0-9._-]*)*(?::[\w.-]+)?", reference):
        return False, "请输入镜像名，可带标签"
    host, repo, tag = split_image_ref(reference)
    if not relay_supports(host, rc):
        return False, "当前中继未确认支持此仓库，请检查白名单和授权"
    base, key = rc
    try:
        with _relay_session() as sess:
            with sess.get(f"{base}/v2/{host}/{repo}/manifests/{tag}", auth=("lydeck", key),
                          headers={"Accept":"application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"},
                          timeout=15, allow_redirects=False, stream=True) as res:
                if res.status_code != 200:
                    return False, f"云中继清单请求失败 · HTTP {res.status_code}"
                doc = json.loads(res.raw.read(2097152, decode_content=True))
                if not isinstance(doc, dict) or doc.get("schemaVersion") != 2 or not (doc.get("manifests") or doc.get("config")):
                    return False, "响应不是有效的镜像清单"
                return True, f"云中继 → {host} · 清单可读（未下载镜像层）"
    except (ValueError, requests.RequestException, OSError) as exc:
        return False, "云中继检测失败 · " + pull_error(exc)


def pull_candidates(reference, data_dir=None):
    """Return ordered list of accelerated pull targets [(pull_ref, auth_config_or_None, label), ...]."""
    reg, repo, tag = split_image_ref(reference)
    if not reg or not repo or "@" in reference:
        return []
    candidates = []
    # 1. LyDeck Cloud Relay OCI Registry v2 pull-through proxy (single domain, all public registries)
    rc = relay_config(scope="pull", data_dir=data_dir)
    if relay_supports(reg, rc):
        relay_url, relay_key = rc
        relay_host = urlsplit(relay_url).netloc
        if relay_host:
            pull_ref = f"{relay_host}/{reg}/{repo}:{tag}"
            candidates.append((pull_ref, {"username": "lydeck", "password": relay_key}, f"云加速网关 ({relay_host})"))

    # 2. User-configured Registry Mirrors
    st = current_settings(data_dir)
    for entry in parse_mirror_entries(st.get("registry_mirrors")):
        if entry["registry"] in (reg, "*"):
            if entry["registry"] == "*":
                pull_ref = f"{entry['prefix']}/{reg}/{repo}:{tag}"
            else:
                pull_ref = f"{entry['prefix']}/{repo}:{tag}"
            candidates.append((pull_ref, None, f"镜像加速 ({entry['prefix']})"))
    return candidates


def recovery_sources(reference):
    """Only use configured mirrors or the original public Docker Hub endpoint."""
    reg, repo, tag = split_image_ref(reference)
    if not reg or "@" in reference:
        return
    seen = {reference}
    sources = list(pull_candidates(reference))
    if reg == "docker.io":
        sources.append((f"registry-1.docker.io/{repo}:{tag}", None, "Docker Hub 源站"))
    for ref, auth, label in sources:
        if ref in seen or (auth and _relay_until.get(ref.split("/", 1)[0], 0) > time.monotonic()):
            continue
        seen.add(ref)
        yield ref, auth, ("云中继" if auth else "Docker Hub 源站" if label == "Docker Hub 源站" else "镜像加速源")


def pull_image_accelerated(engine, reference, stream=False, data_dir=None):
    """Streaming callers iterate events. Synchronous callers must complete the pull here."""
    events = _pull_events(engine, reference, stream, data_dir)
    if stream:
        return events
    try:
        next(events)
    except StopIteration as done:
        return done.value
    raise RuntimeError("Unexpected progress event in synchronous pull")


def _pull_events(engine, reference, stream, data_dir):
    reg, repo, tag = split_image_ref(reference)
    candidates = pull_candidates(reference, data_dir=data_dir)
    orig_repo = reference.rsplit(":", 1)[0] if ":" in reference.rsplit("/", 1)[-1] else reference
    orig_tag = tag or "latest"

    last_err = None
    pull_rc = relay_config(scope="pull", data_dir=data_dir)
    for pull_ref, auth_cfg, _label in candidates:
        route = "云中继" if auth_cfg else "镜像加速源"
        host = pull_ref.split("/", 1)[0]
        if auth_cfg and _relay_until.get(host, 0) > time.monotonic():
            trace_pull("云中继", status="短暂退避")
            continue
        tried_private = False
        cur_auth = dict(auth_cfg) if isinstance(auth_cfg, dict) else auth_cfg
        if cur_auth and pull_rc and (reg, repo) in _private_relay_repos:
            up_auth = local_registry_basic_auth(reg)
            ptok = _relay_pull_session(pull_rc[0], pull_rc[1], reg, repo, up_auth) if up_auth else ""
            if ptok:
                cur_auth = {"username": f"lydeck-priv:{ptok}", "password": pull_rc[1]}
                route = "云中继(私有鉴权)"
                tried_private = True
        max_attempts = 2 if cur_auth else 1
        attempt = 0
        while attempt < max_attempts:
            try:
                pull_repo, pull_tag = pull_ref.rsplit(":", 1)
                if stream:
                    for evt in engine.api.pull(pull_repo, tag=pull_tag, auth_config=cur_auth, stream=True, decode=True):
                        if isinstance(evt, dict) and evt.get("error"):
                            raise RuntimeError(str(evt["error"]))
                        yield evt
                else:
                    engine.images.pull(pull_repo, tag=pull_tag, auth_config=cur_auth)
                img = engine.images.get(pull_ref)
                if pull_ref == f"{orig_repo}:{orig_tag}":
                    trace_pull(route)
                    return img
                if not img.tag(orig_repo, tag=orig_tag) or engine.images.get(reference).id != img.id:
                    raise RuntimeError("image retag failed")
                try:
                    engine.images.remove(pull_ref, force=False, noprune=True)
                except Exception:
                    pass
                trace_pull(route)
                if not stream:
                    return img
                return
            except Exception as exc:
                trace_pull(route, exc)
                last_err = exc
                if cur_auth and not tried_private and pull_rc and pull_error(exc) == "授权失败":
                    up_auth = local_registry_basic_auth(reg)
                    ptok = _relay_pull_session(pull_rc[0], pull_rc[1], reg, repo, up_auth) if up_auth else ""
                    if ptok:
                        _remember_private_repo(reg, repo)
                        cur_auth = {"username": f"lydeck-priv:{ptok}", "password": pull_rc[1]}
                        route = "云中继(私有鉴权)"
                        tried_private = True
                        attempt = 0
                        continue
                if cur_auth and transient_pull(exc) and attempt + 1 == max_attempts:
                    _relay_until[host] = time.monotonic() + 45
                if transient_pull(exc) and attempt + 1 < max_attempts:
                    time.sleep(1.0)
                    attempt += 1
                    continue
                break

    # Fallback to direct pull
    if stream:
        try:
            for evt in engine.api.pull(orig_repo, tag=orig_tag, stream=True, decode=True):
                if isinstance(evt, dict) and evt.get("error"):
                    raise RuntimeError(str(evt["error"]))
                yield evt
            trace_pull("Docker 默认")
            return
        except Exception as direct_err:
            trace_pull("Docker 默认", direct_err)
            if last_err is not None:
                raise RuntimeError("云加速拉取中断 · " + trace_text()) from direct_err
            raise
    try:
        img = engine.images.pull(orig_repo, tag=orig_tag)
        trace_pull("Docker 默认")
        return img
    except Exception as err:
        trace_pull("Docker 默认", err)
        raise


def _relay_session():
    """Return a clean requests.Session that connects directly to Cloud Relay (ignores broken ALL_PROXY/SOCKS env)."""
    sess = requests.Session()
    sess.trust_env = False
    return sess


def _log_relay_event(data_dir, endpoint, status_code=0, message="", ok=None):
    base = Path(data_dir) if data_dir else _data_dir
    if base is None or not base.is_dir():
        return
    try:
        import runtime_logs
        runtime_logs.record_relay(base, endpoint, status_code=status_code, message=message, ok=ok)
    except Exception:
        pass


def relay_status(url=None, key=None, timeout=8, data_dir=None):
    """Verify Cloud Relay connectivity and membership license status."""
    st = current_settings(data_dir)
    base = str(url if url is not None else st.get("cloud_relay_url") or "").strip().rstrip("/")
    tok = str(key if key is not None else st.get("cloud_relay_key") or "").strip()
    if not base or not tok:
        return {"ok": False, "message": "未配置云加速网关地址或会员授权 Key"}
    t0 = time.monotonic()
    try:
        with _relay_session() as sess:
            resp = sess.get(
                f"{base}/relay/v1/status",
                headers={"Authorization": f"Bearer {tok}", "User-Agent": "LyDeck-Client/2.8"},
                timeout=timeout,
                allow_redirects=False,
            )
        ms = int((time.monotonic() - t0) * 1000)
        data = {}
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code == 200 and data.get("ok"):
            data["latency_ms"] = ms
            _log_relay_event(data_dir, "status", 200, f"连通正常 ({ms}ms)", ok=True)
            return data
        msg = data.get("message") or f"云加速网关返回 HTTP {resp.status_code}"
        _log_relay_event(data_dir, "status", resp.status_code, msg, ok=False)
        return {"ok": False, "status_code": resp.status_code, "latency_ms": ms, "message": msg}
    except requests.exceptions.Timeout:
        _log_relay_event(data_dir, "status", 0, "连接云加速网关超时", ok=False)
        return {"ok": False, "message": "连接云加速网关超时，请检查网关地址与网络"}
    except Exception as exc:
        detail = str(exc).strip()[:120]
        _log_relay_event(data_dir, "status", 0, f"连接失败：{type(exc).__name__}", ok=False)
        return {"ok": False, "message": f"无法连接云加速网关：{type(exc).__name__}" + (f" ({detail})" if detail else "")}


def get_instance_id(data_dir=None):
    """Return a stable per-instance device identifier persisted under DATA_DIR."""
    base = Path(data_dir) if data_dir else _data_dir
    if base is None:
        return "lydeck-" + secrets.token_hex(8)
    p = base / "instance-id"
    try:
        if p.exists():
            val = p.read_text(encoding="utf-8").strip()
            if len(val) >= 12:
                return val
    except OSError:
        pass
    val = "lyd-" + secrets.token_hex(12)
    try:
        base.mkdir(parents=True, exist_ok=True)
        p.write_text(val, encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass
    except OSError:
        pass
    return val


def relay_plans(url=None, timeout=8, data_dir=None):
    """Fetch available membership tiers, free quota, and Afdian sponsor link from Cloud Relay."""
    st = current_settings(data_dir)
    base = str(url if url is not None else st.get("cloud_relay_url") or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "message": "请先填写云加速网关地址"}
    try:
        with _relay_session() as sess:
            resp = sess.get(f"{base}/relay/v1/plans", headers={"User-Agent": "LyDeck-Client/2.9"}, timeout=timeout, allow_redirects=False)
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return data
        return {"ok": False, "message": data.get("message") or f"网关返回 HTTP {resp.status_code}"}
    except Exception as exc:
        return {"ok": False, "message": f"无法读取云加速套餐信息：{type(exc).__name__}"}


def relay_claim_free(url=None, timeout=10, data_dir=None):
    """Claim a free daily-quota Cloud Relay key for this LyDeck instance."""
    st = current_settings(data_dir)
    base = str(url if url is not None else st.get("cloud_relay_url") or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "message": "请先填写云加速网关地址"}
    device_id = get_instance_id(data_dir)
    try:
        with _relay_session() as sess:
            resp = sess.post(
                f"{base}/relay/v1/free-claim",
                json={"device_id": device_id},
                headers={"User-Agent": "LyDeck-Client/2.9"},
                timeout=timeout,
                allow_redirects=False,
            )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return data
        return {"ok": False, "status_code": resp.status_code, "message": data.get("message") or f"免费领取失败 (HTTP {resp.status_code})"}
    except Exception as exc:
        return {"ok": False, "message": f"连接云加速网关失败：{type(exc).__name__}"}


def relay_redeem_afdian(url=None, out_trade_no="", existing_key="", timeout=15, data_dir=None):
    """Verify an Afdian order number with Cloud Relay and automatically issue or upgrade a membership key."""
    st = current_settings(data_dir)
    base = str(url if url is not None else st.get("cloud_relay_url") or "").strip().rstrip("/")
    order_no = str(out_trade_no or "").strip()
    if not base:
        return {"ok": False, "message": "请先填写云加速网关地址"}
    if not order_no:
        return {"ok": False, "message": "请输入爱发电订单号"}
    device_id = get_instance_id(data_dir)
    cur_key = str(existing_key if existing_key is not None else st.get("cloud_relay_key") or "").strip()
    try:
        with _relay_session() as sess:
            resp = sess.post(
                f"{base}/relay/v1/afdian/redeem",
                json={"out_trade_no": order_no, "device_id": device_id, "existing_key": cur_key},
                headers={"User-Agent": "LyDeck-Client/2.9"},
                timeout=timeout,
                allow_redirects=False,
            )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return data
        return {"ok": False, "status_code": resp.status_code, "message": data.get("message") or f"爱发电验单失败 (HTTP {resp.status_code})"}
    except Exception as exc:
        return {"ok": False, "message": f"连接云加速网关验单失败：{type(exc).__name__}"}


def verify_github_token(token, timeout=10, data_dir=None):
    """Verify a GitHub Personal Access Token directly via GitHub API and return the resolved username & scopes."""
    tok = str(token or "").strip()
    if not tok or any(ch in tok for ch in "\r\n "):
        return {"ok": False, "message": "请输入有效的 GitHub Personal Access Token"}
    proxies = proxy_map(data_dir) or None
    try:
        resp = requests.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "LyDeck-GHCR/2.9",
            },
            proxies=proxies,
            timeout=timeout,
            allow_redirects=False,
        )
        if resp.status_code == 401:
            return {"ok": False, "auth_failed": True, "message": "GitHub Token 无效或已过期，请重新生成勾选 read:packages 权限的 PAT"}
        if resp.status_code != 200:
            return {"ok": False, "message": f"GitHub API 返回 HTTP {resp.status_code}"}
        info = resp.json() if resp.content else {}
        login = str(info.get("login") or "").strip()
        if not login:
            return {"ok": False, "message": "GitHub 未返回有效用户名"}
        scopes = [s.strip() for s in str(resp.headers.get("X-OAuth-Scopes") or "").split(",") if s.strip()]
        return {
            "ok": True,
            "login": login,
            "name": str(info.get("name") or "").strip(),
            "scopes": scopes,
            "has_read_packages": (not scopes) or ("read:packages" in scopes) or ("write:packages" in scopes),
        }
    except requests.exceptions.Timeout:
        return {"ok": False, "network_error": True, "message": "直连 GitHub API 超时（可补充填写 GitHub 用户名直接绑定 GHCR，或先配置本地代理）"}
    except Exception as exc:
        return {"ok": False, "network_error": True, "message": f"无法连接 GitHub API（{type(exc).__name__}），可填写 GitHub 用户名直接绑定 GHCR"}


_quota_until = {}
_inspect_routes = ContextVar("inspect_routes", default=None)


def trace_route(label):
    routes = _inspect_routes.get()
    if routes is not None and label not in routes:
        routes.append(label)


def tracked_check(fn):
    from functools import wraps

    @wraps(fn)
    def wrapped(*args, **kwargs):
        routes = []
        token = _inspect_routes.set(routes)
        try:
            result = fn(*args, **kwargs)
            result["inspect_routes"] = routes
            return result
        finally:
            _inspect_routes.reset(token)
    return wrapped


def _inspect_quota_blocked(rc, response=None):
    # The relay also forwards upstream 429s. Only its own quota response
    # should disable inspection. Allow an upgraded license to recover early.
    key = (rc[0], hashlib.sha256(rc[1].encode()).digest())
    now = time.time()
    if response is not None:
        try:
            data = response.json()
        except ValueError:
            return False
        if not (isinstance(data, dict) and data.get("ok") is False
                and (data.get("code") == "inspect_quota_exhausted"
                     or str(data.get("message")).startswith("今日云端检测配额已达上限"))):
            return False
        with _lock:
            if len(_quota_until) >= 64:
                _quota_until.pop(next(iter(_quota_until)))
            _quota_until[key] = min(now + 900, (now // 86400 + 1) * 86400)
    with _lock:
        blocked = _quota_until.get(key, 0) > now
    if blocked:
        trace_route("中继额度用完")
    return blocked


def relay_inspect(reference, platform=None, need_tags=False, timeout=15, data_dir=None, fresh=False):
    """Query image manifest digest and/or tag list through LyDeck Cloud Relay."""
    rc = relay_config(scope="inspect", data_dir=data_dir)
    if not rc or _inspect_quota_blocked(rc):
        return None
    base, tok = rc
    trace_route("云中继")
    reg, repo, _tag = split_image_ref(reference)
    plat_payload = {}
    if isinstance(platform, dict):
        for k in ("Os", "Architecture", "Variant", "os", "architecture", "variant"):
            if platform.get(k):
                plat_payload[k.lower()] = str(platform[k])
    body = {
        "reference": str(reference or "").strip(),
        "platform": plat_payload,
        "need_tags": bool(need_tags),
        "fresh": bool(fresh),
    }
    headers = {"Authorization": f"Bearer {tok}", "User-Agent": "LyDeck-Client/2.8"}
    used_private = False
    if base.startswith("https://") and (reg, repo) in _private_relay_repos:
        up_auth = local_registry_basic_auth(reg)
        if up_auth:
            headers["X-Upstream-Authorization"] = up_auth
            body["fresh"] = True
            used_private = True
            trace_route("私有鉴权")

    with _relay_session() as sess:
        resp = sess.post(
            f"{base}/relay/v1/inspect",
            json=body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if not used_private and not (200 <= resp.status_code < 300) and resp.status_code not in (401, 403, 429):
            err_data = {}
            try:
                err_data = resp.json()
            except Exception:
                pass
            if base.startswith("https://") and _is_upstream_auth_message(err_data.get("message")):
                up_auth = local_registry_basic_auth(reg)
                if up_auth:
                    trace_route("私有鉴权")
                    retry_headers = {**headers, "X-Upstream-Authorization": up_auth}
                    retry_body = {**body, "fresh": True}
                    resp = sess.post(
                        f"{base}/relay/v1/inspect",
                        json=retry_body,
                        headers=retry_headers,
                        timeout=timeout,
                        allow_redirects=False,
                    )
                    if 200 <= resp.status_code < 300:
                        _remember_private_repo(reg, repo)
    if resp.status_code == 401:
        _log_relay_event(data_dir, "inspect", 401, "云加速会员授权 Key 无效或已失效", ok=False)
        raise RuntimeError("云加速会员授权 Key 无效或已失效")
    if resp.status_code == 403:
        data = resp.json() if resp.content else {}
        msg = data.get("message") or "云加速会员已到期或被禁用"
        _log_relay_event(data_dir, "inspect", 403, msg, ok=False)
        raise RuntimeError(msg)
    if resp.status_code == 429:
        if _inspect_quota_blocked(rc, resp):
            _log_relay_event(data_dir, "inspect", 429, "今日云端检测配额已达上限", ok=False)
            return None
        data = resp.json() if resp.content else {}
        msg = data.get("message") or "今日云加速检测配额已用完"
        _log_relay_event(data_dir, "inspect", 429, msg, ok=False)
        raise RuntimeError(msg)
    if not 200 <= resp.status_code < 300:
        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        msg = data.get("message") or f"云加速检测失败 (HTTP {resp.status_code})"
        _log_relay_event(data_dir, "inspect", resp.status_code, msg, ok=False)
        raise RuntimeError(msg)
    return resp.json()


def relay_fetch_json(url, timeout=15, scope="inspect", data_dir=None):
    """Fetch JSON from an allowlisted HTTPS metadata endpoint (e.g. hub.docker.com) via Cloud Relay."""
    rc = relay_config(scope=scope, data_dir=data_dir)
    if not rc or (scope == "inspect" and _inspect_quota_blocked(rc)):
        return None
    base, tok = rc
    trace_route("云中继")
    relay_endpoint = f"{base}/relay/v1/fetch?{urlencode({'url': url})}"
    with _relay_session() as sess:
        resp = sess.get(
            relay_endpoint,
            headers={"Authorization": f"Bearer {tok}", "User-Agent": "LyDeck-Client/2.8"},
            timeout=timeout,
            allow_redirects=False,
        )
    if resp.status_code == 429:
        if scope == "inspect" and _inspect_quota_blocked(rc, resp):
            _log_relay_event(data_dir, "fetch", 429, "今日云端检测配额已达上限", ok=False)
            return None
        _log_relay_event(data_dir, "fetch", 429, "Docker Hub HTTP 429", ok=False)
        raise RuntimeError("Docker Hub HTTP 429")
    if resp.status_code == 404:
        _log_relay_event(data_dir, "fetch", 404, "Docker Hub HTTP 404", ok=False)
        raise RuntimeError("Docker Hub HTTP 404")
    if not 200 <= resp.status_code < 300:
        _log_relay_event(data_dir, "fetch", resp.status_code, f"云加速元数据请求失败 (HTTP {resp.status_code})", ok=False)
        return None
    return resp.json()


def fetch_url_bytes(url, timeout=15, max_bytes=2 * 1024 * 1024, headers=None, scope="store", data_dir=None):
    """Fetch HTTPS content via Cloud Relay (if enabled for scope) with automatic proxy/direct fallback."""
    req_headers = {"User-Agent": "LyDeck/2.8"}
    if headers:
        req_headers.update(headers)
    rc = relay_config(scope=scope, data_dir=data_dir)
    if rc:
        base, tok = rc
        relay_endpoint = f"{base}/relay/v1/fetch?{urlencode({'url': url})}"
        try:
            with _relay_session() as sess:
                resp = sess.get(
                    relay_endpoint,
                    headers={"Authorization": f"Bearer {tok}", "User-Agent": "LyDeck-Client/2.8"},
                    timeout=timeout,
                    allow_redirects=False,
                )
            if 200 <= resp.status_code < 300:
                return resp.content[:max_bytes]
        except Exception:
            pass

    req = Request(url, headers=req_headers)
    with urllib_opener(no_redirect=False, data_dir=data_dir).open(req, timeout=timeout) as resp:
        return resp.read(max_bytes)


def probe_connectivity(data_dir=None):
    """Test reachability & latency to Docker Hub, GHCR, GitHub, and Cloud Relay."""
    targets = [
        ("dockerhub", "Docker Hub", "https://hub.docker.com/v2/"),
        ("ghcr", "GitHub Container Registry (GHCR)", "https://ghcr.io/v2/"),
        ("github", "GitHub API (商店 / 自更新)", "https://api.github.com/rate_limit"),
    ]
    proxies = proxy_map(data_dir) or None
    results = []
    for key, label, url in targets:
        t0 = time.monotonic()
        try:
            resp = requests.get(url, proxies=proxies, timeout=6, allow_redirects=True, headers={"User-Agent": "LyDeck-Probe/2.8"})
            ms = int((time.monotonic() - t0) * 1000)
            ok = resp.status_code in (200, 401, 403)
            results.append({"key": key, "label": label, "ok": ok, "status": resp.status_code, "latency_ms": ms, "mode": "代理" if proxies else "直连"})
        except requests.exceptions.Timeout:
            results.append({"key": key, "label": label, "ok": False, "status": 0, "latency_ms": 6000, "error": "连接超时", "mode": "代理" if proxies else "直连"})
        except Exception as exc:
            results.append({"key": key, "label": label, "ok": False, "status": 0, "latency_ms": 0, "error": type(exc).__name__, "mode": "代理" if proxies else "直连"})

    rc = relay_config(data_dir=data_dir)
    if rc:
        if relay_config(scope="pull", data_dir=data_dir):
            start = time.monotonic()
            status, error = 0, ""
            try:
                if not rc[0].startswith("https://"):
                    raise ValueError("HTTPS required")
                with _relay_session() as sess:
                    probe = sess.get(rc[0]+"/v2/", auth=("lydeck", rc[1]), timeout=6, allow_redirects=False)
                    status = probe.status_code
                    if status != 200 or "registry/2.0" not in probe.headers.get("Docker-Distribution-Api-Version", ""):
                        error = "请检查中继路由与拉取权限"
            except Exception as exc:
                error = pull_error(exc)
            results.append(dict(key="relay_pull",label="云中继 Registry v2 拉取入口",ok=not error,
                                status=status,latency_ms=int((time.monotonic()-start)*1000),error=error,mode="面板直连"))
        st = relay_status(rc[0], rc[1], timeout=6, data_dir=data_dir)
        results.append({
            "key": "cloud_relay",
            "label": "LyDeck 云加速会员通道",
            "ok": bool(st.get("ok")),
            "status": 200 if st.get("ok") else int(st.get("status_code") or 0),
            "latency_ms": int(st.get("latency_ms") or 0),
            "error": "" if st.get("ok") else str(st.get("message") or "未连通"),
            "mode": "云中转",
            "plan": st.get("plan_label") or st.get("plan") or "",
        })
    return results
