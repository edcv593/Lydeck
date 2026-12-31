"""Compose live port-conflict diagnostics, draft-vs-running diff, and multi-container aggregated logs."""
from contextlib import closing
import re
import yaml
from flask import Response, abort, jsonify, request

import ports as host_ports

_PORT_STR_RE = re.compile(r"^(?:(?:\[[^\]]+\]|[^:\s/]+):)?(\d{1,5})(?:-\d{1,5})?:\d{1,5}(?:-\d{1,5})?(?:/(?:tcp|udp))?$", re.I)
_LINE_PORT_RE = re.compile(r"""^\s*-\s*['"]?(?:(?:\[[^\]]+\]|[^:\s/'"]+):)?(\d{1,5})(?:-\d{1,5})?:\d{1,5}""")
_LINE_PUB_RE = re.compile(r"""^\s*(?:-\s*)?published\s*:\s*['"]?(\d{1,5})['"]?""")
_TS_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)\s?(.*)$")


def _parse_host_port(entry):
    if isinstance(entry, dict):
        pub = entry.get("published")
        if pub is not None and str(pub).strip().isdigit():
            return int(str(pub).strip())
        return None
    raw = str(entry or "").strip()
    m = _PORT_STR_RE.match(raw)
    if m:
        return int(m.group(1))
    return None


def _locate_port_lines(raw_yaml):
    """Map (service_name, host_port) -> queue of 1-based line numbers in raw YAML."""
    lines = str(raw_yaml or "").splitlines()
    positions = {}
    in_services = False
    services_indent = -1
    cur_svc = ""
    svc_indent = -1
    in_ports = False
    ports_indent = -1
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if not in_services:
            if stripped == "services:":
                in_services = True
                services_indent = indent
            continue
        if indent <= services_indent and not stripped.startswith("-"):
            in_services = False
            cur_svc = ""
            in_ports = False
            continue
        if not cur_svc or (indent == svc_indent and stripped.endswith(":") and not stripped.startswith("-")):
            if stripped.endswith(":") and not stripped.startswith("-"):
                cur_svc = stripped[:-1].strip().strip("'\"")
                svc_indent = indent
                in_ports = False
                continue
        if cur_svc:
            if indent <= svc_indent and stripped.endswith(":") and not stripped.startswith("-"):
                cur_svc = stripped[:-1].strip().strip("'\"")
                svc_indent = indent
                in_ports = False
                continue
            if stripped == "ports:":
                in_ports = True
                ports_indent = indent
                continue
            if in_ports:
                if indent <= ports_indent and not stripped.startswith("-"):
                    in_ports = False
                    continue
                m = _LINE_PORT_RE.match(line) or _LINE_PUB_RE.match(line)
                if m:
                    p = int(m.group(1))
                    positions.setdefault((cur_svc, p), []).append(idx)
    return positions


def extract_yaml_host_ports(raw_yaml, doc=None):
    if doc is None:
        doc = yaml.safe_load(raw_yaml) if str(raw_yaml or "").strip() else {}
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict):
        return []
    line_map = _locate_port_lines(raw_yaml)
    out = []
    for svc, cfg in services.items():
        if not isinstance(cfg, dict):
            continue
        for entry in cfg.get("ports") or []:
            hp = _parse_host_port(entry)
            if hp is None:
                continue
            queue = line_map.get((str(svc), hp)) or []
            line_no = queue.pop(0) if queue else 1
            out.append({"service": str(svc), "host_port": hp, "line": line_no, "raw": str(entry)})
    return out


def _env_keys_from_spec(env_spec):
    keys = set()
    if isinstance(env_spec, dict):
        keys.update(str(k).strip() for k in env_spec.keys() if str(k).strip())
    elif isinstance(env_spec, list):
        for item in env_spec:
            s = str(item or "").strip()
            if s:
                keys.add(s.split("=", 1)[0].strip())
    return keys


def _mount_targets_from_spec(vol_spec):
    targets = set()
    for item in vol_spec or []:
        if isinstance(item, dict):
            t = str(item.get("target") or "").strip()
            if t:
                targets.add(t)
        else:
            parts = str(item or "").split(":")
            if len(parts) >= 2 and parts[1].strip():
                targets.add(parts[1].strip())
    return targets


def _container_ports(container):
    out = set()
    attrs = getattr(container, "attrs", None) or {}
    for bindings in ((attrs.get("HostConfig") or {}).get("PortBindings") or {}).values():
        for b in bindings or []:
            hp = str((b or {}).get("HostPort") or "")
            if hp.isdigit():
                out.add(int(hp))
    return out


def _container_env_keys(container):
    attrs = getattr(container, "attrs", None) or {}
    env = (attrs.get("Config") or {}).get("Env") or []
    return {str(e).split("=", 1)[0].strip() for e in env if str(e or "").strip()}


def _container_mount_targets(container):
    attrs = getattr(container, "attrs", None) or {}
    return {
        str(mt.get("Destination") or "").strip()
        for mt in (attrs.get("Mounts") or [])
        if isinstance(mt, dict) and str(mt.get("Destination") or "").strip()
    }


def _project_containers_by_service(client, project):
    found = {}
    for c in client.containers.list(all=True):
        labels = getattr(c, "labels", None) or ((getattr(c, "attrs", None) or {}).get("Config") or {}).get("Labels") or {}
        if labels.get("com.docker.compose.project") == project:
            svc = labels.get("com.docker.compose.service") or getattr(c, "name", "")
            found[str(svc)] = c
    return found


def diagnose_compose(m, project, raw_yaml):
    """Analyze Compose YAML for host-port conflicts/advisories and structured diff vs running containers."""
    try:
        doc = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        return {
            "ok": False,
            "error": str(getattr(exc, "problem", None) or exc),
            "line": (mark.line + 1) if mark else 1,
            "ports": [],
            "runtime_diff": [],
        }
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        return {
            "ok": False,
            "error": "Compose 配置缺少有效的 services 定义",
            "line": 1,
            "ports": [],
            "runtime_diff": [],
        }

    services = doc["services"]
    extracted_ports = extract_yaml_host_ports(raw_yaml, doc=doc)
    port_issues = []
    runtime_diff = []

    with closing(m.docker.from_env(timeout=8)) as client, m.status_db() as conn:
        own_containers = _project_containers_by_service(client, project)
        own_names = {getattr(c, "name", "") for c in own_containers.values()}
        own_ports = set()
        for c in own_containers.values():
            own_ports.update(_container_ports(c))

        all_owners = host_ports.reserved_details(client, conn)
        other_owners = {}
        for p, owner in all_owners.items():
            if owner == f"项目 {project}":
                continue
            if any(owner == f"容器 {n}" for n in own_names if n):
                continue
            if p in own_ports and owner.startswith("宿主机监听"):
                continue
            other_owners[p] = owner

        used_for_suggest = set(all_owners.keys()) | {item["host_port"] for item in extracted_ports}
        seen_in_yaml = {}
        for item in extracted_ports:
            p = item["host_port"]
            advisory = None
            if p in seen_in_yaml:
                advisory = {
                    "level": "error",
                    "reason": f"端口 {p} 在当前 Compose 中重复声明（与服务 {seen_in_yaml[p]} 冲突）",
                }
            else:
                seen_in_yaml[p] = item["service"]
                advisory = host_ports.port_advisory(p, other_owners)
            if advisory:
                suggested = None
                try:
                    picked = host_ports.pick_random_ports(used_for_suggest, count=1, probe_loopback=False)
                    if picked:
                        suggested = picked[0]
                        used_for_suggest.add(suggested)
                except ValueError:
                    suggested = None
                port_issues.append({
                    "service": item["service"],
                    "host_port": p,
                    "line": item["line"],
                    "level": advisory["level"],
                    "reason": advisory["reason"],
                    "suggested_port": suggested,
                })

        # Structured diff vs currently running containers (never exposing secrets or host paths)
        for svc, cfg in services.items():
            if not isinstance(cfg, dict):
                continue
            svc_name = str(svc)
            running = own_containers.get(svc_name)
            new_image = str(cfg.get("image") or "").strip()
            new_ports = sorted({hp for hp in (_parse_host_port(e) for e in (cfg.get("ports") or [])) if hp is not None})
            if running is None:
                runtime_diff.append({
                    "service": svc_name,
                    "field": "服务",
                    "action": "新增",
                    "detail": f"将创建新容器（镜像 {new_image or '未指定'}）",
                })
                continue
            cur_image = str(((running.attrs or {}).get("Config") or {}).get("Image") or "").strip()
            if new_image and cur_image and new_image != cur_image:
                runtime_diff.append({
                    "service": svc_name,
                    "field": "镜像",
                    "action": "变更",
                    "detail": f"{cur_image} → {new_image}",
                })
            cur_ports = sorted(_container_ports(running))
            if new_ports != cur_ports:
                added_p = sorted(set(new_ports) - set(cur_ports))
                removed_p = sorted(set(cur_ports) - set(new_ports))
                parts = []
                if added_p:
                    parts.append("新增 " + ", ".join(map(str, added_p)))
                if removed_p:
                    parts.append("移除 " + ", ".join(map(str, removed_p)))
                runtime_diff.append({
                    "service": svc_name,
                    "field": "端口",
                    "action": "变更",
                    "detail": "；".join(parts) or f"{cur_ports} → {new_ports}",
                })
            new_targets = _mount_targets_from_spec(cfg.get("volumes"))
            cur_targets = _container_mount_targets(running)
            added_m = sorted(new_targets - cur_targets)
            removed_m = sorted(cur_targets - new_targets)
            if added_m or removed_m:
                parts = []
                if added_m:
                    parts.append("新增挂载 " + ", ".join(added_m[:4]))
                if removed_m:
                    parts.append("移除挂载 " + ", ".join(removed_m[:4]))
                runtime_diff.append({
                    "service": svc_name,
                    "field": "挂载",
                    "action": "变更",
                    "detail": "；".join(parts),
                })
            new_env_keys = _env_keys_from_spec(cfg.get("environment"))
            cur_env_keys = _container_env_keys(running)
            added_e = sorted(new_env_keys - cur_env_keys)
            if added_e:
                runtime_diff.append({
                    "service": svc_name,
                    "field": "环境变量",
                    "action": "新增键",
                    "detail": "新增键：" + ", ".join(added_e[:6]) + (f" 等 {len(added_e)} 项" if len(added_e) > 6 else ""),
                })

        for svc_name in sorted(set(own_containers.keys()) - {str(s) for s in services.keys()}):
            runtime_diff.append({
                "service": svc_name,
                "field": "服务",
                "action": "移除",
                "detail": "当前运行中的容器在草稿中已不存在",
            })

    return {
        "ok": True,
        "ports": port_issues,
        "runtime_diff": runtime_diff,
        "checked_ports": len(extracted_ports),
    }


def aggregated_project_logs(m, project, tail=120):
    """Fetch and chronologically merge logs across all containers in a Compose project."""
    try:
        per_tail = max(20, min(500, int(tail or 120)))
    except (TypeError, ValueError):
        per_tail = 120
    entries = []
    max_total = 262144
    total_bytes = 0
    with closing(m.docker.from_env(timeout=10)) as client:
        by_svc = _project_containers_by_service(client, project)
        if not by_svc:
            return None
        per_cap = max(16384, max_total // max(1, len(by_svc)))
        for svc, container in sorted(by_svc.items()):
            stream = container.logs(tail=per_tail, stream=True, follow=False, timestamps=True)
            buf = bytearray()
            try:
                for chunk in stream:
                    rem = min(per_cap - len(buf), max_total - total_bytes)
                    if rem <= 0:
                        break
                    piece = chunk[:rem]
                    buf.extend(piece)
                    total_bytes += len(piece)
            finally:
                stream.close()
            text = buf.decode("utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines()):
                m_ts = _TS_PREFIX_RE.match(line)
                if m_ts:
                    ts, body = m_ts.group(1), m_ts.group(2)
                    entries.append((ts, svc, idx, f"{ts} [{svc}] {body}"))
                else:
                    entries.append(("", svc, idx, f"[{svc}] {line}"))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return "\n".join(item[3] for item in entries) + ("\n" if entries else "")


def register(m):
    @m.app.post("/workbench/project/<project>/compose-diagnose")
    def project_compose_diagnose(project):
        raw = request.form.get("compose")
        if raw is None and request.is_json:
            raw = (request.get_json(silent=True) or {}).get("compose", "")
        if not str(raw or "").strip():
            return jsonify(ok=False, error="Compose 内容为空", ports=[], runtime_diff=[]), 400
        try:
            res = diagnose_compose(m, project, str(raw))
        except Exception:
            return jsonify(ok=False, error="暂时无法连接 Docker 进行端口与运行态校验", ports=[], runtime_diff=[]), 503
        return jsonify(**res), (200 if res.get("ok") else 400)

    @m.app.get("/workbench/project/<project>/logs")
    def project_logs(project):
        try:
            text = aggregated_project_logs(m, project, tail=request.args.get("tail", 120))
        except Exception:
            abort(503)
        if text is None:
            abort(404)
        return Response(text, mimetype="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})
