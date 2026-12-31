"""Import portable templates from the official online catalogs."""
import ipaddress
import os
from graphlib import CycleError, TopologicalSorter
import re
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.request import urlopen

import yaml
import net_accel


def _fetch_bytes(url, timeout=15, max_bytes=524289):
    if net_accel.relay_config(scope="store") or net_accel.proxy_map():
        return net_accel.fetch_url_bytes(url, timeout=timeout, max_bytes=max_bytes, scope="store")
    with urlopen(url, timeout=timeout) as response:
        return response.read(max_bytes)

REPOSITORIES = {
    "1panel": ("1Panel-dev/appstore", r"apps/([a-z0-9-]+)/[A-Za-z0-9._-]+/docker-compose.yml"),
    "casaos": ("IceWhaleTech/CasaOS-AppStore", r"Apps/([A-Za-z0-9_-]+)/docker-compose.yml"),
    "fnos": ("conversun/fnos-apps", r"apps/([a-z0-9-]+)/fnos/docker/docker-compose.yaml"),
    "curated": (os.getenv("CURATED_STORE_REPO", "edcv593/docker-manger-store"), r"apps/([a-z0-9-]+)/docker-compose\.ya?ml"),
}
CURATED_BRANCH = os.getenv("CURATED_STORE_BRANCH", "main")


def set_curated_repo(repo, branch="main"):
    global CURATED_BRANCH
    REPOSITORIES["curated"] = (repo, r"apps/([a-z0-9-]+)/docker-compose\.ya?ml")
    CURATED_BRANCH = branch or "main"


def _repo_branch(source):
    return CURATED_BRANCH if source == "curated" else "main"


def _curated_starter_dir():
    return Path(__file__).resolve().parents[1] / "curated_store_starter"


def _is_default_curated_repo(repo):
    return repo == os.getenv("CURATED_STORE_REPO", "edcv593/docker-manger-store")


def _local_curated_index():
    starter_apps = _curated_starter_dir() / "apps"
    if not starter_apps.is_dir():
        return {}
    apps = {}
    for cf in sorted(starter_apps.glob("*/docker-compose.y*ml")):
        slug = cf.parent.name
        if re.fullmatch(r"[a-z0-9-]+", slug):
            apps.setdefault(slug, []).append(f"apps/{slug}/{cf.name}")
    return apps


def _extract_compose_images(compose_path):
    try:
        doc = yaml.safe_load(Path(compose_path).read_text(encoding="utf-8-sig")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return []
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict):
        return []
    images = []
    for sdef in services.values():
        if isinstance(sdef, dict) and isinstance(sdef.get("image"), str):
            img = sdef["image"].strip()
            if img and img not in images:
                images.append(img)
    return images


def _local_curated_metadata(name, rel_path):
    from urllib.parse import urlsplit

    app_dir = _curated_starter_dir() / "apps" / name
    meta_file = app_dir / "meta.yml"
    try:
        doc = yaml.safe_load(meta_file.read_text(encoding="utf-8")) or {} if meta_file.is_file() else {}
    except (OSError, ValueError, yaml.YAMLError):
        doc = {}
    cats = doc.get("categories") or doc.get("tags") or [catalog_category(name)]
    if isinstance(cats, str):
        cats = [cats]
    keywords = doc.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [keywords]
    icon = str(doc.get("icon") or "").strip()
    if icon:
        parsed = urlsplit(icon)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username:
            icon = ""
    images = _extract_compose_images(_curated_starter_dir() / rel_path)
    return {
        "title": str(doc.get("title") or name),
        "categories": [str(c) for c in cats if str(c).strip()] or [catalog_category(name)],
        "description": str(doc.get("description") or "")[:700],
        "icon": icon,
        "keywords": [str(k).strip() for k in keywords if str(k).strip()],
        "images": images,
        "starter": True,
    }


def local_curated_catalog():
    listings = _local_curated_index()
    metadata = {name: _local_curated_metadata(name, paths[0]) for name, paths in listings.items()}
    return listings, metadata


VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def deployment_review(doc):
    """Classify a Compose document without creating containers or resolving secrets."""
    risks, blockers = [], []
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict) or not services:
        return [], ["缺少 services 服务定义"]
    if "include" in doc:
        blockers.append("请合并外部 include 文件")
    for name, svc in services.items():
        if not isinstance(name, str) or not isinstance(svc, dict):
            blockers.append("服务配置格式无效")
            continue
        if "build" in svc or "extends" in svc or not isinstance(svc.get("image"), str) or not svc.get("image"):
            blockers.append(f"{name} 需要预构建 image，不能依赖本地 build 或 extends")
        if svc.get("env_file"):
            blockers.append(f"{name} 请将外部 env_file 改为显式 environment")
        if svc.get("network_mode") == "host" and (svc.get("ports") or svc.get("networks")):
            blockers.append(f"{name} 使用 host 网络时请移除 ports 和 networks")
        for field, label in (("privileged","特权模式"), ("devices","设备直通"),
                             ("device_cgroup_rules","设备访问规则"), ("cap_add","附加 Linux 权限"),
                             ("security_opt","自定义安全策略")):
            if svc.get(field):
                risks.append(f"{name} · {label} ({field})")
        for field in ("network_mode","pid","ipc","uts"):
            if svc.get(field) == "host" or "$" in str(svc.get(field,"")):
                risks.append(f"{name} · {field} 可能共用宿主机命名空间")
        for mount in svc.get("volumes") or []:
            src = mount.get("source") if isinstance(mount,dict) else str(mount).split(":")[0]
            if src and (str(src).endswith(".sock") or str(src).rstrip("/") in ("","/etc","/var","/run","/var/run","/dev","/proc","/sys","/var/lib/docker")):
                risks.append(f"{name} · 敏感宿主机挂载 {src}")
    return list(dict.fromkeys(risks)), list(dict.fromkeys(blockers))


def fetch_raw_compose(source, path, version=None, *, native=False, automatic=True, app_root="/srv/docker"):
    """Fetch raw upstream Compose YAML and clean platform glue so ANY app can be edited & deployed via Compose."""
    if source not in REPOSITORIES:
        raise ValueError("请选择商店来源")
    repo, pattern = REPOSITORIES[source]
    match = re.fullmatch(pattern, path.strip())
    if not match:
        raise ValueError("模板路径格式不正确")
    slug = re.sub(r"[^a-z0-9-]+", "-", match[1].lower()).strip("-") or "app"
    url = f"https://raw.githubusercontent.com/{repo}/{_repo_branch(source)}/{match[0]}"
    local_file = _curated_starter_dir() / match[0] if (source == "curated" and _is_default_curated_repo(repo)) else None
    has_local = bool(local_file and local_file.is_file())
    try:
        text = _fetch_bytes(url, timeout=4 if has_local else 15, max_bytes=131073)
    except HTTPError as error:
        if error.code in (404, 410) and has_local:
            text = local_file.read_bytes()
        elif error.code in (404, 410):
            raise ValueError("上游已移除这个模板版本") from error
        else:
            raise
    except OSError:
        if has_local:
            text = local_file.read_bytes()
        else:
            raise
    if len(text) > 131072:
        raise ValueError("模板超过 128 KiB")
    raw = text.decode("utf-8-sig")
    if native:
        yaml.safe_load(raw)
        return slug, raw, ["保留上游原文，请先核对变量、目录和外部依赖。"]
    data_root = f"{app_root}/{slug}/data"
    raw = raw.replace("${DOCKER_MIRROR}", "")
    if isinstance(version, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
        raw = raw.replace("${VERSION}", version)
    raw = raw.replace("${TRIM_PKGVAR:?}", data_root).replace("${TRIM_PKGVAR}", data_root)
    raw = re.sub(r"\$\{PANEL_APP_PORT_HTTP:-([0-9]+)\}", r"\1", raw)
    raw = re.sub(r"\$\{PANEL_APP_PORT_HTTPS:-([0-9]+)\}", r"\1", raw)
    raw = raw.replace("${PANEL_APP_PORT_HTTP}", "18080").replace("${PANEL_APP_PORT_HTTPS}", "18443")
    raw = re.sub(r"\$\{(?:DATA_PATH|APP_DATA_DIR|DATA_DIR)(?::-[^}]*)?\}", data_root, raw)
    raw = raw.replace("$AppDataDir", data_root)
    raw = re.sub(r"\$\{CONTAINER_NAME(?::-[^}]*)?\}", slug, raw)
    raw = _expand_defaults(raw)

    doc = yaml.safe_load(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        raise ValueError("上游模板缺少有效的 services 定义")

    # Strip non-runtime platform metadata & external 1panel-network boilerplate
    for k in list(doc.keys()):
        if str(k).startswith("x-") or k == "version":
            doc.pop(k, None)
    nets = doc.get("networks")
    if isinstance(nets, dict) and "1panel-network" in nets:
        if isinstance(nets["1panel-network"], dict) and nets["1panel-network"].get("external"):
            nets.pop("1panel-network", None)
        if not nets:
            doc.pop("networks", None)

    warnings = []
    for sname, sdef in list(doc["services"].items()):
        if not isinstance(sdef, dict):
            continue
        for k in list(sdef.keys()):
            if str(k).startswith("x-"):
                sdef.pop(k, None)
        snets = sdef.get("networks")
        if isinstance(snets, list) and "1panel-network" in snets:
            snets = [n for n in snets if n != "1panel-network"]
            if snets:
                sdef["networks"] = snets
            else:
                sdef.pop("networks", None)
        elif isinstance(snets, dict) and "1panel-network" in snets:
            snets.pop("1panel-network", None)
            if not snets:
                sdef.pop("networks", None)
        if isinstance(sdef.get("container_name"), str) and "$" in sdef["container_name"]:
            sdef.pop("container_name", None)
        if not sdef.get("restart"):
            sdef["restart"] = "unless-stopped"
        if sdef.get("privileged") is True:
            warnings.append(f"服务 {sname} 启用了 privileged 特权模式，请确认镜像来源可信")
        if sdef.get("network_mode") == "host":
            warnings.append(f"服务 {sname} 使用 host 主机网络，将直接监听宿主机端口")
        if sdef.get("devices"):
            warnings.append(f"服务 {sname} 声明了宿主机设备直通（devices），若无对应硬件可先删除该段")
        for vol in (sdef.get("volumes") or []):
            vstr = vol.get("source", "") if isinstance(vol, dict) else str(vol).split(":", 1)[0]
            if vstr.startswith("/var/run/docker.sock"):
                warnings.append(f"服务 {sname} 挂载了 Docker Socket，具备宿主机容器管理权限")

    if automatic:
        from store_repair import adapt
        warnings.extend(adapt(source, path, doc))
    cleaned_yaml = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    leftover = sorted({m.group(1) or m.group(2) for m in VARIABLE.finditer(cleaned_yaml)})
    if leftover:
        warnings.append("以下占位变量尚未赋值，部署前请按需替换为实际值：" + ", ".join(leftover[:10]))
    return slug, cleaned_yaml, warnings


def fetch_template(source, path, version=None):
    if source not in REPOSITORIES:
        raise ValueError("请选择商店来源")
    repo, pattern = REPOSITORIES[source]
    match = re.fullmatch(pattern, path.strip())
    if not match:
        raise ValueError("模板路径格式不正确")
    url = f"https://raw.githubusercontent.com/{repo}/{_repo_branch(source)}/{match[0]}"
    local_file = _curated_starter_dir() / match[0] if (source == "curated" and _is_default_curated_repo(repo)) else None
    has_local = bool(local_file and local_file.is_file())
    try:
        text = _fetch_bytes(url, timeout=4 if has_local else 15, max_bytes=131073)
    except HTTPError as error:
        if error.code in (404, 410):
            if has_local:
                text = local_file.read_bytes()
            else:
                raise ValueError("上游已移除这个模板版本") from error
        else:
            raise
    except OSError:
        if has_local:
            text = local_file.read_bytes()
        else:
            raise
    if len(text) > 131072:
        raise ValueError("模板超过 128 KiB")
    template = text.decode("utf-8-sig")
    if source == "fnos":
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
            raise ValueError("请先同步飞牛社区商店，以确定镜像版本")
        template = template.replace("${DOCKER_MIRROR}", "").replace("${VERSION}", version)
        template = template.replace("${TRIM_PKGVAR:?}", "./data")
    doc = yaml.safe_load(template)
    from store_repair import adapt
    notes = adapt(source, path, doc)
    notes.extend(portable_defaults(doc))
    import store_smart
    if isinstance(doc,dict) and isinstance(doc.get("services"),dict):
        notes.extend(store_smart.portable(doc["services"]))
        notes.extend(store_smart.dependencies(doc["services"]))
    risks, blockers = deployment_review(doc)
    if any(note.startswith("PHP-FPM 已适配") for note in notes):
        risks.extend(notes)
    try:
        inline = store_smart.inline_configs(doc) if isinstance(doc,dict) and isinstance(doc.get("services"),dict) else None
        if inline:
            clean,refs=inline
            result=normalize_stack(source,match[1],clean,force_stack=True)
            result[1]["configs"]=doc["configs"]
            for service,items in refs.items():
                result[1]["services"][service]["configs"]=items
            notes.append("已保留模板内置只读配置")
        else:
            result = normalize_stack(source, match[1], doc)
        if risks or blockers:
            raise ValueError("；".join(blockers or risks))
    except ValueError as exc:
        if notes:
            exc.args = ("自动适配 · "+"；".join(notes)+"；"+"；".join(blockers or risks or [str(exc)]),)
        exc.check_doc = doc
        exc.install_mode = "blocked" if blockers else "advanced" if risks else "native"
        raise
    if notes:
        result[0]["auto_adapted"] = notes
    store_smart.mark_secrets(result[0],doc["services"])
    result[0].update(upstream_source=source, upstream_path=path)
    return result


BASIC_FIELDS = {
    "image", "ports", "volumes", "environment", "restart", "container_name",
    "labels", "command", "entrypoint", "working_dir", "user", "hostname",
    "domainname", "stdin_open", "tty", "shm_size", "stop_grace_period",
    "stop_signal", "init", "platform", "pull_policy", "logging",
    "extra_hosts", "dns", "dns_search", "expose", "profiles", "ulimits",
    "tmpfs", "read_only", "mem_limit", "memswap_limit", "mem_reservation",
    "cpus", "cpu_shares", "cpu_quota", "cpu_period", "cpuset", "pids_limit",
    "oom_kill_disable", "oom_score_adj", "pid", "ipc", "runtime",
    "group_add", "userns_mode", "mac_address",
    "security_opt", "cap_add", "cap_drop", "sysctls", "deploy", "x-casaos",
}
_SAFE_RUNTIME_FIELDS = (
    "command", "entrypoint", "working_dir", "user", "hostname", "domainname",
    "stdin_open", "tty", "shm_size", "stop_grace_period", "stop_signal",
    "init", "platform", "pull_policy", "logging", "extra_hosts", "dns",
    "dns_search", "expose", "tmpfs", "read_only", "ulimits", "sysctls",
    "mem_limit", "mem_reservation", "cpus", "cpu_shares", "pids_limit",
    "pid", "ipc", "runtime", "group_add",
    "security_opt", "cap_add", "cap_drop", "deploy", "labels",
)


def _expand_defaults(value):
    if isinstance(value, str):
        return re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-([^}]*)\}", r"\1", value)
    if isinstance(value, list):
        return [_expand_defaults(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_defaults(v) for k, v in value.items()}
    return value


def _allowed_service_field(field, value):
    if field in BASIC_FIELDS or (isinstance(field, str) and field.startswith("x-")):
        return True
    if field == "privileged" and value is False:
        return True
    if field == "network_mode" and value in (None, "bridge", "default"):
        return True
    return False


def _tcp_mapping(port):
    """Parse a UDP endpoint with the same range checks as TCP, preserving its protocol separately."""
    if isinstance(port, str) and port.lower().endswith("/udp"):
        return port[:-4], "udp"
    if isinstance(port, dict) and port.get("protocol") == "udp":
        return {**port, "protocol": "tcp"}, "udp"
    return port, "tcp"


def parse_port(port):
    port = _expand_defaults(port)
    if isinstance(port, str):
        port = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*-([0-9]+)\}", r"\1", port)
    if isinstance(port, int) and not isinstance(port, bool):
        published, target = "", str(port)
    elif isinstance(port, dict) and port.get("protocol", "tcp") == "tcp":
        published, target = str(port.get("published", "")), str(port.get("target", ""))
    elif isinstance(port, str):
        if "$" in port.removesuffix("/tcp").rsplit(":", 1)[-1]:
            raise ValueError("请明确指定容器端口")
        port = re.sub(r"\$\{[^}]+\}", "18084", port)
        parts = port.removesuffix("/tcp").split(":")
        if len(parts) == 1:
            published, target = "", parts[0]
        elif len(parts) in (2, 3):
            published, target = parts[-2:]
        else:
            published, target = "", ""
    else:
        published, target = "", ""
    if not target.isascii() or not target.isdecimal() or not 1 <= int(target) <= 65535:
        raise ValueError("无法识别模板的容器端口")
    default_port = int(published) if published.isascii() and published.isdecimal() else 18084
    return default_port, int(target)


def check_fields(services):
    issues = []
    hints = {
        "privileged": "请选择无需特权模式的版本",
        "devices": "需要设备映射，请选择无需直通设备的版本",
        "build": "请选择提供预构建镜像的版本",
        "network_mode": "请选择使用 Compose 默认网络的版本",
        "env_file": "请选择直接声明 environment 的版本",
    }
    for name, service in services.items():
        if not isinstance(name, str) or not isinstance(service, dict):
            raise ValueError("服务名称或配置格式无效")
        def issue(field, hint):
            if len(issues) < 8:
                issues.append(f"services.{name}.{field} · {hint}")
        for field in sorted(set(service) - {"depends_on", "networks", "healthcheck"}, key=str):
            if not _allowed_service_field(field, service.get(field)):
                issue(field, hints.get(field, "暂不支持此字段，请更换模板版本"))
        for field in ("ports", "volumes"):
            value = service.get(field)
            if value is not None and not isinstance(value, list):
                issue(field, "请使用列表格式")
        env = service.get("environment")
        if env is not None and (not isinstance(env, (dict,list)) or
                isinstance(env, list) and any(not isinstance(v,str) for v in env) or
                isinstance(env, dict) and any(not isinstance(k,str) or isinstance(v,(list,dict)) for k,v in env.items())):
            issue("environment", "请使用键值映射或 KEY=VALUE 字符串列表")
        health = service.get("healthcheck")
        if health is not None and not isinstance(health,dict):
            issue("healthcheck", "请使用包含 test 或 disable 的配置映射")
        ports = service.get("ports")
        if isinstance(ports, list):
            has_tcp = any(_tcp_mapping(p)[1] == "tcp" for p in ports)
            for i, port in enumerate(ports):
                try:
                    parse_port(_tcp_mapping(port)[0] if has_tcp else port)
                except ValueError:
                    issue(f"ports[{i}]", "请使用 TCP 映射，例如 8080:80，容器端口范围为 1–65535")
        img_val = _expand_defaults(service.get("image")) if isinstance(service.get("image"), str) else service.get("image")
        if not isinstance(img_val, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", img_val):
            issue("image", "请指定可拉取的镜像名称和版本")
    if issues:
        raise ValueError("\n".join(issues))


def portable_defaults(doc):
    """Normalize explicit Compose defaults before retrying ordinary installation rules."""
    if not isinstance(doc,dict) or not isinstance(doc.get("services"),dict):
        return []
    notes=[]
    for name,svc in doc["services"].items():
        if not isinstance(svc,dict):
            continue
        image=svc.get("image")
        if isinstance(image,str):
            normalized=re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*-([a-zA-Z0-9._/-]+)\}",r"\1",image)
            if normalized!=image:
                svc["image"]=normalized
                notes.append(f"{name} · 已采用模板显式镜像默认值")
        ports=svc.get("ports")
        if isinstance(ports,list):
            for i,port in enumerate(ports):
                if isinstance(port,dict) and isinstance(port.get("published"),str) and re.fullmatch(
                        r"\$\{(?:PANEL_APP_PORT_[A-Z0-9_]+|HOST_PORT|HTTP_PORT|HTTPS_PORT|APP_PORT)\}",port["published"]):
                    if str(port.get("target","")).isdigit() and 0<int(port["target"])<=65535:
                        ports[i]={**port,"published":str(port["target"])}
                        notes.append(f"{name} · 宿主机端口改由安装表单分配")
        mounts=svc.get("volumes")
        if isinstance(mounts,list):
            for i,mount in enumerate(mounts):
                if not isinstance(mount,str):
                    continue
                # Keep only unambiguous default paths. Do not drop bind options.
                normalized=re.sub(r"^\$\{[A-Za-z_][A-Za-z0-9_]*-([./][\w./-]*)\}(?=[:/])",r"\1",mount)
                if normalized!=mount:
                    mounts[i]=normalized
                    notes.append(f"{name} · 已解析模板默认挂载路径")
    return notes


def _mount_fields(value):
    # The install form supplies the host path. Required variables can contain colons.
    value = _expand_defaults(value)
    if isinstance(value, str):
        return re.sub(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:\?[^}]*\}(?=/|:)", "./data", value)
    return value


def normalize(source, name, spec):
    services = spec.get("services") if isinstance(spec, dict) else None
    if not isinstance(services, dict) or len(services) != 1:
        raise ValueError("目前在线导入支持单服务模板")
    nets_raw = spec.get("networks")
    if source == "1panel" and isinstance(nets_raw, dict) and list(nets_raw) == ["1panel-network"] and isinstance(nets_raw.get("1panel-network"), dict) and nets_raw["1panel-network"].get("external") is True:
        spec = dict(spec)
        spec.pop("networks")
        name_key, original = next(iter(services.items()))
        if isinstance(original, dict) and original.get("networks") == ["1panel-network"]:
            service_copy = dict(original)
            service_copy.pop("networks")
            services = {name_key: service_copy}
    if any(k not in {"services", "name", "version"} and not str(k).startswith("x-") for k in spec):
        raise ValueError("模板依赖额外的 Compose 资源")
    service = next(iter(services.values()))
    if not isinstance(service, dict):
        raise ValueError("服务配置必须是键值映射")
    unsupported = sorted((f for f in service if not _allowed_service_field(f, service.get(f))), key=str)
    if unsupported:
        name = next(iter(services))
        raise ValueError(f"服务 {name} 包含暂不支持的字段：{', '.join(map(str, unsupported))}")
    image = _expand_defaults(service.get("image", ""))
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", image):
        raise ValueError("模板需要明确指定镜像")
    ports = service.get("ports") or []
    if len(ports) != 1:
        raise ValueError("请选择仅发布一个 TCP 端口的模板")
    default_port, target = parse_port(ports[0])
    mounts = []
    for item in service.get("volumes") or []:
        item = _mount_fields(item)
        if isinstance(item, str) and item.startswith("/") and ":" not in item:
            dest, read_only = item, False
        elif isinstance(item, dict) and item.get("type") == "bind":
            dest, read_only = item.get("target"), bool(item.get("read_only"))
        elif isinstance(item, str) and len(item.split(":")) in (2, 3) and not item.split(":")[0].startswith("/var/run"):
            parts = item.split(":")
            if len(parts) == 3 and parts[2] not in ("ro", "rw"):
                raise ValueError("挂载选项需通过 Compose 人工核对")
            dest, read_only = parts[1], len(parts) == 3 and parts[2] == "ro"
        else:
            raise ValueError("模板含不受支持的挂载")
        if not isinstance(dest, str) or not dest.startswith("/") or "$" in dest or ".." in PurePosixPath(dest).parts:
            raise ValueError("模板挂载目标无效")
        mounts.append({"target": dest, "read_only": read_only})
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict((part.partition("=")[0], part.partition("=")[2]) for part in env)
    if not isinstance(env, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", str(k)) for k in env):
        raise ValueError("模板环境变量格式无效")
    env = {k: _expand_defaults(v) for k, v in env.items()}
    for key, value in env.items():
        if isinstance(value, str):
            env[key] = re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*-([^{}$]*)\}", r"\1", value)
    required = [k for k,v in env.items() if re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?\?",str(v))]
    defaults = {k: ("" if v is None or VARIABLE.search(str(v)) or k in required else str(v)) for k,v in env.items()}
    meta = {"name": name, "category": "在线模板", "description": image, "port": default_port,
            "target": int(target), "mounts": mounts, "env": defaults, "required_env":required}
    result = {"image": image, "restart": "unless-stopped"}
    for key in _SAFE_RUNTIME_FIELDS:
        if key in service:
            val = _expand_defaults(service[key])
            if key in ("command", "entrypoint", "user", "deploy") and "$" in str(val):
                unmatched = [
                    m.group(1) or m.group(2)
                    for m in VARIABLE.finditer(str(val))
                    if (m.group(1) or m.group(2)) not in defaults
                ]
                if unmatched or "${" in str(val):
                    raise ValueError("模板命令或运行配置依赖额外环境变量")
            result[key] = val
    return meta, result


def configured_spec(meta, service, form, port, bind_ip, *, app_key="", volume_defs=None, prefix="web"):
    for key in meta.get("required_env",[]):
        if not form.get("env_"+key,"").strip():
            raise ValueError(f"请填写必需的环境变量 {key}")
    service = dict(service)
    host = ipaddress.ip_address(bind_ip)
    address = f"[{host}]" if host.version == 6 else str(host)
    service["ports"] = [f"{address}:{port}:{meta['target']}"]
    service["environment"] = {
        key: form.get("env_" + key, default).replace("$", "$$")
        for key, default in meta["env"].items()
    }
    volumes = []
    owned = volume_defs is None
    if owned:
        volume_defs = {}
    for index, mount in enumerate(meta["mounts"]):
        source = form.get(f"mount_{index}", "").strip()
        if source=="@volume":
            import store_plan
            if mount.get("read_only") or not store_plan.copy_directory(app_key,mount["target"]):
                raise ValueError("无法为此挂载自动创建项目卷")
            import hashlib
            name="lydeck_data_"+hashlib.sha256(f"{prefix}:{mount['target']}".encode()).hexdigest()[:16]
            if name in volume_defs:
                raise ValueError("自动规划卷与现有卷名称冲突")
            volume_defs[name]={}
            volumes.append({"type":"volume","source":name,"target":mount["target"]})
            continue
        if source=="@image":
            volumes.append({"type":"bind","source":"@image","_image_default":True,**mount})
            continue
        path = PurePosixPath(source)
        if not path.is_absolute() or ".." in path.parts or "$" in source or path == PurePosixPath("/"):
            raise ValueError("数据目录必须是 Docker 主机上的绝对路径")
        import store_plan
        binding={"type":"bind","source":str(path),**mount}
        if mount.get("read_only") or store_plan.mount_kind(mount.get("target"))=="file":
            binding["bind"]={"create_host_path":False}
        volumes.append(binding)
    if volumes:
        service["volumes"] = volumes
    doc={"services":{"web":service}}
    if owned and volume_defs:
        doc["volumes"]=volume_defs
    return yaml.safe_dump(doc,sort_keys=False)


def catalog_index(source):
    import json

    repo, pattern = REPOSITORIES[source]
    url = f"https://api.github.com/repos/{repo}/git/trees/{_repo_branch(source)}?recursive=1"
    try:
        tree = json.loads(_fetch_bytes(url, timeout=30, max_bytes=8 * 1024 * 1024).decode("utf-8"))
    except HTTPError as error:
        if source == "curated" and error.code in (404, 410):
            if _is_default_curated_repo(repo):
                apps = _local_curated_index()
                if apps:
                    return apps
            raise ValueError(
                f"精选源仓库 {repo} ({_repo_branch(source)}) 不存在或未公开（HTTP {error.code}），请在「⚙ 配置精选源仓库」中检查仓库名和分支"
            ) from error
        raise
    except OSError:
        if source == "curated" and _is_default_curated_repo(repo):
            apps = _local_curated_index()
            if apps:
                return apps
        raise
    if tree.get("truncated") or not isinstance(tree.get("tree"), list):
        raise ValueError("上游目录不完整，已保留上次同步结果")
    apps = {}
    for item in tree["tree"]:
        if item.get("type") != "blob":
            continue
        path = item.get("path", "")
        match = re.fullmatch(pattern, path)
        if match and ".." not in path.split("/"):
            apps.setdefault(match[1], []).append(path)
    if not apps:
        raise ValueError("上游没有返回应用目录")
    return apps


def catalog_category(name):
    name = name.lower()
    for category, words in {
        "影音": ("jellyfin", "emby", "plex", "music", "navidrome", "audiobook"),
        "存储与下载": ("torrent", "alist", "nextcloud", "file", "download", "aria"),
        "数据库": ("postgres", "redis", "mariadb", "mysql", "mongo", "influx"),
        "网络与监控": ("kuma", "nginx", "traefik", "grafana", "proxy", "prometheus"),
        "开发工具": ("git", "code", "hugo", "cyberchef", "it-tools", "jupyter"),
    }.items():
        if any(word in name for word in words):
            return category
    return "其他应用"


def validate_services(services):
    """Validate the portable Compose graph without contacting Docker."""
    if not isinstance(services,dict) or not services:
        raise ValueError("模板缺少服务定义")
    graph = TopologicalSorter()
    links = []
    for name, service in services.items():
        if not isinstance(name,str) or not isinstance(service,dict):
            raise ValueError("服务名称或配置格式无效")
        deps = service.get("depends_on", [])
        if not isinstance(deps,(dict,list)):
            raise ValueError(f"服务 {name} 的依赖格式无效")
        for dep in deps:
            if not isinstance(dep,str) or dep not in services:
                raise ValueError(f"服务 {name} 缺少依赖 {dep}，请选择包含该服务的完整模板")
            rule = deps[dep] if isinstance(deps,dict) else {}
            if not isinstance(rule,dict) or rule.get("condition","service_started") not in (
                    "service_started","service_healthy","service_completed_successfully"):
                raise ValueError(f"服务 {name} 对 {dep} 的启动条件无效")
            if rule.get("condition")=="service_healthy":
                check = (services[dep] or {}).get("healthcheck") if isinstance(services[dep],dict) else None
                if isinstance(check,dict) and (check.get("disable") or check.get("test")==["NONE"]):
                    raise ValueError(f"服务 {name} 需要 {dep} 健康，但其健康检查已禁用")
            links.append((name,dep,rule.get("condition","service_started")))
        graph.add(name,*deps)
        targets=set()
        for mount in service.get("volumes") or []:
            mount = _mount_fields(mount)
            if isinstance(mount,dict):
                dest=mount.get("target")
            elif isinstance(mount,str):
                parts=mount.split(":")
                dest=parts[1] if len(parts)>1 else parts[0]
            else:
                dest=None
            if not isinstance(dest,str) or not dest.startswith("/") or ".." in PurePosixPath(dest).parts:
                raise ValueError(f"服务 {name} 的挂载目标无效")
            target=str(PurePosixPath(dest))
            if target in targets:
                raise ValueError(f"服务 {name} 重复挂载 {target}，请更换模板版本")
            targets.add(target)
    try:
        tuple(graph.static_order())
    except CycleError as error:
        raise ValueError("服务循环依赖："+" → ".join(error.args[1])) from None
    return links


def normalize_stack(source, name, spec, force_stack=False):
    services = spec.get("services") if isinstance(spec, dict) else None
    if isinstance(services, dict):
        check_fields(services)
    links = validate_services(services)
    first = next(iter(services.values()))
    advanced = ("healthcheck" in first or "depends_on" in first or spec.get("volumes")
                or "networks" in first or len(first.get("ports") or []) > 1 or
                ("networks" in spec and not (source == "1panel" and isinstance(spec["networks"], dict) and list(spec["networks"]) == ["1panel-network"] and isinstance(spec["networks"].get("1panel-network"), dict) and spec["networks"]["1panel-network"].get("external") is True)))
    if len(services) == 1 and not advanced and not force_stack:
        return normalize(source, name, spec)
    if any(k not in {"services", "name", "version", "networks", "volumes"} and not str(k).startswith("x-") for k in spec):
        raise ValueError("模板含尚未支持的项目资源")
    for field in ("networks", "volumes"):
        if spec.get(field) is not None and not isinstance(spec[field],dict):
            raise ValueError(f"{field} · 项目资源请使用名称与配置的键值映射")
    local_networks = spec.get("networks") or {}
    panel_net_cfg = local_networks.get("1panel-network")
    panel_network = source == "1panel" and isinstance(panel_net_cfg, dict) and panel_net_cfg.get("external") is True
    def _ok_local_net(value):
        if value in ({}, None):
            return True
        if isinstance(value, dict) and not value.get("external") and value.get("driver") in (None, "bridge"):
            return True
        return False
    if any(not _ok_local_net(value) for key, value in local_networks.items()
           if not (panel_network and key == "1panel-network")):
        raise ValueError("模板需要外部或自定义网络")
    named_volumes = spec.get("volumes") or {}
    def _ok_named_vol(value):
        if value in ({}, None):
            return True
        if isinstance(value, dict) and not value.get("external") and value.get("driver") in (None, "local") and not value.get("driver_opts"):
            return True
        return False
    if any(not _ok_named_vol(value) for value in named_volumes.values()):
        raise ValueError("模板需要额外的卷驱动")
    result = {"services": {}}
    if local_networks:
        result["networks"] = {key: {} for key in local_networks if not (panel_network and key == "1panel-network")}
    if named_volumes:
        result["volumes"] = {key: {} for key in named_volumes}
    fields, endpoints = {}, []
    for key, raw in services.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", key):
            raise ValueError("服务名无效")
        service = dict(raw)
        ports = service.pop("ports", []) or []
        dependencies = service.pop("depends_on", [])
        networks = service.pop("networks", [])
        healthcheck = service.pop("healthcheck", None)
        if isinstance(networks, dict):
            networks = list(networks.keys())
        if not isinstance(networks, list) or any(network not in local_networks for network in networks):
            raise ValueError(f"services.{key}.networks · 请使用已在项目中声明的网络名称列表")
        if healthcheck is not None:
            healthcheck = {k: (_expand_defaults(v) if "$$" not in str(v) else v)
                           for k, v in healthcheck.items()}
            if "$" in str(healthcheck).replace("$$", ""):
                raise ValueError(f"services.{key}.healthcheck · 请改用不依赖模板变量的健康检查")
        service["ports"] = ["18084:80"]
        persistent = []
        for mount in service.get("volumes") or []:
            volume = mount.split(":", 1)[0] if isinstance(mount, str) else ""
            if isinstance(mount, dict) and mount.get("type") == "volume":
                if set(mount) - {"type", "source", "target", "read_only"} or not isinstance(mount.get("source"), str):
                    raise ValueError("命名卷配置需通过 Compose 人工核对")
                volume = mount["source"]
            if volume in named_volumes:
                persistent.append(mount)
        service["volumes"] = [m for m in (service.get("volumes") or []) if m not in persistent]
        try:
            form, normalized = normalize(source, key, {"services": {key: service}})
        except ValueError as error:
            raise ValueError(f"服务 {key} · {error}，请检查该服务的配置或更换版本") from None
        form["mounts"] = form.get("mounts", [])
        form["image"] = normalized["image"]
        fields[key] = form
        if persistent:
            normalized["volumes"] = persistent
        if dependencies:
            if not isinstance(dependencies, (list, dict)) or any(item not in services for item in dependencies):
                raise ValueError("依赖指向未知服务")
            normalized["depends_on"] = dependencies
        if healthcheck is not None:
            normalized["healthcheck"] = healthcheck
        filtered = [network for network in networks if not (panel_network and network == "1panel-network")]
        if filtered:
            normalized["networks"] = filtered
        result["services"][key] = normalized
        for raw_port in ports:
            mapping, protocol = _tcp_mapping(raw_port)
            published, target = parse_port(mapping)
            endpoints.append({"service": key, "target": target, "port": published, "protocol": protocol,
                              "web": protocol == "tcp" and ("PORT_HTTP" in str(raw_port) or target in (80,443,8080,8443))})
    if not endpoints:
        raise ValueError("模板需要至少声明一个发布端口")
    endpoints.sort(key=lambda ep: (ep["protocol"] != "tcp", not ep["web"]))
    return {"name": name, "category": catalog_category(name), "description": " · ".join(services),
            "port": endpoints[0]["port"], "dependencies": links, "stack": fields, "endpoints": endpoints}, result


def configured_stack(meta, spec, form, first_port, bind_ip, *, app_key=""):
    host = ipaddress.ip_address(bind_ip)
    address = f"[{host}]" if host.version == 6 else str(host)
    validate_services(spec["services"])
    for key, fields in meta["stack"].items():
        values = {field: form.get(key + "_" + field, "")
                  for field in ("mount_" + str(i) for i in range(len(fields["mounts"])))}
        values.update({"env_" + name: form.get(key + "_env_" + name, default)
                       for name, default in fields["env"].items()})
        service = spec["services"][key]
        defs=spec.get("volumes") or {}
        configured = yaml.safe_load(configured_spec(fields,service,values,first_port,bind_ip,
                                      app_key=app_key,volume_defs=defs,prefix=key))["services"]["web"]
        if defs:
            spec["volumes"]=defs
        configured.pop("ports")
        tag = form.get(key + "_image_tag", "").strip()
        if tag:
            image = service["image"]
            if "@" in image or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
                raise ValueError("镜像标签无效")
            repository = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
            configured["image"] = repository + ":" + tag
        if fields["mounts"] and service.get("volumes"):
            configured["volumes"] = service["volumes"] + configured["volumes"]
        spec["services"][key] = configured
    used = set()
    for i, endpoint in enumerate(meta["endpoints"]):
        raw = str(first_port) if i == 0 else form.get(f"port_{i}", "")
        if not raw.isascii() or not raw.isdecimal() or not 1 <= int(raw) <= 65535 or int(raw) in used:
            raise ValueError("请为每个发布端口填写不同的有效宿主机端口")
        used.add(int(raw))
        suffix = "/udp" if endpoint.get("protocol") == "udp" else ""
        spec["services"][endpoint["service"]].setdefault("ports", []).append(f"{address}:{int(raw)}:{endpoint['target']}{suffix}")
    return yaml.safe_dump(spec, sort_keys=False)


def official_metadata(source, name, path):
    from urllib.parse import urlsplit

    repo, _ = REPOSITORIES[source]
    base = f"https://raw.githubusercontent.com/{repo}/{_repo_branch(source)}/"
    if source == "curated":
        try:
            raw = _fetch_bytes(f"{base}apps/{name}/meta.yml", timeout=7, max_bytes=131073)
            doc = yaml.safe_load(raw) or {}
        except (OSError, ValueError, yaml.YAMLError):
            local_meta = _curated_starter_dir() / "apps" / name / "meta.yml"
            if _is_default_curated_repo(repo) and local_meta.is_file():
                try:
                    doc = yaml.safe_load(local_meta.read_text(encoding="utf-8")) or {}
                except (OSError, ValueError, yaml.YAMLError):
                    doc = {}
            else:
                doc = {}
        cats = doc.get("categories") or doc.get("tags") or [catalog_category(name)]
        if isinstance(cats, str):
            cats = [cats]
        keywords = doc.get("keywords") or []
        if isinstance(keywords, str):
            keywords = [keywords]
        icon = str(doc.get("icon") or "").strip()
        if icon and not icon.startswith("https://"):
            icon = f"{base}apps/{name}/{icon.lstrip('/')}" if ".." not in icon else ""
        else:
            parsed = urlsplit(icon)
            if icon and (parsed.scheme != "https" or not parsed.hostname or parsed.username):
                icon = ""
        info = {
            "title": str(doc.get("title") or name),
            "categories": [str(c) for c in cats if str(c).strip()] or [catalog_category(name)],
            "description": str(doc.get("description") or "")[:700],
            "icon": icon,
        }
        if keywords:
            info["keywords"] = [str(k).strip() for k in keywords if str(k).strip()]
        local_compose = _curated_starter_dir() / path
        if _is_default_curated_repo(repo) and local_compose.is_file():
            imgs = _extract_compose_images(local_compose)
            if imgs:
                info["images"] = imgs
        return info
    meta_path = f"apps/{name}/data.yml" if source == "1panel" else path
    raw = _fetch_bytes(base + meta_path, timeout=7, max_bytes=524289)
    if len(raw) > 524288:
        raise ValueError("应用元数据过大")
    document = yaml.safe_load(raw) or {}
    if source == "1panel":
        fields = document.get("additionalProperties") or {}
        tags = document.get("tags") or fields.get("tags") or []
        return {"title": str(fields.get("name") or document.get("name") or name),
                "categories": [str(tag) for tag in tags],
                "description": str(fields.get("shortDescZh") or document.get("description") or fields.get("shortDescEn") or ""),
                "icon": f"{base}apps/{name}/logo.png"}
    fields = document.get("x-casaos") or {}
    icon = str(fields.get("icon") or "")
    parsed = urlsplit(icon)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username:
        icon = ""
    return {"title": localized_metadata(fields.get("title")) or name,
            "categories": [str(fields["category"])] if fields.get("category") else [],
            "description": localized_metadata(fields.get("tagline") or fields.get("description"))[:700],
            "icon": icon}


def localized_metadata(value):
    if isinstance(value, dict):
        values = {str(key).lower().replace("-", "_"): text for key, text in value.items()}
        value = values.get("zh_cn") or values.get("zh") or values.get("en_us") or values.get("en") or ""
    return str(value or "")


def catalog_metadata(source, listings):
    from concurrent.futures import ThreadPoolExecutor

    def read(item):
        name, paths = item
        try:
            return name, official_metadata(source, name, paths[0])
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            return name, None

    with ThreadPoolExecutor(max_workers=12) as executor:
        return {name: info for name, info in executor.map(read, listings.items()) if info is not None}


def fetch_curated_catalog():
    """Fetch curated store index + metadata from GitHub, with instant local starter fallback for the default repo."""
    import json

    repo, pattern = REPOSITORIES["curated"]
    url = f"https://api.github.com/repos/{repo}/git/trees/{_repo_branch('curated')}?recursive=1"
    try:
        tree = json.loads(_fetch_bytes(url, timeout=15, max_bytes=8 * 1024 * 1024).decode("utf-8"))
    except HTTPError as error:
        if error.code in (404, 410):
            if _is_default_curated_repo(repo):
                listings, metadata = local_curated_catalog()
                if listings:
                    return listings, metadata, True
            raise ValueError(
                f"精选源仓库 {repo} ({_repo_branch('curated')}) 不存在或未公开（HTTP {error.code}），请在「⚙ 配置精选源仓库」中检查仓库名和分支"
            ) from error
        raise
    except OSError:
        if _is_default_curated_repo(repo):
            listings, metadata = local_curated_catalog()
            if listings:
                return listings, metadata, True
        raise
    if tree.get("truncated") or not isinstance(tree.get("tree"), list):
        raise ValueError("上游目录不完整，已保留上次同步结果")
    apps = {}
    for item in tree["tree"]:
        if item.get("type") != "blob":
            continue
        path = item.get("path", "")
        match = re.fullmatch(pattern, path)
        if match and ".." not in path.split("/"):
            apps.setdefault(match[1], []).append(path)
    if not apps:
        raise ValueError("上游没有返回应用目录")
    return apps, catalog_metadata("curated", apps), False


def fnos_catalog():
    """Match fnOS community store metadata to public Docker Compose recipes."""
    import json

    listings = catalog_index("fnos")
    base = "https://raw.githubusercontent.com/conversun/fnos-apps/main/"
    catalog = json.loads(_fetch_bytes(base + "apps.json", timeout=20, max_bytes=4 * 1024 * 1024).decode("utf-8"))
    categories = {
        "media": "影音娱乐", "download": "下载", "network": "网络", "system": "系统工具",
        "development": "开发工具", "productivity": "效率工具", "ai": "人工智能", "office": "办公",
        "finance": "财务", "security": "安全",
    }
    metadata = {}
    for item in catalog["apps"]:
        slug = item.get("slug")
        if item.get("app_type") != "docker" or slug not in listings:
            continue
        version = item.get("version", "")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
            continue
        category = item.get("category") or "其他"
        icon = item.get("icon_url") or ""
        metadata[slug] = {"title": item.get("display_name") or slug,
                          "categories": [categories.get(category, category)],
                          "description": str(item.get("description") or "")[:700],
                          "icon": icon if icon.startswith(base) else "", "version": version}
    if not metadata:
        raise ValueError("飞牛社区源未返回可公开读取的 Docker 模板")
    return {slug:listings[slug] for slug in metadata}, metadata
