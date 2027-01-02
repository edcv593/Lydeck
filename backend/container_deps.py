"""Container dependency and relation analyzer (zero host-path leakage)."""
from pathlib import PurePosixPath

DEFAULT_NETWORKS = {"bridge", "host", "none", "default"}
RELATION_LABELS = {
    "compose_depends_on": "Compose 依赖",
    "shared_network_ns": "共享网络命名空间",
    "volumes_from": "共享挂载源",
    "links": "容器 Link",
    "compose_peer": "同项目服务",
    "shared_network": "同网络互联",
    "shared_volume": "共享数据卷",
}


def parse_depends_on_label(raw_label):
    """Parse `com.docker.compose.depends_on` label values safely."""
    out = []
    seen = set()
    for part in str(raw_label or "").split(","):
        item = part.strip()
        if not item:
            continue
        fields = item.split(":")
        svc = fields[0].strip()
        condition = fields[1].strip() if len(fields) >= 2 and fields[1].strip() else "service_started"
        required = True
        if len(fields) >= 3:
            required = fields[2].strip().lower() != "false"
        if not svc or svc in seen:
            continue
        seen.add(svc)
        out.append({"service": svc, "condition": condition, "required": required})
    return out


def _container_name(entry):
    names = entry.get("Names") or []
    if names:
        return str(names[0]).lstrip("/")
    return str(entry.get("Name") or entry.get("Id") or "")[:12].lstrip("/")


def _container_state(entry):
    state = entry.get("State")
    if isinstance(state, dict):
        return str(state.get("Status") or "unknown")
    return str(state or "unknown")


def _extract_node(entry):
    labels = entry.get("Labels") or (entry.get("Config") or {}).get("Labels") or {}
    cid = str(entry.get("Id") or "")
    name = _container_name(entry)
    project = str(labels.get("com.docker.compose.project") or "").strip()
    service = str(labels.get("com.docker.compose.service") or "").strip()
    hc = entry.get("HostConfig") or {}
    ns_nets = (entry.get("NetworkSettings") or {}).get("Networks") or {}
    mounts = entry.get("Mounts") or []
    named_vols = set()
    bind_sources = {}
    for m in mounts:
        mtype = m.get("Type")
        if mtype == "volume" and m.get("Name"):
            named_vols.add(str(m["Name"]))
        elif mtype == "bind" and m.get("Source"):
            # Internal comparison key only; NEVER expose raw host source path in output.
            src = str(m["Source"]).rstrip("/")
            dst = str(m.get("Destination") or "")
            label = PurePosixPath(dst).name or "bind"
            bind_sources[src] = f"挂载点 /{label}" if label != "bind" else "共享绑定挂载"
    return {
        "id": cid,
        "name": name,
        "state": _container_state(entry),
        "project": project,
        "service": service,
        "depends_on": parse_depends_on_label(labels.get("com.docker.compose.depends_on")),
        "network_mode": str(hc.get("NetworkMode") or ""),
        "volumes_from": [str(x).strip() for x in (hc.get("VolumesFrom") or []) if str(x).strip()],
        "links": [str(x).strip() for x in (hc.get("Links") or []) if str(x).strip()],
        "networks": {k for k in ns_nets.keys() if k and k not in DEFAULT_NETWORKS},
        "named_volumes": named_vols,
        "bind_sources": bind_sources,
    }


def _match_node(ref, by_id, by_name):
    token = str(ref or "").strip().lstrip("/")
    if not token:
        return None
    if token in by_id:
        return by_id[token]
    if token in by_name:
        return by_name[token]
    # Prefix match for short container IDs (>= 12 chars)
    if len(token) >= 12:
        for cid, node in by_id.items():
            if cid.startswith(token):
                return node
    return None


def _rel_item(node, relation, detail=""):
    return {
        "id": node["id"],
        "name": node["name"],
        "state": node["state"],
        "project": node["project"],
        "service": node["service"],
        "relation": relation,
        "label": RELATION_LABELS.get(relation, relation),
        "detail": detail,
    }


def _dedupe_relations(items):
    seen = set()
    out = []
    for item in items:
        key = (item["id"], item["relation"], item["detail"])
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return sorted(out, key=lambda x: (x["relation"], x["name"].casefold()))


def build_dependencies(target_attrs, all_containers):
    """Build upstream, downstream, peer, and missing-ref dependency metadata for one container."""
    target = _extract_node(target_attrs or {})
    nodes_by_id = {}
    for entry in all_containers or []:
        node = _extract_node(entry)
        if not node["id"]:
            continue
        if node["id"] == target["id"]:
            # Prefer full inspect attrs for the target container.
            nodes_by_id[node["id"]] = target
        else:
            nodes_by_id[node["id"]] = node
    nodes_by_id.setdefault(target["id"], target)

    by_name = {n["name"]: n for n in nodes_by_id.values() if n["name"]}
    by_proj_svc = {
        (n["project"], n["service"]): n
        for n in nodes_by_id.values()
        if n["project"] and n["service"]
    }

    upstream = []
    downstream = []
    missing_refs = []

    # 1. Target's own upstream dependencies
    for dep in target["depends_on"]:
        svc = dep["service"]
        cond = dep["condition"]
        req_txt = "必需" if dep["required"] else "可选"
        peer = by_proj_svc.get((target["project"], svc)) if target["project"] else None
        if peer and peer["id"] != target["id"]:
            upstream.append(_rel_item(peer, "compose_depends_on", f"{cond} · {req_txt}"))
        elif target["project"]:
            missing_refs.append({
                "relation": "compose_depends_on",
                "label": RELATION_LABELS["compose_depends_on"],
                "target": svc,
                "detail": f"同项目未找到服务 {svc}（{cond}）",
            })

    if target["network_mode"].startswith("container:"):
        net_ref = target["network_mode"].split(":", 1)[1].strip()
        peer = _match_node(net_ref, nodes_by_id, by_name)
        if peer and peer["id"] != target["id"]:
            upstream.append(_rel_item(peer, "shared_network_ns", "复用对方网络栈"))
        else:
            missing_refs.append({
                "relation": "shared_network_ns",
                "label": RELATION_LABELS["shared_network_ns"],
                "target": net_ref,
                "detail": f"network_mode 引用的容器 {net_ref} 不存在",
            })

    for vf in target["volumes_from"]:
        ref = vf.split(":", 1)[0].strip()
        mode = vf.split(":", 1)[1].strip() if ":" in vf else "rw"
        peer = _match_node(ref, nodes_by_id, by_name)
        if peer and peer["id"] != target["id"]:
            upstream.append(_rel_item(peer, "volumes_from", f"挂载模式 {mode}"))
        else:
            missing_refs.append({
                "relation": "volumes_from",
                "label": RELATION_LABELS["volumes_from"],
                "target": ref,
                "detail": f"volumes_from 引用的容器 {ref} 不存在",
            })

    for link in target["links"]:
        src_part = link.split(":", 1)[0].strip().lstrip("/")
        peer = _match_node(src_part, nodes_by_id, by_name)
        if peer and peer["id"] != target["id"]:
            upstream.append(_rel_item(peer, "links", "传统容器链接"))
        else:
            missing_refs.append({
                "relation": "links",
                "label": RELATION_LABELS["links"],
                "target": src_part,
                "detail": f"Link 引用的容器 {src_part} 不存在",
            })

    # 2. Reverse scan: downstream dependents + peers
    peers_map = {}

    def _add_peer(node, rel_label, shared_net=None, shared_vol=None):
        entry = peers_map.setdefault(node["id"], {
            "id": node["id"],
            "name": node["name"],
            "state": node["state"],
            "project": node["project"],
            "service": node["service"],
            "relations": [],
            "shared_networks": [],
            "shared_volumes": [],
        })
        if rel_label not in entry["relations"]:
            entry["relations"].append(rel_label)
        if shared_net and shared_net not in entry["shared_networks"]:
            entry["shared_networks"].append(shared_net)
        if shared_vol and shared_vol not in entry["shared_volumes"]:
            entry["shared_volumes"].append(shared_vol)

    for node in nodes_by_id.values():
        if node["id"] == target["id"]:
            continue

        # Reverse Compose depends_on
        if target["project"] and target["service"] and node["project"] == target["project"]:
            for dep in node["depends_on"]:
                if dep["service"] == target["service"]:
                    downstream.append(_rel_item(node, "compose_depends_on", f"{dep['condition']}"))

        # Reverse shared network namespace
        if node["network_mode"].startswith("container:"):
            net_ref = node["network_mode"].split(":", 1)[1].strip()
            matched = _match_node(net_ref, nodes_by_id, by_name)
            if matched and matched["id"] == target["id"]:
                downstream.append(_rel_item(node, "shared_network_ns", "正在复用当前容器网络栈"))

        # Reverse volumes_from
        for vf in node["volumes_from"]:
            ref = vf.split(":", 1)[0].strip()
            matched = _match_node(ref, nodes_by_id, by_name)
            if matched and matched["id"] == target["id"]:
                downstream.append(_rel_item(node, "volumes_from", "正在复用当前容器挂载"))

        # Reverse links
        for link in node["links"]:
            src_part = link.split(":", 1)[0].strip().lstrip("/")
            matched = _match_node(src_part, nodes_by_id, by_name)
            if matched and matched["id"] == target["id"]:
                downstream.append(_rel_item(node, "links", "通过 Link 依赖当前容器"))

        # Peers: same Compose project
        if target["project"] and node["project"] == target["project"]:
            _add_peer(node, RELATION_LABELS["compose_peer"])

        # Peers: shared custom networks
        common_nets = sorted(target["networks"].intersection(node["networks"]))
        for net in common_nets:
            _add_peer(node, RELATION_LABELS["shared_network"], shared_net=net)

        # Peers: shared named volumes
        common_vols = sorted(target["named_volumes"].intersection(node["named_volumes"]))
        for vol in common_vols:
            _add_peer(node, RELATION_LABELS["shared_volume"], shared_vol=vol)

        # Peers: shared bind mount path (output uses safe destination label, NEVER host path)
        common_binds = set(target["bind_sources"].keys()).intersection(node["bind_sources"].keys())
        for src in sorted(common_binds):
            _add_peer(node, RELATION_LABELS["shared_volume"], shared_vol=target["bind_sources"][src])

    upstream = _dedupe_relations(upstream)
    downstream = _dedupe_relations(downstream)
    peers = sorted(peers_map.values(), key=lambda p: (-len(p["relations"]), p["name"].casefold()))[:40]

    running_down = [d["name"] for d in downstream if d["state"] == "running"]
    stopped_up = [u["name"] for u in upstream if u["state"] != "running"]
    hints = []
    if missing_refs:
        hints.append(f"检测到 {len(missing_refs)} 项失效依赖引用，请检查关联容器或 Compose 配置。")
    if stopped_up:
        hints.append(f"上游依赖未运行：{', '.join(stopped_up[:4])}，可能影响本容器启动或业务连通。")
    if running_down:
        hints.append(f"停止或重启本容器前请注意：下游 {', '.join(running_down[:4])} 正在依赖它。")

    return {
        "ok": True,
        "container": {
            "id": target["id"],
            "name": target["name"],
            "state": target["state"],
            "project": target["project"],
            "service": target["service"],
        },
        "upstream": upstream,
        "downstream": downstream,
        "peers": peers,
        "missing_refs": missing_refs,
        "summary": {
            "upstream_count": len(upstream),
            "downstream_count": len(downstream),
            "peer_count": len(peers),
            "missing_count": len(missing_refs),
            "has_warning": bool(missing_refs or stopped_up),
        },
        "start_order_hint": " ".join(hints),
    }


def inspect_dependencies(client, cid):
    """Fetch target container inspect attrs + all container summaries to build relations."""
    target = client.containers.get(cid)
    all_containers = client.api.containers(all=True)
    return build_dependencies(target.attrs or {}, all_containers)
