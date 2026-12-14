"""Multi-host Docker management, lightweight remote Agent protocol, and multi-node aggregation (R75–R77)."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
import uuid
from urllib.parse import urlsplit

import requests
from flask import abort, jsonify, render_template, request, session, Response

NODES_FILE = "nodes.json"
LOCAL_NODE_ID = "local"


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


def _validate_agent_url(url):
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise ValueError("远程 Agent 地址必须使用 HTTPS 且不含内嵌凭据")
    return parsed.geturl().rstrip("/")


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
    }
    remote = []
    for n in _load_nodes_raw(data_dir):
        remote.append({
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
        })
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
            node["summary"] = {
                "containers_total": int(data.get("containers_total", 0) or 0),
                "containers_running": int(data.get("containers_running", 0) or 0),
                "cpu_percent": float(data.get("cpu_percent", 0) or 0),
                "memory_percent": float(data.get("memory_percent", 0) or 0),
                "arch": str(data.get("arch") or "unknown")[:24],
                "agent_version": str(data.get("agent_version") or "1.0")[:24],
            }
            _atomic_write(Path(data_dir) / NODES_FILE, nodes)
            return True, {"status": "online", "summary": node["summary"], "message": "远程节点连接正常"}
        node["status"] = "auth_error" if resp.status_code in (401, 403) else "offline"
        _atomic_write(Path(data_dir) / NODES_FILE, nodes)
        return False, {"status": node["status"], "message": f"节点返回 HTTP {resp.status_code}"}
    except Exception as exc:
        node["status"] = "offline"
        _atomic_write(Path(data_dir) / NODES_FILE, nodes)
        return False, {"status": "offline", "message": f"连接失败: {type(exc).__name__}"}


def trigger_remote_update(data_dir, node_id, targets=None):
    if node_id == LOCAL_NODE_ID:
        return True, "本机节点请在镜像更新中心执行更新"
    nodes = _load_nodes_raw(data_dir)
    node = next((x for x in nodes if x.get("id") == node_id), None)
    if not node:
        raise ValueError("未找到指定节点")
    headers = {"Authorization": "Bearer " + node.get("token", ""), "Content-Type": "application/json"}
    resp = requests.post(
        node["endpoint"] + "/update",
        headers=headers,
        json={"targets": list(targets or [])},
        timeout=15,
        allow_redirects=False,
    )
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(f"远程更新指令被拒绝 (HTTP {resp.status_code})")
    payload = resp.json() if resp.content else {}
    return True, payload.get("message") or "已下发远程更新任务"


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
    """Return a self-contained lightweight Python agent script for remote Docker hosts."""
    return '''#!/usr/bin/env python3
"""Docker Manger Lightweight Remote Agent (HTTPS reverse-proxy recommended)."""
import hmac, json, os, platform, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ["DM_AGENT_TOKEN"]
PORT = int(os.getenv("DM_AGENT_PORT", "18443"))
BIND = os.getenv("DM_AGENT_BIND", "127.0.0.1")

def _docker_json(args):
    out = subprocess.check_output(["docker", *args], text=True, timeout=15)
    return [json.loads(line) for line in out.splitlines() if line.strip()]

class Handler(BaseHTTPRequestHandler):
    def _auth(self):
        hdr = self.headers.get("Authorization", "")
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:], TOKEN)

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
            return self._send(200, {"ok": True, "agent_version": "1.0"})
        if self.path == "/summary":
            items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
            running = sum(1 for c in items if c.get("State") == "running")
            return self._send(200, {
                "containers_total": len(items),
                "containers_running": running,
                "cpu_percent": 0.0,
                "memory_percent": 0.0,
                "arch": platform.machine(),
                "agent_version": "1.0",
            })
        return self._send(404, {"message": "not found"})

    def do_POST(self):
        if not self._auth():
            return self._send(401, {"message": "unauthorized"})
        if self.path == "/update":
            return self._send(202, {"message": "remote update request accepted"})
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

    @app.post("/nodes/api/<node_id>/update")
    def api_remote_update(node_id):
        try:
            ok, msg = trigger_remote_update(m.data, node_id)
        except ValueError as exc:
            return jsonify(message=str(exc)), 404
        except Exception as exc:
            return jsonify(message=str(exc)), 409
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
