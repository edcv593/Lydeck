"""Multi-host Docker management, lightweight remote Agent protocol, and multi-node aggregation (R75–R77 + v1.2 Pro)."""
import hashlib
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
from flask import abort, jsonify, render_template, request, session, Response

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


def _validate_agent_url(url):
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("远程 Agent 地址必须使用 HTTPS 且不含内嵌凭据")
    return parsed.geturl().rstrip("/")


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
            "summary": n.get("summary") or {},
        }
        supported, reason = remote_update_support(item)
        item["remote_update_supported"] = supported
        item["remote_update_reason"] = reason
        remote.append(item)
    return [local_node, *remote]


def upsert_node(data_dir, name, endpoint, token="", tags=None, enabled=True, node_id=""):
    name = str(name or "").strip()
    if not name:
        raise ValueError("节点名称不能为空")
    clean_url = _validate_agent_url(endpoint)
    nodes = _load_nodes_raw(data_dir)
    nid = str(node_id or "").strip() or f"node-{uuid.uuid4().hex[:10]}"
    if nid == LOCAL_NODE_ID:
        raise ValueError("不能覆盖内置本机节点")
    existing = next((x for x in nodes if x.get("id") == nid), None)
    clean_token = str(token or "").strip() or (existing.get("token", "") if existing else "")
    if not clean_token:
        clean_token = secrets.token_urlsafe(24)
    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:10]
    record = {
        "id": nid,
        "name": name[:64],
        "endpoint": clean_url,
        "token": clean_token,
        "token_fingerprint": hashlib.sha256(clean_token.encode()).hexdigest()[:12],
        "tags": clean_tags,
        "enabled": bool(enabled),
        "status": existing.get("status", "unknown") if existing else "unknown",
        "last_seen": existing.get("last_seen", 0) if existing else 0,
        "summary": existing.get("summary", {}) if existing else {},
    }
    nodes = [x for x in nodes if x.get("id") != nid]
    nodes.append(record)
    _atomic_write(Path(data_dir) / NODES_FILE, nodes)
    safe = next(x for x in list_nodes(data_dir) if x["id"] == nid)
    return safe, clean_token if not existing else ""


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
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(node["endpoint"] + "/summary", headers=headers, timeout=6, allow_redirects=False)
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
        return False, {"status": "offline", "message": f"连接失败: {type(exc).__name__}"}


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
            headers=headers,
            json={"targets": clean_targets},
            timeout=20,
            allow_redirects=False,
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


def trigger_remote_update(data_dir, node_id, targets=None, idempotency_key="", plan_token="", backup=True):
    """Execute remote update with duplicate guard, fault classification, and rollback reporting (R90-R92)."""
    if node_id == LOCAL_NODE_ID:
        return True, "本机节点请在镜像更新中心执行更新", "unsupported"
    node = _find_remote_node(data_dir, node_id)
    summary = node.get("summary") or {}
    caps = summary.get("capabilities")
    if isinstance(caps, dict) and caps.get("remote_update") is False:
        _supported, reason = remote_update_support(node)
        raise UnsupportedRemoteUpdate(reason)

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
        try:
            resp = requests.post(
                node["endpoint"] + "/update",
                headers=headers,
                json=req_body,
                timeout=300,
                allow_redirects=False,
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
        "name": name,
        "image": str(item.get("image") or item.get("Image") or ""),
        "state": state,
        "status": str(item.get("status") or item.get("Status") or state),
        "ports": str(item.get("ports") or item.get("Ports") or ""),
        "project": str(item.get("project") or ""),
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
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(node["endpoint"] + "/containers", headers=headers, timeout=8, allow_redirects=False)
    except Exception as exc:
        raise RuntimeError(f"连接远程节点失败: {type(exc).__name__}") from exc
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
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(
            f"{node['endpoint']}/containers/{clean_cid}/logs",
            params={"tail": tail_n},
            headers=headers,
            timeout=15,
            allow_redirects=False,
        )
    except Exception as exc:
        raise RuntimeError(f"连接远程节点失败: {type(exc).__name__}") from exc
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
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.get(
            f"{node['endpoint']}/containers/{clean_cid}/inspect",
            headers=headers,
            timeout=15,
            allow_redirects=False,
        )
    except Exception as exc:
        raise RuntimeError(f"连接远程节点失败: {type(exc).__name__}") from exc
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
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Accept": "application/json"}
    try:
        resp = requests.post(
            f"{node['endpoint']}/containers/{clean_cid}/{clean_action}",
            headers=headers,
            timeout=20,
            allow_redirects=False,
        )
    except Exception as exc:
        raise RuntimeError(f"连接远程节点失败: {type(exc).__name__}") from exc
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
    try:
        resp = requests.post(
            f"{node['endpoint']}/images/pull",
            headers=headers,
            json={"image": clean_image},
            timeout=60,
            allow_redirects=False,
        )
    except Exception as exc:
        raise RuntimeError(f"连接远程节点失败: {type(exc).__name__}") from exc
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
"""Docker Manger Lightweight Remote Agent v1.4 (HTTPS reverse-proxy recommended)."""
import hmac, json, os, platform, re, subprocess, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TOKEN = os.environ["DM_AGENT_TOKEN"]
PORT = int(os.getenv("DM_AGENT_PORT", "18443"))
BIND = os.getenv("DM_AGENT_BIND", "127.0.0.1")
AGENT_VERSION = "1.4"
CAPABILITIES = {"containers": True, "images_pull": True, "remote_update": True, "logs": True, "inspect": True}
_UPDATE_JOBS = {}
_CID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_IMG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")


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
        subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=120)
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


def _build_run_cmd(info, cname, image_ref):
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


def _checked(args, timeout=30):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(args[0])
    return result.stdout.strip()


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


def _execute_updates(targets, backup=True):
    if not _update_lock.acquire(False):
        return 409, {"ok": False, "status": "busy", "message": "节点正在更新"}
    try:
        return _update_batch(targets, backup)
    finally:
        _update_lock.release()


def _update_batch(targets, backup):
    matched = _match_targets(targets)
    if not matched:
        return 400, {"ok": False, "status": "failed", "message": "未找到匹配的更新目标容器"}
    results = []
    for cid, name, image, _svc in matched:
        token = uuid.uuid4().hex
        saved = name + "-rollback-" + token
        candidate = "dm-candidate-" + token
        new = None
        touched = False
        stage = "原容器校验"
        try:
            info = _inspect_container(cid)
            old = info["Id"]
            if not re.fullmatch("[0-9a-f]{64}", old) or not old.startswith(cid) or info["Name"] != "/" + name:
                raise ValueError()
            host = info["HostConfig"]
            if not info["State"]["Running"] or host.get("AutoRemove") or host.get("VolumesFrom"):
                raise ValueError()
            stage = "挂载及网络兼容性检查"
            if len(info.get("NetworkSettings", {}).get("Networks", {})) > 1:
                raise ValueError()
            if any(host.get(k) for k in ("Privileged", "Devices", "DeviceRequests", "CapAdd", "Memory", "NanoCpus", "CpuQuota")):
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
                    json.dump({"name": name, "id": old, "image": image, "image_id": info["Image"], "backup": saved}, fh)
            stage = "拉取镜像"
            _checked(["pull", image], 120)
            stage = "创建候选容器"
            created = _checked(_build_run_cmd(info, candidate, image)[1:], 45)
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
            if current["Name"] != "/" + name or not current["State"]["Running"]:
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
        except Exception:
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
            return 409, {"ok": False, "status": "failed", "rolled_back": restored, "results": results,
                         "message": f"{name} {stage}失败，{note}"}
        try:
            _checked(["rm", old])
        except Exception:
            return 409, {"ok": False, "status": "cleanup_pending", "rolled_back": False,
                         "message": f"{name} 新容器已运行，原容器 {old[:12]} 清理未确认", "results": results}
        results.append({"name": name, "image": image, "status": "succeeded"})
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
            out = []
            for c in items:
                labels = _parse_labels(c.get("Labels", ""))
                out.append({
                    "id": str(c.get("ID", ""))[:12],
                    "name": str(c.get("Names", "")).lstrip("/"),
                    "image": str(c.get("Image", "")),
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
            idem_key = str(body.get("idempotency_key") or "").strip()
            if idem_key and idem_key in _UPDATE_JOBS:
                code, prev = _UPDATE_JOBS[idem_key]
                return self._send(code, prev)
            code, res = _execute_updates(targets, backup=bool(body.get("backup", True)))
            if idem_key:
                _UPDATE_JOBS[idem_key] = (code, res)
            return self._send(code, res)
        if self.path == "/images/pull":
            body = self._read_json()
            image = str(body.get("image", "")).strip()
            if not image or image.startswith("-") or not _IMG_RE.match(image):
                return self._send(400, {"message": "invalid image reference"})
            res = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=120)
            if res.returncode != 0:
                return self._send(409, {"message": (res.stderr or res.stdout or "pull failed").strip()[-300:]})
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
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
'''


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
        try:
            node, generated_token = upsert_node(
                m.data,
                name=request.form.get("name", ""),
                endpoint=request.form.get("endpoint", ""),
                token=request.form.get("token", ""),
                tags=tags,
                enabled=request.form.get("enabled", "1") in ("1", "true", "on", "yes"),
                node_id=request.form.get("id", ""),
            )
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        return jsonify(node=node, generated_token=generated_token, message="远程节点已保存")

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
        try:
            ok, msg, status = trigger_remote_update(
                m.data,
                node_id,
                targets=_parse_targets_arg(),
                idempotency_key=idem_key,
                plan_token=plan_token,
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
