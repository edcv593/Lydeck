"""Import portable templates from the official online catalogs."""
import ipaddress
from graphlib import CycleError, TopologicalSorter
import re
from pathlib import PurePosixPath
from urllib.error import HTTPError
from urllib.request import urlopen

import yaml

REPOSITORIES = {
    "1panel": ("1Panel-dev/appstore", r"apps/([a-z0-9-]+)/[A-Za-z0-9._-]+/docker-compose.yml"),
    "casaos": ("IceWhaleTech/CasaOS-AppStore", r"Apps/([A-Za-z0-9_-]+)/docker-compose.yml"),
    "fnos": ("conversun/fnos-apps", r"apps/([a-z0-9-]+)/fnos/docker/docker-compose.yaml"),
}
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def fetch_template(source, path, version=None):
    if source not in REPOSITORIES:
        raise ValueError("请选择商店来源")
    repo, pattern = REPOSITORIES[source]
    match = re.fullmatch(pattern, path.strip())
    if not match:
        raise ValueError("模板路径格式不正确")
    url = f"https://raw.githubusercontent.com/{repo}/main/{match[0]}"
    try:
        with urlopen(url, timeout=15) as response:
            text = response.read(131073)
    except HTTPError as error:
        if error.code in (404, 410):
            raise ValueError("上游已移除这个模板版本") from error
        raise
    if len(text) > 131072:
        raise ValueError("模板超过 128 KiB")
    template = text.decode("utf-8-sig")
    if source == "fnos":
        if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
            raise ValueError("请先同步飞牛社区商店，以确定镜像版本")
        template = template.replace("${DOCKER_MIRROR}", "").replace("${VERSION}", version)
        template = template.replace("${TRIM_PKGVAR:?}", "./data")
    return normalize_stack(source, match[1], yaml.safe_load(template))


def normalize(source, name, spec):
    services = spec.get("services") if isinstance(spec, dict) else None
    if not isinstance(services, dict) or len(services) != 1:
        raise ValueError("目前在线导入支持单服务模板")
    if source == "1panel" and spec.get("networks") == {"1panel-network": {"external": True}}:
        spec = dict(spec)
        spec.pop("networks")
        name_key, original = next(iter(services.items()))
        if isinstance(original, dict) and original.get("networks") == ["1panel-network"]:
            service_copy = dict(original)
            service_copy.pop("networks")
            services = {name_key: service_copy}
    if set(spec) - {"services", "name", "version", "x-casaos"}:
        raise ValueError("模板依赖额外的 Compose 资源")
    service = next(iter(services.values()))
    allowed = {"image", "ports", "volumes", "environment", "restart", "container_name", "labels", "command", "user", "deploy", "x-casaos"}
    if not isinstance(service, dict):
        raise ValueError("服务配置必须是键值映射")
    unsupported = sorted(set(service) - allowed, key=str)
    if unsupported:
        name = next(iter(services))
        raise ValueError(f"服务 {name} 包含暂不支持的字段：{', '.join(map(str, unsupported))}")
    image = service.get("image", "")
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./_:@-]*", image):
        raise ValueError("模板需要明确指定镜像")
    ports = service.get("ports") or []
    if len(ports) != 1:
        raise ValueError("请选择仅发布一个 TCP 端口的模板")
    port = ports[0]
    if isinstance(port, dict) and port.get("protocol", "tcp") == "tcp":
        published, target = str(port.get("published", "")), str(port.get("target", ""))
    elif isinstance(port, str):
        port = re.sub(r"\$\{[^}]+\}", "18084", port)
        parts = port.removesuffix("/tcp").split(":")
        published, target = parts[-2:] if len(parts) in (2, 3) else ("", "")
    else:
        published, target = "", ""
    if not target.isascii() or not target.isdecimal() or not 1 <= int(target) <= 65535:
        raise ValueError("无法识别模板的容器端口")
    default_port = int(published) if published.isascii() and published.isdecimal() else 18084
    mounts = []
    for item in service.get("volumes") or []:
        if isinstance(item, dict) and item.get("type") == "bind":
            dest, read_only = item.get("target"), bool(item.get("read_only"))
        elif isinstance(item, str) and len(item.split(":")) in (2, 3) and not item.split(":")[0].startswith("/var/run"):
            parts = item.split(":")
            dest, read_only = parts[1], len(parts) == 3 and parts[2] == "ro"
        else:
            raise ValueError("模板含不受支持的挂载")
        if not isinstance(dest, str) or not dest.startswith("/") or "$" in dest or ".." in PurePosixPath(dest).parts:
            raise ValueError("模板挂载目标无效")
        mounts.append({"target": dest, "read_only": read_only})
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict((part.partition("=")[0], part.partition("=")[2]) for part in env)
    if not isinstance(env, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)) for k in env):
        raise ValueError("模板环境变量格式无效")
    required = [k for k,v in env.items() if re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*:\?",str(v))]
    defaults = {k: ("" if v is None or VARIABLE.search(str(v)) or k in required else str(v)) for k,v in env.items()}
    meta = {"name": name, "category": "在线模板", "description": image, "port": default_port,
            "target": int(target), "mounts": mounts, "env": defaults, "required_env":required}
    result = {"image": image, "restart": "unless-stopped"}
    for key in ("command", "user", "deploy"):
        if key in service:
            if "$" in str(service[key]):
                raise ValueError("模板命令或运行配置依赖额外环境变量")
            result[key] = service[key]
    return meta, result


def configured_spec(meta, service, form, port, bind_ip):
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
    for index, mount in enumerate(meta["mounts"]):
        source = form.get(f"mount_{index}", "").strip()
        path = PurePosixPath(source)
        if not path.is_absolute() or ".." in path.parts or "$" in source or path == PurePosixPath("/"):
            raise ValueError("数据目录必须是 Docker 主机上的绝对路径")
        volumes.append({"type": "bind", "source": str(path), **mount})
    if volumes:
        service["volumes"] = volumes
    return yaml.safe_dump({"services": {"web": service}}, sort_keys=False)


def catalog_index(source):
    import json

    repo, pattern = REPOSITORIES[source]
    url = f"https://api.github.com/repos/{repo}/git/trees/main?recursive=1"
    with urlopen(url, timeout=30) as response:
        tree = json.load(response)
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


def normalize_stack(source, name, spec):
    services = spec.get("services") if isinstance(spec, dict) else None
    links = validate_services(services)
    if len(services) < 2:
        return normalize(source, name, spec)
    if set(spec) - {"services", "name", "version", "x-casaos", "networks", "volumes"}:
        raise ValueError("模板含尚未支持的项目资源")
    local_networks = spec.get("networks") or {}
    panel_network = source == "1panel" and local_networks.get("1panel-network") == {"external": True}
    if any(value not in ({}, None) for key, value in local_networks.items()
           if not (panel_network and key == "1panel-network")):
        raise ValueError("模板需要外部或自定义网络")
    named_volumes = spec.get("volumes") or {}
    if any(value not in ({}, None) for value in named_volumes.values()):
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
        if not isinstance(networks, list) or any(network not in local_networks for network in networks):
            raise ValueError("模板网络配置暂不支持")
        if healthcheck is not None and "$" in str(healthcheck):
            raise ValueError("健康检查使用了未配置的模板变量")
        service["ports"] = ["18084:80"]
        persistent = []
        for mount in service.get("volumes") or []:
            volume = mount.split(":", 1)[0] if isinstance(mount, str) else ""
            if volume in named_volumes:
                persistent.append(mount)
        service["volumes"] = [m for m in (service.get("volumes") or []) if m not in persistent]
        form, normalized = normalize(source, key, {"services": {key: service}})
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
            port_meta, _ = normalize(source, key, {"services": {key: {"image": normalized["image"], "ports": [raw_port]}}})
            endpoints.append({"service": key, "target": port_meta["target"], "port": port_meta["port"], "web": "PORT_HTTP" in str(raw_port) or port_meta["target"] in (80, 443, 8080, 8443)})
    if not endpoints:
        raise ValueError("模板需要至少声明一个发布端口")
    endpoints.sort(key=lambda endpoint: not endpoint["web"])
    return {"name": name, "category": catalog_category(name), "description": " · ".join(services),
            "port": endpoints[0]["port"], "dependencies": links, "stack": fields, "endpoints": endpoints}, result


def configured_stack(meta, spec, form, first_port, bind_ip):
    host = ipaddress.ip_address(bind_ip)
    address = f"[{host}]" if host.version == 6 else str(host)
    validate_services(spec["services"])
    for key, fields in meta["stack"].items():
        values = {field: form.get(key + "_" + field, "")
                  for field in ("mount_" + str(i) for i in range(len(fields["mounts"])))}
        values.update({"env_" + name: form.get(key + "_env_" + name, default)
                       for name, default in fields["env"].items()})
        service = spec["services"][key]
        configured = yaml.safe_load(configured_spec(fields, service, values, first_port, bind_ip))["services"]["web"]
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
        spec["services"][endpoint["service"]].setdefault("ports", []).append(f"{address}:{int(raw)}:{endpoint['target']}")
    return yaml.safe_dump(spec, sort_keys=False)


def official_metadata(source, name, path):
    from urllib.parse import urlsplit

    repo, _ = REPOSITORIES[source]
    base = f"https://raw.githubusercontent.com/{repo}/main/"
    meta_path = f"apps/{name}/data.yml" if source == "1panel" else path
    with urlopen(base + meta_path, timeout=7) as response:
        raw = response.read(524289)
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


def fnos_catalog():
    """Match fnOS community store metadata to public Docker Compose recipes."""
    import json

    listings = catalog_index("fnos")
    base = "https://raw.githubusercontent.com/conversun/fnos-apps/main/"
    with urlopen(base + "apps.json", timeout=20) as response:
        catalog = json.load(response)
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
