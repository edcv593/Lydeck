"""Guarded container edit, diff preview, recovery rollback, clone, and Compose export."""
import hashlib
import hmac
import json
import os
import re
import shlex
import socket
import tempfile
import time
from pathlib import Path
import docker
import yaml

MASK_SENTINEL = "••••••"
SENSITIVE_KEY_RE = re.compile(r"(?:PASS|SECRET|TOKEN|KEY|AUTH|COOKIE|DSN|CREDENTIAL|PRIVATE|PWD)", re.I)
RESTART_POLICIES = {"no", "always", "unless-stopped", "on-failure"}


def is_protected(attrs):
    cid = (attrs.get("Id") or "")[:12]
    return bool(cid and cid == socket.gethostname())


def _signer_secret(data):
    path = Path(data) / "container-ops.secret"
    try:
        raw = path.read_bytes()
        if len(raw) >= 32:
            return raw
    except OSError:
        pass
    Path(data).mkdir(parents=True, exist_ok=True)
    raw = os.urandom(32)
    path.write_bytes(raw)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return raw


def _sign_plan(data, cid, payload_hash, ts=None):
    ts = int(time.time() if ts is None else ts)
    msg = f"{cid}:{payload_hash}:{ts}".encode()
    sig = hmac.new(_signer_secret(data), msg, hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"


def _verify_plan(data, cid, payload_hash, token, ttl=900):
    if not token or "." not in token:
        return False
    ts_str, sig = token.split(".", 1)
    try:
        ts = int(ts_str)
    except ValueError:
        return False
    if abs(time.time() - ts) > ttl:
        return False
    expected = _sign_plan(data, cid, payload_hash, ts)
    return hmac.compare_digest(expected, token)


def explain_docker_error(exc, action="操作"):
    """Translate Docker API/Engine exceptions into clear, actionable Chinese hints."""
    raw = str(getattr(exc, "explanation", "") or exc or "").strip()
    raw = re.sub(r"\s+", " ", raw)
    # Redact any accidental credential-like substrings
    raw = re.sub(r"(?i)(token|password|secret|authorization)\s*[:=]\s*\S+", r"\1=***", raw)
    low = raw.lower()
    if "port is already allocated" in low or "address already in use" in low:
        m = re.search(r":(\d+)\s*(?:failed|bind)", raw, re.I) or re.search(r"port\s+(\d+)", raw, re.I)
        port_hint = f"端口 {m.group(1)} " if m else "映射端口"
        return f"{port_hint}已被其他容器或宿主机占用，请编辑容器更换端口后重试。"
    if ("error while creating mount source path" in low
            or "bind source path does not exist" in low
            or "mount source path" in low
            or ("mounts denied" in low)
            or ("not a directory" in low and "mount" in low)):
        pm = re.search(r"path\s+['\"]?([^'\":]+)['\"]?", raw, re.I)
        path_hint = f"（{pm.group(1).strip()}）" if pm else ""
        return f"宿主机挂载路径不存在或不可访问{path_hint}，请检查磁盘/外接盘是否在线或修改挂载目录。"
    if "network" in low and "not found" in low:
        return "关联的 Docker 网络已不存在，请编辑容器切换网络（如 bridge）后重试。"
    if "error gathering device information" in low or "linux runtime spec devices" in low or "no such device" in low:
        return "直通设备不可用（硬件/设备路径缺失），请检查宿主机设备配置。"
    if "is already in use by container" in low or "marked for removal" in low:
        return "容器名称冲突或原容器正在移除，请刷新页面后重试。"
    if "cannot remove a running container" in low:
        return "容器仍在运行，请先停止后再删除。"
    if "no such image" in low:
        return "容器依赖的本地镜像已丢失，请先重新拉取镜像。"
    if "permission denied" in low:
        return f"权限不足，Docker 拒绝执行{action}（{raw[:120]}）。"
    if "read-only file system" in low:
        return "目标路径为只读文件系统，无法创建或写入挂载目录。"
    if raw:
        return f"Docker 拒绝执行：{raw[:180]}"
    return "Docker 未能完成此操作，请查看容器状态与日志。"


def _format_port_line(hip, hp, cp):
    hip = str(hip or "").strip()
    if not hip or hip == "0.0.0.0":
        return f"{hp}:{cp}"
    if ":" in hip:
        return f"[{hip.strip('[]')}]:{hp}:{cp}"
    return f"{hip}:{hp}:{cp}"


def _parse_port_line(line):
    text = str(line or "").strip()
    m = re.fullmatch(r"\[([^\]]+)\]:(\d+):([^:\s]+)", text)
    if m:
        return m.group(1).strip(), m.group(2), m.group(3)
    m = re.fullmatch(r":::(\d+):([^:\s]+)", text)
    if m:
        return "::", m.group(1), m.group(2)
    parts = text.split(":")
    if len(parts) == 2:
        return "", parts[0], parts[1]
    if len(parts) == 3:
        return parts[0].strip(), parts[1], parts[2]
    raise ValueError(f"端口映射格式无效: {line}（应为 宿主机端口:容器端口[/协议]）")


def extract_editable_spec(attrs):
    cfg = attrs.get("Config") or {}
    hc = attrs.get("HostConfig") or {}
    ns = attrs.get("NetworkSettings") or {}
    rp = hc.get("RestartPolicy") or {}
    rp_name = rp.get("Name") or "no"

    nano_cpus = hc.get("NanoCpus") or 0
    cpu_cores = round(nano_cpus / 1e9, 2) if nano_cpus > 0 else None
    mem = hc.get("Memory") or 0
    memory_mb = round(mem / 1048576) if mem > 0 else None

    ports = []
    for cport, bindings in (hc.get("PortBindings") or ns.get("Ports") or {}).items():
        if not bindings:
            continue
        wildcard_ports = {
            b.get("HostPort") or ""
            for b in bindings
            if (b.get("HostPort") or "") and (b.get("HostIp") or "") in ("", "0.0.0.0")
        }
        for b in bindings:
            hp = b.get("HostPort") or ""
            hip = (b.get("HostIp") or "").strip()
            if not hp:
                continue
            # Docker dual-stack exposes both 0.0.0.0:P and :::P for a single wildcard P:cport binding.
            if hip in ("::", "[::]") and hp in wildcard_ports:
                continue
            ports.append(_format_port_line(hip, hp, cport))

    mounts = []
    for m in attrs.get("Mounts") or []:
        src = m.get("Name") or m.get("Source") or ""
        dst = m.get("Destination") or ""
        if src and dst:
            mode = "rw" if m.get("RW", True) else "ro"
            mounts.append(f"{src}:{dst}:{mode}")
    mounts = sorted(set(mounts))

    env = []
    for item in cfg.get("Env") or []:
        if "=" in item:
            k, v = item.split("=", 1)
        else:
            k, v = item, ""
        env.append((k, v))

    cmd = cfg.get("Cmd")
    cmd_str = " ".join(shlex.quote(x) for x in cmd) if isinstance(cmd, list) else (cmd or "")
    return {
        "image": cfg.get("Image") or "",
        "ports": sorted(set(ports)),
        "env": env,
        "mounts": mounts,
        "network_mode": hc.get("NetworkMode") or "default",
        "cpu_cores": cpu_cores,
        "memory_mb": memory_mb,
        "restart_policy": rp_name if rp_name in RESTART_POLICIES else "no",
        "cmd": cmd_str,
    }


def _parse_lines(raw):
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [line.strip() for line in str(raw or "").splitlines() if line.strip()]


def normalize_edit_payload(payload, original_spec):
    image = str(payload.get("image") or original_spec["image"]).strip()
    if not image or len(image) > 255 or any(ch.isspace() for ch in image):
        raise ValueError("镜像名称格式无效")

    ports = []
    for line in _parse_lines(payload.get("ports") if "ports" in payload else original_spec["ports"]):
        hip, hp, cp = _parse_port_line(line)
        if not hp.isdigit() or not (1 <= int(hp) <= 65535):
            raise ValueError(f"宿主机端口无效: {hp}")
        if "/" not in cp:
            cp = f"{cp}/tcp"
        cnum, proto = cp.split("/", 1)
        if not cnum.isdigit() or not (1 <= int(cnum) <= 65535) or proto not in ("tcp", "udp"):
            raise ValueError(f"容器端口无效: {cp}")
        ports.append(_format_port_line(hip, hp, f"{cnum}/{proto}"))

    orig_env = dict(original_spec["env"])
    env = []
    if "env" in payload:
        for line in _parse_lines(payload.get("env")):
            if "=" not in line:
                raise ValueError(f"环境变量格式无效: {line}（应为 KEY=VALUE）")
            k, v = line.split("=", 1)
            k = k.strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", k):
                raise ValueError(f"环境变量名无效: {k}")
            if v == MASK_SENTINEL and k in orig_env:
                v = orig_env[k]
            env.append((k, v))
    else:
        env = list(original_spec["env"])

    mounts = []
    for line in _parse_lines(payload.get("mounts") if "mounts" in payload else original_spec["mounts"]):
        parts = line.split(":")
        if len(parts) == 2:
            src, dst = parts
            mode = "rw"
        elif len(parts) == 3 and parts[2] in ("rw", "ro"):
            src, dst, mode = parts
        else:
            raise ValueError(f"挂载目录格式无效: {line}（应为 源路径或卷名:容器路径[:rw|ro]）")
        if not src.strip() or not dst.strip().startswith("/"):
            raise ValueError(f"挂载路径无效: {line}")
        mounts.append(f"{src.strip()}:{dst.strip()}:{mode}")

    network_mode = str(payload.get("network_mode") or original_spec["network_mode"] or "default").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", network_mode):
        raise ValueError("网络模式名称无效")

    restart_policy = str(payload.get("restart_policy") or original_spec["restart_policy"] or "no").strip()
    if restart_policy not in RESTART_POLICIES:
        raise ValueError("不支持的重启策略")

    cpu_raw = payload.get("cpu_cores", original_spec["cpu_cores"])
    if cpu_raw in ("", None):
        cpu_cores = None
    else:
        try:
            cpu_cores = round(float(cpu_raw), 2)
        except (TypeError, ValueError):
            raise ValueError("CPU 核数限制必须为数字")
        if not (0.05 <= cpu_cores <= 128):
            raise ValueError("CPU 核数限制须在 0.05–128 之间")

    mem_raw = payload.get("memory_mb", original_spec["memory_mb"])
    if mem_raw in ("", None):
        memory_mb = None
    else:
        try:
            memory_mb = int(mem_raw)
        except (TypeError, ValueError):
            raise ValueError("内存限制必须为整数 (MiB)")
        if not (16 <= memory_mb <= 1048576):
            raise ValueError("内存限制须在 16–1048576 MiB 之间")

    cmd = str(payload.get("cmd") if "cmd" in payload else original_spec["cmd"]).strip()
    return {
        "image": image,
        "ports": sorted(set(ports)),
        "env": env,
        "mounts": sorted(set(mounts)),
        "network_mode": network_mode,
        "cpu_cores": cpu_cores,
        "memory_mb": memory_mb,
        "restart_policy": restart_policy,
        "cmd": cmd,
    }


def compute_diff(before, after):
    changes = []
    for field, label in [
        ("image", "镜像"),
        ("network_mode", "网络模式"),
        ("restart_policy", "重启策略"),
        ("cpu_cores", "CPU 限制 (核)"),
        ("memory_mb", "内存限制 (MiB)"),
        ("cmd", "启动命令"),
    ]:
        if before[field] != after[field]:
            changes.append({"field": label, "before": str(before[field] or "默认"), "after": str(after[field] or "默认")})
    if before["ports"] != after["ports"]:
        changes.append({"field": "端口映射", "before": ", ".join(before["ports"]) or "无", "after": ", ".join(after["ports"]) or "无"})
    if before["mounts"] != after["mounts"]:
        changes.append({"field": "挂载目录", "before": ", ".join(before["mounts"]) or "无", "after": ", ".join(after["mounts"]) or "无"})

    b_env = dict(before["env"])
    a_env = dict(after["env"])
    env_changed = []
    for k in sorted(set(b_env) | set(a_env)):
        if b_env.get(k) != a_env.get(k):
            tag = "新增" if k not in b_env else "删除" if k not in a_env else "修改"
            env_changed.append(f"{tag} {k}")
    if env_changed:
        changes.append({"field": "环境变量", "before": f"{len(b_env)} 项", "after": f"{len(a_env)} 项（" + "、".join(env_changed[:6]) + (" 等" if len(env_changed) > 6 else "") + "）"})
    return changes


def preview_edit(data, attrs, payload):
    if is_protected(attrs):
        raise PermissionError("面板自身容器受保护，禁止在线编辑重建")
    cid = attrs.get("Id") or ""
    before = extract_editable_spec(attrs)
    after = normalize_edit_payload(payload, before)
    changes = compute_diff(before, after)
    canonical = json.dumps([attrs.get("Name"), (attrs.get("State") or {}).get("Status"), before, after], sort_keys=True, ensure_ascii=False)
    payload_hash = hashlib.sha256(canonical.encode()).hexdigest()[:24]
    token = _sign_plan(data, cid, payload_hash)
    return {
        "changes": changes,
        "token": token,
        "spec": _public_spec(after),
    }


def _public_spec(spec):
    safe_env = []
    for k, v in spec["env"]:
        val = MASK_SENTINEL if (SENSITIVE_KEY_RE.search(k) and v) else v
        safe_env.append(f"{k}={val}")
    return dict(spec, env=safe_env)


def _snapshot_path(data, cid):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", cid)[:64]
    return Path(data) / "container-snapshots" / f"{safe}.json"


def _save_snapshot(data, cid, snapshot):
    p = _snapshot_path(data, cid)
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False, mode="w", encoding="utf8") as tmp:
        json.dump(snapshot, tmp, ensure_ascii=False)
    os.replace(tmp.name, p)


def _build_create_kwargs(name, spec):
    port_bindings = {}
    ports_exposed = []
    for line in spec["ports"]:
        hip, hp, cp = _parse_port_line(line)
        ports_exposed.append(cp)
        port_bindings.setdefault(cp, []).append((hip, int(hp)) if hip else int(hp))

    volumes = {}
    for line in spec["mounts"]:
        src, dst, mode = line.split(":", 2)
        if src in volumes: raise ValueError("重复挂载源，请使用 Compose")
        volumes[src] = {"bind": dst, "mode": mode}

    kwargs = {
        "image": spec["image"],
        "name": name,
        "detach": True,
        "environment": [f"{k}={v}" for k, v in spec["env"]],
        "volumes": volumes or None,
        "ports": port_bindings or None,
        "network_mode": None if spec["network_mode"] in ("", "default") else spec["network_mode"],
        "restart_policy": {"Name": spec["restart_policy"], "MaximumRetryCount": 5 if spec["restart_policy"] == "on-failure" else 0},
    }
    if spec["cpu_cores"]:
        kwargs["nano_cpus"] = int(round(spec["cpu_cores"] * 1e9))
    if spec["memory_mb"]:
        kwargs["mem_limit"] = f"{spec['memory_mb']}m"
    if spec["cmd"]:
        kwargs["command"] = shlex.split(spec["cmd"])
    return {k: v for k, v in kwargs.items() if v is not None}


def preserve_runtime(attrs, kwargs, clone=False):
    cfg = attrs.get("Config") or {}
    host = attrs.get("HostConfig") or {}
    if (host.get("AutoRemove") or host.get("Privileged") or host.get("Devices")
            or host.get("DeviceRequests") or host.get("VolumesFrom") or host.get("Tmpfs")
            or any(m.get("Type") not in ("bind", "volume") for m in attrs.get("Mounts", []))):
        raise ValueError("特殊设备、挂载或自动删除容器请使用 Compose，无法安全重建")
    for key, param in (("User","user"),("WorkingDir","working_dir"),("Entrypoint","entrypoint"),
                       ("Tty","tty"),("OpenStdin","stdin_open")):
        if cfg.get(key):
            kwargs[param] = cfg[key]
    for key, param in (("ReadonlyRootfs","read_only"),("CapDrop","cap_drop"),
                       ("SecurityOpt","security_opt"),("Dns","dns"),("ExtraHosts","extra_hosts")):
        if host.get(key):
            kwargs[param] = host[key]
    if not clone and cfg.get("Labels"):
        kwargs["labels"] = cfg["Labels"]


def apply_edit(client, data, cid, payload, token):
    container = client.containers.get(cid)
    attrs = container.attrs or {}
    if is_protected(attrs):
        raise PermissionError("面板自身容器受保护，禁止在线编辑重建")
    before = extract_editable_spec(attrs)
    after = normalize_edit_payload(payload, before)
    canonical = json.dumps([attrs.get("Name"), (attrs.get("State") or {}).get("Status"), before, after], sort_keys=True, ensure_ascii=False)
    payload_hash = hashlib.sha256(canonical.encode()).hexdigest()[:24]
    if not _verify_plan(data, attrs.get("Id") or cid, payload_hash, token):
        raise ValueError("预览凭证已过期或配置已变更，请重新预览")

    orig_name = (attrs.get("Name") or "").lstrip("/") or cid[:12]
    was_running = (attrs.get("State") or {}).get("Status") == "running"
    if before == after:
        raise ValueError("未检测到配置变更")
    if (attrs.get("State") or {}).get("Status") not in ("running", "exited", "created"):
        raise ValueError("请先确认容器处于运行或停止状态")
    if (attrs.get("Config",{}).get("Labels") or {}).get("com.docker.compose.project"):
        raise ValueError("请通过项目 Compose 配置修改，避免单独重建丢失项目关联")
    if len((attrs.get("NetworkSettings") or {}).get("Networks") or {}) > 1:
        raise ValueError("当前重建不支持多网络容器")
    backup_name = f"{orig_name}-rollback-{int(time.time())}"

    _save_snapshot(data, attrs.get("Id") or cid, {
        "old_id": attrs.get("Id") or cid,
        "name": orig_name,
        "backup_name": backup_name,
        "was_running": was_running,
        "spec": before,
        "created_at": int(time.time()),
    })

    kwargs = _build_create_kwargs(orig_name, after)
    preserve_runtime(attrs, kwargs)
    created = None
    renamed = False
    stopped = False
    try:
        if was_running:
            container.stop(timeout=15)
            stopped = True
        container.rename(backup_name)
        renamed = True
        created = client.containers.create(**kwargs)
        if was_running:
            created.start()
            time.sleep(0.7)
            created.reload()
            if created.status != "running" or created.attrs.get("RestartCount", 0):
                raise RuntimeError("新容器启动后退出")
        return {
            "id": created.id,
            "name": orig_name,
            "backup_name": backup_name,
            "rollback_available": True,
            "message": f"容器 {orig_name} 已按新配置重建" + ("并启动" if was_running else "") + "，原容器保留为回滚点",
        }
    except Exception as exc:
        try:
            if created is not None:
                created.remove(force=True)
            if renamed:
                container.rename(orig_name)
            if stopped:
                container.start()
                time.sleep(0.7)
            container.reload()
            restored = container.attrs
            if (restored.get("Name") or "").lstrip("/") != orig_name or (
                (restored.get("State") or {}).get("Status") == "running") != was_running:
                raise RuntimeError("容器状态与原状态不符")
        except Exception as recovery_error:
            raise RuntimeError(f"重建失败，未能确认回滚。请检查原容器 {orig_name} 和回滚点 {backup_name}") from recovery_error
        raise RuntimeError(f"重建失败，已自动回滚并核对原容器 {orig_name}") from exc


def rename_container(client, data, cid, new_name):
    """Rename a Docker container in-place without restarting it, migrating saved alias/note metadata."""
    clean_new = str(new_name or "").strip().lstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", clean_new):
        raise ValueError("容器名称格式无效（1–128 位，需以字母或数字开头，仅允许字母、数字、点、下划线、连字符）")
    container = client.containers.get(cid)
    attrs = container.attrs or {}
    compose_proj = ((attrs.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project", "")
    import brand as _brand
    if is_protected(attrs) or _brand.is_panel_project(compose_proj):
        raise PermissionError("面板自身容器受保护，禁止重命名")
    old_name = (attrs.get("Name") or container.name or "").lstrip("/")
    if clean_new == old_name:
        raise ValueError("新名称与当前容器名相同")
    container.rename(clean_new)
    if data:
        try:
            import container_meta
            container_meta.rename_meta(data, old_name, clean_new)
        except Exception:
            pass
    return {
        "ok": True,
        "id": container.id,
        "old_name": old_name,
        "name": clean_new,
        "compose_project": compose_proj,
        "message": f"容器已重命名为 {clean_new}",
    }


def clone_container(client, cid, new_name, keep_ports=False):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}", new_name or ""):
        raise ValueError("新容器名称格式无效（仅支持字母、数字、._-）")
    source = client.containers.get(cid)
    attrs = source.attrs or {}
    if is_protected(attrs):
        raise ValueError("禁止克隆当前面板容器")
    spec = extract_editable_spec(attrs)
    if keep_ports and spec["ports"] and attrs.get("State", {}).get("Running"):
        raise ValueError("端口已被原容器占用，请取消保留端口")
    if spec["network_mode"] == "host":
        raise ValueError("主机网络无法隔离端口，请使用 Compose")
    spec["mounts"] = [v.rsplit(":", 1)[0]+":ro" for v in spec["mounts"]]
    if not keep_ports:
        spec["ports"] = []
    kwargs = _build_create_kwargs(new_name, spec)
    preserve_runtime(attrs, kwargs, clone=True)
    cloned = client.containers.create(**kwargs)
    return {"id": cloned.id, "name": new_name, "message": f"已克隆为新容器 {new_name}（未启动，请核对端口与挂载后启动）"}


def container_to_compose(attrs):
    name = (attrs.get("Name") or "service").lstrip("/") or "service"
    svc = re.sub(r"[^a-zA-Z0-9_-]", "-", name).strip("-") or "app"
    spec = extract_editable_spec(attrs)
    entry = {"image": spec["image"]}
    cfg = attrs.get("Config") or {}
    for key, field in (("Entrypoint","entrypoint"), ("User","user"), ("WorkingDir","working_dir")):
        if cfg.get(key):
            entry[field] = cfg[key]
    if spec["ports"]:
        entry["ports"] = spec["ports"]
    if spec["mounts"]:
        entry["volumes"] = spec["mounts"]
    if spec["env"]:
        env_out = {}
        for k, v in spec["env"]:
            env_out[k] = f"${{{k}}}" if (SENSITIVE_KEY_RE.search(k) and v) else v
        entry["environment"] = env_out
    if spec["restart_policy"] and spec["restart_policy"] != "no":
        entry["restart"] = spec["restart_policy"]
    if spec["network_mode"] and spec["network_mode"] not in ("default", "bridge"):
        entry["network_mode"] = spec["network_mode"]
    if spec["cmd"]:
        entry["command"] = shlex.split(spec["cmd"])
    doc = {"services": {svc: entry}}
    for mount in attrs.get("Mounts", []):
        if mount.get("Type") == "volume" and mount.get("Name"):
            doc.setdefault("volumes", {})[mount["Name"]] = {"external": True}
    if spec["cpu_cores"]: entry["cpus"] = spec["cpu_cores"]
    if spec["memory_mb"]: entry["mem_limit"] = str(spec["memory_mb"])+"m"
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
