import re
import yaml


def _rewrite_port_item(item, target_bind):
    if isinstance(item, dict):
        updated = dict(item)
        if "published" in updated:
            updated["host_ip"] = target_bind
        return updated, True
    if not isinstance(item, str):
        return item, False
    proto = ""
    raw = item.strip()
    if raw.endswith("/tcp") or raw.endswith("/udp"):
        proto = raw[-4:]
        raw = raw[:-4]
    parts = raw.split(":")
    if len(parts) == 3:
        _, host_port, container_port = parts
        return f"{target_bind}:{host_port}:{container_port}{proto}", True
    if len(parts) == 2:
        host_port, container_port = parts
        return f"{target_bind}:{host_port}:{container_port}{proto}", True
    return item, False


def rewrite_spec_bind(spec_text, target_bind):
    if target_bind not in ("127.0.0.1", "0.0.0.0"):
        raise ValueError("绑定模式仅支持 127.0.0.1 或 0.0.0.0")
    data = yaml.safe_load(spec_text)
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise ValueError("Compose 配置缺少有效的 services 定义")
    changed = 0
    for svc in data["services"].values():
        if not isinstance(svc, dict) or not isinstance(svc.get("ports"), list):
            continue
        new_ports = []
        for item in svc["ports"]:
            rewritten, ok = _rewrite_port_item(item, target_bind)
            if ok:
                changed += 1
            new_ports.append(rewritten)
        svc["ports"] = new_ports
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True), changed


def extract_port_endpoints(spec_text):
    data = yaml.safe_load(spec_text) or {}
    services = data.get("services") if isinstance(data, dict) else {}
    endpoints = []
    if not isinstance(services, dict):
        return endpoints
    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        for item in svc.get("ports") or []:
            if isinstance(item, dict):
                host_ip = str(item.get("host_ip") or "0.0.0.0")
                host_port = str(item.get("published") or "")
                target = str(item.get("target") or "")
                if host_port:
                    endpoints.append({"service": svc_name, "host_ip": host_ip, "host_port": host_port, "container_port": target})
            elif isinstance(item, str):
                raw = item.strip().removesuffix("/tcp").removesuffix("/udp")
                parts = raw.split(":")
                if len(parts) == 3:
                    endpoints.append({"service": svc_name, "host_ip": parts[0], "host_port": parts[1], "container_port": parts[2]})
                elif len(parts) == 2:
                    endpoints.append({"service": svc_name, "host_ip": "0.0.0.0", "host_port": parts[0], "container_port": parts[1]})
    return endpoints


def build_proxy_snippets(endpoints, domain="app.example.com", ssh_host="161.33.15.27"):
    clean_domain = re.sub(r"[^A-Za-z0-9.:-]", "", (domain or "").strip()) or "app.example.com"
    if not endpoints:
        return {"caddy": "# 当前项目未发布宿主机端口", "nginx": "# 当前项目未发布宿主机端口", "ssh": "# 当前项目未发布宿主机端口"}
    primary = endpoints[0]
    hp = primary["host_port"]
    upstream = f"127.0.0.1:{hp}"
    caddy = f"{clean_domain} {{\n  reverse_proxy {upstream}\n}}"
    nginx = (
        f"server {{\n"
        f"  listen 80;\n"
        f"  server_name {clean_domain};\n"
        f"  location / {{\n"
        f"    proxy_pass http://{upstream};\n"
        f"    proxy_set_header Host $host;\n"
        f"    proxy_set_header X-Real-IP $remote_addr;\n"
        f"    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        f"    proxy_set_header X-Forwarded-Proto $scheme;\n"
        f"    proxy_http_version 1.1;\n"
        f"    proxy_set_header Upgrade $http_upgrade;\n"
        f"    proxy_set_header Connection \"upgrade\";\n"
        f"  }}\n"
        f"}}"
    )
    forwards = " ".join(f"-L {ep['host_port']}:127.0.0.1:{ep['host_port']}" for ep in endpoints[:4])
    ssh = f"ssh -N {forwards} ubuntu@{ssh_host}"
    return {"caddy": caddy, "nginx": nginx, "ssh": ssh}


def register(m):
    from flask import abort, flash, jsonify, redirect, request, url_for

    app = m.app

    @app.get("/project/<project>/access-info")
    def get_project_access_info(project):
        with m.status_db() as conn:
            row = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
        if not row:
            return jsonify({"managed": False, "bind_mode": "none", "ports": [], "snippets": {}})
        _, spec_text = row
        endpoints = extract_port_endpoints(spec_text)
        ips = {ep["host_ip"] for ep in endpoints}
        if not endpoints:
            bind_mode = "none"
        elif ips == {"127.0.0.1"}:
            bind_mode = "127.0.0.1"
        elif ips == {"0.0.0.0"}:
            bind_mode = "0.0.0.0"
        else:
            bind_mode = "mixed"
        domain = request.args.get("domain") or "app.example.com"
        ssh_host = (request.host or "").split(":")[0]
        if not ssh_host or ssh_host in ("127.0.0.1", "localhost"):
            ssh_host = "your-server-ip"
        return jsonify({
            "managed": True,
            "bind_mode": bind_mode,
            "ports": endpoints,
            "snippets": build_proxy_snippets(endpoints, domain=domain, ssh_host=ssh_host),
        })

    @app.post("/project/<project>/bind-mode")
    def post_project_bind_mode(project):
        target_bind = request.form.get("bind_mode", "").strip()
        if target_bind not in ("127.0.0.1", "0.0.0.0"):
            abort(400, "绑定模式仅支持 127.0.0.1 或 0.0.0.0")
        with m.operations, m.status_db() as conn:
            row = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
            if not row:
                abort(404, "仅支持切换面板托管项目的访问绑定策略")
            port, spec_text = row
            updated_spec, changed = rewrite_spec_bind(spec_text, target_bind)
            if changed == 0:
                abort(400, "当前项目未包含可切换的发布端口")
            m.deploy(project, port, updated_spec, pull=False)
            conn.execute("UPDATE managed SET spec=? WHERE project=?", (updated_spec, project))
        msg = (
            "已切换为 0.0.0.0 全网卡监听，请确认服务器防火墙策略已按需限制"
            if target_bind == "0.0.0.0"
            else "已收紧为 127.0.0.1 仅本机监听（推荐配合反代或 SSH 转发）"
        )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": True, "bind_mode": target_bind, "message": msg})
        flash(msg, "success")
        return redirect(url_for("project_detail", project=project, tab="containers"))
