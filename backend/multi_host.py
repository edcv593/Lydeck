"""Multi-host Docker management, lightweight remote Agent protocol, and multi-node aggregation (R75–R77 + v1.2 Pro)."""
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import threading
import tempfile
import time
import uuid
from urllib.parse import urlsplit

import requests
import container_meta
import net_accel
from flask import abort, jsonify, render_template, request, session, Response
from itsdangerous import BadData, URLSafeTimedSerializer

NODES_FILE = "nodes.json"
_REMOTE_UPDATE_LOCK = threading.Lock()
_ACTIVE_REMOTE_UPDATES = {}  # (node_id, targets_key) -> started_ts
_IDEMPOTENCY_CACHE = {}     # (node_id, idempotency_key) -> (ts, status_code, payload)
_PREVIEW_PLANS = {}         # plan_token -> (ts, node_id, targets)
LOCAL_NODE_ID = "local"
ALLOWED_CONTAINER_ACTIONS = ("start", "stop", "restart")
_SAFE_CID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def _load_nodes_raw(data_dir):
    path = Path(data_dir) / NODES_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def _find_remote_node(data_dir, node_id):
    node = next((x for x in _load_nodes_raw(data_dir) if x.get("id") == node_id), None)
    if not node:
        raise ValueError("未找到指定节点")
    return node


def _is_private_or_tailscale_host(hostname):
    host = str(hostname or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith((".local", ".lan", ".internal", ".ts.net")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return True
        # Tailscale / Carrier-Grade NAT 100.64.0.0/10
        if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
    except ValueError:
        return False
    return False


def _validate_agent_url(url, allow_http=False):
    parsed = urlsplit(str(url or "").strip())
    if not parsed.hostname or parsed.username:
        raise ValueError("远程 Agent 地址格式无效或包含内嵌凭据")
    if parsed.scheme == "https":
        return parsed.geturl().rstrip("/")
    if parsed.scheme == "http" and allow_http:
        if not _is_private_or_tailscale_host(parsed.hostname):
            raise ValueError("公网地址必须使用 HTTPS；仅内网私有 IP / Tailscale 节点允许启用 HTTP")
        return parsed.geturl().rstrip("/")
    raise ValueError("远程 Agent 地址必须使用 HTTPS 且不含内嵌凭据（内网或 Tailscale 节点可勾选允许内网 HTTP）")


def _req_kwargs(node, headers, timeout):
    kw = {"headers": headers, "timeout": timeout, "allow_redirects": False}
    if node and node.get("insecure_tls"):
        kw["verify"] = False
    return kw


def _format_conn_error(exc, insecure_tls=False):
    name = type(exc).__name__
    msg = str(exc or "")
    if isinstance(exc, requests.exceptions.SSLError) or "SSL" in name or "CERTIFICATE" in msg.upper():
        if not insecure_tls:
            return "TLS 证书验证失败：若目标节点使用自签证书，请勾选「信任自签 HTTPS 证书」"
        return f"TLS 握手失败: {name}"
    if isinstance(exc, requests.exceptions.Timeout):
        return "连接超时：请检查防火墙端口、反代服务或网络连通性"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "无法连接到节点：请确认 Agent 已启动、监听地址非仅 127.0.0.1（对外/内网需绑定 0.0.0.0）且端口已放行"
    return f"连接失败: {name}"


def _validate_cid(cid):
    clean = str(cid or "").strip()
    if not _SAFE_CID_RE.match(clean):
        raise ValueError("无效的容器标识")
    return clean


def _validate_image_ref(image):
    clean = str(image or "").strip()
    if not clean or clean.startswith("-") or not _SAFE_IMAGE_RE.match(clean):
        raise ValueError("镜像名称格式无效")
    return clean


class UnsupportedRemoteUpdate(RuntimeError):
    """Raised when a remote Agent does not support remote update execution."""


class RemoteUpdateFailed(RuntimeError):
    """Raised when a remote update request fails on the target Agent."""


def remote_update_support(node):
    if not node or node.get("is_local") or node.get("id") == LOCAL_NODE_ID:
        return True, ""
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    ver = str(summary.get("agent_version") or "").strip()
    if isinstance(caps, dict):
        if caps.get("remote_update") is True:
            return True, ""
        if caps.get("remote_update") is False:
            label = f"Agent v{ver}" if ver else "当前 Agent"
            return False, f"{label} 暂不支持远程自动更新，请先手动更新或升级 Agent"
    if ver in ("1.0", "1.1", "1.2"):
        return False, f"Agent v{ver} 仅支持监控与容器/镜像基础控制，暂不支持远程自动更新"
    return True, ""


def list_nodes(data_dir):
    """Return local node + configured remote nodes with tokens redacted."""
    local_node = {
        "id": LOCAL_NODE_ID,
        "name": "本机节点 (Local)",
        "endpoint": "unix:///var/run/docker.sock",
        "is_local": True,
        "enabled": True,
        "tags": ["local"],
        "status": "online",
        "last_seen": int(time.time()),
        "has_token": True,
        "summary": {},
        "remote_update_supported": True,
        "remote_update_reason": "",
    }
    remote = []
    for n in _load_nodes_raw(data_dir):
        item = {
            "id": n.get("id", ""),
            "name": n.get("name", ""),
            "endpoint": n.get("endpoint", ""),
            "is_local": False,
            "enabled": bool(n.get("enabled", True)),
            "tags": list(n.get("tags") or []),
            "status": n.get("status", "unknown"),
            "last_seen": int(n.get("last_seen") or 0),
            "has_token": bool(n.get("token")),
            "token_fingerprint": n.get("token_fingerprint", ""),
            "insecure_tls": bool(n.get("insecure_tls", False)),
            "allow_http": bool(n.get("allow_http", False)),
            "summary": n.get("summary") or {},
        }
        supported, reason = remote_update_support(item)
        item["remote_update_supported"] = supported
        item["remote_update_reason"] = reason
        remote.append(item)
    return [local_node, *remote]


def upsert_node(data_dir, name, endpoint="", token="", tags=None, enabled=True, node_id="", insecure_tls=False, allow_http=False):
    name = str(name or "").strip()
    if not name:
        raise ValueError("节点名称不能为空")
    raw_ep = str(endpoint or "").strip()
    clean_url = _validate_agent_url(raw_ep, allow_http=bool(allow_http)) if raw_ep else ""
    nodes = _load_nodes_raw(data_dir)
    nid = str(node_id or "").strip() or f"node-{uuid.uuid4().hex[:10]}"
    if nid == LOCAL_NODE_ID:
        raise ValueError("不能覆盖内置本机节点")
    existing = next((x for x in nodes if x.get("id") == nid), None)
    clean_token = str(token or "").strip() or (existing.get("token", "") if existing else "")
    if not clean_token:
        clean_token = secrets.token_urlsafe(24)
    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:10]
    default_status = "unknown" if clean_url else "pending"
    record = {
        "id": nid,
        "name": name[:64],
        "endpoint": clean_url,
        "token": clean_token,
        "token_fingerprint": hashlib.sha256(clean_token.encode()).hexdigest()[:12],
        "tags": clean_tags,
        "enabled": bool(enabled),
        "insecure_tls": bool(insecure_tls),
        "allow_http": bool(allow_http),
        "status": (existing.get("status", default_status) if (existing and clean_url) else default_status),
        "last_seen": existing.get("last_seen", 0) if existing else 0,
        "summary": existing.get("summary", {}) if existing else {},
    }
    nodes = [x for x in nodes if x.get("id") != nid]
    nodes.append(record)
    _atomic_write(Path(data_dir) / NODES_FILE, nodes)
    safe = next(x for x in list_nodes(data_dir) if x["id"] == nid)
    return safe, clean_token if not existing else ""


def register_node_endpoint(data_dir, node_id, endpoint, arch="", agent_version="1.4"):
    """Update a remote node's endpoint from its signed one-line installer auto-registration callback."""
    nodes = _load_nodes_raw(data_dir)
    target = next((x for x in nodes if x.get("id") == node_id), None)
    if not target:
        raise ValueError("未找到指定节点")
    clean_url = _validate_agent_url(endpoint, allow_http=bool(target.get("allow_http")))
    target["endpoint"] = clean_url
    target["last_seen"] = int(time.time())
    if target.get("status") in ("pending", "unknown", ""):
        target["status"] = "online"
    summary = dict(target.get("summary") or {})
    if arch:
        summary["arch"] = str(arch)[:24]
    if agent_version:
        summary["agent_version"] = str(agent_version)[:24]
    target["summary"] = summary
    _atomic_write(Path(data_dir) / NODES_FILE, nodes)
    return next(x for x in list_nodes(data_dir) if x["id"] == node_id)


def rotate_node_token(data_dir, node_id):
    if node_id == LOCAL_NODE_ID:
        raise ValueError("内置本机节点无需轮换 Token")
    nodes = _load_nodes_raw(data_dir)
    target = next((x for x in nodes if x.get("id") == node_id), None)
    if not target:
        raise ValueError("未找到指定节点")
    new_token = secrets.token_urlsafe(24)
    target["token"] = new_token
    target["token_fingerprint"] = hashlib.sha256(new_token.encode()).hexdigest()[:12]
    _atomic_write(Path(data_dir) / NODES_FILE, nodes)
    safe = next(x for x in list_nodes(data_dir) if x["id"] == node_id)
    return safe, new_token


def test_agent_endpoint(endpoint, token="", insecure_tls=False, allow_http=False):
    """Pre-flight connectivity & auth test before saving a remote node."""
    clean_url = _validate_agent_url(endpoint, allow_http=bool(allow_http))
    tok = str(token or "").strip()
    if not tok:
        raise ValueError("测试连通性时请先填写目标节点已配置的 Token（或先创建节点获取自动生成的 Token）")
    headers = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
    t0 = time.monotonic()
    try:
        kw = _req_kwargs({"insecure_tls": bool(insecure_tls)}, headers, timeout=6)
        resp = requests.get(clean_url + "/summary", **kw)
        ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            return True, {
                "status": "online",
                "latency_ms": ms,
                "summary": {
                    "containers_total": int(data.get("containers_total", 0) or 0),
                    "containers_running": int(data.get("containers_running", 0) or 0),
                    "cpu_percent": float(data.get("cpu_percent", 0) or 0),
                    "memory_percent": float(data.get("memory_percent", 0) or 0),
                    "arch": str(data.get("arch") or "unknown")[:24],
                    "agent_version": str(data.get("agent_version") or "1.0")[:24],
                },
                "message": f"连通成功（{ms}ms · {data.get('arch', 'linux')} · Agent v{data.get('agent_version', '1.4')} · 容器 {data.get('containers_running', 0)}/{data.get('containers_total', 0)}）",
            }
        if resp.status_code in (401, 403):
            return False, {"status": "auth_error", "latency_ms": ms, "message": f"Token 认证失败 (HTTP {resp.status_code})，请核对远程 Agent 的 DM_AGENT_TOKEN"}
        return False, {"status": "offline", "latency_ms": ms, "message": f"节点返回异常状态 HTTP {resp.status_code}"}
    except Exception as exc:
        return False, {"status": "offline", "latency_ms": int((time.monotonic() - t0) * 1000), "message": _format_conn_error(exc, insecure_tls=bool(insecure_tls))}


def delete_node(data_dir, node_id):
    if node_id == LOCAL_NODE_ID:
        raise ValueError("内置本机节点不可删除")
    nodes = _load_nodes_raw(data_dir)
    kept = [x for x in nodes if x.get("id") != node_id]
    _atomic_write(Path(data_dir) / NODES_FILE, kept)
    return len(kept) < len(nodes)


def probe_node(data_dir, node_id):
    if node_id == LOCAL_NODE_ID:
        return True, {"status": "online", "message": "本机节点运行正常"}
    nodes = _load_nodes_raw(data_dir)
    node = next((x for x in nodes if x.get("id") == node_id), None)
    if not node:
        raise ValueError("未找到指定节点")
    if not node.get("endpoint"):
        return False, {"status": "pending", "message": "节点尚未上报接入地址，请在目标主机运行一键安装命令（安装后会自动回传地址并上线）"}
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(node["endpoint"] + "/summary", **_req_kwargs(node, headers, 6))
        if resp.status_code == 200:
            data = resp.json()
            node["status"] = "online"
            node["last_seen"] = int(time.time())
            raw_caps = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else None
            caps = None
            if raw_caps is not None:
                caps = {
                    "containers": bool(raw_caps.get("containers", True)),
                    "images_pull": bool(raw_caps.get("images_pull", True)),
                    "remote_update": bool(raw_caps.get("remote_update", False)),
                    "image_id": bool(raw_caps.get("image_id", False)),
                    "target_image": bool(raw_caps.get("target_image", False)),
                    "bound_panel_update": bool(raw_caps.get("bound_panel_update", False)),
                }
            node["summary"] = {
                "containers_total": int(data.get("containers_total", 0) or 0),
                "containers_running": int(data.get("containers_running", 0) or 0),
                "cpu_percent": float(data.get("cpu_percent", 0) or 0),
                "memory_percent": float(data.get("memory_percent", 0) or 0),
                "arch": str(data.get("arch") or "unknown")[:24],
                "agent_version": str(data.get("agent_version") or "1.0")[:24],
            }
            if caps is not None:
                node["summary"]["capabilities"] = caps
            _atomic_write(Path(data_dir) / NODES_FILE, nodes)
            return True, {"status": "online", "summary": node["summary"], "message": "远程节点连接正常"}
        node["status"] = "auth_error" if resp.status_code in (401, 403) else "offline"
        _atomic_write(Path(data_dir) / NODES_FILE, nodes)
        return False, {"status": node["status"], "message": f"节点返回 HTTP {resp.status_code}"}
    except Exception as exc:
        node["status"] = "offline"
        _atomic_write(Path(data_dir) / NODES_FILE, nodes)
        return False, {"status": "offline", "message": _format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))}


def _mark_node_status(data_dir, node_id, status):
    nodes = _load_nodes_raw(data_dir)
    changed = False
    for n in nodes:
        if n.get("id") == node_id:
            n["status"] = status
            if status == "online":
                n["last_seen"] = int(time.time())
            changed = True
            break
    if changed:
        _atomic_write(Path(data_dir) / NODES_FILE, nodes)


def _normalize_targets(targets):
    clean = []
    for t in (targets or []):
        s = str(t or "").strip()
        if s and _SAFE_CID_RE.match(s) and s not in clean:
            clean.append(s)
    return clean


def preview_remote_update(data_dir, node_id, targets=None):
    """Preview image diffs and backup plan for target services on a remote node (R91)."""
    if node_id == LOCAL_NODE_ID:
        raise UnsupportedRemoteUpdate("本机节点请在镜像更新中心预览并执行更新")
    node = _find_remote_node(data_dir, node_id)
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    if isinstance(caps, dict) and caps.get("remote_update") is False:
        _supported, reason = remote_update_support(node)
        raise UnsupportedRemoteUpdate(reason)
    clean_targets = _normalize_targets(targets)
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Content-Type": "application/json"}
    try:
        resp = requests.post(
            node["endpoint"] + "/update/preview",
            json={"targets": clean_targets},
            **_req_kwargs(node, headers, 45),
        )
    except requests.exceptions.Timeout as exc:
        _mark_node_status(data_dir, node_id, "timeout")
        raise RemoteUpdateFailed("远程节点预览超时，请检查网络连通性") from exc
    except requests.exceptions.RequestException as exc:
        _mark_node_status(data_dir, node_id, "offline")
        raise RemoteUpdateFailed(f"远程节点离线或不可达: {type(exc).__name__}") from exc

    payload = {}
    if getattr(resp, "content", None):
        try:
            payload = resp.json()
        except Exception:
            payload = {}
    if resp.status_code in (401, 403):
        _mark_node_status(data_dir, node_id, "auth_error")
        raise RemoteUpdateFailed(f"节点凭据已撤销或无权限 (HTTP {resp.status_code})")
    if resp.status_code in (404, 501) or payload.get("supported") is False:
        raise UnsupportedRemoteUpdate(payload.get("message") or "该节点 Agent 暂不支持远程更新预览")
    if not 200 <= resp.status_code < 300:
        raise RemoteUpdateFailed(payload.get("message") or f"远程预览失败 (HTTP {resp.status_code})")

    items = payload.get("items") or []
    plan_token = secrets.token_urlsafe(16)
    with _REMOTE_UPDATE_LOCK:
        now = time.time()
        for k in [k for k, v in _PREVIEW_PLANS.items() if now - v[0] > 600]:
            _PREVIEW_PLANS.pop(k, None)
        _PREVIEW_PLANS[plan_token] = (now, node_id, clean_targets)
    return {
        "node_id": node_id,
        "node_name": node.get("name", node_id),
        "plan_token": plan_token,
        "targets": clean_targets,
        "items": items,
        "backup_supported": bool(payload.get("backup_supported", True)),
        "message": payload.get("message") or f"已生成 {len(items)} 项更新差异预览",
    }


_LYDECK_REPO_NAMES = {"lydeck", "docker-manger", "docker-manager"}
_HEX_IMAGE_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{12,64}$", re.I)
_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _split_image_repo_tag(image_ref):
    raw = str(image_ref or "").strip()
    if not raw or "@" in raw or _HEX_IMAGE_RE.fullmatch(raw):
        return raw, ""
    last_slash = raw.rfind("/")
    last_colon = raw.rfind(":")
    if last_colon > last_slash:
        return raw[:last_colon], raw[last_colon + 1:]
    return raw, "latest"


def _is_lydeck_image(image_ref):
    repo, _tag = _split_image_repo_tag(image_ref)
    if not repo:
        return False
    leaf = repo.rsplit("/", 1)[-1].strip().lower()
    return leaf in _LYDECK_REPO_NAMES


def _is_agent_container(container):
    if container.get("is_agent"):
        return True
    name = str(container.get("name") or "").strip().lower()
    project = str(container.get("project") or "").strip().lower()
    if _is_lydeck_image(container.get("image", "")) and ("agent" in name or "agent" in project):
        return True
    return False


def _is_newer_panel_tag(cur_tag, target_tag):
    import update_policy

    if str(cur_tag or "").strip().lower().startswith("sha-"):
        return False
    ck = update_policy.release_key(cur_tag)
    tk = update_policy.release_key(target_tag)
    if tk is None:
        return False
    if ck is None:
        return str(cur_tag or "").strip() != str(target_tag or "").strip()
    return tk > ck


def _latest_lydeck_version(data_dir):
    import release_hardening
    import self_update

    best = str(getattr(release_hardening, "PANEL_VERSION", "") or "").strip()
    try:
        st = self_update.load_state(data_dir)
        cand = str(st.get("latest_version") or "").strip()
        if cand and (not best or _is_newer_panel_tag(best, cand)):
            best = cand
    except Exception:
        pass
    return best or "latest"


def _remote_platform(node):
    arch_raw = str((node.get("summary") or {}).get("arch") or "").strip().lower()
    if "arm64" in arch_raw or "aarch64" in arch_raw:
        arch = "arm64"
    elif "arm" in arch_raw:
        arch = "arm"
    else:
        arch = "amd64"
    return {"Os": "linux", "Architecture": arch}


def scan_remote_updates(data_dir, node_id):
    """Fast scan of running containers on a remote node, returning only real updates by default."""
    from concurrent.futures import ThreadPoolExecutor
    import update_policy
    import updates as updates_mod

    if node_id == LOCAL_NODE_ID:
        raise UnsupportedRemoteUpdate("本机节点请在镜像更新中心检测并执行更新")
    node = _find_remote_node(data_dir, node_id)
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    if isinstance(caps, dict) and caps.get("remote_update") is False:
        _supported, reason = remote_update_support(node)
        raise UnsupportedRemoteUpdate(reason)

    listing = fetch_node_containers(None, data_dir, node_id)
    running = [c for c in (listing.get("containers") or []) if c.get("state") == "running"]
    platform_info = _remote_platform(node)
    latest_lydeck = _latest_lydeck_version(data_dir)
    supports_tag_switch = bool(isinstance(caps, dict) and caps.get("target_image"))
    has_any_image_id = any(str(c.get("image_id") or "").startswith("sha256:") for c in running)

    updatable = []
    up_to_date = []
    skipped = []
    lydeck_panels = []
    digest_candidates = []

    for c in running:
        name = c["name"]
        image = str(c.get("image") or "").strip()
        img_id = str(c.get("image_id") or "").strip()
        if _is_agent_container(c):
            skipped.append({
                "name": name, "alias": c.get("alias") or name, "current_image": image,
                "status": "agent_self", "reason": "多主机 Agent 容器（请通过宿主机或 Compose 更新）",
            })
            continue
        if _is_lydeck_image(image):
            repo, cur_tag = _split_image_repo_tag(image)
            is_floating = cur_tag.lower() in ("", "latest", "main", "edge")
            # Do not prefill an older release when the panel is already newer.
            target_tag = "latest" if is_floating else (
                latest_lydeck if _is_newer_panel_tag(cur_tag, latest_lydeck) else cur_tag
            )
            target_img = f"{repo}:{target_tag}" if repo else image
            panel_entry = {
                "found": True,
                "container_id": c.get("full_id", ""),
                "image_id": img_id,
                "name": name,
                "alias": c.get("alias") or name,
                "current_image": image,
                "current_tag": cur_tag or "latest",
                "current_digest": img_id[:19],
                "latest_version": latest_lydeck,
                "target_tag": target_tag,
                "target_image": target_img,
                "has_update": False,
                "is_lydeck": True,
                "supports_tag_switch": supports_tag_switch or is_floating,
                "status": "up_to_date",
                "reason": "已是当前最新版本",
            }
            lydeck_panels.append(panel_entry)
            if not is_floating and latest_lydeck and latest_lydeck != "latest":
                if _is_newer_panel_tag(cur_tag, latest_lydeck):
                    panel_entry["has_update"] = True
                    panel_entry["status"] = "updatable"
                    panel_entry["reason"] = f"可从 {cur_tag} 升级至 {latest_lydeck}"
                (updatable if panel_entry["has_update"] else up_to_date).append(panel_entry)
                continue
            # Floating LyDeck (:latest) -> check digest if image_id is available
            if img_id.startswith("sha256:"):
                digest_candidates.append((c, panel_entry))
            else:
                panel_entry["status"] = "unchecked"
                panel_entry["reason"] = "使用 :latest 标签，可点击「远程更新 LyDeck」拉取最新版"
                skipped.append(panel_entry)
            continue

        if not image or "@" in image or _HEX_IMAGE_RE.fullmatch(image) or image.endswith(":local"):
            skipped.append({
                "name": name, "alias": c.get("alias") or name, "current_image": image,
                "status": "skipped", "reason": "本地镜像或固定摘要，跳过远程检查",
            })
            continue
        if img_id.startswith("sha256:"):
            digest_candidates.append((c, None))
        else:
            skipped.append({
                "name": name, "alias": c.get("alias") or name, "current_image": image,
                "status": "unchecked", "reason": "旧版 Agent 未提供镜像摘要，可勾选预览或升级 Agent",
            })

    def _check_one(pair):
        c, panel_entry = pair
        name = c["name"]
        image = str(c.get("image") or "").strip()
        img_id = str(c.get("image_id") or "").strip()
        base = panel_entry or {
            "name": name,
            "alias": c.get("alias") or name,
            "current_image": image,
            "target_image": image,
            "current_digest": img_id[:19],
            "target_digest": "",
            "has_update": False,
            "is_lydeck": False,
            "status": "up_to_date",
            "reason": "已是最新版本",
        }
        try:
            remote_digest = updates_mod.remote_config_digest(image, platform_info)
            if remote_digest:
                base["target_digest"] = remote_digest[:19]
                if remote_digest != img_id:
                    base["has_update"] = True
                    base["status"] = "updatable"
                    base["reason"] = f"镜像摘要已更新（{img_id[:12]} → {remote_digest[:12]}）"
                else:
                    base["has_update"] = False
                    base["status"] = "up_to_date"
                    base["reason"] = "已是最新版本"
            else:
                base["status"] = "check_failed"
                base["reason"] = "未获取到远程摘要"
        except Exception as exc:
            base["status"] = "check_failed"
            base["reason"] = f"远程检查失败：{type(exc).__name__}"
        return base

    if digest_candidates:
        with ThreadPoolExecutor(max_workers=min(6, len(digest_candidates))) as pool:
            for item in pool.map(_check_one, digest_candidates):
                if item.get("has_update"):
                    updatable.append(item)
                elif item.get("status") == "up_to_date":
                    up_to_date.append(item)
                else:
                    skipped.append(item)

    lydeck_panel = None
    if len(lydeck_panels) > 1:
        lydeck_panel = {
            "found": False, "ambiguous": True,
            "reason": "检测到多个运行中的 LyDeck 面板，无法安全确定升级目标，请分别在各面板使用系统更新。",
            "names": sorted(x["name"] for x in lydeck_panels),
        }
    elif lydeck_panels:
        lydeck_panel = lydeck_panels[0]
        lydeck_panel["can_update"] = bool(
            isinstance(caps, dict) and caps.get("bound_panel_update")
            and re.fullmatch(r"[0-9a-f]{64}", lydeck_panel["container_id"])
            and re.fullmatch(r"sha256:[0-9a-f]{64}", lydeck_panel["image_id"])
        )

    updatable_names = [x["name"] for x in updatable]
    plan_token = secrets.token_urlsafe(16)
    with _REMOTE_UPDATE_LOCK:
        now = time.time()
        for k in [k for k, v in _PREVIEW_PLANS.items() if now - v[0] > 600]:
            _PREVIEW_PLANS.pop(k, None)
        _PREVIEW_PLANS[plan_token] = (now, node_id, updatable_names)

    checked_count = len(updatable) + len(up_to_date)
    if has_any_image_id:
        msg = (
            f"检测完成：发现 {len(updatable)} 个容器需要更新（已最新 {len(up_to_date)} 个，跳过 {len(skipped)} 个）"
            if updatable else
            f"检测完成：全部 {checked_count} 个可检测容器均已是最新版本（跳过 {len(skipped)} 个）"
        )
    else:
        msg = (
            f"发现 {len(updatable)} 项可升级（当前节点 Agent 未返回本地镜像摘要，更新 Agent 后可自动检测全部容器）"
            if updatable else
            "当前节点 Agent 尚未返回镜像摘要，请更新 Agent 后启用自动筛查，或展开下方容器手动勾选预览"
        )

    return {
        "node_id": node_id,
        "node_name": node.get("name", node_id),
        "plan_token": plan_token,
        "supports_fast_scan": has_any_image_id,
        "supports_tag_switch": supports_tag_switch,
        "updatable": updatable,
        "up_to_date": up_to_date,
        "skipped": skipped,
        "lydeck_panel": lydeck_panel,
        "checked_count": checked_count,
        "updatable_count": len(updatable),
        "message": msg,
    }


def update_remote_lydeck(data_dir, node_id, target_tag="", idempotency_key="", expected_panel=None):
    """Remotely update the LyDeck panel container on a managed remote node."""
    if node_id == LOCAL_NODE_ID:
        raise UnsupportedRemoteUpdate("本机节点请使用右上角「系统更新」升级 LyDeck")
    node = _find_remote_node(data_dir, node_id)
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    if isinstance(caps, dict) and caps.get("remote_update") is False:
        _supported, reason = remote_update_support(node)
        raise UnsupportedRemoteUpdate(reason)

    listing = fetch_node_containers(None, data_dir, node_id)
    panels = [
        c for c in (listing.get("containers") or [])
        if c.get("state") == "running" and _is_lydeck_image(c.get("image", "")) and not _is_agent_container(c)
    ]
    if not panels:
        raise RemoteUpdateFailed("未在该节点检测到运行中的 LyDeck 面板容器")
    if len(panels) != 1:
        raise RemoteUpdateFailed("检测到多个运行中的 LyDeck 面板，无法安全确定目标，请分别在各面板使用系统更新")
    panel = panels[0]
    cname = panel["name"]
    cur_image = str(panel.get("image") or "").strip()
    expected = {
        "container_id": panel.get("full_id", ""),
        "name": cname,
        "current_image": cur_image,
        "image_id": panel.get("image_id", ""),
    }
    if (not isinstance(expected_panel, dict) or expected_panel != expected
            or not re.fullmatch(r"[0-9a-f]{64}", expected["container_id"])
            or expected["container_id"][:12] != panel.get("id")
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected["image_id"])):
        raise RemoteUpdateFailed("面板容器或原镜像与检测结果不一致，请重新检测后确认")
    if not (isinstance(caps, dict) and caps.get("bound_panel_update")):
        raise UnsupportedRemoteUpdate("Agent 尚不支持绑定容器身份的安全升级，请先更新 Agent 并重新探测节点")

    repo, cur_tag = _split_image_repo_tag(cur_image)
    clean_tag = str(target_tag or "").strip()
    if not _SAFE_TAG_RE.fullmatch(clean_tag):
        raise RemoteUpdateFailed("请指定有效的目标版本标签")
    chosen_tag = clean_tag
    target_image = f"{repo}:{chosen_tag}" if repo else cur_image

    if target_image != cur_image and not (isinstance(caps, dict) and caps.get("target_image")):
        raise UnsupportedRemoteUpdate(
            f"该节点 Agent 尚不支持跨标签升级（{cur_tag} → {chosen_tag}），请先在节点行点击「接入命令」更新 Agent 后再一键远程升级 LyDeck"
        )

    ok, msg, status = trigger_remote_update(
        data_dir,
        node_id,
        targets=[expected["container_id"][:12]],
        expected_panel=expected,
        idempotency_key=idempotency_key or f"lydeck-{node_id}-{chosen_tag}-{int(time.time())}",
        backup=True,
        target_images={expected["container_id"][:12]: target_image} if target_image != cur_image else None,
        allow_lydeck_caps=True,
    )
    return {
        "ok": ok,
        "status": status,
        "container": cname,
        "current_image": cur_image,
        "target_image": target_image,
        "message": msg,
    }


def trigger_remote_update(
    data_dir,
    node_id,
    targets=None,
    idempotency_key="",
    plan_token="",
    backup=True,
    target_images=None,
    allow_lydeck_caps=False,
    expected_panel=None,
):
    """Execute remote update with duplicate guard, fault classification, and rollback reporting (R90-R92)."""
    if node_id == LOCAL_NODE_ID:
        return True, "本机节点请在镜像更新中心执行更新", "unsupported"
    node = _find_remote_node(data_dir, node_id)
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    if isinstance(caps, dict) and caps.get("remote_update") is False:
        _supported, reason = remote_update_support(node)
        raise UnsupportedRemoteUpdate(reason)
    if isinstance(target_images, dict) and target_images and not (isinstance(caps, dict) and caps.get("target_image")):
        raise UnsupportedRemoteUpdate("该节点 Agent 尚不支持跨标签升级，请先在节点行点击「接入命令」更新 Agent 后重试")

    clean_targets = _normalize_targets(targets)
    clean_key = str(idempotency_key or "").strip()[:64]
    if plan_token:
        with _REMOTE_UPDATE_LOCK:
            plan = _PREVIEW_PLANS.get(plan_token)
            if not plan or plan[1] != node_id or time.time() - plan[0] > 600:
                raise RemoteUpdateFailed("更新预览凭证已过期或节点不匹配，请重新预览")
            if not clean_targets and plan[2]:
                clean_targets = list(plan[2])

    active_key = (node_id, tuple(sorted(clean_targets)))
    with _REMOTE_UPDATE_LOCK:
        now = time.time()
        for k in [k for k, v in _IDEMPOTENCY_CACHE.items() if now - v[0] > 300]:
            _IDEMPOTENCY_CACHE.pop(k, None)
        if clean_key and (node_id, clean_key) in _IDEMPOTENCY_CACHE:
            _ts, _ok, cached_msg, cached_status = _IDEMPOTENCY_CACHE[(node_id, clean_key)]
            if not _ok:
                raise RemoteUpdateFailed(cached_msg)
            return True, cached_msg, cached_status
        started = _ACTIVE_REMOTE_UPDATES.get(active_key)
        if started and now - started < 120:
            raise RemoteUpdateFailed("该节点已有更新任务正在执行中，请勿重复提交")
        _ACTIVE_REMOTE_UPDATES[active_key] = now

    try:
        headers = {"Authorization": "Bearer " + node.get("token", ""), "Content-Type": "application/json"}
        req_body = {"targets": clean_targets, "backup": bool(backup)}
        if clean_key:
            req_body["idempotency_key"] = clean_key
        if isinstance(target_images, dict) and target_images:
            req_body["target_images"] = {
                str(k).strip(): str(v).strip()
                for k, v in target_images.items()
                if str(k).strip() and str(v).strip()
            }
        if allow_lydeck_caps:
            req_body["allow_lydeck_caps"] = True
        if expected_panel is not None:
            req_body["expected_panel"] = expected_panel
        if str(node.get("endpoint") or "").startswith("https://"):
            rc = net_accel.relay_config(scope="pull", data_dir=data_dir)
            if rc and rc[0].startswith("https://"):
                req_body["relay"] = {"url": rc[0], "key": rc[1]}
        try:
            resp = requests.post(
                node["endpoint"] + "/update",
                json=req_body,
                **_req_kwargs(node, headers, 360),
            )
        except requests.exceptions.Timeout as exc:
            _mark_node_status(data_dir, node_id, "timeout")
            raise RemoteUpdateFailed("远程节点更新请求超时，未确认结果，请稍后探测节点状态") from exc
        except requests.exceptions.RequestException as exc:
            _mark_node_status(data_dir, node_id, "offline")
            raise RemoteUpdateFailed(f"远程节点离线或无法连接: {type(exc).__name__}") from exc

        payload = {}
        if getattr(resp, "content", None):
            try:
                payload = resp.json()
            except Exception:
                payload = {}
        raw_status = str(payload.get("status") or "").strip().lower()
        msg = str(payload.get("message") or "").strip()
        if resp.status_code in (401, 403):
            _mark_node_status(data_dir, node_id, "auth_error")
            raise RemoteUpdateFailed(msg or f"节点凭据已撤销或无权限 (HTTP {resp.status_code})")
        if resp.status_code == 501 or raw_status == "unsupported" or payload.get("supported") is False:
            raise UnsupportedRemoteUpdate(msg or "该节点 Agent 暂不支持远程自动更新")
        if not 200 <= resp.status_code < 300 or raw_status == "failed":
            if payload.get("rolled_back") and msg and "回滚" not in msg:
                msg = f"{msg}（已回滚原容器，未还原卷数据）"
            err_msg = msg or f"远程更新失败 (HTTP {resp.status_code})"
            if clean_key:
                with _REMOTE_UPDATE_LOCK:
                    _IDEMPOTENCY_CACHE[(node_id, clean_key)] = (time.time(), False, err_msg, "failed")
            raise RemoteUpdateFailed(err_msg)

        _mark_node_status(data_dir, node_id, "online")
        if raw_status == "running":
            out = (True, msg or "远程更新正在执行中", "running")
        elif resp.status_code == 202 or raw_status == "accepted":
            out = (True, msg or "远程更新请求已受理（等待执行）", "accepted")
        else:
            out = (True, msg or "远程更新已执行成功", "succeeded")
        if clean_key:
            with _REMOTE_UPDATE_LOCK:
                _IDEMPOTENCY_CACHE[(node_id, clean_key)] = (time.time(), True, out[1], out[2])
        if plan_token:
            with _REMOTE_UPDATE_LOCK:
                _PREVIEW_PLANS.pop(plan_token, None)
        return out
    finally:
        with _REMOTE_UPDATE_LOCK:
            _ACTIVE_REMOTE_UPDATES.pop(active_key, None)


def batch_remote_update(data_dir, node_ids, targets=None, backup=True):
    """Execute updates across multiple nodes with strict per-node fault isolation (R92)."""
    results = []
    seen = set()
    for nid in (node_ids or []):
        clean_id = str(nid or "").strip()
        if not clean_id or clean_id in seen:
            continue
        seen.add(clean_id)
        try:
            ok, msg, status = trigger_remote_update(data_dir, clean_id, targets=targets, backup=backup)
            results.append({"node_id": clean_id, "ok": ok, "status": status, "message": msg})
        except UnsupportedRemoteUpdate as exc:
            results.append({"node_id": clean_id, "ok": False, "status": "unsupported", "message": str(exc)})
        except Exception as exc:
            results.append({"node_id": clean_id, "ok": False, "status": "failed", "message": str(exc)})
    succeeded = sum(1 for r in results if r["ok"])
    return {
        "total": len(results),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "results": results,
    }


def _format_local_ports(attrs):
    ports = (attrs or {}).get("NetworkSettings", {}).get("Ports") or {}
    out = []
    for cport, binds in ports.items():
        if not binds:
            continue
        for b in binds:
            hip = b.get("HostIp") or ""
            hport = b.get("HostPort") or ""
            if hport:
                out.append(f"{hip}:{hport}->{cport}" if hip else f"{hport}->{cport}")
    return ", ".join(out[:4])


def _normalize_remote_container(item):
    if not isinstance(item, dict):
        return None
    cid = str(item.get("id") or item.get("ID") or "")[:12]
    name = str(item.get("name") or item.get("Names") or cid).lstrip("/")
    state = str(item.get("state") or item.get("State") or "unknown").lower()
    return {
        "id": cid,
        "full_id": str(item.get("full_id") or ""),
        "name": name,
        "image": str(item.get("image") or item.get("Image") or ""),
        "state": state,
        "status": str(item.get("status") or item.get("Status") or state),
        "ports": str(item.get("ports") or item.get("Ports") or ""),
        "project": str(item.get("project") or ""),
        "image_id": str(item.get("image_id") or ""),
        "is_agent": bool(item.get("is_agent", False)),
    }


def fetch_node_containers(engine, data_dir, node_id):
    """List containers on the local host or a configured remote Agent node."""
    if node_id == LOCAL_NODE_ID:
        items = []
        if engine is not None:
            for c in engine.containers.list(all=True):
                attrs = getattr(c, "attrs", None) or {}
                cfg = attrs.get("Config") or {}
                labels = getattr(c, "labels", None) or cfg.get("Labels") or {}
                img_obj = getattr(c, "image", None)
                tags = list(getattr(img_obj, "tags", None) or [])
                raw_image = str(cfg.get("Image") or (tags[0] if tags else ""))
                is_rollback = raw_image.startswith(("docker-manger-rollback/", "docker-manger-local:"))
                real_tags = [t for t in tags if not str(t).startswith(("docker-manger-rollback/", "docker-manger-local:"))]
                if real_tags:
                    image_name = real_tags[0]
                elif tags and not is_rollback:
                    image_name = tags[0]
                else:
                    image_name = raw_image
                state = str(getattr(c, "status", "") or (attrs.get("State") or {}).get("Status") or "unknown").lower()
                items.append({
                    "id": str(getattr(c, "short_id", "") or getattr(c, "id", "")[:12]),
                    "name": str(getattr(c, "name", "") or "").lstrip("/"),
                    "image": image_name,
                    "raw_image": raw_image,
                    "is_rollback": is_rollback,
                    "state": state,
                    "status": state,
                    "ports": _format_local_ports(attrs),
                    "project": str(labels.get("com.docker.compose.project", "")),
                })
        meta_map = container_meta.load_meta(data_dir)
        for it in items:
            container_meta.enrich_item(it, meta_map)
        items.sort(key=lambda x: (0 if x["state"] == "running" else 1, x["display_name"].lower()))
        return {
            "node_id": LOCAL_NODE_ID,
            "node_name": "本机节点 (Local)",
            "is_local": True,
            "containers": items,
        }

    node = _find_remote_node(data_dir, node_id)
    if not node.get("endpoint"):
        raise RuntimeError("节点尚未完成一键安装注册，请先在目标主机运行一键安装命令")
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(node["endpoint"] + "/containers", **_req_kwargs(node, headers, 8))
    except Exception as exc:
        raise RuntimeError(_format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))) from exc
    if resp.status_code == 404:
        raise RuntimeError("远程 Agent 版本过旧，请升级至 v1.1 以上以支持容器列表")
    if resp.status_code != 200:
        raise RuntimeError(f"远程节点返回 HTTP {resp.status_code}")
    payload = resp.json() if resp.content else {}
    raw_list = payload.get("containers") if isinstance(payload, dict) else payload
    items = [norm for norm in (_normalize_remote_container(x) for x in (raw_list or [])) if norm]
    meta_map = container_meta.load_meta(data_dir)
    for it in items:
        container_meta.enrich_item(it, meta_map)
    items.sort(key=lambda x: (0 if x["state"] == "running" else 1, x["display_name"].lower()))
    return {
        "node_id": node_id,
        "node_name": node.get("name", node_id),
        "is_local": False,
        "containers": items,
    }


def _is_self_container(container):
    host = (os.getenv("HOSTNAME") or "").strip()
    if not host:
        return False
    cid = str(getattr(container, "id", "") or "")
    short_id = str(getattr(container, "short_id", "") or "")
    name = str(getattr(container, "name", "") or "").lstrip("/")
    return host == name or (len(host) >= 8 and (cid.startswith(host) or short_id == host))



def _sanitize_inspect_payload(raw):
    """Extract safe read-only container metadata without leaking environment variable values."""
    if not isinstance(raw, dict):
        return {}
    cfg = raw.get("Config") or {}
    host = raw.get("HostConfig") or {}
    net = raw.get("NetworkSettings") or {}
    state = raw.get("State") or {}
    env_keys = []
    for item in (cfg.get("Env") or []):
        s = str(item or "").strip()
        if s:
            env_keys.append(s.split("=", 1)[0])
    ports = []
    for cport, bindings in (net.get("Ports") or {}).items():
        if not bindings:
            ports.append(str(cport))
            continue
        for b in bindings:
            hp = (b or {}).get("HostPort") or ""
            hip = (b or {}).get("HostIp") or ""
            if hp:
                ports.append(f"{hip}:{hp}->{cport}" if hip else f"{hp}->{cport}")
            else:
                ports.append(str(cport))
    mounts = []
    for m in (raw.get("Mounts") or []):
        if isinstance(m, dict):
            mounts.append({
                "type": m.get("Type", ""),
                "source": m.get("Source", ""),
                "destination": m.get("Destination", ""),
                "rw": bool(m.get("RW", True)),
            })
    return {
        "id": str(raw.get("Id") or "")[:12],
        "name": str(raw.get("Name") or "").lstrip("/"),
        "image": str(cfg.get("Image") or raw.get("Image") or ""),
        "state": str(state.get("Status") or ("running" if state.get("Running") else "unknown")),
        "started_at": str(state.get("StartedAt") or ""),
        "restart_policy": str((host.get("RestartPolicy") or {}).get("Name") or ""),
        "env_keys": env_keys,
        "networks": sorted((net.get("Networks") or {}).keys()),
        "ports": ports,
        "mounts": mounts,
        "cmd": cfg.get("Cmd") or [],
        "entrypoint": cfg.get("Entrypoint") or [],
    }


def fetch_node_container_logs(engine, data_dir, node_id, cid, tail=100):
    """Fetch recent container logs (read-only) from local host or remote Agent."""
    clean_cid = _validate_cid(cid)
    try:
        tail_n = max(1, min(1000, int(tail or 100)))
    except (TypeError, ValueError):
        tail_n = 100

    if node_id == LOCAL_NODE_ID:
        if engine is None:
            raise RuntimeError("本机 Docker 引擎不可用")
        container = engine.containers.get(clean_cid)
        raw_logs = container.logs(tail=tail_n, timestamps=True)
        lines = raw_logs.decode("utf-8", errors="replace") if isinstance(raw_logs, (bytes, bytearray)) else str(raw_logs or "")
        return {"ok": True, "node_id": node_id, "cid": clean_cid, "tail": tail_n, "lines": lines}

    node = _find_remote_node(data_dir, node_id)
    if not node.get("endpoint"):
        raise RuntimeError("节点尚未完成一键安装注册，请先在目标主机运行一键安装命令")
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(
            f"{node['endpoint']}/containers/{clean_cid}/logs",
            params={"tail": tail_n},
            **_req_kwargs(node, headers, 15),
        )
    except Exception as exc:
        raise RuntimeError(_format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))) from exc
    payload = {}
    try:
        payload = resp.json() if resp.content else {}
    except ValueError:
        payload = {}
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(payload.get("message") or f"获取远程日志失败 (HTTP {resp.status_code})")
    return {
        "ok": True,
        "node_id": node_id,
        "cid": clean_cid,
        "tail": tail_n,
        "lines": str(payload.get("lines") or ""),
    }


def inspect_node_container(engine, data_dir, node_id, cid):
    """Fetch sanitized container inspect metadata (read-only, env values redacted)."""
    clean_cid = _validate_cid(cid)
    if node_id == LOCAL_NODE_ID:
        if engine is None:
            raise RuntimeError("本机 Docker 引擎不可用")
        container = engine.containers.get(clean_cid)
        attrs = getattr(container, "attrs", None) or {}
        return {"ok": True, "node_id": node_id, "cid": clean_cid, "inspect": _sanitize_inspect_payload(attrs)}

    node = _find_remote_node(data_dir, node_id)
    if not node.get("endpoint"):
        raise RuntimeError("节点尚未完成一键安装注册，请先在目标主机运行一键安装命令")
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(
            f"{node['endpoint']}/containers/{clean_cid}/inspect",
            **_req_kwargs(node, headers, 15),
        )
    except Exception as exc:
        raise RuntimeError(_format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))) from exc
    payload = {}
    try:
        payload = resp.json() if resp.content else {}
    except ValueError:
        payload = {}
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(payload.get("message") or f"获取远程配置失败 (HTTP {resp.status_code})")
    return {
        "ok": True,
        "node_id": node_id,
        "cid": clean_cid,
        "inspect": payload.get("inspect") or {},
    }


def control_node_container(engine, data_dir, node_id, cid, action):
    """Execute start/stop/restart on a container belonging to local or remote node."""
    clean_cid = _validate_cid(cid)
    clean_action = str(action or "").strip().lower()
    if clean_action not in ALLOWED_CONTAINER_ACTIONS:
        raise ValueError(f"不支持的容器操作: {clean_action}")

    if node_id == LOCAL_NODE_ID:
        if engine is None:
            raise RuntimeError("本机 Docker 引擎不可用")
        container = engine.containers.get(clean_cid)
        if clean_action in ("stop", "restart") and _is_self_container(container):
            raise ValueError("不能停止或重启面板自身容器")
        getattr(container, clean_action)()
        cname = str(getattr(container, "name", clean_cid) or clean_cid).lstrip("/")
        return True, f"本机容器 {cname} 已执行 {clean_action}"

    node = _find_remote_node(data_dir, node_id)
    if not node.get("endpoint"):
        raise RuntimeError("节点尚未完成一键安装注册，请先在目标主机运行一键安装命令")
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.post(
            f"{node['endpoint']}/containers/{clean_cid}/{clean_action}",
            **_req_kwargs(node, headers, 20),
        )
    except Exception as exc:
        raise RuntimeError(_format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))) from exc
    payload = {}
    try:
        payload = resp.json() if resp.content else {}
    except ValueError:
        payload = {}
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(payload.get("message") or f"远程操作失败 (HTTP {resp.status_code})")
    return True, payload.get("message") or f"远程容器 {clean_cid} 已执行 {clean_action}"


def pull_node_image(engine, data_dir, node_id, image):
    """Pull a Docker image on the local host or a remote Agent node."""
    clean_image = _validate_image_ref(image)
    if node_id == LOCAL_NODE_ID:
        if engine is None:
            raise RuntimeError("本机 Docker 引擎不可用")
        engine.images.pull(clean_image)
        return True, f"本机已拉取镜像 {clean_image}"

    node = _find_remote_node(data_dir, node_id)
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Content-Type": "application/json"}
    pull_body = {"image": clean_image}
    if str(node.get("endpoint") or "").startswith("https://"):
        rc = net_accel.relay_config(scope="pull", data_dir=data_dir)
        if rc and rc[0].startswith("https://"):
            pull_body["relay"] = {"url": rc[0], "key": rc[1]}
    try:
        resp = requests.post(
            f"{node['endpoint']}/images/pull",
            json=pull_body,
            **_req_kwargs(node, headers, 300),
        )
    except Exception as exc:
        raise RuntimeError(_format_conn_error(exc, insecure_tls=bool(node.get("insecure_tls")))) from exc
    payload = {}
    try:
        payload = resp.json() if resp.content else {}
    except ValueError:
        payload = {}
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(payload.get("message") or f"远程拉取镜像失败 (HTTP {resp.status_code})")
    return True, payload.get("message") or f"远程节点已拉取镜像 {clean_image}"


def aggregate_fleet(engine, data_dir, local_snapshot=None):
    """Aggregate resources and container counts across local host and all remote nodes."""
    local_containers = []
    if engine is not None:
        try:
            local_containers = engine.containers.list(all=True)
        except Exception:
            local_containers = []
    local_running = sum(1 for c in local_containers if getattr(c, "status", "") == "running")
    pct = (local_snapshot or {}).get("percent") or [0, 0, 0]
    local_cpu = float(pct[0] or 0)
    local_mem = float(pct[1] or 0)

    nodes = list_nodes(data_dir)
    nodes[0]["summary"] = {
        "containers_total": len(local_containers),
        "containers_running": local_running,
        "cpu_percent": local_cpu,
        "memory_percent": local_mem,
        "arch": os.uname().machine if hasattr(os, "uname") else "linux",
    }

    total_nodes = len(nodes)
    online_nodes = sum(1 for n in nodes if n["status"] == "online")
    total_containers = sum(int((n.get("summary") or {}).get("containers_total", 0) or 0) for n in nodes)
    running_containers = sum(int((n.get("summary") or {}).get("containers_running", 0) or 0) for n in nodes)
    cpu_samples = [float(n["summary"]["cpu_percent"]) for n in nodes if n["status"] == "online" and "cpu_percent" in (n.get("summary") or {})]
    mem_samples = [float(n["summary"]["memory_percent"]) for n in nodes if n["status"] == "online" and "memory_percent" in (n.get("summary") or {})]

    return {
        "totals": {
            "nodes": total_nodes,
            "online_nodes": online_nodes,
            "containers": total_containers,
            "running_containers": running_containers,
            "avg_cpu": round(sum(cpu_samples) / len(cpu_samples), 1) if cpu_samples else 0.0,
            "avg_memory": round(sum(mem_samples) / len(mem_samples), 1) if mem_samples else 0.0,
        },
        "nodes": nodes,
    }


def agent_script():
    """Return a self-contained lightweight Python agent script (v1.1) for remote Docker hosts."""
    return '''#!/usr/bin/env python3
"""LyDeck Lightweight Remote Agent v1.4 (HTTPS reverse-proxy recommended)."""
import base64, hmac, json, os, platform, re, shutil, subprocess, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request as _UrlRequest, urlopen as _urlopen

TOKEN = os.environ["DM_AGENT_TOKEN"]
PORT = int(os.getenv("DM_AGENT_PORT", "18443"))
BIND = os.getenv("DM_AGENT_BIND", "127.0.0.1")
AGENT_VERSION = "1.4"
CAPABILITIES = {"containers": True, "images_pull": True, "remote_update": True, "logs": True, "inspect": True, "image_id": True, "target_image": True, "bound_panel_update": True, "smart_pull": True}
_UPDATE_JOBS = {}
_CID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_IMG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
_SAFE_LYDECK_CAPS = {"DAC_READ_SEARCH"}
_DOCKER_HUB_HOSTS = {"docker.io", "index.docker.io", "registry-1.docker.io", "hub.docker.com"}
_RELAY_REGISTRIES = {"docker.io", "registry-1.docker.io", "ghcr.io", "quay.io", "lscr.io", "registry.k8s.io", "gcr.io", "registry.kspeeder.com"}
try:
    _PULL_TIMEOUT = max(30, min(900, int(os.getenv("DM_AGENT_PULL_TIMEOUT", "300") or "300")))
except ValueError:
    _PULL_TIMEOUT = 300


def _self_container_id():
    host = (os.getenv("HOSTNAME") or "").strip()
    for p in ("/proc/self/mountinfo", "/proc/1/mountinfo"):
        try:
            txt = open(p, encoding="utf-8", errors="ignore").read()
            m = re.search(r"/containers/([0-9a-f]{64})(?:/|\\s)", txt)
            if m:
                return m.group(1)
        except OSError:
            pass
    return host if re.fullmatch(r"[0-9a-f]{12,64}", host) else ""


def _same_image_repo(cur_ref, new_ref):
    def _repo(r):
        s = str(r or "").strip().split("@", 1)[0]
        slash = s.rfind("/")
        colon = s.rfind(":")
        return (s[:colon] if colon > slash else s).lower()
    r1, r2 = _repo(cur_ref), _repo(new_ref)
    if not r1 or not r2:
        return False
    if r1 == r2:
        return True
    ly = {"lydeck", "docker-manger", "docker-manager"}
    return r1.rsplit("/", 1)[-1] in ly and r2.rsplit("/", 1)[-1] in ly


def _docker_json(args):
    out = subprocess.check_output(["docker", *args], text=True, timeout=15)
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _host_metrics():
    cpu_pct, mem_pct = 0.0, 0.0
    try:
        load1 = os.getloadavg()[0]
        cores = os.cpu_count() or 1
        cpu_pct = round(min(100.0, (load1 / cores) * 100.0), 1)
    except OSError:
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total > 0:
            mem_pct = round(max(0.0, min(100.0, (total - avail) * 100.0 / total)), 1)
    except OSError:
        pass
    return cpu_pct, mem_pct


def _inspect_container(cid):
    out = subprocess.check_output(["docker", "inspect", cid], text=True, timeout=15)
    arr = json.loads(out)
    return arr[0] if arr else {}


def _sanitize_inspect(raw):
    cfg = raw.get("Config") or {}
    host = raw.get("HostConfig") or {}
    net = raw.get("NetworkSettings") or {}
    state = raw.get("State") or {}
    env_keys = [str(e).split("=", 1)[0] for e in (cfg.get("Env") or []) if str(e or "").strip()]
    ports = []
    for cport, bindings in (net.get("Ports") or {}).items():
        if not bindings:
            ports.append(str(cport))
            continue
        for b in bindings:
            hp = (b or {}).get("HostPort") or ""
            hip = (b or {}).get("HostIp") or ""
            ports.append(f"{hip}:{hp}->{cport}" if (hp and hip) else (f"{hp}->{cport}" if hp else str(cport)))
    mounts = [
        {"type": m.get("Type", ""), "source": m.get("Source", ""), "destination": m.get("Destination", ""), "rw": bool(m.get("RW", True))}
        for m in (raw.get("Mounts") or []) if isinstance(m, dict)
    ]
    return {
        "id": str(raw.get("Id") or "")[:12],
        "name": str(raw.get("Name") or "").lstrip("/"),
        "image": str(cfg.get("Image") or raw.get("Image") or ""),
        "state": str(state.get("Status") or ("running" if state.get("Running") else "unknown")),
        "started_at": str(state.get("StartedAt") or ""),
        "restart_policy": str((host.get("RestartPolicy") or {}).get("Name") or ""),
        "env_keys": env_keys,
        "networks": sorted((net.get("Networks") or {}).keys()),
        "ports": ports,
        "mounts": mounts,
        "cmd": cfg.get("Cmd") or [],
        "entrypoint": cfg.get("Entrypoint") or [],
    }


def _image_digest(image_ref):
    try:
        out = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], text=True, timeout=10)
        return out.strip()
    except Exception:
        return ""


def _match_targets(targets):
    items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
    if not targets:
        return []
    wanted = set(targets)
    matched = []
    for c in items:
        cid = str(c.get("ID", ""))[:12]
        name = str(c.get("Names", "")).lstrip("/")
        labels = _parse_labels(c.get("Labels", ""))
        svc = labels.get("com.docker.compose.service", "")
        if cid in wanted or name in wanted or (svc and svc in wanted):
            matched.append((cid, name, str(c.get("Image", "")), svc))
    return matched


def _preview_updates(targets):
    out = []
    for cid, name, image, svc in _match_targets(targets):
        cur_id = _inspect_container(cid).get("Image", "")
        try:
            _pull_image(image, timeout=_PULL_TIMEOUT)
        except Exception:
            pass
        new_id = _image_digest(image)
        out.append({
            "container_id": cid,
            "name": name,
            "service": svc or name,
            "current_image": image,
            "current_digest": cur_id[:19],
            "target_image": image,
            "target_digest": new_id[:19],
            "has_update": bool(cur_id and new_id and cur_id != new_id),
            "backup_plan": f"保留旧镜像 {cur_id[:19] or image} 与原挂载配置，失败自动回滚",
        })
    return out


def _build_run_cmd(info, cname, image_ref, allow_caps=False):
    cfg = info.get("Config") or {}
    host = info.get("HostConfig") or {}
    cmd = ["docker", "create", "--name", cname]
    rp = (host.get("RestartPolicy") or {}).get("Name")
    if rp and rp != "no":
        retries = host["RestartPolicy"].get("MaximumRetryCount")
        cmd.extend(["--restart", f"{rp}:{retries}" if rp == "on-failure" and retries else rp])
    for key, value in (cfg.get("Labels") or {}).items():
        cmd.extend(["--label", f"{key}={value}"])
    for key, flag in (("User", "--user"), ("WorkingDir", "--workdir")):
        if cfg.get(key):
            cmd.extend([flag, cfg[key]])
    for key, flag in (("ReadonlyRootfs", "--read-only"), ("Init", "--init")):
        if host.get(key):
            cmd.append(flag)
    if allow_caps:
        for cap in host.get("CapAdd") or []:
            cmd.extend(["--cap-add", cap])
    for cap in host.get("CapDrop") or []:
        cmd.extend(["--cap-drop", cap])
    for opt in host.get("SecurityOpt") or []:
        cmd.extend(["--security-opt", opt])
    for env in (cfg.get("Env") or []):
        cmd.extend(["-e", env])
    for bind in (host.get("Binds") or []):
        cmd.extend(["-v", bind])
    for cport, bindings in ((host.get("PortBindings") or {}).items()):
        for b in (bindings or []):
            hp = b.get("HostPort") or ""
            hip = b.get("HostIp") or ""
            if hp:
                if ":" in hip:
                    hip = f"[{hip}]"
                spec = f"{hip}:{hp}:{cport}" if hip else f"{hp}:{cport}"
                cmd.extend(["-p", spec])
    net_mode = host.get("NetworkMode")
    if net_mode and net_mode not in ("default", "bridge"):
        cmd.extend(["--network", net_mode])
    cmd.append(image_ref)
    for arg in (cfg.get("Cmd") or []):
        cmd.append(arg)
    return cmd


_update_lock = threading.Lock()


class _DockerCmdError(RuntimeError):
    def __init__(self, op, detail=""):
        super().__init__(op)
        self.op = op
        self.detail = str(detail or "").strip()


def _checked(args, timeout=30, env=None):
    kw = {"capture_output": True, "text": True, "timeout": timeout}
    if env is not None:
        kw["env"] = env
    result = subprocess.run(["docker", *args], **kw)
    if result.returncode:
        err = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
        raise _DockerCmdError(args[0], err[-400:])
    return result.stdout.strip()


def _split_image_ref(reference):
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


def _lydeck_data_dir():
    cands = []
    env_dir = (os.getenv("DM_AGENT_LYDECK_DATA") or "").strip()
    if env_dir:
        cands.append(env_dir)
    cands.extend(["/lydeck-data", "/data"])
    for p in cands:
        if p and (os.path.isfile(os.path.join(p, "global-settings.json")) or os.path.isfile(os.path.join(p, "registry-auth", "config.json"))):
            return p
    return ""


def _docker_config_dir():
    env_cfg = (os.getenv("DOCKER_CONFIG") or "").strip()
    if env_cfg and os.path.isfile(os.path.join(env_cfg, "config.json")):
        return env_cfg
    ldata = _lydeck_data_dir()
    if ldata:
        reg_dir = os.path.join(ldata, "registry-auth")
        if os.path.isfile(os.path.join(reg_dir, "config.json")):
            return reg_dir
    home_cfg = os.path.expanduser("~/.docker")
    if os.path.isfile(os.path.join(home_cfg, "config.json")):
        return home_cfg
    return ""


def _load_local_net_config():
    st = {}
    ldata = _lydeck_data_dir()
    if ldata:
        try:
            with open(os.path.join(ldata, "global-settings.json"), encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                st = raw
        except (OSError, ValueError):
            st = {}
    relay_url = (os.getenv("DM_AGENT_RELAY_URL") or "").strip().rstrip("/")
    relay_key = (os.getenv("DM_AGENT_RELAY_KEY") or "").strip()
    if not (relay_url and relay_key) and st.get("cloud_relay_enabled"):
        scopes = st.get("cloud_relay_scopes")
        if not isinstance(scopes, list) or not scopes or "pull" in scopes:
            u = str(st.get("cloud_relay_url") or "").strip().rstrip("/")
            k = str(st.get("cloud_relay_key") or "").strip()
            if u and k:
                relay_url, relay_key = u, k
    mirrors = []
    for raw_m in (st.get("registry_mirrors") or []):
        s = str(raw_m or "").strip()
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
            mirrors.append({"registry": target_reg, "prefix": parsed.netloc + parsed.path.rstrip("/")})
    proxy = {}
    hp = str(st.get("http_proxy") or "").strip()
    hsp = str(st.get("https_proxy") or "").strip() or hp
    np = str(st.get("no_proxy") or "").strip()
    if hp and not (os.getenv("HTTP_PROXY") or os.getenv("http_proxy")):
        proxy["HTTP_PROXY"] = proxy["http_proxy"] = hp
    if hsp and not (os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")):
        proxy["HTTPS_PROXY"] = proxy["https_proxy"] = hsp
    if np and not (os.getenv("NO_PROXY") or os.getenv("no_proxy")):
        proxy["NO_PROXY"] = proxy["no_proxy"] = np
    return {"relay_url": relay_url, "relay_key": relay_key, "mirrors": mirrors, "proxy": proxy}


def _resolve_registry_basic_auth(reg):
    target = str(reg or "").strip().lower()
    cfg_dir = _docker_config_dir()
    if not target or not cfg_dir:
        return ""
    try:
        with open(os.path.join(cfg_dir, "config.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return ""
    auths = doc.get("auths") if isinstance(doc, dict) else None
    if not isinstance(auths, dict):
        return ""
    wanted = {target}
    if target in _DOCKER_HUB_HOSTS:
        wanted.update({"index.docker.io", "registry-1.docker.io", "docker.io", "https://index.docker.io/v1/"})
    for k, entry in auths.items():
        if not isinstance(entry, dict):
            continue
        norm = str(k or "").strip().lower()
        host = urlsplit(norm).netloc if "://" in norm else norm.split("/", 1)[0]
        if norm in wanted or host in wanted:
            raw_auth = str(entry.get("auth") or "").strip()
            if raw_auth:
                return "Basic " + raw_auth
            user = entry.get("username")
            pwd = entry.get("password")
            if user is not None and pwd:
                tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                return "Basic " + tok
    return ""


def _relay_pull_session(base, tok, reg, repo, upstream_auth, timeout=15):
    if not base.startswith("https://") or not upstream_auth:
        return ""
    try:
        req = _UrlRequest(
            f"{base}/relay/v1/pull-session",
            data=json.dumps({"registry": reg, "repository": repo}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Upstream-Authorization": upstream_auth,
                "Content-Type": "application/json",
                "User-Agent": "LyDeck-Agent/1.4",
            },
            method="POST",
        )
        with _urlopen(req, timeout=timeout) as resp:
            if not 200 <= getattr(resp, "status", 200) < 300:
                return ""
            data = json.loads(resp.read(65536).decode("utf-8"))
        return str(data.get("pull_token") or "").strip()
    except Exception:
        return ""


def _sanitize_error_detail(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"(?i)(basic|bearer)\\s+[A-Za-z0-9._+/=-]+", r"\\1 ***", text)
    text = re.sub(r"://[^/@\\s]+:[^/@\\s]+@", "://***:***@", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = lines[-1] if lines else text
    return tail[:100]


def _pull_error_hint(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    if any(w in low for w in ("unauthorized", "denied", "authentication required", "no basic auth", "401", "403")):
        return "镜像仓库未授权（私有镜像请为 Agent 挂载 LyDeck 数据目录 /lydeck-data:ro 或配置 DOCKER_CONFIG）"
    if any(w in low for w in ("timeout", "timed out", "deadline exceeded")):
        return "连接仓库超时（国内网络建议为 Agent 启用云中继或代理）"
    if any(w in low for w in ("manifest unknown", "not found", "404")):
        return "镜像或标签不存在"
    if any(w in low for w in ("toomanyrequests", "too many requests", "rate limit", "429")):
        return "触发仓库拉取频率限制"
    if any(w in low for w in ("tls", "x509", "certificate", "eof", "connection reset", "connection refused", "no such host", "dial tcp")):
        return "仓库网络连接中断"
    return _sanitize_error_detail(text)


def _pull_with_temp_auth(pull_ref, relay_host, user, password, orig_ref, timeout, extra_env=None):
    tmp_cfg = tempfile.mkdtemp(prefix="dm-agent-auth-")
    try:
        os.chmod(tmp_cfg, 0o700)
        cfg_file = os.path.join(tmp_cfg, "config.json")
        auth_b64 = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump({"auths": {relay_host: {"auth": auth_b64}}}, fh)
        os.chmod(cfg_file, 0o600)
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        env["DOCKER_CONFIG"] = tmp_cfg
        _checked(["pull", pull_ref], timeout, env=env)
        if pull_ref != orig_ref:
            _checked(["tag", pull_ref, orig_ref], 30)
            try:
                subprocess.run(["docker", "rmi", pull_ref], capture_output=True, text=True, timeout=15)
            except Exception:
                pass
    finally:
        shutil.rmtree(tmp_cfg, ignore_errors=True)


def _pull_image(image_ref, timeout=None, relay=None):
    tout = int(timeout or _PULL_TIMEOUT)
    cfg = _load_local_net_config()
    reg, repo, tag = _split_image_ref(image_ref)
    relay_url, relay_key = cfg["relay_url"], cfg["relay_key"]
    if not (relay_url and relay_key) and isinstance(relay, dict):
        ru = str(relay.get("url") or "").strip().rstrip("/")
        rk = str(relay.get("key") or "").strip()
        if ru.startswith("https://") and rk:
            relay_url, relay_key = ru, rk

    last_err = None
    if relay_url and relay_key and reg in _RELAY_REGISTRIES and repo and "@" not in image_ref:
        relay_host = urlsplit(relay_url).netloc
        if relay_host:
            pull_ref = f"{relay_host}/{reg}/{repo}:{tag}"
            try:
                _pull_with_temp_auth(pull_ref, relay_host, "lydeck", relay_key, image_ref, tout)
                return
            except Exception as exc:
                last_err = exc
                detail = getattr(exc, "detail", "") or str(exc)
                low = detail.lower()
                if relay_url.startswith("https://") and any(w in low for w in ("unauthorized", "denied", "401", "403")):
                    up_auth = _resolve_registry_basic_auth(reg)
                    ptok = _relay_pull_session(relay_url, relay_key, reg, repo, up_auth) if up_auth else ""
                    if ptok:
                        try:
                            _pull_with_temp_auth(pull_ref, relay_host, f"lydeck-priv:{ptok}", relay_key, image_ref, tout)
                            return
                        except Exception as priv_exc:
                            last_err = priv_exc

    for m in cfg["mirrors"]:
        if reg and repo and "@" not in image_ref and m["registry"] in (reg, "*"):
            m_ref = f"{m['prefix']}/{reg}/{repo}:{tag}" if m["registry"] == "*" else f"{m['prefix']}/{repo}:{tag}"
            try:
                _checked(["pull", m_ref], tout)
                if m_ref != image_ref:
                    _checked(["tag", m_ref, image_ref], 30)
                    try:
                        subprocess.run(["docker", "rmi", m_ref], capture_output=True, text=True, timeout=15)
                    except Exception:
                        pass
                return
            except Exception as exc:
                last_err = exc

    direct_env = None
    cfg_dir = _docker_config_dir()
    need_cfg = bool(cfg_dir and cfg_dir != (os.getenv("DOCKER_CONFIG") or "").strip())
    if need_cfg or cfg["proxy"]:
        direct_env = dict(os.environ)
        direct_env.update(cfg["proxy"])
        if need_cfg:
            direct_env["DOCKER_CONFIG"] = cfg_dir
    try:
        _checked(["pull", image_ref], tout, env=direct_env)
    except Exception as exc:
        detail = getattr(exc, "detail", "") or (getattr(last_err, "detail", "") if last_err else "")
        if not detail and isinstance(exc, subprocess.TimeoutExpired):
            detail = "timeout"
        raise _DockerCmdError("pull", detail) from None


def _ready(cid):
    for attempt in range(30):
        state = _inspect_container(cid)["State"]
        health = (state.get("Health") or {}).get("Status", "healthy")
        if not state.get("Running") or health == "unhealthy":
            return False
        if health == "healthy":
            return True
        time.sleep(1)
    return False


def _restore(old, name, saved, new):
    try:
        if new:
            _checked(["rm", "-f", new])
        info = _inspect_container(old)
        if info["Name"] == "/" + saved:
            _checked(["rename", old, name])
        elif info["Name"] != "/" + name:
            return False
        if not info["State"]["Running"]:
            _checked(["start", old])
        return _inspect_container(old)["Name"] == "/" + name and _ready(old)
    except Exception:
        return False


def _execute_updates(targets, backup=True, target_images=None, allow_lydeck_caps=False, expected_panel=None, relay=None):
    if not _update_lock.acquire(False):
        return 409, {"ok": False, "status": "busy", "message": "节点正在更新"}
    try:
        return _update_batch(targets, backup, target_images=target_images, allow_lydeck_caps=allow_lydeck_caps, expected_panel=expected_panel, relay=relay)
    finally:
        _update_lock.release()


def _update_batch(targets, backup, target_images=None, allow_lydeck_caps=False, expected_panel=None, relay=None):
    matched = _match_targets(targets)
    if not matched:
        return 400, {"ok": False, "status": "failed", "message": "未找到匹配的更新目标容器"}
    if expected_panel is not None:
        if (not isinstance(expected_panel, dict) or len(matched) != 1
                or not re.fullmatch(r"[0-9a-f]{64}", str(expected_panel.get("container_id") or ""))
                or targets != [expected_panel["container_id"][:12]]
                or tuple(matched[0][:3]) != (
                    expected_panel["container_id"][:12], expected_panel.get("name"), expected_panel.get("current_image")
                )):
            return 409, {"ok": False, "status": "failed", "message": "面板升级目标已变化，请重新检测"}
    self_cid = _self_container_id()
    target_map = target_images if isinstance(target_images, dict) else {}
    results = []
    for cid, name, image, _svc in matched:
        target_image = str(target_map.get(name) or target_map.get(cid) or image).strip()
        if target_image != image:
            if not _IMG_RE.match(target_image) or not _same_image_repo(image, target_image):
                return 400, {"ok": False, "status": "failed", "results": results,
                             "message": f"{name} 目标镜像校验失败：{target_image}"}
        token = uuid.uuid4().hex
        saved = name + "-rollback-" + token
        candidate = "dm-candidate-" + token
        new = None
        touched = False
        stage = "原容器校验"
        try:
            info = _inspect_container(cid)
            old = info["Id"]
            if self_cid and (old == self_cid or old.startswith(self_cid)):
                return 409, {"ok": False, "status": "failed", "results": results,
                             "message": f"{name} 是多主机 Agent 自身容器，无法远程停止自身，请在目标主机更新"}
            if not re.fullmatch("[0-9a-f]{64}", old) or not old.startswith(cid) or info["Name"] != "/" + name:
                raise ValueError()
            if expected_panel is not None and (old != expected_panel.get("container_id")
                    or info.get("Image") != expected_panel.get("image_id")):
                raise ValueError("面板原镜像已变化")
            host = info["HostConfig"]
            if not info["State"]["Running"] or host.get("AutoRemove") or host.get("VolumesFrom"):
                raise ValueError()
            stage = "挂载及网络兼容性检查"
            if len(info.get("NetworkSettings", {}).get("Networks", {})) > 1:
                raise ValueError()
            cap_add = list(host.get("CapAdd") or [])
            safe_caps_ok = bool(
                allow_lydeck_caps and cap_add and
                all(str(c).upper() in _SAFE_LYDECK_CAPS for c in cap_add) and
                _same_image_repo(image, "ghcr.io/edcv593/lydeck:latest")
            )
            blocked_keys = ("Privileged", "Devices", "DeviceRequests", "Memory", "NanoCpus", "CpuQuota")
            if any(host.get(k) for k in blocked_keys) or (cap_add and not safe_caps_ok):
                raise ValueError()
            if any(not b or not all(x.get("HostPort") not in ("", "0", None) for x in b)
                   for b in (host.get("PortBindings") or {}).values()):
                raise ValueError()
            if host.get("Mounts") or host.get("Tmpfs") or len(info.get("Mounts") or []) != len(host.get("Binds") or []):
                raise ValueError()
            if any(len(x.split(":")) < 2 for x in host.get("Binds") or []):
                raise ValueError()
            if backup:
                stage = "保存回滚记录"
                with tempfile.NamedTemporaryFile(mode="w", prefix="dm-agent-", suffix=".json", delete=False) as fh:
                    json.dump({"name": name, "id": old, "image": image, "target_image": target_image, "image_id": info["Image"], "backup": saved}, fh)
            stage = "拉取镜像"
            _pull_image(target_image, timeout=_PULL_TIMEOUT, relay=relay)
            stage = "创建候选容器"
            created = _checked(_build_run_cmd(info, candidate, target_image, allow_caps=safe_caps_ok)[1:], 45)
            if not re.fullmatch("[0-9a-f]{64}", created) or created == old:
                raise ValueError()
            check = _inspect_container(created)
            if check["Name"] != "/" + candidate or check["Id"] != created:
                raise ValueError()
            new = created
            stage = "核对数据挂载"
            def mounts(obj):
                return sorted((x["Type"], x["Source"], x["Destination"], x["RW"]) for x in obj.get("Mounts", []))
            if mounts(check) != mounts(info):
                raise ValueError()
            current = _inspect_container(old)
            if (current["Name"] != "/" + name or not current["State"]["Running"]
                    or (expected_panel is not None and current.get("Image") != expected_panel.get("image_id"))):
                raise ValueError()
            stage = "停止原容器"
            touched = True
            _checked(["stop", old])
            stage = "保留原容器"
            _checked(["rename", old, saved])
            stage = "切换候选容器"
            _checked(["rename", new, name])
            _checked(["start", new])
            stage = "健康检查"
            if not _ready(new) or _inspect_container(new)["Name"] != "/" + name:
                raise RuntimeError()
        except Exception as exc:
            restored = False
            if touched:
                restored = _restore(old, name, saved, new)
                note = "已回滚原容器，未还原卷数据" if restored else "需人工核对原容器 " + old[:12]
            else:
                note = "原容器未停止"
                if new:
                    try:
                        _checked(["rm", "-f", new])
                    except Exception:
                        note += "，需核对候选容器 " + new[:12]
                elif stage == "创建候选容器":
                    note += "，请检查 " + candidate
            hint = _pull_error_hint(getattr(exc, "detail", "") or ("" if isinstance(exc, _DockerCmdError) else str(exc))) if stage == "拉取镜像" else ""
            reason_part = f"（{hint}）" if hint else ""
            return 409, {"ok": False, "status": "failed", "rolled_back": restored, "results": results,
                         "message": f"{name} {stage}失败{reason_part}，{note}"}
        try:
            _checked(["rm", old])
        except Exception:
            return 409, {"ok": False, "status": "cleanup_pending", "rolled_back": False,
                         "message": f"{name} 新容器已运行，原容器 {old[:12]} 清理未确认", "results": results}
        results.append({"name": name, "image": target_image, "status": "succeeded"})
    return 200, {"ok": True, "status": "succeeded", "results": results, "message": f"已完成 {len(results)} 个容器更新"}


def _parse_labels(raw):
    out = {}
    for pair in str(raw or "").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class Handler(BaseHTTPRequestHandler):
    def _auth(self):
        hdr = self.headers.get("Authorization", "")
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:], TOKEN)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._auth():
            return self._send(401, {"message": "unauthorized"})
        if self.path == "/health":
            return self._send(200, {"ok": True, "agent_version": AGENT_VERSION, "capabilities": CAPABILITIES})
        if self.path == "/summary":
            items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
            running = sum(1 for c in items if c.get("State") == "running")
            cpu_pct, mem_pct = _host_metrics()
            return self._send(200, {
                "containers_total": len(items),
                "containers_running": running,
                "cpu_percent": cpu_pct,
                "memory_percent": mem_pct,
                "arch": platform.machine(),
                "agent_version": AGENT_VERSION,
                "capabilities": CAPABILITIES,
            })
        if self.path == "/containers":
            items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
            self_cid = _self_container_id()
            img_id_map = {}
            cids = [str(c.get("ID", "")) for c in items if c.get("ID")]
            if cids:
                try:
                    raw_ins = subprocess.check_output(
                        ["docker", "inspect", "--format", "{{.Id}}|{{.Image}}", *cids],
                        text=True, timeout=15,
                    )
                    for line in raw_ins.splitlines():
                        if "|" in line:
                            fid, iid = line.split("|", 1)
                            img_id_map[fid[:12]] = (fid.strip(), iid.strip())
                except Exception:
                    pass
            out = []
            for c in items:
                labels = _parse_labels(c.get("Labels", ""))
                short_id = str(c.get("ID", ""))[:12]
                full_id, iid = img_id_map.get(short_id, ("", ""))
                out.append({
                    "id": short_id,
                    "full_id": full_id,
                    "name": str(c.get("Names", "")).lstrip("/"),
                    "image": str(c.get("Image", "")),
                    "image_id": iid,
                    "is_agent": bool(self_cid and full_id and (full_id == self_cid or full_id.startswith(self_cid))),
                    "state": str(c.get("State", "unknown")).lower(),
                    "status": str(c.get("Status", "")),
                    "ports": str(c.get("Ports", "")),
                    "project": labels.get("com.docker.compose.project", ""),
                })
            return self._send(200, {"containers": out})
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "containers" and parts[2] in ("logs", "inspect"):
            cid = parts[1]
            if not _CID_RE.match(cid):
                return self._send(400, {"message": "invalid container id"})
            if parts[2] == "logs":
                qs = parse_qs(parsed.query)
                try:
                    tail_n = max(1, min(1000, int((qs.get("tail") or ["100"])[0])))
                except ValueError:
                    tail_n = 100
                res = subprocess.run(["docker", "logs", "--tail", str(tail_n), "--timestamps", cid], capture_output=True, text=True, timeout=15)
                if res.returncode != 0:
                    return self._send(404, {"message": (res.stderr or "container logs failed").strip()[-200:]})
                return self._send(200, {"ok": True, "cid": cid, "tail": tail_n, "lines": (res.stdout or "") + (res.stderr or "")})
            try:
                raw = _inspect_container(cid)
            except Exception as exc:
                return self._send(404, {"message": f"inspect failed: {exc}"})
            if not raw:
                return self._send(404, {"message": "container not found"})
            return self._send(200, {"ok": True, "cid": cid, "inspect": _sanitize_inspect(raw)})
        return self._send(404, {"message": "not found"})

    def do_POST(self):
        if not self._auth():
            return self._send(401, {"message": "unauthorized"})
        if self.path == "/update/preview":
            body = self._read_json()
            targets = [str(x).strip() for x in (body.get("targets") or []) if str(x).strip()]
            items = _preview_updates(targets)
            return self._send(200, {
                "ok": True,
                "backup_supported": True,
                "items": items,
                "message": f"已检查 {len(items)} 个目标容器",
            })
        if self.path == "/update":
            body = self._read_json()
            targets = [str(x).strip() for x in (body.get("targets") or []) if str(x).strip()]
            target_images = body.get("target_images") if isinstance(body.get("target_images"), dict) else None
            allow_lydeck_caps = bool(body.get("allow_lydeck_caps", False))
            idem_key = str(body.get("idempotency_key") or "").strip()
            if idem_key and idem_key in _UPDATE_JOBS:
                code, prev = _UPDATE_JOBS[idem_key]
                return self._send(code, prev)
            code, res = _execute_updates(
                targets,
                backup=bool(body.get("backup", True)),
                target_images=target_images,
                allow_lydeck_caps=allow_lydeck_caps,
                expected_panel=body.get("expected_panel"),
                relay=body.get("relay") if isinstance(body.get("relay"), dict) else None,
            )
            if idem_key:
                _UPDATE_JOBS[idem_key] = (code, res)
            return self._send(code, res)
        if self.path == "/images/pull":
            body = self._read_json()
            image = str(body.get("image", "")).strip()
            if not image or image.startswith("-") or not _IMG_RE.match(image):
                return self._send(400, {"message": "invalid image reference"})
            try:
                _pull_image(image, timeout=_PULL_TIMEOUT, relay=body.get("relay") if isinstance(body.get("relay"), dict) else None)
            except Exception as exc:
                hint = _pull_error_hint(getattr(exc, "detail", "") or str(exc))
                return self._send(409, {"message": hint or "pull failed"})
            return self._send(200, {"ok": True, "message": f"pulled {image}"})
        parts = [p for p in self.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "containers":
            cid, action = parts[1], parts[2]
            if not _CID_RE.match(cid) or action not in ("start", "stop", "restart"):
                return self._send(400, {"message": "invalid container or action"})
            res = subprocess.run(["docker", action, cid], capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                return self._send(409, {"message": (res.stderr or res.stdout or "action failed").strip()[-300:]})
            return self._send(200, {"ok": True, "message": f"container {cid} {action} ok"})
        return self._send(404, {"message": "not found"})


if __name__ == "__main__":
    import ssl
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    tls_cert = os.getenv("DM_AGENT_TLS_CERT", "").strip()
    tls_key = os.getenv("DM_AGENT_TLS_KEY", "").strip()
    if os.getenv("DM_AGENT_SELF_SIGNED") == "1" and not (tls_cert and tls_key):
        cert_dir = os.getenv("DM_AGENT_TLS_DIR", "/tmp/lydeck-agent-tls")
        os.makedirs(cert_dir, exist_ok=True)
        tls_cert = os.path.join(cert_dir, "cert.pem")
        tls_key = os.path.join(cert_dir, "key.pem")
        if not (os.path.isfile(tls_cert) and os.path.isfile(tls_key)):
            subprocess.check_call([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", tls_key, "-out", tls_cert, "-days", "3650",
                "-subj", "/CN=lydeck-agent",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
'''


def build_install_shell_script(token, port=18443, bind="0.0.0.0", self_signed=True, register_url="", preset_endpoint=""):
    """Build a self-contained bash installer script embedding dm_agent.py with systemd auto-start & auto-register."""
    b64_agent = base64.b64encode(agent_script().encode("utf-8")).decode("ascii")
    tls_env = "Environment=DM_AGENT_SELF_SIGNED=1\n" if self_signed else ""
    proto = "https" if self_signed else "http"
    reg_block = ""
    if register_url:
        reg_host = (urlsplit(register_url).hostname or "").strip()
        prefer_private = "1" if _is_private_or_tailscale_host(reg_host) else "0"
        reg_block = f"""
# Auto-detect reachable host IP and register back to LyDeck panel
AGENT_EP="{preset_endpoint}"
if [ -z "$AGENT_EP" ]; then
  DETECTED_IP=""
  if [ "{prefer_private}" = "1" ]; then
    if command -v tailscale >/dev/null 2>&1; then
      DETECTED_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
    fi
    if [ -z "$DETECTED_IP" ]; then
      DETECTED_IP="$(hostname -I 2>/dev/null | awk '{{print $1}}' || true)"
    fi
  else
    DETECTED_IP="$(curl -4fsS --max-time 3 https://api.ipify.org 2>/dev/null || curl -4fsS --max-time 3 https://ifconfig.me/ip 2>/dev/null || hostname -I 2>/dev/null | awk '{{print $1}}' || true)"
  fi
  DETECTED_IP="$(printf '%s' "$DETECTED_IP" | tr -d '[:space:]')"
  if [ -n "$DETECTED_IP" ]; then
    AGENT_EP="{proto}://${{DETECTED_IP}}:{int(port)}"
  fi
fi
if [ -n "$AGENT_EP" ]; then
  HOST_ARCH="$(uname -m 2>/dev/null || echo linux)"
  if curl -fsSk --max-time 8 -X POST \\
    -H "Authorization: Bearer {token}" \\
    -H "Content-Type: application/json" \\
    -d "{{\\"endpoint\\":\\"$AGENT_EP\\",\\"arch\\":\\"$HOST_ARCH\\",\\"agent_version\\":\\"1.4\\"}}" \\
    "{register_url}" >/dev/null 2>&1; then
    echo "[LyDeck Agent] 已自动注册至面板并上线: $AGENT_EP"
  else
    echo "[LyDeck Agent] Agent 已启动 ($AGENT_EP)，但未能自动回调面板；请在面板节点列表中手动填写该地址并点击「探测」。"
  fi
fi
"""
    return f"""#!/usr/bin/env bash
set -euo pipefail
echo "[LyDeck Agent] Installing lightweight remote agent v1.4..."
mkdir -p /usr/local/bin /etc/lydeck-agent
cat <<'LYDECK_AGENT_B64' | base64 -d > /usr/local/bin/dm_agent.py
{b64_agent}
LYDECK_AGENT_B64
chmod 755 /usr/local/bin/dm_agent.py

cat <<'UNIT' > /etc/systemd/system/lydeck-agent.service
[Unit]
Description=LyDeck Lightweight Remote Agent v1.4
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
Environment=DM_AGENT_TOKEN={token}
Environment=DM_AGENT_BIND={bind}
Environment=DM_AGENT_PORT={int(port)}
Environment=DM_AGENT_TLS_DIR=/etc/lydeck-agent
{tls_env}ExecStart=/usr/bin/python3 /usr/local/bin/dm_agent.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now lydeck-agent
systemctl restart lydeck-agent
sleep 2
systemctl is-active --quiet lydeck-agent && echo "[LyDeck Agent] Running on {proto}://{bind}:{int(port)}"
{reg_block}"""


def _install_serializer(app):
    return URLSafeTimedSerializer(app.secret_key, salt="lydeck-agent-install")


def _detect_public_origin(req):
    """Infer external https/http origin accurately behind Caddy/Nginx/Cloudflare proxies."""
    origin_hdr = (req.headers.get("Origin") or "").strip().rstrip("/")
    if origin_hdr.startswith(("https://", "http://")):
        pu = urlsplit(origin_hdr)
        if pu.hostname and not pu.username:
            return f"{pu.scheme}://{pu.netloc}"
    xf_proto = (req.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    xf_host = (req.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    if xf_proto in ("http", "https"):
        host = xf_host or req.host
        if host:
            return f"{xf_proto}://{host}"
    return req.host_url.rstrip("/")


def build_deploy_kit(app, data_dir, node_id, origin=""):
    """Build ready-to-copy deployment commands & signed one-line installer URL for an existing node."""
    node = _find_remote_node(data_dir, node_id)
    tok = node.get("token", "")
    raw_ep = str(node.get("endpoint") or "").strip()
    parsed = urlsplit(raw_ep) if raw_ep else urlsplit("")
    port = parsed.port or 18443
    use_lan_http = bool(node.get("allow_http")) and (parsed.scheme == "http" or (not raw_ep and not node.get("insecure_tls")))
    use_self_signed = (not use_lan_http) and (bool(node.get("insecure_tls")) or not raw_ep or parsed.port not in (None, 443))
    bind = "0.0.0.0" if (use_self_signed or use_lan_http or not raw_ep) else "127.0.0.1"
    clean_origin = str(origin or "").rstrip("/")
    signed = _install_serializer(app).dumps({
        "nid": node_id,
        "port": port,
        "bind": bind,
        "tls": use_self_signed,
        "origin": clean_origin,
    })
    display_origin = clean_origin or "<面板地址>"
    install_url = f"{display_origin}/nodes/agent/install?t={signed}"
    register_url = f"{clean_origin}/nodes/agent/register?t={signed}" if clean_origin else ""
    b64_agent = base64.b64encode(agent_script().encode("utf-8")).decode("ascii")
    tls_flag = "-e DM_AGENT_SELF_SIGNED=1 " if use_self_signed else ""
    proto = "https" if use_self_signed else "http"
    docker_reg = ""
    if register_url and not raw_ep:
        docker_reg = (
            f"\n# 启动后自动上报本机 IP 至面板\n"
            f"IP=$(curl -4fsS --max-time 3 https://api.ipify.org 2>/dev/null || hostname -I | awk '{{print $1}}'); "
            f"[ -n \"$IP\" ] && curl -fsSk -X POST -H 'Authorization: Bearer {tok}' -H 'Content-Type: application/json' "
            f"-d \"{{\\\"endpoint\\\":\\\"{proto}://$IP:{port}\\\",\\\"arch\\\":\\\"$(uname -m)\\\"}}\" '{register_url}' || true"
        )
    docker_cmd = (
        f"# 无需宿主机 Python，直接以轻量容器启动 LyDeck Agent（支持群晖/极空间/飞牛/Linux）\n"
        f"mkdir -p /opt/lydeck-agent && echo '{b64_agent}' | base64 -d > /opt/lydeck-agent/dm_agent.py\n"
        f"docker rm -f lydeck-agent 2>/dev/null || true\n"
        f"docker run -d --name lydeck-agent --restart unless-stopped \\\n"
        f"  -p {port}:{port} \\\n"
        f"  -v /var/run/docker.sock:/var/run/docker.sock \\\n"
        f"  -v /opt/lydeck-agent:/app \\\n"
        f"  -e DM_AGENT_TOKEN='{tok}' \\\n"
        f"  -e DM_AGENT_BIND='0.0.0.0' \\\n"
        f"  -e DM_AGENT_PORT='{port}' \\\n"
        f"  {tls_flag}python:3.12-alpine sh -c 'apk add --no-cache docker-cli openssl >/dev/null 2>&1; python3 /app/dm_agent.py'{docker_reg}"
    )
    one_line = (
        f"# 在目标主机执行即可：自动安装 systemd 守护服务、开启自签 HTTPS 并自动回连上线（1 小时有效）\n"
        f"# 若面板外层 Caddy/Nginx 开启了 Basic Auth 导致 401，请切换「⚡ 离线一键 (systemd)」或放行 /nodes/agent/*\n"
        f"curl -fsSL '{install_url}' | sudo bash"
    )
    offline_script = build_install_shell_script(
        token=tok,
        port=port,
        bind=bind,
        self_signed=use_self_signed,
        register_url=register_url,
        preset_endpoint=raw_ep,
    )
    b64_installer = base64.b64encode(offline_script.encode("utf-8")).decode("ascii")
    offline_systemd_cmd = (
        f"# 100% 离线自包含一键安装（无需从面板下载，完全绕过 Caddy Basic Auth / Cloudflare Access 401）\n"
        f"echo '{b64_installer}' | base64 -d | sudo bash"
    )
    self_signed_cmd = (
        f"# 内置自签 HTTPS 直连（免装 Caddy / Nginx，需在节点配置勾选「信任自签 HTTPS 证书」）\n"
        f"DM_AGENT_TOKEN='{tok}' DM_AGENT_BIND='0.0.0.0' DM_AGENT_PORT='{port}' DM_AGENT_SELF_SIGNED=1 python3 /usr/local/bin/dm_agent.py"
    )
    return {
        "node_id": node_id,
        "node_name": node.get("name", node_id),
        "endpoint": raw_ep,
        "port": port,
        "bind": bind,
        "self_signed": use_self_signed,
        "allow_http": use_lan_http,
        "token_fingerprint": node.get("token_fingerprint", ""),
        "install_url": install_url,
        "register_url": register_url,
        "one_line_cmd": one_line,
        "offline_systemd_cmd": offline_systemd_cmd,
        "docker_cmd": docker_cmd,
        "self_signed_cmd": self_signed_cmd,
    }


def register(m):
    app = m.app

    @app.get("/nodes")
    def nodes_page():
        engine = None
        try:
            engine = m.docker.from_env()
            snap = m.app.extensions["monitor"].snapshot("live") if "monitor" in m.app.extensions else None
            fleet = aggregate_fleet(engine, m.data, local_snapshot=snap)
        except Exception:
            fleet = aggregate_fleet(None, m.data)
        finally:
            if engine:
                engine.close()
        return render_template(
            "nodes.html",
            panel_revision=m.panel_revision,
            fleet=fleet,
            active_node=session.get("active_node", LOCAL_NODE_ID),
        )

    @app.get("/nodes/api/fleet")
    def api_nodes_fleet():
        engine = None
        try:
            engine = m.docker.from_env()
            snap = m.app.extensions["monitor"].snapshot("live") if "monitor" in m.app.extensions else None
            fleet = aggregate_fleet(engine, m.data, local_snapshot=snap)
        except Exception:
            fleet = aggregate_fleet(None, m.data)
        finally:
            if engine:
                engine.close()
        return jsonify(active_node=session.get("active_node", LOCAL_NODE_ID), **fleet)

    @app.post("/nodes/api")
    def api_upsert_node():
        tags = [t.strip() for t in request.form.get("tags", "").replace("，", ",").split(",") if t.strip()]
        insecure_tls = request.form.get("insecure_tls", "0") in ("1", "true", "on", "yes")
        allow_http = request.form.get("allow_http", "0") in ("1", "true", "on", "yes")
        try:
            node, generated_token = upsert_node(
                m.data,
                name=request.form.get("name", ""),
                endpoint=request.form.get("endpoint", ""),
                token=request.form.get("token", ""),
                tags=tags,
                enabled=request.form.get("enabled", "1") in ("1", "true", "on", "yes"),
                node_id=request.form.get("id", ""),
                insecure_tls=insecure_tls,
                allow_http=allow_http,
            )
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        kit = build_deploy_kit(app, m.data, node["id"], origin=_detect_public_origin(request))
        return jsonify(node=node, generated_token=generated_token, deploy_kit=kit, message="远程节点已保存")

    @app.post("/nodes/api/test-endpoint")
    def api_test_node_endpoint():
        endpoint = request.form.get("endpoint", "")
        token = request.form.get("token", "")
        node_id = request.form.get("id", "").strip()
        if not token and node_id:
            try:
                token = _find_remote_node(m.data, node_id).get("token", "")
            except ValueError:
                pass
        insecure_tls = request.form.get("insecure_tls", "0") in ("1", "true", "on", "yes")
        allow_http = request.form.get("allow_http", "0") in ("1", "true", "on", "yes")
        try:
            ok, result = test_agent_endpoint(endpoint, token=token, insecure_tls=insecure_tls, allow_http=allow_http)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        return jsonify(ok=ok, **result), (200 if ok else 409)

    @app.get("/nodes/api/<node_id>/deploy-kit")
    def api_node_deploy_kit(node_id):
        try:
            kit = build_deploy_kit(app, m.data, node_id, origin=_detect_public_origin(request))
        except ValueError as exc:
            return jsonify(message=str(exc)), 404
        return jsonify(ok=True, **kit)

    @app.post("/nodes/api/<node_id>/rotate-token")
    def api_rotate_node_token(node_id):
        try:
            node, new_token = rotate_node_token(m.data, node_id)
            kit = build_deploy_kit(app, m.data, node_id, origin=_detect_public_origin(request))
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        return jsonify(ok=True, node=node, generated_token=new_token, deploy_kit=kit, message="节点 Token 已轮换，请同步更新远程 Agent 并重启")

    @app.get("/nodes/agent/install")
    def api_agent_install():
        signed = request.args.get("t", "").strip()
        if not signed:
            abort(403, "缺少安装签名令牌")
        try:
            data = _install_serializer(app).loads(signed, max_age=3600)
        except BadData:
            abort(403, "安装链接已过期或无效，请在面板重新获取")
        nid = str((data or {}).get("nid") or "")
        try:
            node = _find_remote_node(m.data, nid)
        except ValueError:
            abort(404, "节点不存在")
        origin = str(data.get("origin") or _detect_public_origin(request)).rstrip("/")
        reg_url = f"{origin}/nodes/agent/register?t={signed}" if origin else ""
        script = build_install_shell_script(
            token=node.get("token", ""),
            port=int(data.get("port") or 18443),
            bind=str(data.get("bind") or "0.0.0.0"),
            self_signed=bool(data.get("tls", True)),
            register_url=reg_url,
            preset_endpoint=str(node.get("endpoint") or ""),
        )
        return Response(script, mimetype="text/x-shellscript")

    @app.post("/nodes/agent/register")
    def api_agent_register():
        signed = request.args.get("t", "").strip()
        if not signed:
            return jsonify(ok=False, message="缺少注册签名令牌"), 403
        try:
            data = _install_serializer(app).loads(signed, max_age=3600)
        except BadData:
            return jsonify(ok=False, message="注册令牌已过期或无效"), 403
        nid = str((data or {}).get("nid") or "")
        try:
            node = _find_remote_node(m.data, nid)
        except ValueError:
            return jsonify(ok=False, message="节点不存在"), 404
        auth = request.headers.get("Authorization", "")
        expected = "Bearer " + str(node.get("token") or "")
        if not auth or not secrets.compare_digest(auth.encode(), expected.encode()):
            return jsonify(ok=False, message="Token 验证失败"), 401
        body = request.get_json(silent=True) if request.is_json else {}
        body = body if isinstance(body, dict) else {}
        ep = str(body.get("endpoint") or request.form.get("endpoint") or "").strip()
        if not ep:
            remote_ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "").strip()
            if remote_ip:
                proto = "https" if bool(data.get("tls", True)) else "http"
                port = int(data.get("port") or 18443)
                host_fmt = f"[{remote_ip}]" if ":" in remote_ip else remote_ip
                ep = f"{proto}://{host_fmt}:{port}"
        try:
            updated = register_node_endpoint(
                m.data,
                nid,
                endpoint=ep,
                arch=str(body.get("arch") or request.form.get("arch") or ""),
                agent_version=str(body.get("agent_version") or request.form.get("agent_version") or "1.4"),
            )
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        probed_ok, probe_res = False, {}
        try:
            probed_ok, probe_res = probe_node(m.data, nid)
        except Exception:
            pass
        return jsonify(ok=True, node=updated, probed=probed_ok, probe=probe_res, message="节点已自动注册")

    @app.post("/nodes/api/<node_id>/switch")
    def api_switch_node(node_id):
        valid_ids = {n["id"] for n in list_nodes(m.data)}
        if node_id not in valid_ids:
            abort(404)
        session["active_node"] = node_id
        return jsonify(active_node=node_id, message="已切换当前活动节点")

    @app.post("/nodes/api/<node_id>/probe")
    def api_probe_node(node_id):
        try:
            ok, result = probe_node(m.data, node_id)
        except ValueError as exc:
            return jsonify(message=str(exc)), 404
        return jsonify(ok=ok, **result), (200 if ok else 409)

    def _parse_targets_arg():
        body = request.get_json(silent=True) if request.is_json else {}
        raw = (body or {}).get("targets") if isinstance(body, dict) else None
        if raw is None:
            raw_str = request.form.get("targets", "")
            raw = [x.strip() for x in raw_str.replace("，", ",").split(",") if x.strip()]
        return raw if isinstance(raw, list) else []

    @app.post("/nodes/api/<node_id>/update/scan")
    def api_remote_update_scan(node_id):
        try:
            report = scan_remote_updates(m.data, node_id)
        except ValueError as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 404
        except UnsupportedRemoteUpdate as exc:
            return jsonify(ok=False, status="unsupported", message=str(exc)), 501
        except Exception as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 409
        return jsonify(ok=True, **report)

    @app.post("/nodes/api/<node_id>/update/lydeck")
    def api_remote_update_lydeck(node_id):
        body = request.get_json(silent=True) if request.is_json else {}
        body = body if isinstance(body, dict) else {}
        target_tag = str(body.get("target_tag") or request.form.get("target_tag", "")).strip()
        idem_key = str(body.get("idempotency_key") or request.form.get("idempotency_key", "")).strip()
        try:
            expected = {
                key: str(body.get(key) or request.form.get(key, "")).strip()
                for key in ("container_id", "name", "current_image", "image_id")
            }
            result = update_remote_lydeck(
                m.data, node_id, target_tag=target_tag, idempotency_key=idem_key, expected_panel=expected
            )
        except ValueError as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 404
        except UnsupportedRemoteUpdate as exc:
            return jsonify(ok=False, status="unsupported", message=str(exc)), 501
        except Exception as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 409
        return jsonify(**result)

    @app.post("/nodes/api/<node_id>/update/preview")
    def api_remote_update_preview(node_id):
        try:
            plan = preview_remote_update(m.data, node_id, targets=_parse_targets_arg())
        except ValueError as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 404
        except UnsupportedRemoteUpdate as exc:
            return jsonify(ok=False, status="unsupported", message=str(exc)), 501
        except Exception as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 409
        return jsonify(ok=True, **plan)

    @app.post("/nodes/api/<node_id>/update")
    def api_remote_update(node_id):
        body = request.get_json(silent=True) if request.is_json else {}
        body = body if isinstance(body, dict) else {}
        idem_key = body.get("idempotency_key") or request.form.get("idempotency_key", "")
        plan_token = body.get("plan_token") or request.form.get("plan_token", "")
        raw_tmap = body.get("target_images")
        if raw_tmap is None and request.form.get("target_images"):
            try:
                raw_tmap = json.loads(request.form.get("target_images"))
            except ValueError:
                raw_tmap = None
        allow_caps = bool(body.get("allow_lydeck_caps")) or request.form.get("allow_lydeck_caps") in ("1", "true", "yes")
        # Old open tabs must not bypass the dedicated identity-bound panel path.
        if allow_caps or (isinstance(raw_tmap, dict) and any(_is_lydeck_image(v) for v in raw_tmap.values())):
            return jsonify(ok=False, status="failed",
                           message="LyDeck 面板请重新加载页面，使用独立的安全升级入口"), 409
        try:
            ok, msg, status = trigger_remote_update(
                m.data,
                node_id,
                targets=_parse_targets_arg(),
                idempotency_key=idem_key,
                plan_token=plan_token,
                target_images=raw_tmap if isinstance(raw_tmap, dict) else None,
                allow_lydeck_caps=allow_caps,
            )
        except ValueError as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 404
        except UnsupportedRemoteUpdate as exc:
            return jsonify(ok=False, status="unsupported", message=str(exc)), 501
        except Exception as exc:
            return jsonify(ok=False, status="failed", message=str(exc)), 409
        return jsonify(ok=ok, status=status, message=msg)

    @app.post("/nodes/api/batch-update")
    def api_batch_remote_update():
        body = request.get_json(silent=True) if request.is_json else {}
        body = body if isinstance(body, dict) else {}
        node_ids = body.get("node_ids") or [
            x.strip() for x in request.form.get("node_ids", "").replace("，", ",").split(",") if x.strip()
        ]
        summary = batch_remote_update(m.data, node_ids, targets=_parse_targets_arg())
        return jsonify(ok=True, **summary)

    @app.get("/nodes/api/<node_id>/containers")
    def api_node_containers(node_id):
        engine = None
        try:
            if node_id == LOCAL_NODE_ID:
                engine = m.docker.from_env()
            data = fetch_node_containers(engine, m.data, node_id)
        except ValueError as exc:
            return jsonify(message=str(exc)), 404
        except Exception as exc:
            return jsonify(message=str(exc)), 409
        finally:
            if engine:
                engine.close()
        return jsonify(**data)

    @app.get("/nodes/api/<node_id>/containers/<cid>/logs")
    def api_node_container_logs(node_id, cid):
        engine = None
        try:
            if node_id == LOCAL_NODE_ID:
                engine = m.docker.from_env()
            data = fetch_node_container_logs(engine, m.data, node_id, cid, tail=request.args.get("tail", 100))
        except ValueError as exc:
            status = 404 if "未找到" in str(exc) else 400
            return jsonify(message=str(exc)), status
        except Exception as exc:
            return jsonify(message=str(exc)), 409
        finally:
            if engine:
                engine.close()
        return jsonify(**data)

    @app.get("/nodes/api/<node_id>/containers/<cid>/inspect")
    def api_node_container_inspect(node_id, cid):
        engine = None
        try:
            if node_id == LOCAL_NODE_ID:
                engine = m.docker.from_env()
            data = inspect_node_container(engine, m.data, node_id, cid)
        except ValueError as exc:
            status = 404 if "未找到" in str(exc) else 400
            return jsonify(message=str(exc)), status
        except Exception as exc:
            return jsonify(message=str(exc)), 409
        finally:
            if engine:
                engine.close()
        return jsonify(**data)

    @app.post("/nodes/api/<node_id>/containers/<cid>/<action>")
    def api_node_container_action(node_id, cid, action):
        engine = None
        try:
            if node_id == LOCAL_NODE_ID:
                engine = m.docker.from_env()
            ok, msg = control_node_container(engine, m.data, node_id, cid, action)
        except ValueError as exc:
            status = 404 if "未找到" in str(exc) else 400
            return jsonify(message=str(exc)), status
        except Exception as exc:
            return jsonify(message=str(exc)), 409
        finally:
            if engine:
                engine.close()
        return jsonify(ok=ok, message=msg)

    @app.post("/nodes/api/<node_id>/images/pull")
    def api_node_image_pull(node_id):
        image = request.form.get("image", "")
        if not image and request.is_json:
            image = (request.get_json(silent=True) or {}).get("image", "")
        engine = None
        try:
            if node_id == LOCAL_NODE_ID:
                engine = m.docker.from_env()
            ok, msg = pull_node_image(engine, m.data, node_id, image)
        except ValueError as exc:
            status = 404 if "未找到" in str(exc) else 400
            return jsonify(message=str(exc)), status
        except Exception as exc:
            return jsonify(message=str(exc)), 409
        finally:
            if engine:
                engine.close()
        return jsonify(ok=ok, message=msg)

    @app.post("/nodes/api/<node_id>/delete")
    def api_delete_node(node_id):
        try:
            removed = delete_node(m.data, node_id)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        if not removed:
            abort(404)
        if session.get("active_node") == node_id:
            session["active_node"] = LOCAL_NODE_ID
        return jsonify(message="远程节点已删除")

    @app.get("/nodes/agent/script")
    def api_agent_script():
        return Response(
            agent_script(),
            mimetype="text/x-python",
            headers={"Content-Disposition": 'attachment; filename="dm_agent.py"'},
        )
