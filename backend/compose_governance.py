"""Compose deep governance: reverse-generate, source detection, drift tracking,
history/rollback, visual env & depends_on editing, and signed migration bundles.
"""
from contextlib import closing
from hashlib import sha256
import hmac
import io
import json
from pathlib import PurePosixPath
import re
import tarfile
import time
import yaml
from flask import Response, abort, jsonify, request, send_file

import automation_ops
import brand
import container_deps
import container_ops
import project_backups
import project_status

MAX_COMPOSE_BYTES = 131072
MAX_HISTORY_PER_PROJECT = 30
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_BUNDLE_MEMBER_BYTES = 512 * 1024
MAX_BUNDLE_TOTAL_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_FILES = 16

PROJECT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")
ALLOWED_DEPENDS_CONDITIONS = {
    "service_started",
    "service_healthy",
    "service_completed_successfully",
}
ACTION_LABELS = {
    "baseline": "初始基线",
    "save_draft": "保存草稿",
    "apply": "部署生效",
    "rollback": "回滚恢复",
    "restore_history": "历史版本回退",
    "env_update": "环境变量编辑",
    "depends_update": "启动顺序编辑",
    "import_managed": "纳管导入",
    "import_bundle": "迁移包导入",
}
DEFAULT_ENV_IGNORE_KEYS = {
    "PATH",
    "HOME",
    "HOSTNAME",
    "LANG",
    "LC_ALL",
    "TERM",
    "PWD",
    "SHLVL",
    "USER",
    "UID",
    "GID",
    "GPG_KEY",
    "PYTHON_VERSION",
    "PYTHON_SHA256",
    "PYTHON_PIP_VERSION",
    "PYTHON_GET_PIP_URL",
    "PYTHON_GET_PIP_SHA256",
    "NODE_VERSION",
    "YARN_VERSION",
    "NGINX_VERSION",
    "NJS_VERSION",
    "PKG_RELEASE",
    "DEBIAN_FRONTEND",
}
ROLLBACK_PREFIXES = ("docker-manger-rollback/", "lydeck-rollback/")
URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
KEEP_SENTINEL = "__LYDECK_KEEP__"


def ensure_schema(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS compose_history(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            spec TEXT NOT NULL,
            digest TEXT NOT NULL,
            action TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            actor TEXT NOT NULL DEFAULT 'admin',
            created_at INTEGER NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_compose_history_proj ON compose_history(project, id DESC)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS compose_drift_state(
            project TEXT PRIMARY KEY,
            has_drift INTEGER NOT NULL DEFAULT 0,
            drift_count INTEGER NOT NULL DEFAULT 0,
            summary_json TEXT NOT NULL DEFAULT '[]',
            checked_at INTEGER NOT NULL
        )"""
    )


def _valid_route_project(project):
    if not project or len(project) > 128:
        return False
    if any(ch in project for ch in ("/", "\\", "\x00", "\r", "\n")) or ".." in project:
        return False
    return True


def _is_sensitive_key(key):
    return bool(container_ops.SENSITIVE_KEY_RE.search(str(key or "")))


def _redact_url_creds(text):
    return URL_CRED_RE.sub(r"\1***\3", str(text or ""))


def _parse_compose_doc(raw_yaml):
    if not str(raw_yaml or "").strip():
        raise ValueError("Compose 内容为空。")
    if len(str(raw_yaml).encode("utf-8")) > MAX_COMPOSE_BYTES:
        raise ValueError("Compose 配置超过 128 KiB。")
    try:
        doc = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark:
            raise ValueError(f"YAML 格式有误，请检查第 {mark.line + 1} 行。") from exc
        raise ValueError("YAML 格式有误。") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        raise ValueError("Compose 配置需要至少一个有效的服务。")
    if "include" in doc or any(isinstance(s, dict) and "extends" in s for s in doc["services"].values()):
        raise ValueError("暂不支持 include 或 extends 引用，请先展开为独立 Compose 配置。")
    for svc, cfg in doc["services"].items():
        if not isinstance(cfg, dict):
            raise ValueError(f"服务 {svc} 定义无效，必须为映射对象。")
    return doc


def _dump_compose(doc):
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _mask_env_value(key, value):
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    if s.startswith("${") and s.endswith("}"):
        return s
    if _is_sensitive_key(key):
        return f"${{{key}}}"
    return _redact_url_creds(s)


def _normalize_env_items(env_spec):
    items = []
    if isinstance(env_spec, dict):
        for k, v in env_spec.items():
            key = str(k or "").strip()
            if key:
                items.append((key, "" if v is None else str(v)))
    elif isinstance(env_spec, list):
        for raw in env_spec:
            s = str(raw or "")
            if "=" in s:
                k, v = s.split("=", 1)
                key = k.strip()
                if key:
                    items.append((key, v))
            elif s.strip():
                items.append((s.strip(), ""))
    return items


def mask_compose_yaml(raw_yaml):
    """Return a copy of Compose YAML with sensitive environment values redacted."""
    try:
        doc = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return "# 无法解析历史 YAML，已隐藏原始内容以防止凭据泄露。\n"
    if not isinstance(doc, dict):
        return ""
    services = doc.get("services")
    if isinstance(services, dict):
        for cfg in services.values():
            if not isinstance(cfg, dict) or "environment" not in cfg:
                continue
            masked = {}
            for k, v in _normalize_env_items(cfg.get("environment")):
                masked[k] = _mask_env_value(k, v)
            cfg["environment"] = masked
    return _dump_compose(doc)


def _attrs_of(container):
    return getattr(container, "attrs", None) if hasattr(container, "attrs") else (container or {})


def _labels_of(container):
    attrs = _attrs_of(container) or {}
    return (
        (attrs.get("Config") or {}).get("Labels")
        or getattr(container, "labels", None)
        or attrs.get("Labels")
        or {}
    )


def _service_name_of(container):
    labels = _labels_of(container)
    attrs = _attrs_of(container) or {}
    raw_name = getattr(container, "name", "") or (attrs.get("Name") or "").lstrip("/")
    return str(labels.get("com.docker.compose.service") or raw_name or "app").strip()


def _sanitize_service_key(name):
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", str(name or "").strip()).strip("-_")
    return cleaned or "app"


def _project_containers(client, project):
    matched = client.containers.list(all=True, filters={"label": "com.docker.compose.project=" + project})
    if not matched:
        try:
            candidate = client.containers.get(project)
        except Exception:
            return []
        if getattr(candidate, "name", "") == project and not _labels_of(candidate).get("com.docker.compose.project"):
            return [candidate]
    return sorted(matched, key=lambda c: getattr(c, "name", ""))


# ---------------------------------------------------------------------------
# 1. Original Compose source auto-detection (safe metadata only, no host FS I/O)
# ---------------------------------------------------------------------------

def detect_original_compose(containers, project_name="", managed_spec=None):
    config_files = []
    working_dir_names = []
    compose_versions = set()
    has_env_file = False
    services_detected = []
    has_compose_labels = False

    for c in containers or []:
        attrs = _attrs_of(c) or {}
        labels = _labels_of(c)
        raw_name = getattr(c, "name", "") or (attrs.get("Name") or "").lstrip("/")
        state = getattr(c, "status", None) or (attrs.get("State") or {}).get("Status") or "unknown"
        svc = _service_name_of(c)
        prefix = "com.docker.compose."
        if any(k.startswith(prefix) for k in labels.keys()):
            has_compose_labels = True
        cf_raw = str(labels.get(prefix + "project.config_files") or "").strip()
        if cf_raw:
            for part in cf_raw.split(","):
                token = part.strip()
                if not token or "\x00" in token:
                    continue
                fname = PurePosixPath(token.replace("\\", "/")).name
                if fname and fname not in (".", "..") and fname not in config_files:
                    config_files.append(fname)
        wd_raw = str(labels.get(prefix + "project.working_dir") or "").strip()
        if wd_raw and "\x00" not in wd_raw:
            wd_name = PurePosixPath(wd_raw.replace("\\", "/")).name
            if wd_name and wd_name not in (".", "..") and wd_name not in working_dir_names:
                working_dir_names.append(wd_name)
        ver = str(labels.get(prefix + "version") or "").strip()
        if ver:
            compose_versions.add(ver)
        if str(labels.get(prefix + "project.environment_file") or "").strip():
            has_env_file = True
        services_detected.append({
            "service": svc,
            "container_name": raw_name,
            "state": state,
            "config_hash": str(labels.get(prefix + "config-hash") or "")[:12],
        })

    managed = bool(managed_spec)
    if managed:
        source = "managed"
    elif has_compose_labels:
        source = "external_compose"
    else:
        source = "standalone"

    ver_list = sorted(compose_versions)
    if managed and config_files:
        summary = f"由面板托管维护，同时检测到原始 Compose 文件：{', '.join(config_files[:4])}"
    elif managed:
        summary = "由 LyDeck 面板托管，Compose 配置存储在面板数据库并保留历史版本。"
    elif config_files:
        ver_note = f"（Compose v{ver_list[0]}）" if ver_list else ""
        summary = f"已识别原始 Compose 文件：{', '.join(config_files[:4])}{ver_note}，共 {len(services_detected)} 个服务。"
    elif has_compose_labels:
        summary = f"检测到外部 Compose 标签（共 {len(services_detected)} 个服务），但未标注原始文件路径。"
    else:
        summary = "未检测到 Compose 标签，属于独立运行的容器，可一键反推生成 Compose 并纳管。"

    return {
        "project": project_name,
        "source": source,
        "managed": managed,
        "has_compose_labels": has_compose_labels,
        "config_files": config_files,
        "has_multiple_files": len(config_files) > 1,
        "working_dir_names": working_dir_names,
        "compose_versions": ver_list,
        "has_env_file": has_env_file,
        "services_detected": services_detected,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# 2. Reverse-generate Compose YAML from running/existing containers
# ---------------------------------------------------------------------------

def reverse_compose_from_containers(containers, project_name="", mask_secrets=True):
    services = {}
    external_volumes = {}
    external_networks = {}
    masked_keys = set()
    warnings = []
    used_keys = set()
    service_list = []

    raw_items = []
    for c in containers or []:
        attrs = _attrs_of(c) or {}
        labels = _labels_of(c)
        raw_svc = _sanitize_service_key(_service_name_of(c))
        key = raw_svc
        idx = 2
        while key in used_keys:
            key = f"{raw_svc}-{idx}"
            idx += 1
        used_keys.add(key)
        raw_items.append((key, attrs, labels))

    known_svcs = {k for k, _, _ in raw_items}
    orig_to_key = {}
    for key, attrs, labels in raw_items:
        orig_svc = str(labels.get("com.docker.compose.service") or "").strip()
        if orig_svc and orig_svc not in orig_to_key:
            orig_to_key[orig_svc] = key

    for key, attrs, labels in raw_items:
        spec = container_ops.extract_editable_spec(attrs)
        cfg = attrs.get("Config") or {}
        img = str(spec["image"] or "")
        if img.startswith(ROLLBACK_PREFIXES):
            warnings.append(f"服务 {key} 当前运行在回滚临时镜像上，导出后请核对 image 字段。")
        entry = {"image": img}
        if cfg.get("Entrypoint"):
            entry["entrypoint"] = cfg["Entrypoint"]
        if cfg.get("User"):
            entry["user"] = cfg["User"]
        if cfg.get("WorkingDir"):
            entry["working_dir"] = cfg["WorkingDir"]
        if spec["ports"]:
            entry["ports"] = list(spec["ports"])
        if spec["mounts"]:
            entry["volumes"] = list(spec["mounts"])
        if spec["env"]:
            env_out = {}
            for k, v in spec["env"]:
                if k in DEFAULT_ENV_IGNORE_KEYS:
                    continue
                if mask_secrets and _is_sensitive_key(k) and v:
                    env_out[k] = f"${{{k}}}"
                    masked_keys.add(k)
                else:
                    env_out[k] = _redact_url_creds(v) if mask_secrets else v
            if env_out:
                entry["environment"] = env_out
        if spec["restart_policy"] and spec["restart_policy"] != "no":
            entry["restart"] = spec["restart_policy"]
        if spec["cmd"]:
            entry["command"] = cfg.get("Cmd") if isinstance(cfg.get("Cmd"), list) else spec["cmd"]
        if spec["cpu_cores"]:
            entry["cpus"] = spec["cpu_cores"]
        if spec["memory_mb"]:
            entry["mem_limit"] = f"{spec['memory_mb']}m"

        net_mode = str(spec["network_mode"] or "")
        if net_mode in ("host", "none") or net_mode.startswith("container:"):
            entry["network_mode"] = net_mode
        else:
            ns_nets = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
            custom_nets = sorted(n for n in ns_nets.keys() if n and n not in container_deps.DEFAULT_NETWORKS)
            if custom_nets:
                entry["networks"] = custom_nets
                for n in custom_nets:
                    external_networks[n] = {"external": True}

        deps = container_deps.parse_depends_on_label(labels.get("com.docker.compose.depends_on"))
        dep_map = {}
        dep_simple = []
        all_default = True
        for dep in deps:
            target = orig_to_key.get(dep["service"], dep["service"])
            if target not in known_svcs:
                warnings.append(f"服务 {key} 的 depends_on 目标 {dep['service']} 当前不在本项目中。")
                continue
            if target == key:
                continue
            cond = dep["condition"] if dep["condition"] in ALLOWED_DEPENDS_CONDITIONS else "service_started"
            req = bool(dep["required"])
            if cond != "service_started" or not req:
                all_default = False
            dep_simple.append(target)
            dep_map[target] = {"condition": cond, "required": req}
        if dep_map:
            entry["depends_on"] = dep_simple if all_default else dep_map

        for mount in attrs.get("Mounts") or []:
            if mount.get("Type") == "volume" and mount.get("Name"):
                external_volumes[str(mount["Name"])] = {"external": True}

        services[key] = entry
        service_list.append(key)

    doc = {"services": services} if services else {"services": {}}
    if external_volumes:
        doc["volumes"] = external_volumes
    if external_networks:
        doc["networks"] = external_networks

    yaml_text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True) if services else ""
    if masked_keys:
        warnings.append(f"已自动脱敏 {len(masked_keys)} 个敏感环境变量（以 ${{VAR}} 占位符导出）。")
    return {
        "ok": bool(services),
        "project": project_name,
        "yaml": yaml_text,
        "services": service_list,
        "masked_env_keys": sorted(masked_keys),
        "warnings": warnings,
        "container_count": len(raw_items),
    }


# ---------------------------------------------------------------------------
# 3. Continuous runtime-vs-Compose drift detection & persistence
# ---------------------------------------------------------------------------

def _spec_host_ports(cfg):
    ports = set()
    for entry in cfg.get("ports") or []:
        if isinstance(entry, dict):
            pub = str(entry.get("published") or "").strip()
            if pub.isdigit():
                ports.add(int(pub))
        else:
            raw = str(entry or "").strip().split("/")[0]
            parts = raw.split(":")
            if len(parts) >= 2 and parts[-2].strip().isdigit():
                ports.add(int(parts[-2].strip()))
    return sorted(ports)


def _runtime_host_ports(attrs):
    ports = set()
    pb = (attrs.get("HostConfig") or {}).get("PortBindings") or {}
    for bindings in pb.values():
        for b in bindings or []:
            hp = str((b or {}).get("HostPort") or "").strip()
            if hp.isdigit():
                ports.add(int(hp))
    return sorted(ports)


def _spec_mount_modes(cfg):
    out = {}
    for item in cfg.get("volumes") or []:
        if isinstance(item, dict):
            dst = str(item.get("target") or "").strip().rstrip("/") or "/"
            mode = "ro" if item.get("read_only") else "rw"
            if item.get("target"):
                out[dst] = mode
        else:
            parts = str(item or "").split(":")
            if len(parts) >= 2 and parts[1].strip():
                dst = parts[1].strip().rstrip("/") or "/"
                mode = "ro" if (len(parts) >= 3 and "ro" in parts[2].split(",")) else "rw"
                out[dst] = mode
    return out


def _runtime_mount_modes(attrs):
    out = {}
    for mt in attrs.get("Mounts") or []:
        if not isinstance(mt, dict):
            continue
        dst = str(mt.get("Destination") or "").strip()
        if not dst:
            continue
        norm = dst.rstrip("/") or "/"
        out[norm] = "rw" if mt.get("RW", True) else "ro"
    return out


def _spec_depends_set(cfg):
    dep = cfg.get("depends_on")
    if isinstance(dep, list):
        return {str(x).strip() for x in dep if str(x).strip()}
    if isinstance(dep, dict):
        return {str(k).strip() for k in dep.keys() if str(k).strip()}
    return set()


def _parse_mem_mb(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw) / 1048576) if raw > 100000 else round(float(raw))
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgb]?i?b?)?\s*", str(raw).lower())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "b"
    if unit.startswith("g"):
        return round(val * 1024)
    if unit.startswith("m"):
        return round(val)
    if unit.startswith("k"):
        return max(1, round(val / 1024))
    return round(val / 1048576)


def compute_runtime_drift(spec_text, containers, project_name=""):
    """Compare declared Compose YAML with live container attributes (no secret or host-path leak)."""
    if not str(spec_text or "").strip():
        return {
            "ok": True,
            "project": project_name,
            "has_drift": False,
            "drift_count": 0,
            "drifted_services": [],
            "items": [],
            "checked_at": int(time.time()),
            "note": "尚未托管 Compose 配置",
        }
    try:
        doc = _parse_compose_doc(spec_text)
    except ValueError as exc:
        return {
            "ok": False,
            "project": project_name,
            "has_drift": True,
            "drift_count": 1,
            "drifted_services": [],
            "items": [{
                "service": "项目",
                "field": "compose",
                "field_label": "Compose 语法",
                "action": "invalid",
                "severity": "high",
                "detail": str(exc),
            }],
            "checked_at": int(time.time()),
        }

    services = doc["services"]
    by_svc = {}
    for c in containers or []:
        svc = _service_name_of(c)
        by_svc.setdefault(svc, []).append(c)

    items = []
    drifted_services = set()

    def _add(svc, field, label, action, severity, detail):
        items.append({
            "service": svc,
            "field": field,
            "field_label": label,
            "action": action,
            "severity": severity,
            "detail": detail,
        })
        if svc != "项目":
            drifted_services.add(svc)

    for svc_raw, cfg in services.items():
        svc = str(svc_raw)
        matched = by_svc.get(svc) or []
        if not matched:
            _add(svc, "service", "服务状态", "missing", "high", "Compose 已声明该服务，但当前未发现对应容器。")
            continue
        c = matched[0]
        attrs = _attrs_of(c) or {}
        labels = _labels_of(c)
        state = str(getattr(c, "status", None) or (attrs.get("State") or {}).get("Status") or "unknown")
        health = ((attrs.get("State") or {}).get("Health") or {}).get("Status")
        if state != "running":
            _add(svc, "state", "运行状态", "state", "high", f"期望 running，实际为 {state}。")
        elif health == "unhealthy":
            _add(svc, "state", "健康状态", "state", "high", "容器正在运行，但健康检查报告 unhealthy。")

        declared_img = str(cfg.get("image") or "").strip()
        runtime_img = str((attrs.get("Config") or {}).get("Image") or "").strip()
        if declared_img and runtime_img and not runtime_img.startswith(ROLLBACK_PREFIXES) and declared_img != runtime_img:
            _add(svc, "image", "镜像版本", "image", "high", f"声明 {declared_img}，实际运行 {runtime_img}。")
        elif runtime_img.startswith(ROLLBACK_PREFIXES):
            _add(svc, "image", "镜像版本", "image", "medium", "当前容器运行在回滚快照镜像上，与声明标签不一致。")

        dec_ports = _spec_host_ports(cfg)
        run_ports = _runtime_host_ports(attrs)
        if dec_ports != run_ports:
            added = sorted(set(run_ports) - set(dec_ports))
            missing = sorted(set(dec_ports) - set(run_ports))
            parts = []
            if missing:
                parts.append("缺少映射 " + ", ".join(map(str, missing)))
            if added:
                parts.append("额外映射 " + ", ".join(map(str, added)))
            _add(svc, "ports", "宿主机端口", "ports", "high", "；".join(parts))

        dec_mounts = _spec_mount_modes(cfg)
        run_mounts = _runtime_mount_modes(attrs)
        missing_m = sorted(set(dec_mounts) - set(run_mounts))
        mode_diff = sorted(k for k in (set(dec_mounts) & set(run_mounts)) if dec_mounts[k] != run_mounts[k])
        if missing_m or mode_diff:
            parts = []
            if missing_m:
                parts.append("缺少挂载目标 " + ", ".join(missing_m[:4]))
            if mode_diff:
                parts.append("读写模式差异 " + ", ".join(f"{k}({dec_mounts[k]}→{run_mounts[k]})" for k in mode_diff[:4]))
            _add(svc, "volumes", "挂载点", "volumes", "high", "；".join(parts))

        dec_env = dict(_normalize_env_items(cfg.get("environment")))
        run_env = dict(_normalize_env_items((attrs.get("Config") or {}).get("Env") or []))
        missing_env = []
        changed_env = []
        for k, v in dec_env.items():
            if k not in run_env:
                missing_env.append(k)
            elif not (v.startswith("${") and v.endswith("}")) and run_env[k] != v:
                changed_env.append(k)
        if missing_env:
            _add(svc, "environment", "环境变量", "env_missing", "medium",
                 "运行态缺失键：" + ", ".join(sorted(missing_env)[:6]) + (f" 等 {len(missing_env)} 项" if len(missing_env) > 6 else ""))
        if changed_env:
            _add(svc, "environment", "环境变量", "env_changed", "medium",
                 "变量值与声明不一致（值已隐藏）：" + ", ".join(sorted(changed_env)[:6]) + (f" 等 {len(changed_env)} 项" if len(changed_env) > 6 else ""))

        dec_restart = str(cfg.get("restart") or "no").split(":")[0].strip()
        run_restart = str(((attrs.get("HostConfig") or {}).get("RestartPolicy") or {}).get("Name") or "no").strip()
        if dec_restart and dec_restart != run_restart:
            _add(svc, "restart", "重启策略", "restart", "medium", f"声明 {dec_restart}，实际 {run_restart}。")

        dec_deps = _spec_depends_set(cfg)
        run_deps = {d["service"] for d in container_deps.parse_depends_on_label(labels.get("com.docker.compose.depends_on"))}
        if dec_deps != run_deps:
            _add(svc, "depends_on", "启动依赖", "depends_on", "medium",
                 f"声明 [{', '.join(sorted(dec_deps)) or '无'}]，运行标签 [{', '.join(sorted(run_deps)) or '无'}]。")

        dec_cpu = cfg.get("cpus")
        run_nano = (attrs.get("HostConfig") or {}).get("NanoCpus") or 0
        if dec_cpu is not None and str(dec_cpu).strip() != "":
            try:
                expected_cpu = round(float(dec_cpu), 2)
                actual_cpu = round(run_nano / 1e9, 2) if run_nano > 0 else 0.0
                if abs(expected_cpu - actual_cpu) > 0.05:
                    _add(svc, "resources", "CPU 限制", "resources", "low", f"声明 {expected_cpu} 核，实际 {actual_cpu or '未限制'}。")
            except (TypeError, ValueError):
                pass

        dec_mem = _parse_mem_mb(cfg.get("mem_limit"))
        run_mem_raw = (attrs.get("HostConfig") or {}).get("Memory") or 0
        if dec_mem is not None:
            actual_mem = round(run_mem_raw / 1048576) if run_mem_raw > 0 else 0
            if abs(dec_mem - actual_mem) > 4:
                _add(svc, "resources", "内存限制", "resources", "low", f"声明 {dec_mem} MiB，实际 {actual_mem or '未限制'}。")

    for extra_svc in sorted(set(by_svc.keys()) - {str(k) for k in services.keys()}):
        _add(extra_svc, "service", "孤立容器", "extra", "high", "容器属于此项目但未在 Compose 中声明。")

    return {
        "ok": True,
        "project": project_name,
        "has_drift": bool(items),
        "drift_count": len(items),
        "drifted_services": sorted(drifted_services),
        "items": items,
        "checked_at": int(time.time()),
    }


def save_drift_state(conn, project, drift):
    ensure_schema(conn)
    summary = [
        {
            "service": item["service"],
            "field_label": item["field_label"],
            "severity": item["severity"],
            "detail": item["detail"][:200],
        }
        for item in (drift.get("items") or [])[:20]
    ]
    conn.execute(
        "INSERT OR REPLACE INTO compose_drift_state(project, has_drift, drift_count, summary_json, checked_at) VALUES(?,?,?,?,?)",
        (
            project,
            1 if drift.get("has_drift") else 0,
            int(drift.get("drift_count") or 0),
            json.dumps(summary, ensure_ascii=False),
            int(drift.get("checked_at") or time.time()),
        ),
    )


def get_persisted_drift(conn, project):
    ensure_schema(conn)
    row = conn.execute(
        "SELECT has_drift, drift_count, summary_json, checked_at FROM compose_drift_state WHERE project=?",
        (project,),
    ).fetchone()
    if not row:
        return None
    try:
        items = json.loads(row[2] or "[]")
    except ValueError:
        items = []
    return {
        "project": project,
        "has_drift": bool(row[0]),
        "drift_count": int(row[1] or 0),
        "items": items,
        "checked_at": int(row[3] or 0),
    }


def list_drift_overview(conn):
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT project, has_drift, drift_count, summary_json, checked_at FROM compose_drift_state ORDER BY has_drift DESC, project"
    ).fetchall()
    out = []
    for project, has_drift, drift_count, summary_json, checked_at in rows:
        try:
            items = json.loads(summary_json or "[]")
        except ValueError:
            items = []
        out.append({
            "project": project,
            "has_drift": bool(has_drift),
            "drift_count": int(drift_count or 0),
            "items": items,
            "checked_at": int(checked_at or 0),
        })
    return out


# ---------------------------------------------------------------------------
# 4. Compose revision history & one-click version restore
# ---------------------------------------------------------------------------

def _spec_service_count(spec_text):
    try:
        doc = yaml.safe_load(spec_text) or {}
        svcs = doc.get("services") if isinstance(doc, dict) else None
        return len(svcs) if isinstance(svcs, dict) else 0
    except yaml.YAMLError:
        return 0


def record_history(conn, project, spec, action, note="", actor="admin", now=None):
    """Persist a Compose revision into compose_history with deduplication and bounded retention."""
    ensure_schema(conn)
    if not project or not str(spec or "").strip():
        return None
    digest = sha256(str(spec).encode("utf-8")).hexdigest()
    always_record = {"apply", "rollback", "restore_history", "import_managed", "import_bundle", "baseline"}
    last = conn.execute(
        "SELECT id, digest, action FROM compose_history WHERE project=? ORDER BY id DESC LIMIT 1",
        (project,),
    ).fetchone()
    if last and last[1] == digest and action not in always_record:
        return last[0]
    ts = int(now if now is not None else time.time())
    cur = conn.execute(
        "INSERT INTO compose_history(project, spec, digest, action, note, actor, created_at) VALUES(?,?,?,?,?,?,?)",
        (project, spec, digest, action, str(note or "")[:200], str(actor or "admin")[:64], ts),
    )
    conn.execute(
        """DELETE FROM compose_history
           WHERE project=? AND id NOT IN (
               SELECT id FROM compose_history WHERE project=? ORDER BY id DESC LIMIT ?
           )""",
        (project, project, MAX_HISTORY_PER_PROJECT),
    )
    return cur.lastrowid


def ensure_baseline_history(conn, project, live_spec):
    ensure_schema(conn)
    if not live_spec:
        return
    exists = conn.execute("SELECT 1 FROM compose_history WHERE project=? LIMIT 1", (project,)).fetchone()
    if not exists:
        record_history(conn, project, live_spec, "baseline", note="自动记录当前运行配置基线", actor="system")


def list_history(conn, project, live_spec="", limit=MAX_HISTORY_PER_PROJECT):
    ensure_schema(conn)
    live_digest = sha256(live_spec.encode("utf-8")).hexdigest() if live_spec else ""
    rows = conn.execute(
        "SELECT id, spec, digest, action, note, actor, created_at FROM compose_history WHERE project=? ORDER BY id DESC LIMIT ?",
        (project, max(1, min(MAX_HISTORY_PER_PROJECT, int(limit or MAX_HISTORY_PER_PROJECT)))),
    ).fetchall()
    out = []
    for hid, spec, digest, action, note, actor, created_at in rows:
        out.append({
            "id": hid,
            "digest": digest,
            "short_digest": digest[:10],
            "action": action,
            "action_label": ACTION_LABELS.get(action, action),
            "note": note,
            "actor": actor,
            "created_at": int(created_at),
            "line_count": len(str(spec or "").splitlines()),
            "service_count": _spec_service_count(spec),
            "is_current": bool(live_digest and digest == live_digest),
        })
    return out


def get_history_detail(conn, project, history_id, live_spec=""):
    ensure_schema(conn)
    row = conn.execute(
        "SELECT id, spec, digest, action, note, actor, created_at FROM compose_history WHERE project=? AND id=?",
        (project, int(history_id)),
    ).fetchone()
    if not row:
        return None
    hid, spec, digest, action, note, actor, created_at = row
    impact = []
    if live_spec:
        try:
            impact = [
                {"service": s, "field": f, "action": a, "detail": d}
                for s, f, a, d in project_status.compose_changes(live_spec, spec)
            ]
        except Exception:
            impact = []
    return {
        "id": hid,
        "digest": digest,
        "short_digest": digest[:10],
        "action": action,
        "action_label": ACTION_LABELS.get(action, action),
        "note": note,
        "actor": actor,
        "created_at": int(created_at),
        "masked_yaml": mask_compose_yaml(spec),
        "impact_vs_live": impact,
    }


def _save_draft_mutation(conn, project, new_spec, action, note, actor="admin", expected_revision=None):
    """Persist an updated Compose spec into compose_drafts and record history atomically."""
    managed = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
    if not managed:
        raise LookupError("项目未由面板托管，请先纳管后再编辑。")
    _, live_spec = managed
    ensure_baseline_history(conn, project, live_spec)
    draft = conn.execute("SELECT spec, revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
    cur_rev = int(draft[1]) if draft else 0
    if expected_revision is not None and str(expected_revision) != "" and int(expected_revision) != cur_rev:
        raise RuntimeError("草稿版本已变化，请刷新页面后再保存。")
    base_spec = draft[0] if draft else live_spec
    if draft and draft[0] != live_spec:
        record_history(conn, project, base_spec, "save_draft", note="编辑前自动快照", actor=actor)
    if draft:
        conn.execute(
            "UPDATE compose_drafts SET spec=?, revision=revision+1 WHERE project=?",
            (new_spec, project),
        )
        new_rev = cur_rev + 1
    else:
        conn.execute("INSERT INTO compose_drafts(project, spec, revision) VALUES(?,?,1)", (project, new_spec))
        new_rev = 1
    live_hash = sha256(live_spec.encode("utf-8")).hexdigest()
    conn.execute("INSERT OR REPLACE INTO draft_bases(project, digest) VALUES(?,?)", (project, live_hash))
    hist_id = record_history(conn, project, new_spec, action, note=note, actor=actor)
    return new_rev, hist_id, live_spec


# ---------------------------------------------------------------------------
# 5. Visual environment variable editor
# ---------------------------------------------------------------------------

def extract_env_matrix(spec_text):
    doc = _parse_compose_doc(spec_text)
    services_out = []
    for svc_raw, cfg in doc["services"].items():
        svc = str(svc_raw)
        entries = []
        for k, v in _normalize_env_items(cfg.get("environment")):
            sensitive = _is_sensitive_key(k)
            is_interp = bool(v.startswith("${") and v.endswith("}"))
            entries.append({
                "key": k,
                "value": "" if (sensitive and v and not is_interp) else v,
                "masked": bool(sensitive and v and not is_interp),
                "has_value": bool(v),
                "sensitive": sensitive,
                "interpolated": is_interp,
            })
        env_files = cfg.get("env_file") or []
        if isinstance(env_files, str):
            env_files = [env_files]
        env_file_list = []
        for f in env_files:
            if isinstance(f, str):
                env_file_list.append(f)
            elif isinstance(f, dict) and f.get("path"):
                env_file_list.append(str(f["path"]))
        services_out.append({
            "service": svc,
            "env": entries,
            "env_files": env_file_list,
        })
    return services_out


def apply_env_updates(spec_text, service_envs):
    """Apply visual env var changes across services while preserving kept secrets."""
    doc = _parse_compose_doc(spec_text)
    if not isinstance(service_envs, dict) or not service_envs:
        raise ValueError("未提供需要更新的服务环境变量。")
    services = doc["services"]
    updated_count = 0

    for svc_raw, rows in service_envs.items():
        svc = str(svc_raw)
        if svc not in services:
            raise ValueError(f"未知服务：{svc}")
        if not isinstance(rows, list):
            raise ValueError(f"服务 {svc} 的环境变量列表格式无效。")
        existing = dict(_normalize_env_items(services[svc].get("environment")))
        next_env = {}
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("环境变量条目格式无效。")
            key = str(row.get("key") or "").strip()
            if not key:
                continue
            if not ENV_KEY_RE.fullmatch(key):
                raise ValueError(f"环境变量名无效：{key}")
            if key in seen:
                raise ValueError(f"服务 {svc} 存在重复的环境变量名：{key}")
            seen.add(key)
            raw_val = "" if row.get("value") is None else str(row.get("value"))
            if any(ch in raw_val for ch in ("\x00", "\r", "\n")):
                raise ValueError(f"变量 {key} 的值不能包含换行或控制字符。")
            keep = bool(row.get("keep_existing")) or raw_val == KEEP_SENTINEL
            if keep and raw_val in ("", KEEP_SENTINEL) and key in existing:
                next_env[key] = existing[key]
            else:
                next_env[key] = raw_val
        if next_env:
            services[svc]["environment"] = next_env
        else:
            services[svc].pop("environment", None)
        updated_count += 1

    if not updated_count:
        raise ValueError("未更新任何服务的环境变量。")
    new_yaml = _dump_compose(doc)
    _parse_compose_doc(new_yaml)
    return new_yaml


# ---------------------------------------------------------------------------
# 6. Multi-service startup order (`depends_on`) management & cycle check
# ---------------------------------------------------------------------------

def _normalize_depends_map(cfg):
    raw = cfg.get("depends_on")
    out = []
    if isinstance(raw, list):
        for item in raw:
            svc = str(item or "").strip()
            if svc:
                out.append({
                    "service": svc,
                    "condition": "service_started",
                    "required": True,
                    "restart": False,
                })
    elif isinstance(raw, dict):
        for k, v in raw.items():
            svc = str(k or "").strip()
            if not svc:
                continue
            meta = v if isinstance(v, dict) else {}
            cond = str(meta.get("condition") or "service_started").strip()
            if cond not in ALLOWED_DEPENDS_CONDITIONS:
                cond = "service_started"
            out.append({
                "service": svc,
                "condition": cond,
                "required": bool(meta.get("required", True)),
                "restart": bool(meta.get("restart", False)),
            })
    return out


def _detect_cycle(service_names, edges):
    """Return a cycle path list if `edges` (svc -> [deps]) contains a cycle, else None."""
    state = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack = []

    def dfs(node):
        state[node] = 1
        stack.append(node)
        for dep in edges.get(node, ()):
            if dep not in service_names:
                continue
            st = state.get(dep, 0)
            if st == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if st == 0:
                found = dfs(dep)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for name in sorted(service_names):
        if state.get(name, 0) == 0:
            found = dfs(name)
            if found:
                return found
    return None


def _compute_startup_tiers(service_names, edges):
    """Kahn's algorithm yielding ordered startup waves: [[deps_first], [next], ...]."""
    names = set(service_names)
    indegree = {n: 0 for n in names}
    dependents = {n: [] for n in names}
    for svc, deps in edges.items():
        if svc not in names:
            continue
        unique_deps = {d for d in deps if d in names}
        indegree[svc] = len(unique_deps)
        for d in unique_deps:
            dependents[d].append(svc)
    tiers = []
    remaining = set(names)
    while remaining:
        wave = sorted(n for n in remaining if indegree[n] == 0)
        if not wave:
            break
        tiers.append(wave)
        for n in wave:
            remaining.remove(n)
            for child in dependents[n]:
                indegree[child] -= 1
    return tiers


def extract_depends_graph(spec_text):
    doc = _parse_compose_doc(spec_text)
    service_names = [str(k) for k in doc["services"].keys()]
    name_set = set(service_names)
    services_out = []
    edges = {}
    missing_refs = []
    self_refs = []
    for svc in service_names:
        deps = _normalize_depends_map(doc["services"][svc])
        valid_targets = []
        for dep in deps:
            t = dep["service"]
            if t == svc:
                self_refs.append(svc)
            elif t not in name_set:
                missing_refs.append({"service": svc, "target": t})
            else:
                valid_targets.append(t)
        edges[svc] = valid_targets
        services_out.append({
            "service": svc,
            "depends_on": deps,
            "has_healthcheck": isinstance(doc["services"][svc].get("healthcheck"), dict),
        })
    cycle = _detect_cycle(name_set, edges)
    tiers = [] if cycle else _compute_startup_tiers(name_set, edges)
    return {
        "services": services_out,
        "all_services": service_names,
        "start_order": tiers,
        "cycle": cycle or [],
        "missing_refs": missing_refs,
        "self_refs": self_refs,
        "valid": not (cycle or missing_refs or self_refs),
    }


def apply_depends_on_updates(spec_text, depends_by_service):
    """Validate and rewrite service `depends_on` definitions, rejecting cycles/missing targets."""
    doc = _parse_compose_doc(spec_text)
    services = doc["services"]
    name_set = {str(k) for k in services.keys()}
    if not isinstance(depends_by_service, dict):
        raise ValueError("depends_on 配置格式无效。")

    edges = {}
    normalized_updates = {}
    for svc in name_set:
        if svc in depends_by_service:
            raw_list = depends_by_service[svc]
            if not isinstance(raw_list, list):
                raise ValueError(f"服务 {svc} 的依赖配置必须为数组。")
            cleaned = []
            seen = set()
            for item in raw_list:
                if isinstance(item, str):
                    target, cond, req, restart = item.strip(), "service_started", True, False
                elif isinstance(item, dict):
                    target = str(item.get("service") or "").strip()
                    cond = str(item.get("condition") or "service_started").strip()
                    req = bool(item.get("required", True))
                    restart = bool(item.get("restart", False))
                else:
                    raise ValueError(f"服务 {svc} 存在无效依赖条目。")
                if not target or target in seen:
                    continue
                if target == svc:
                    raise ValueError(f"服务 {svc} 不能依赖自身。")
                if target not in name_set:
                    raise ValueError(f"服务 {svc} 依赖的目标 {target} 不存在。")
                if cond not in ALLOWED_DEPENDS_CONDITIONS:
                    raise ValueError(f"不支持的依赖条件：{cond}")
                seen.add(target)
                cleaned.append({"service": target, "condition": cond, "required": req, "restart": restart})
            normalized_updates[svc] = cleaned
            edges[svc] = [d["service"] for d in cleaned]
        else:
            edges[svc] = [d["service"] for d in _normalize_depends_map(services[svc]) if d["service"] in name_set]

    cycle = _detect_cycle(name_set, edges)
    if cycle:
        raise ValueError("检测到循环依赖：" + " → ".join(cycle))

    for svc, deps in normalized_updates.items():
        if not deps:
            services[svc].pop("depends_on", None)
        elif all(d["condition"] == "service_started" and d["required"] and not d["restart"] for d in deps):
            services[svc]["depends_on"] = [d["service"] for d in deps]
        else:
            dep_obj = {}
            for d in deps:
                entry = {"condition": d["condition"]}
                if not d["required"]:
                    entry["required"] = False
                if d["restart"]:
                    entry["restart"] = True
                dep_obj[d["service"]] = entry
            services[svc]["depends_on"] = dep_obj

    new_yaml = _dump_compose(doc)
    _parse_compose_doc(new_yaml)
    return new_yaml, _compute_startup_tiers(name_set, edges)


# ---------------------------------------------------------------------------
# 7. Project migration bundle export & safe bounded import
# ---------------------------------------------------------------------------

def _build_env_template(spec_text):
    lines = ["# LyDeck 迁移环境变量模板（敏感变量已留空，部署前请补全真实凭据）"]
    try:
        matrix = extract_env_matrix(spec_text)
    except ValueError:
        return "\n".join(lines) + "\n"
    for svc_row in matrix:
        if not svc_row["env"]:
            continue
        lines.append(f"\n# --- service: {svc_row['service']} ---")
        for item in svc_row["env"]:
            if item["sensitive"]:
                lines.append(f"{item['key']}=")
            else:
                lines.append(f"{item['key']}={item['value']}")
    return "\n".join(lines) + "\n"


def _build_migration_md(project, services, mask_secrets, managed):
    mode_note = "敏感环境变量已脱敏（以 `${VAR}` 占位符导出）" if mask_secrets else "已包含完整环境变量值，请妥善保管并尽快轮换凭据"
    return "\n".join([
        f"# 项目迁移包：{project}",
        "",
        f"- 托管状态：{'LyDeck 托管项目' if managed else '外部项目（反推生成）'}",
        f"- 服务列表：{', '.join(services) or '无'}",
        f"- 凭据策略：{mode_note}",
        "",
        "## 迁移步骤",
        "1. 在目标 LyDeck 节点打开任意项目详情页 → Compose 配置 → 「导入迁移包」，上传此 `.tar.gz` 文件。",
        "2. 导入仅写入托管配置与草稿，不会自动启动容器，请先核对端口、挂载目录与 `env.template`。",
        "3. 若直接使用命令行部署：",
        "   - 复制 `env.template` 为 `.env` 并填写真实密码/令牌",
        "   - 执行 `docker compose -p " + project + " -f compose.yaml up -d`",
        "",
    ])


def export_project_bundle(project, spec_text, history_rows=None, metadata=None, secret=None, mask_secrets=True, app_version=""):
    """Create a deterministic, signed `.tar.gz` project migration bundle in memory."""
    doc = _parse_compose_doc(spec_text)
    services = [str(k) for k in doc["services"].keys()]
    compose_payload = mask_compose_yaml(spec_text) if mask_secrets else spec_text

    hist_export = []
    for row in (history_rows or [])[:MAX_HISTORY_PER_PROJECT]:
        hist_spec = row.get("spec") or ""
        hist_export.append({
            "id": row.get("id"),
            "digest": row.get("digest"),
            "action": row.get("action"),
            "note": row.get("note", ""),
            "actor": row.get("actor", ""),
            "created_at": row.get("created_at", 0),
            "spec": mask_compose_yaml(hist_spec) if mask_secrets else hist_spec,
        })

    files = {
        "compose.yaml": compose_payload.encode("utf-8"),
        "env.template": _build_env_template(spec_text).encode("utf-8"),
        "history.json": json.dumps(hist_export, ensure_ascii=False, indent=2).encode("utf-8"),
        "metadata.json": json.dumps(metadata or {}, ensure_ascii=False, indent=2).encode("utf-8"),
        "MIGRATION.md": _build_migration_md(
            project, services, mask_secrets, bool((metadata or {}).get("managed"))
        ).encode("utf-8"),
    }
    hashes = {name: sha256(content).hexdigest() for name, content in sorted(files.items())}
    manifest = {
        "format": "lydeck-project-bundle",
        "version": 1,
        "project": project,
        "app_version": str(app_version or ""),
        "created_at": int(time.time()),
        "managed": bool((metadata or {}).get("managed")),
        "services": services,
        "history_count": len(hist_export),
        "mask_secrets": bool(mask_secrets),
        "sha256": hashes,
    }
    if secret:
        digest_input = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
        manifest["signature"] = project_backups.bundle_signature(secret, project, sha256(digest_input).hexdigest())

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tf:
        for name, data_bytes in [("manifest.json", manifest_bytes), *sorted(files.items())]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data_bytes)
            info.mode = 0o644
            info.mtime = int(manifest["created_at"])
            tf.addfile(info, io.BytesIO(data_bytes))
    return buf.getvalue(), manifest


def inspect_import_bundle(raw_bytes, secret=None):
    """Safely parse and verify a migration `.tar.gz` bundle without writing files or executing code."""
    if not raw_bytes:
        raise ValueError("迁移包为空。")
    if len(raw_bytes) > MAX_BUNDLE_BYTES:
        raise ValueError("迁移包超过 2 MiB 上限。")
    files = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if len(members) > MAX_BUNDLE_FILES:
                raise ValueError("迁移包文件数量超过安全上限。")
            for info in members:
                if info.issym() or info.islnk():
                    raise PermissionError("迁移包包含非法符号链接或硬链接。")
                if not info.isfile():
                    raise ValueError(f"迁移包包含非普通文件条目：{info.name}")
                clean_name = info.name.replace("\\", "/")
                if clean_name.startswith("/") or ".." in clean_name.split("/") or "/" in clean_name:
                    raise ValueError(f"迁移包包含非法路径：{info.name}")
                if clean_name in files:
                    raise ValueError(f"迁移包存在重复文件：{clean_name}")
                if info.size > MAX_BUNDLE_MEMBER_BYTES:
                    raise ValueError(f"文件 {clean_name} 超过单文件大小上限。")
                total += info.size
                if total > MAX_BUNDLE_TOTAL_BYTES:
                    raise ValueError("迁移包解压体积超过安全上限。")
                extracted = tf.extractfile(info)
                if extracted is None:
                    raise ValueError(f"无法读取文件：{clean_name}")
                content = extracted.read(MAX_BUNDLE_MEMBER_BYTES + 1)
                if len(content) > MAX_BUNDLE_MEMBER_BYTES:
                    raise ValueError(f"文件 {clean_name} 实际内容超出大小上限。")
                files[clean_name] = content
    except PermissionError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ValueError("迁移包格式损坏或不是有效的 .tar.gz 压缩包。") from exc

    if "manifest.json" not in files or "compose.yaml" not in files:
        raise ValueError("迁移包缺少必需的 manifest.json 或 compose.yaml。")
    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("manifest.json 无法解析。") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != "lydeck-project-bundle" or manifest.get("version") != 1:
        raise ValueError("不是受支持的 LyDeck 项目迁移包格式。")

    hashes = manifest.get("sha256")
    if not isinstance(hashes, dict) or "compose.yaml" not in hashes:
        raise ValueError("迁移包清单缺少完整性摘要。")
    for name, expected_hash in hashes.items():
        if name not in files:
            raise ValueError(f"迁移包缺少清单声明的文件：{name}")
        actual_hash = sha256(files[name]).hexdigest()
        if not hmac.compare_digest(actual_hash, str(expected_hash or "")):
            raise ValueError(f"文件 {name} 完整性校验失败（SHA-256 不匹配）。")

    source_project = str(manifest.get("project") or "").strip()
    sig_status = "unsigned"
    if manifest.get("signature"):
        if secret and source_project:
            digest_input = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
            expected_sig = project_backups.bundle_signature(secret, source_project, sha256(digest_input).hexdigest())
            sig_status = "verified" if hmac.compare_digest(expected_sig, str(manifest["signature"])) else "foreign_instance"
        else:
            sig_status = "foreign_instance"

    try:
        compose_yaml = files["compose.yaml"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("compose.yaml 不是有效 UTF-8 文本。") from exc
    doc = _parse_compose_doc(compose_yaml)
    services = [str(k) for k in doc["services"].keys()]

    history_items = []
    if "history.json" in files:
        try:
            raw_hist = json.loads(files["history.json"].decode("utf-8"))
            if isinstance(raw_hist, list):
                history_items = raw_hist[:MAX_HISTORY_PER_PROJECT]
        except (UnicodeDecodeError, ValueError):
            history_items = []

    return {
        "ok": True,
        "manifest": manifest,
        "source_project": source_project,
        "services": services,
        "compose_yaml": compose_yaml,
        "masked_preview": mask_compose_yaml(compose_yaml),
        "history_items": history_items,
        "signature_status": sig_status,
        "mask_secrets": bool(manifest.get("mask_secrets", True)),
    }


def _extract_first_port_safe(spec_text):
    try:
        doc = yaml.safe_load(spec_text) or {}
    except yaml.YAMLError:
        return 0
    for cfg in (doc.get("services") or {}).values():
        if not isinstance(cfg, dict):
            continue
        ports = _spec_host_ports(cfg)
        if ports:
            return ports[0]
    return 0


def _actor():
    try:
        from flask import session
        return str(session.get("username") or "admin")[:64]
    except Exception:
        return "admin"


# ---------------------------------------------------------------------------
# Flask route registration
# ---------------------------------------------------------------------------

def register(m):
    @m.app.get("/workbench/project/<project>/compose/governance")
    def compose_governance_overview(project):
        if not _valid_route_project(project):
            abort(400)
        with m.status_db() as conn:
            ensure_schema(conn)
            managed = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
            draft = conn.execute("SELECT spec, revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
            live_spec = managed[1] if managed else ""
            edit_spec = draft[0] if draft else live_spec
            draft_rev = int(draft[1]) if draft else 0
            if live_spec:
                ensure_baseline_history(conn, project, live_spec)
            history = list_history(conn, project, live_spec=live_spec) if managed else []

        with closing(m.docker.from_env(timeout=8)) as client:
            containers = _project_containers(client, project)
        if not containers and not managed:
            abort(404)

        original = detect_original_compose(containers, project_name=project, managed_spec=live_spec)
        reversed_info = reverse_compose_from_containers(containers, project_name=project, mask_secrets=True) if containers else {
            "ok": False, "yaml": "", "services": [], "masked_env_keys": [], "warnings": [], "container_count": 0,
        }
        compare_spec = live_spec or reversed_info["yaml"]
        drift = compute_runtime_drift(compare_spec, containers, project_name=project)
        if managed:
            with m.status_db() as conn:
                save_drift_state(conn, project, drift)

        env_matrix = []
        depends_graph = {"services": [], "all_services": [], "start_order": [], "cycle": [], "missing_refs": [], "self_refs": [], "valid": True}
        target_spec = edit_spec or reversed_info["yaml"]
        if target_spec:
            try:
                env_matrix = extract_env_matrix(target_spec)
            except ValueError:
                env_matrix = []
            try:
                depends_graph = extract_depends_graph(target_spec)
            except ValueError:
                pass

        return jsonify(
            ok=True,
            project=project,
            managed=bool(managed),
            has_draft=bool(draft and draft[0] != live_spec),
            draft_revision=draft_rev,
            original=original,
            reversed=reversed_info,
            drift=drift,
            history=history,
            env=env_matrix,
            depends=depends_graph,
        ), 200, {"Cache-Control": "no-store"}

    @m.app.get("/workbench/project/<project>/compose/reverse")
    def compose_reverse(project):
        if not _valid_route_project(project):
            abort(400)
        with closing(m.docker.from_env(timeout=8)) as client:
            containers = _project_containers(client, project)
        if not containers:
            return jsonify(ok=False, error="未找到该项目的运行或已停止容器。"), 404
        res = reverse_compose_from_containers(containers, project_name=project, mask_secrets=True)
        if request.args.get("download") == "1":
            return Response(
                res["yaml"],
                mimetype="application/x-yaml; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{project}-reversed.compose.yaml"',
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )
        return jsonify(**res), 200, {"Cache-Control": "no-store"}

    @m.app.post("/workbench/project/<project>/compose/adopt")
    def compose_adopt(project):
        if not PROJECT_SLUG_RE.fullmatch(project or "") or brand.is_panel_project(project):
            return jsonify(ok=False, error="项目名称无效或属于面板自身项目，禁止纳管覆盖。"), 400
        if request.form.get("confirm") != "1" and not (request.is_json and (request.get_json(silent=True) or {}).get("confirm")):
            return jsonify(ok=False, error="请先确认纳管操作（仅写入面板配置，不会重启现有容器）。"), 400
        raw_spec = request.form.get("compose")
        if raw_spec is None and request.is_json:
            raw_spec = (request.get_json(silent=True) or {}).get("compose")
        if not str(raw_spec or "").strip():
            with closing(m.docker.from_env(timeout=8)) as client:
                containers = _project_containers(client, project)
            if not containers:
                return jsonify(ok=False, error="未找到该项目的容器，无法反推纳管。"), 404
            raw_spec = reverse_compose_from_containers(containers, project_name=project, mask_secrets=False)["yaml"]
        try:
            _parse_compose_doc(raw_spec)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        first_port = _extract_first_port_safe(raw_spec)
        with m.operations, m.status_db() as conn:
            ensure_schema(conn)
            if conn.execute("SELECT 1 FROM managed WHERE project=?", (project,)).fetchone():
                return jsonify(ok=False, error="该项目已由面板托管。"), 409
            conn.execute("INSERT INTO managed(project, port, spec) VALUES(?,?,?)", (project, first_port, raw_spec))
            conn.execute("INSERT OR REPLACE INTO draft_bases(project, digest) VALUES(?,?)",
                         (project, sha256(raw_spec.encode("utf-8")).hexdigest()))
            record_history(conn, project, raw_spec, "import_managed", note="从运行容器反推并纳管到面板", actor=_actor())
        try:
            automation_ops.record_audit(m.data, _actor(), "compose", "adopt", project, "ok", "from_running_containers")
        except Exception:
            pass
        return jsonify(ok=True, project=project, message="已将项目纳管到面板编辑器（未重启容器）。")

    @m.app.get("/workbench/project/<project>/compose/drift")
    def compose_drift_check(project):
        if not _valid_route_project(project):
            abort(400)
        with m.status_db() as conn:
            managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
        with closing(m.docker.from_env(timeout=8)) as client:
            containers = _project_containers(client, project)
        if not managed and not containers:
            abort(404)
        spec_text = managed[0] if managed else reverse_compose_from_containers(containers, project_name=project, mask_secrets=True)["yaml"]
        drift = compute_runtime_drift(spec_text, containers, project_name=project)
        if managed:
            with m.status_db() as conn:
                save_drift_state(conn, project, drift)
        return jsonify(**drift), 200, {"Cache-Control": "no-store"}

    @m.app.get("/workbench/compose/drift-overview")
    def compose_drift_overview():
        refresh = request.args.get("refresh") == "1"
        if refresh:
            with m.status_db() as conn:
                rows = conn.execute("SELECT project, spec FROM managed ORDER BY project").fetchall()
            if rows:
                with closing(m.docker.from_env(timeout=10)) as client:
                    results = []
                    for proj, spec in rows:
                        containers = _project_containers(client, proj)
                        results.append((proj, compute_runtime_drift(spec, containers, project_name=proj)))
                with m.status_db() as conn:
                    for proj, drift in results:
                        save_drift_state(conn, proj, drift)
        with m.status_db() as conn:
            items = list_drift_overview(conn)
        return jsonify(
            ok=True,
            drifted_count=sum(1 for i in items if i["has_drift"]),
            total=len(items),
            items=items,
        ), 200, {"Cache-Control": "no-store"}

    @m.app.get("/workbench/project/<project>/compose/history")
    def compose_history_list(project):
        if not _valid_route_project(project):
            abort(400)
        with m.status_db() as conn:
            managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                return jsonify(ok=True, managed=False, history=[]), 200, {"Cache-Control": "no-store"}
            ensure_baseline_history(conn, project, managed[0])
            history = list_history(conn, project, live_spec=managed[0])
        return jsonify(ok=True, managed=True, history=history), 200, {"Cache-Control": "no-store"}

    @m.app.get("/workbench/project/<project>/compose/history/<int:history_id>")
    def compose_history_detail(project, history_id):
        if not _valid_route_project(project):
            abort(400)
        with m.status_db() as conn:
            managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
            live_spec = managed[0] if managed else ""
            item = get_history_detail(conn, project, history_id, live_spec=live_spec)
        if not item:
            abort(404)
        return jsonify(ok=True, item=item), 200, {"Cache-Control": "no-store"}

    @m.app.post("/workbench/project/<project>/compose/history/<int:history_id>/restore")
    def compose_history_restore(project, history_id):
        if not _valid_route_project(project) or brand.is_panel_project(project):
            return jsonify(ok=False, error="禁止修改该项目的 Compose 配置。"), 403
        apply_now = (request.form.get("apply_now") == "1") or bool(
            request.is_json and (request.get_json(silent=True) or {}).get("apply_now")
        )
        with m.operations, m.status_db() as conn:
            ensure_schema(conn)
            managed = conn.execute("SELECT project, port, spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                return jsonify(ok=False, error="项目未由面板托管。"), 404
            row = conn.execute(
                "SELECT spec, digest, action FROM compose_history WHERE project=? AND id=?",
                (project, history_id),
            ).fetchone()
            if not row:
                return jsonify(ok=False, error="未找到对应的历史版本。"), 404
            target_spec, target_digest, _ = row
            try:
                _parse_compose_doc(target_spec)
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 400
            new_rev, new_hist_id, live_spec = _save_draft_mutation(
                conn, project, target_spec, "restore_history",
                note=f"回退至历史版本 #{history_id} ({target_digest[:10]})", actor=_actor(),
            )
            if not apply_now:
                return jsonify(
                    ok=True,
                    applied=False,
                    revision=new_rev,
                    history_id=new_hist_id,
                    message=f"已将历史版本 #{history_id} 恢复到草稿（第 {new_rev} 版），请核对差异后部署生效。",
                )
            prev_rel = conn.execute(
                "SELECT phase FROM compose_releases WHERE project=?", (project,)
            ).fetchone()
            if prev_rel and prev_rel[0] != "applied":
                return jsonify(ok=False, error="上次 Compose 变更尚未恢复，请先前往回滚页处理。"), 409
            _, live_port, _ = managed
            with closing(m.docker.from_env()) as d_client:
                try:
                    pinned = m.pin_snapshot(live_spec, m.service_containers(d_client, project, live_spec))
                    backup_key = m.make_backup(conn, d_client, managed, "历史版本回退前")
                except Exception:
                    return jsonify(ok=False, error="历史版本已写入草稿，但回滚点或数据备份失败，已取消部署。"), 422
            conn.execute("INSERT OR REPLACE INTO compose_releases VALUES(?,?,?,?,?)",
                         (project, live_spec, pinned, backup_key, "applying"))
            conn.commit()
            next_port = _extract_first_port_safe(target_spec) or live_port
            try:
                m.deploy(project, next_port or None, target_spec, pull=False, offline=False, remove_orphans=True)
            except Exception:
                conn.execute("UPDATE compose_releases SET phase='failed' WHERE project=?", (project,))
                return jsonify(ok=False, error="历史版本部署失败，已保留回滚点，请前往回滚页恢复。"), 500
            conn.execute("UPDATE managed SET port=?, spec=? WHERE project=?", (next_port or 0, target_spec, project))
            conn.execute("INSERT OR REPLACE INTO draft_bases(project, digest) VALUES(?,?)",
                         (project, sha256(target_spec.encode("utf-8")).hexdigest()))
            conn.execute("UPDATE compose_releases SET phase='applied' WHERE project=?", (project,))
            record_history(conn, project, target_spec, "apply", note=f"部署历史版本 #{history_id}", actor=_actor())
        return jsonify(ok=True, applied=True, revision=new_rev, message=f"已回退并重新部署历史版本 #{history_id}。")

    @m.app.post("/workbench/project/<project>/compose/env")
    def compose_env_save(project):
        if not _valid_route_project(project) or brand.is_panel_project(project):
            return jsonify(ok=False, error="禁止修改该项目的环境变量。"), 403
        payload = request.get_json(silent=True) if request.is_json else None
        if payload is None:
            raw = request.form.get("service_envs", "")
            try:
                payload = {"service_envs": json.loads(raw)}
            except ValueError:
                return jsonify(ok=False, error="环境变量数据格式无效。"), 400
        service_envs = payload.get("service_envs") if isinstance(payload, dict) else None
        expected_rev = payload.get("revision") if isinstance(payload, dict) else None
        with m.operations, m.status_db() as conn:
            managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                return jsonify(ok=False, error="项目未由面板托管，请先纳管。"), 404
            draft = conn.execute("SELECT spec, revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
            source_spec = draft[0] if draft else managed[0]
            try:
                new_spec = apply_env_updates(source_spec, service_envs)
                new_rev, hist_id, _ = _save_draft_mutation(
                    conn, project, new_spec, "env_update",
                    note=f"可视化编辑服务环境变量（{', '.join(sorted(service_envs.keys())[:4])}）",
                    actor=_actor(), expected_revision=expected_rev,
                )
            except LookupError as exc:
                return jsonify(ok=False, error=str(exc)), 404
            except RuntimeError as exc:
                return jsonify(ok=False, error=str(exc)), 409
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 400
        return jsonify(
            ok=True,
            revision=new_rev,
            history_id=hist_id,
            env=extract_env_matrix(new_spec),
            message=f"环境变量已保存至草稿第 {new_rev} 版，请核对后部署生效。",
        )

    @m.app.post("/workbench/project/<project>/compose/depends")
    def compose_depends_save(project):
        if not _valid_route_project(project) or brand.is_panel_project(project):
            return jsonify(ok=False, error="禁止修改该项目的启动顺序。"), 403
        payload = request.get_json(silent=True) if request.is_json else None
        if payload is None:
            raw = request.form.get("depends_by_service", "")
            try:
                payload = {"depends_by_service": json.loads(raw)}
            except ValueError:
                return jsonify(ok=False, error="启动顺序数据格式无效。"), 400
        deps_map = payload.get("depends_by_service") if isinstance(payload, dict) else None
        expected_rev = payload.get("revision") if isinstance(payload, dict) else None
        with m.operations, m.status_db() as conn:
            managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                return jsonify(ok=False, error="项目未由面板托管，请先纳管。"), 404
            draft = conn.execute("SELECT spec, revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
            source_spec = draft[0] if draft else managed[0]
            try:
                new_spec, tiers = apply_depends_on_updates(source_spec, deps_map)
                new_rev, hist_id, _ = _save_draft_mutation(
                    conn, project, new_spec, "depends_update",
                    note="更新多服务启动顺序（depends_on）",
                    actor=_actor(), expected_revision=expected_rev,
                )
            except LookupError as exc:
                return jsonify(ok=False, error=str(exc)), 404
            except RuntimeError as exc:
                return jsonify(ok=False, error=str(exc)), 409
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 400
        return jsonify(
            ok=True,
            revision=new_rev,
            history_id=hist_id,
            depends=extract_depends_graph(new_spec),
            start_order=tiers,
            message=f"启动顺序已保存至草稿第 {new_rev} 版，请核对后部署生效。",
        )

    @m.app.get("/workbench/project/<project>/compose/export")
    def compose_export_bundle(project):
        if not _valid_route_project(project):
            abort(400)
        include_secrets = request.args.get("include_secrets") == "1"
        with m.status_db() as conn:
            ensure_schema(conn)
            managed = conn.execute("SELECT port, spec FROM managed WHERE project=?", (project,)).fetchone()
            backup_cfg = conn.execute(
                "SELECT db_container, db_name, auto, state FROM backup_settings WHERE project=?", (project,)
            ).fetchone()
            backup_plan = conn.execute(
                "SELECT hours, keep_count, alert FROM backup_plans WHERE project=?", (project,)
            ).fetchone()
            hist_rows = [
                {"id": hid, "spec": spec, "digest": digest, "action": action, "note": note, "actor": actor, "created_at": created_at}
                for hid, spec, digest, action, note, actor, created_at in conn.execute(
                    "SELECT id, spec, digest, action, note, actor, created_at FROM compose_history WHERE project=? ORDER BY id DESC LIMIT ?",
                    (project, MAX_HISTORY_PER_PROJECT),
                ).fetchall()
            ] if managed else []
            drift = get_persisted_drift(conn, project)

        with closing(m.docker.from_env(timeout=8)) as client:
            containers = _project_containers(client, project)
        if not managed and not containers:
            abort(404)

        original = detect_original_compose(containers, project_name=project, managed_spec=managed[1] if managed else None)
        spec_text = managed[1] if managed else reverse_compose_from_containers(
            containers, project_name=project, mask_secrets=not include_secrets
        )["yaml"]
        metadata = {
            "managed": bool(managed),
            "original_compose": original,
            "drift": drift,
            "backup_settings": {
                "db_container": backup_cfg[0],
                "db_name": backup_cfg[1],
                "auto": bool(backup_cfg[2]),
            } if backup_cfg else None,
            "backup_plan": {
                "hours": backup_plan[0],
                "keep_count": backup_plan[1],
                "alert": bool(backup_plan[2]),
            } if backup_plan else None,
        }
        try:
            secret = m.bundle_secret()
        except Exception:
            secret = None
        payload, _manifest = export_project_bundle(
            project=project,
            spec_text=spec_text,
            history_rows=hist_rows,
            metadata=metadata,
            secret=secret,
            mask_secrets=not include_secrets,
            app_version=getattr(m, "APP_VERSION", ""),
        )
        try:
            automation_ops.record_audit(
                m.data, _actor(), "compose", "export_bundle", project, "ok",
                f"include_secrets={include_secrets}; bytes={len(payload)}",
            )
        except Exception:
            pass
        return send_file(
            io.BytesIO(payload),
            mimetype="application/gzip",
            as_attachment=True,
            download_name=f"{project}-migration-bundle.tar.gz",
            max_age=0,
        )

    @m.app.post("/workbench/compose/import-bundle")
    def compose_import_bundle():
        upload = request.files.get("bundle")
        if not upload:
            return jsonify(ok=False, error="请选择 .tar.gz 项目迁移包文件。"), 400
        raw_bytes = upload.read(MAX_BUNDLE_BYTES + 1)
        try:
            secret = m.bundle_secret()
        except Exception:
            secret = None
        try:
            info = inspect_import_bundle(raw_bytes, secret=secret)
        except PermissionError as exc:
            return jsonify(ok=False, error=str(exc)), 403
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400

        target_project = str(request.form.get("project") or info["source_project"] or "").strip()
        if not PROJECT_SLUG_RE.fullmatch(target_project) or brand.is_panel_project(target_project):
            return jsonify(ok=False, error="目标项目名称无效（仅允许小写字母、数字、-_，且不能为面板自身）。"), 400

        preview_only = request.form.get("preview") == "1"
        overwrite = request.form.get("overwrite") == "1"
        if preview_only:
            return jsonify(
                ok=True,
                preview=True,
                target_project=target_project,
                source_project=info["source_project"],
                services=info["services"],
                signature_status=info["signature_status"],
                mask_secrets=info["mask_secrets"],
                history_count=len(info["history_items"]),
                masked_preview=info["masked_preview"],
            )

        first_port = _extract_first_port_safe(info["compose_yaml"])
        with m.operations, m.status_db() as conn:
            ensure_schema(conn)
            exists = conn.execute("SELECT 1 FROM managed WHERE project=?", (target_project,)).fetchone()
            if exists and not overwrite:
                return jsonify(ok=False, error=f"项目 {target_project} 已存在，如需覆盖请勾选确认覆盖。"), 409
            conn.execute("INSERT OR REPLACE INTO managed(project, port, spec) VALUES(?,?,?)",
                         (target_project, first_port, info["compose_yaml"]))
            conn.execute("INSERT OR REPLACE INTO draft_bases(project, digest) VALUES(?,?)",
                         (target_project, sha256(info["compose_yaml"].encode("utf-8")).hexdigest()))
            conn.execute("INSERT OR REPLACE INTO compose_drafts(project, spec, revision) VALUES(?,?,1)",
                         (target_project, info["compose_yaml"]))
            record_history(
                conn, target_project, info["compose_yaml"], "import_bundle",
                note=f"从迁移包导入（来源 {info['source_project'] or target_project}，校验 {info['signature_status']}）",
                actor=_actor(),
            )
        try:
            automation_ops.record_audit(
                m.data, _actor(), "compose", "import_bundle", target_project, "ok",
                f"source={info['source_project']}; sig={info['signature_status']}; services={len(info['services'])}",
            )
        except Exception:
            pass
        return jsonify(
            ok=True,
            project=target_project,
            services=info["services"],
            signature_status=info["signature_status"],
            redirect_url=f"/workbench/project/{target_project}?tab=compose",
            message=f"迁移包已导入至项目 {target_project}（未自动启动容器，请核对变量与挂载后再部署）。",
        )
