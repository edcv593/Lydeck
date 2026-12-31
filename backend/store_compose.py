"""App Store deduplication, compatibility checks, install preflight, Compose validation, GitHub import, and custom store."""
import json
import os
from pathlib import Path
import re
import shutil
import socket
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
import hashlib
import difflib
import threading
from urllib.request import build_opener, HTTPRedirectHandler

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

urlopen = build_opener(NoRedirect).open
store_lock = threading.RLock()

def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()

def service_summary(raw):
    services = yaml.safe_load(raw)["services"]
    return [name + " · " + str(service.get("image", "未指定")) +
            " · 配置指纹 " + fingerprint(json.dumps(service, sort_keys=True))[:12]
            for name,service in services.items()]


import yaml
import online_store

CUSTOM_STORE_FILE = "custom-store.json"
GITHUB_SOURCES_FILE = "github-compose-sources.json"

CATEGORY_MAP = {
    "media": "影音娱乐", "video": "影音娱乐", "music": "影音娱乐", "photo": "影音娱乐", "影音": "影音娱乐", "影音娱乐": "影音娱乐",
    "download": "下载传输", "bt": "下载传输", "pt": "下载传输", "下载": "下载传输", "下载传输": "下载传输",
    "network": "网络服务", "proxy": "网络服务", "dns": "网络服务", "vpn": "网络服务", "网络": "网络服务", "网络服务": "网络服务",
    "system": "系统运维", "monitor": "系统运维", "tools": "系统运维", "utility": "系统运维", "系统工具": "系统运维", "系统运维": "系统运维",
    "development": "开发工具", "dev": "开发工具", "git": "开发工具", "code": "开发工具", "开发工具": "开发工具",
    "productivity": "效率办公", "office": "效率办公", "notes": "效率办公", "效率工具": "效率办公", "办公": "效率办公", "效率办公": "效率办公",
    "ai": "人工智能", "llm": "人工智能", "人工智能": "人工智能",
    "database": "数据存储", "storage": "数据存储", "cloud": "数据存储", "网盘": "数据存储", "数据存储": "数据存储",
    "security": "安全与隐私", "auth": "安全与隐私", "安全": "安全与隐私", "安全与隐私": "安全与隐私",
    "finance": "财务记账", "财务": "财务记账", "财务记账": "财务记账",
}

ENV_HINTS = {
    "TZ": "容器时区，推荐 Asia/Shanghai",
    "PUID": "运行用户 UID，推荐与宿主机目录所有者一致（如 1000）",
    "PGID": "运行用户组 GID，推荐与宿主机目录属组一致（如 1000）",
    "UMASK": "新建文件权限掩码，推荐 022",
    "PASSWORD": "管理员或服务访问密码，请使用强密码",
    "DB_PASSWORD": "数据库连接密码",
    "POSTGRES_PASSWORD": "PostgreSQL 数据库管理员密码",
    "MYSQL_ROOT_PASSWORD": "MySQL/MariaDB Root 密码",
}


def normalize_category(raw):
    text = str(raw or "").strip()
    if not text:
        return "其他"
    lowered = text.lower()
    for k, v in CATEGORY_MAP.items():
        if k == lowered or k in lowered:
            return v
    return text


def deduplicate_catalog(apps, listings):
    """Deduplicate catalog items across fnOS/1Panel/CasaOS while preserving source priority."""
    seen = {}
    for key, app in (apps or []):
        slug = re.sub(r"[^a-z0-9]", "", str(key).lower())
        seen[slug] = {"kind": "builtin", "key": key, "duplicates": 0}
    deduped_listings = []
    priority = {"fnos": 1, "1panel": 2, "casaos": 3}
    sorted_listings = sorted(listings or [], key=lambda item: priority.get(item[0], 9))
    for source, name, paths, meta in sorted_listings:
        slug = re.sub(r"[^a-z0-9]", "", str(name).lower())
        norm_cats = []
        for c in (meta.get("categories") or []):
            nc = normalize_category(c)
            if nc not in norm_cats:
                norm_cats.append(nc)
        meta_copy = dict(meta)
        meta_copy["categories"] = norm_cats or ["其他"]
        if slug in seen:
            seen[slug]["duplicates"] += 1
            continue
        entry = {"kind": "listing", "source": source, "name": name, "duplicates": 0}
        seen[slug] = entry
        deduped_listings.append((source, name, paths, meta_copy))
    return deduped_listings


def app_detail_payload(source, name, meta, builtin_app=None):
    """Build structured store detail metadata (screenshots, homepage, repo, requirements)."""
    if builtin_app:
        return {
            "title": builtin_app.get("title") or name,
            "source": "官方内置",
            "version": builtin_app.get("version") or "latest",
            "homepage": builtin_app.get("homepage") or "",
            "repo_url": builtin_app.get("repo_url") or "",
            "screenshots": builtin_app.get("screenshots") or [],
            "description": builtin_app.get("description") or "",
            "categories": [normalize_category(c) for c in (builtin_app.get("categories") or [])] or ["其他"],
            "requirements": {
                "ports": len(builtin_app.get("endpoints") or []) or (1 if builtin_app.get("port") else 0),
                "mounts": len(builtin_app.get("mounts") or []),
                "arch": ["amd64", "arm64"],
            },
        }
    repo_map = {
        "1panel": f"https://github.com/1Panel-dev/appstore/tree/main/apps/{name}",
        "casaos": f"https://github.com/IceWhaleTech/CasaOS-AppStore/tree/main/Apps/{name}",
        "fnos": f"https://github.com/conversun/fnos-apps/tree/main/apps/{name}",
    }
    return {
        "title": (meta or {}).get("title") or name,
        "source": {"1panel": "1Panel", "casaos": "CasaOS", "fnos": "飞牛社区"}.get(source, source or "外部源"),
        "version": (meta or {}).get("version") or "默认模板版本",
        "homepage": (meta or {}).get("homepage") or "",
        "repo_url": repo_map.get(source, ""),
        "screenshots": (meta or {}).get("screenshots") or [],
        "description": (meta or {}).get("description") or "暂无详细中文简介",
        "categories": [normalize_category(c) for c in ((meta or {}).get("categories") or [])] or ["其他"],
        "blocked_reason": (meta or {}).get("blocked_reason") or "",
        "requirements": {
            "ports": 1,
            "mounts": 1,
            "arch": ["amd64", "arm64"],
        },
    }


def check_source_compatibility(source, spec, host_arch="arm64"):
    """Detect source-specific quirks (fnOS/1Panel/CasaOS) and unsupported Compose fields."""
    issues = []
    adaptations = []
    services = (spec or {}).get("services") if isinstance(spec, dict) else None
    if not isinstance(services, dict) or not services:
        return False, source, ["模板缺少有效的 services 定义"], []

    if source == "1panel" and (spec.get("networks") or {}).get("1panel-network") == {"external": True}:
        adaptations.append("已自动移除 1panel-network 外部网络依赖，改用独立项目网络")
    if source == "fnos":
        raw_str = json.dumps(spec, ensure_ascii=False)
        if "${TRIM_PKGVAR" in raw_str:
            adaptations.append("已自动将飞牛 ${TRIM_PKGVAR} 路径变量映射为 ./data")
        if "${DOCKER_MIRROR}" in raw_str:
            adaptations.append("已自动清理飞牛 ${DOCKER_MIRROR} 前缀占位符")
    if source == "casaos" and "x-casaos" in spec:
        adaptations.append("已保留 x-casaos 元数据并转换为标准 Compose 服务")

    try:
        online_store.check_fields(services)
    except ValueError as exc:
        issues.extend(str(exc).splitlines())

    for sname, sdef in services.items():
        if isinstance(sdef, dict) and sdef.get("platform") and host_arch not in str(sdef.get("platform")):
            issues.append(f"services.{sname}.platform ({sdef.get('platform')}) 与当前架构 {host_arch} 可能不匹配")

    return len(issues) == 0, source, issues, adaptations


def install_wizard_defaults(app_name, meta, data_root="/srv/docker"):
    """Provide recommended mount paths, free port suggestions, and env var hints."""
    slug = re.sub(r"[^a-z0-9_-]", "-", str(app_name or "app").lower()).strip("-") or "app"
    mounts = []
    for idx, m in enumerate((meta or {}).get("mounts") or []):
        target = m.get("target") or f"/data{idx or ''}"
        leaf = Path(target).name or f"data{idx}"
        mounts.append({"target": target, "recommended": f"{data_root.rstrip('/')}/{slug}/{leaf}"})
    env_hints = {}
    for k in ((meta or {}).get("env") or {}):
        if k in ENV_HINTS:
            env_hints[k] = ENV_HINTS[k]
        elif "PASS" in k.upper() or "SECRET" in k.upper() or "TOKEN" in k.upper():
            env_hints[k] = "敏感凭据，请妥善保存"
        else:
            env_hints[k] = "应用配置参数"
    return {
        "recommended_dir": f"{data_root.rstrip('/')}/{slug}",
        "mounts": mounts,
        "env_hints": env_hints,
    }


def _port_in_use(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.15)
            return s.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False


_ARCH_ALIASES = {"aarch64": "arm64", "x86_64": "amd64", "x64": "amd64"}
_SENSITIVE_MOUNT_PREFIXES = ("/var/run/docker.sock", "/etc", "/root", "/proc", "/sys")


def _norm_arch(arch):
    low = str(arch or "arm64").strip().lower()
    return _ARCH_ALIASES.get(low, low)


def _extract_spec_ports_and_mounts(services):
    ports, mounts, risks = [], [], []
    for sname, sdef in (services or {}).items():
        if not isinstance(sdef, dict):
            continue
        if sdef.get("privileged") is True:
            risks.append(f"服务 {sname} 启用了 privileged 特权模式，请确认来源可信")
        for pspec in (sdef.get("ports") or []):
            if isinstance(pspec, dict):
                pub = pspec.get("published")
                if pub is not None and str(pub).isdigit():
                    ports.append(int(pub))
            else:
                parts = str(pspec).split(":")
                if len(parts) >= 2 and parts[-2].strip().isdigit():
                    ports.append(int(parts[-2].strip()))
        for vspec in (sdef.get("volumes") or []):
            src = str(vspec.get("source") or "").strip() if isinstance(vspec, dict) and vspec.get("type", "bind") == "bind" else (str(vspec or "").split(":", 1)[0].strip() if ":" in str(vspec or "") else "")
            if not src:
                continue
            if src == "/" or any(src == pref or src.startswith(pref + "/") for pref in _SENSITIVE_MOUNT_PREFIXES):
                risks.append(f"服务 {sname} 挂载敏感宿主机路径 {src}，请注意权限隔离")
            if src.startswith("/"):
                mounts.append(src)
    return ports, mounts, risks


def run_preflight(spec, host_ports=None, mount_paths=None, data_dir="/data", host_arch="arm64"):
    """Run pre-install checks: dependencies, ports, duplicate ports, mount writability, risks, disk space, and arch."""
    checks = []
    ready = True
    norm_host_arch = _norm_arch(host_arch)
    services = (spec or {}).get("services") if isinstance(spec, dict) else None
    extracted_ports, extracted_mounts, risk_notes = ([], [], [])
    if isinstance(services, dict) and services:
        extracted_ports, extracted_mounts, risk_notes = _extract_spec_ports_and_mounts(services)
        try:
            online_store.validate_services(services)
            checks.append({"item": "服务依赖与挂载拓扑", "status": "ok", "detail": f"共 {len(services)} 个服务，拓扑合法"})
        except ValueError as exc:
            ready = False
            checks.append({"item": "服务依赖与挂载拓扑", "status": "error", "detail": str(exc)})
        for sname, sdef in services.items():
            plat = str((sdef or {}).get("platform") or "").lower()
            plat_norm = plat.replace("aarch64", "arm64").replace("x86_64", "amd64")
            if plat_norm and norm_host_arch not in plat_norm:
                ready = False
                checks.append({"item": f"镜像架构 ({sname})", "status": "error", "detail": f"声明 {plat} 与主机 {norm_host_arch} 不匹配"})
        if not any(c["item"].startswith("镜像架构") for c in checks):
            checks.append({"item": "镜像架构", "status": "ok", "detail": f"兼容主机架构 {norm_host_arch}"})
        for rk in risk_notes:
            checks.append({"item": "安全与挂载风险", "status": "warn", "detail": rk})

    effective_ports = list(host_ports) if host_ports is not None else extracted_ports
    seen_ports, dup_ports = set(), set()
    for pt in effective_ports:
        try:
            p_int = int(pt)
            if not 1 <= p_int <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            ready = False
            checks.append({"item": f"端口 {pt}", "status": "error", "detail": "端口号必须在 1–65535 之间"})
            continue
        if p_int in seen_ports:
            if p_int not in dup_ports:
                dup_ports.add(p_int)
                ready = False
                checks.append({"item": f"端口冲突 ({p_int})", "status": "error", "detail": f"模板内存在重复的宿主机端口映射 {p_int}"})
            continue
        seen_ports.add(p_int)
        if _port_in_use(p_int):
            ready = False
            checks.append({"item": f"端口 {p_int}", "status": "error", "detail": f"宿主机端口 {p_int} 已被占用"})
        else:
            import ports as host_ports_mod
            adv = host_ports_mod.port_advisory(p_int)
            if adv and adv.get("level") == "warn":
                checks.append({"item": f"端口 {p_int}", "status": "warn", "detail": adv["reason"]})
            else:
                checks.append({"item": f"端口 {p_int}", "status": "ok", "detail": "端口空闲可用"})
    if mount_paths is None:
        mount_paths = extracted_mounts

    for mp in (mount_paths or []):
        p = Path(str(mp))
        probe = p if p.exists() else p.parent
        while probe != probe.parent and not probe.exists():
            probe = probe.parent
        if probe.exists() and os.access(probe, os.W_OK):
            checks.append({"item": f"目录权限 ({mp})", "status": "ok", "detail": f"可写 ({probe})"})
        else:
            ready = False
            checks.append({"item": f"目录权限 ({mp})", "status": "error", "detail": f"目录不可写或无权创建 ({probe})"})

    try:
        usage = shutil.disk_usage(str(data_dir) if Path(str(data_dir)).exists() else "/")
        free_gb = usage.free / (1024 ** 3)
        if free_gb < 1.0:
            checks.append({"item": "磁盘空间", "status": "warn", "detail": f"剩余仅 {free_gb:.2f} GiB，建议至少保留 1 GiB"})
        else:
            checks.append({"item": "磁盘空间", "status": "ok", "detail": f"可用 {free_gb:.1f} GiB"})
    except OSError:
        checks.append({"item": "磁盘空间", "status": "warn", "detail": "未能读取磁盘容量"})

    return {"ready": ready, "checks": checks}


_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}")
_SECRET_KEY_RE = re.compile(r"(?:SECRET|PASS(?:WORD)?|PWD|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|ENCRYPT|JWT)", re.I)


def _extract_placeholders(raw_yaml):
    seen = {}
    for m in _PLACEHOLDER_RE.finditer(str(raw_yaml or "")):
        name, default = m.group(1), m.group(2)
        if name not in seen:
            kind = "port" if "PORT" in name.upper() else ("secret" if _SECRET_KEY_RE.search(name) else "text")
            seen[name] = {"name": name, "default": default or "", "kind": kind}
    return list(seen.values())


def _parse_port_entry(item):
    if isinstance(item, dict):
        return {
            "host": str(item.get("published") or ""),
            "container": str(item.get("target") or ""),
            "proto": str(item.get("protocol") or "tcp").lower(),
            "host_ip": str(item.get("host_ip") or ""),
        }
    s = str(item or "").strip()
    proto = "tcp"
    if "/" in s:
        s, proto = s.rsplit("/", 1)
        proto = proto.lower() or "tcp"
    parts = s.split(":")
    if len(parts) == 3:
        return {"host_ip": parts[0], "host": parts[1], "container": parts[2], "proto": proto}
    if len(parts) == 2:
        return {"host_ip": "", "host": parts[0], "container": parts[1], "proto": proto}
    return {"host_ip": "", "host": "", "container": s, "proto": proto}


def _format_port_entry(p):
    host = str(p.get("host") or "").strip()
    cont = str(p.get("container") or "").strip()
    if not cont:
        return None
    ip = str(p.get("host_ip") or "").strip()
    proto = str(p.get("proto") or "tcp").strip().lower()
    if ip and host:
        base = f"{ip}:{host}:{cont}"
    elif host:
        base = f"{host}:{cont}"
    else:
        base = cont
    return f"{base}/{proto}" if proto and proto != "tcp" else base


def _parse_volume_entry(item):
    if isinstance(item, dict):
        return {
            "source": str(item.get("source") or ""),
            "target": str(item.get("target") or ""),
            "mode": "ro" if item.get("read_only") else "rw",
        }
    s = str(item or "").strip()
    parts = s.split(":")
    if len(parts) >= 3:
        return {"source": parts[0], "target": parts[1], "mode": parts[2] or "rw"}
    if len(parts) == 2:
        return {"source": parts[0], "target": parts[1], "mode": "rw"}
    return {"source": "", "target": s, "mode": "rw"}


def _format_volume_entry(v):
    src = str(v.get("source") or "").strip()
    tgt = str(v.get("target") or "").strip()
    mode = str(v.get("mode") or "rw").strip()
    if not tgt:
        return None
    if not src:
        return tgt
    return f"{src}:{tgt}:{mode}" if mode and mode != "rw" else f"{src}:{tgt}"


def _parse_env_entries(env_raw):
    out = []
    if isinstance(env_raw, dict):
        for k, v in env_raw.items():
            key = str(k).strip()
            if not key:
                continue
            val = "" if v is None else str(v)
            out.append({"key": key, "value": val, "is_secret": bool(_SECRET_KEY_RE.search(key))})
    elif isinstance(env_raw, list):
        for item in env_raw:
            s = str(item or "")
            if "=" in s:
                k, v = s.split("=", 1)
            else:
                k, v = s, ""
            key = k.strip()
            if not key:
                continue
            out.append({"key": key, "value": v, "is_secret": bool(_SECRET_KEY_RE.search(key))})
    return out


def parse_compose_form(raw_yaml):
    """Parse Compose YAML into modular service cards and unresolved placeholder variables."""
    check = validate_and_format_compose(raw_yaml)
    if not check["valid"]:
        return {"ok": False, "error": check["error"], "services": [], "placeholders": []}
    doc = yaml.safe_load(raw_yaml) or {}
    services_out = []
    for sname, sdef in (doc.get("services") or {}).items():
        if not isinstance(sdef, dict):
            continue
        services_out.append({
            "name": str(sname),
            "image": str(sdef.get("image") or ""),
            "container_name": str(sdef.get("container_name") or ""),
            "restart": str(sdef.get("restart") or ""),
            "network_mode": str(sdef.get("network_mode") or ""),
            "privileged": bool(sdef.get("privileged")),
            "ports": [_parse_port_entry(p) for p in (sdef.get("ports") or [])],
            "volumes": [_parse_volume_entry(v) for v in (sdef.get("volumes") or [])],
            "environment": _parse_env_entries(sdef.get("environment")),
        })
    return {
        "ok": True,
        "services": services_out,
        "placeholders": _extract_placeholders(raw_yaml),
        "formatted": check["formatted"],
    }


def apply_compose_form(raw_yaml, payload):
    """Apply modular form edits onto original Compose YAML while preserving all advanced fields."""
    text = str(raw_yaml or "").strip()
    doc = yaml.safe_load(text) if text else {"services": {}}
    if not isinstance(doc, dict):
        raise ValueError("Compose YAML 根节点必须为映射对象")
    services_map = doc.get("services")
    if not isinstance(services_map, dict):
        services_map = {}
        doc["services"] = services_map

    replacements = {}
    for item in (payload.get("placeholders") or []):
        if not isinstance(item, dict):
            continue
        pname = str(item.get("name") or "").strip()
        pval = str(item.get("value") or "").strip()
        if pname and pval:
            replacements[pname] = pval

    def _sub(val):
        if not replacements or not isinstance(val, str) or "${" not in val:
            return val
        return _PLACEHOLDER_RE.sub(lambda m: replacements.get(m.group(1), m.group(0)), val)

    for svc in (payload.get("services") or []):
        if not isinstance(svc, dict):
            continue
        sname = str(svc.get("name") or "").strip()
        if not sname:
            continue
        sdef = services_map.get(sname)
        if not isinstance(sdef, dict):
            sdef = {}
            services_map[sname] = sdef
        img = _sub(str(svc.get("image") or "").strip())
        if img:
            sdef["image"] = img
        cname = _sub(str(svc.get("container_name") or "").strip())
        if cname:
            sdef["container_name"] = cname
        else:
            sdef.pop("container_name", None)
        restart = str(svc.get("restart") or "").strip()
        if restart:
            sdef["restart"] = restart
        else:
            sdef.pop("restart", None)
        nmode = _sub(str(svc.get("network_mode") or "").strip())
        if nmode:
            sdef["network_mode"] = nmode
        else:
            sdef.pop("network_mode", None)
        if "privileged" in svc:
            if svc.get("privileged"):
                sdef["privileged"] = True
            else:
                sdef.pop("privileged", None)
        if "ports" in svc and isinstance(svc["ports"], list):
            formatted_ports = []
            for p in svc["ports"]:
                if isinstance(p, dict):
                    p_sub = {k: _sub(str(v)) for k, v in p.items()}
                    fp = _format_port_entry(p_sub)
                    if fp:
                        formatted_ports.append(fp)
            if formatted_ports:
                sdef["ports"] = formatted_ports
            else:
                sdef.pop("ports", None)
        if "volumes" in svc and isinstance(svc["volumes"], list):
            formatted_vols = []
            for v in svc["volumes"]:
                if isinstance(v, dict):
                    v_sub = {k: _sub(str(v2)) for k, v2 in v.items()}
                    fv = _format_volume_entry(v_sub)
                    if fv:
                        formatted_vols.append(fv)
            if formatted_vols:
                sdef["volumes"] = formatted_vols
            else:
                sdef.pop("volumes", None)
        if "environment" in svc and isinstance(svc["environment"], list):
            env_list = []
            for e in svc["environment"]:
                if isinstance(e, dict):
                    ek = str(e.get("key") or "").strip()
                    ev = _sub(str(e.get("value") if e.get("value") is not None else ""))
                    if ek:
                        env_list.append(f"{ek}={ev}")
            if env_list:
                sdef["environment"] = env_list
            else:
                sdef.pop("environment", None)

    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False)
    if replacements:
        rendered = _PLACEHOLDER_RE.sub(lambda m: replacements.get(m.group(1), m.group(0)), rendered)
    parsed = parse_compose_form(rendered)
    return {
        "ok": parsed["ok"],
        "yaml": rendered,
        "services": parsed.get("services", []),
        "placeholders": parsed.get("placeholders", []),
        "error": parsed.get("error", ""),
    }


def validate_and_format_compose(raw_yaml):
    """Validate Compose YAML syntax with line/column error location and return formatted YAML."""
    text = str(raw_yaml or "")
    if not text.strip():
        return {"valid": False, "error": "Compose 内容不能为空", "line": 1, "column": 1, "formatted": ""}
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = (mark.line + 1) if mark else 1
        col = (mark.column + 1) if mark else 1
        return {
            "valid": False,
            "error": f"第 {line} 行第 {col} 列语法错误：{getattr(exc, 'problem', str(exc))}",
            "line": line,
            "column": col,
            "formatted": "",
        }
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        return {
            "valid": False,
            "error": "缺少有效的 services 映射节点",
            "line": 1,
            "column": 1,
            "formatted": "",
        }
    if any(not isinstance(k,str) or not isinstance(v,dict) for k,v in doc["services"].items()):
        return {"valid":False,"error":"服务名和服务配置必须为字符串与映射","line":1,"column":1,"formatted":""}
    formatted = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return {
        "valid": True,
        "services": list(doc["services"].keys()),
        "formatted": formatted,
        "error": "",
    }


def parse_github_compose_url(url):
    """Parse and validate GitHub / raw.githubusercontent.com URLs safely (preventing SSRF)."""
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("仅支持 HTTPS GitHub 链接")
    host = parsed.netloc.lower()
    parts = [p for p in parsed.path.split("/") if p]
    if any(x in (".","..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", x) for x in parts):
        raise ValueError("请指定有效的仓库、版本及文件路径")
    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise ValueError("Raw GitHub 文件地址不完整")
        owner, repo, branch = parts[0], parts[1], parts[2]
        file_path = "/".join(parts[3:])
        return owner, repo, branch, file_path, f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{file_path}"
    if host == "github.com":
        if len(parts) < 2:
            raise ValueError("GitHub 仓库地址不完整")
        owner, repo = parts[0], parts[1].removesuffix(".git")
        if len(parts) >= 5 and parts[2] in ("blob", "raw"):
            branch = parts[3]
            file_path = "/".join(parts[4:])
        elif len(parts) == 2:
            branch = "main"
            file_path = "docker-compose.yml"
        else:
            raise ValueError("请使用指定版本的 blob 文件链接")
        return owner, repo, branch, file_path, f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{file_path}"
    raise ValueError("仅支持 github.com 或 raw.githubusercontent.com 链接")


def fetch_github_compose(url):
    owner, repo, branch, file_path, raw_url = parse_github_compose_url(url)
    candidates = [raw_url]
    if len(urlsplit(url).path.strip("/").split("/")) == 2:
        candidates += [f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{name}"
                       for ref in ("main","master") for name in
                       ("compose.yaml","compose.yml","docker-compose.yaml","docker-compose.yml")
                       if (ref,name)!=("main","docker-compose.yml")]
    for candidate in candidates:
        try:
            with urlopen(candidate, timeout=10) as resp:
                raw = resp.read(262145)
            raw_url = candidate
            branch,file_path = candidate.split("/",5)[5].split("/",1)
            break
        except HTTPError as exc:
            if exc.code != 404:
                raise ValueError(f"GitHub 返回 HTTP {exc.code}，请检查文件权限或稍后重试") from exc
        except (URLError,TimeoutError) as exc:
            raise ValueError("连接 GitHub 失败，请检查网络后重试") from exc
    else:
        raise ValueError("GitHub 未找到 Compose 文件（404），请粘贴具体 YAML 文件的链接")
    if len(raw) > 262144:
        raise ValueError("Compose 文件超过 256 KiB")
    text = raw.decode("utf-8-sig")
    checked = validate_and_format_compose(text)
    if not checked["valid"]:
        raise ValueError(checked["error"])
    return {
        "project": re.sub(r"[^a-z0-9_-]", "-", repo.lower()).strip("-") or "github-app",
        "owner": owner,
        "repo": repo,
        "branch": branch,
        "path": file_path,
        "raw_url": raw_url,
        "spec": checked["formatted"],
        "services": checked["services"],
    }


def load_custom_store(data_dir):
    path = Path(data_dir) / CUSTOM_STORE_FILE
    base = {"favorites": [], "custom_apps": []}
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "favorites": list(dict.fromkeys(str(x) for x in (raw.get("favorites") or []) if x)),
                "custom_apps": [x for x in (raw.get("custom_apps") or []) if isinstance(x, dict) and x.get("name")],
            }
    except (OSError, ValueError, TypeError):
        pass
    return base


def save_custom_store(data_dir, payload):
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    target = Path(data_dir) / CUSTOM_STORE_FILE
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return payload


def toggle_favorite(data_dir, key):
    store = load_custom_store(data_dir)
    key = str(key or "").strip()
    if not key:
        return store
    if key in store["favorites"]:
        store["favorites"] = [x for x in store["favorites"] if x != key]
    else:
        store["favorites"].append(key)
    return save_custom_store(data_dir, store)


def add_custom_app(data_dir, name, title, spec_yaml, category="其他", description=""):
    clean_name = re.sub(r"[^a-z0-9_-]", "-", str(name or "").lower()).strip("-")
    if not clean_name:
        raise ValueError("应用标识无效")
    checked = validate_and_format_compose(spec_yaml)
    if not checked["valid"]:
        raise ValueError(checked["error"])
    store = load_custom_store(data_dir)
    if any(a["name"] == clean_name for a in store["custom_apps"]):
        raise ValueError("模板标识已存在，请使用新名称或编辑原模板")
    apps = store["custom_apps"]
    apps.append({
        "name": clean_name,
        "title": str(title or clean_name).strip(),
        "category": normalize_category(category),
        "description": str(description or "").strip()[:300],
        "spec": checked["formatted"],
    })
    store["custom_apps"] = apps
    return save_custom_store(data_dir, store)


def register(m):
    from flask import abort, jsonify, request

    app = m.app
    import access_policy
    access_policy.register(m)
    import store_precheck
    store_precheck.register(m)

    @app.get("/store/custom")
    def get_custom_store():
        return jsonify(load_custom_store(m.data))

    @app.post("/store/favorite")
    def post_store_favorite():
        key = request.form.get("key", "").strip()
        if not key:
            abort(400, "缺少应用标识")
        with store_lock: store = toggle_favorite(m.data, key)
        return jsonify(favorites=store["favorites"])

    @app.post("/store/custom")
    def post_custom_store_app():
        name = request.form.get("name", "").strip()
        title = request.form.get("title", "").strip()
        spec_yaml = request.form.get("spec", "")
        category = request.form.get("category", "其他").strip()
        description = request.form.get("description", "").strip()
        try:
            with store_lock:
                store = add_custom_app(m.data, name, title, spec_yaml, category=category, description=description)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        return jsonify(custom_apps=store["custom_apps"], message="自定义应用模板已保存")

    @app.post("/store/preflight")
    def post_store_preflight():
        raw_spec = request.form.get("spec", "").strip()
        ports = [p.strip() for p in request.form.get("ports", "").split(",") if p.strip()]
        mounts = [p.strip() for p in request.form.get("mounts", "").split(",") if p.strip()]
        spec = None
        if raw_spec:
            try:
                spec = yaml.safe_load(raw_spec)
            except yaml.YAMLError as exc:
                return jsonify(ready=False, checks=[{"item": "Compose 语法", "status": "error", "detail": str(exc)}])
        arch = os.uname().machine if hasattr(os, "uname") else "amd64"
        host_arch = "arm64" if "aarch64" in arch or "arm64" in arch else "amd64"
        return jsonify(run_preflight(spec, host_ports=ports, mount_paths=mounts, data_dir=m.data, host_arch=host_arch))

    @app.post("/workbench/yaml-validate")
    def post_yaml_validate():
        raw = request.form.get("yaml", "")
        return jsonify(validate_and_format_compose(raw))

    @app.post("/workbench/compose-parse")
    def post_compose_parse():
        raw = request.form.get("yaml", "")
        res = parse_compose_form(raw)
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/workbench/compose-apply-form")
    def post_compose_apply_form():
        raw = request.form.get("yaml", "")
        raw_payload = request.form.get("payload", "{}")
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
            if not isinstance(payload, dict):
                raise ValueError("表单数据格式无效")
            res = apply_compose_form(raw, payload)
        except (ValueError, yaml.YAMLError) as exc:
            return jsonify(ok=False, error=str(exc)), 400
        return jsonify(res), (200 if res.get("ok") else 400)

    @app.post("/workbench/import-github")
    def post_import_github():
        url = request.form.get("url", "").strip()
        try:
            imported = fetch_github_compose(url)
        except Exception as exc:
            app.logger.warning("Compose GitHub 导入失败 %s",type(exc).__name__)
            return jsonify(message=str(exc) if isinstance(exc,ValueError) else "GitHub 导入失败，请检查链接和网络"),400
        return jsonify(imported)

    @app.post("/store/template/<action>")
    def template_action(action):
        name = request.form.get("name","")
        with store_lock:
            state = load_custom_store(m.data)
            original = json.loads(json.dumps(state))
            item = next((a for a in state["custom_apps"] if a["name"] == name),None)
            if not item:
                return jsonify(message="模板不存在"),404
            base = fingerprint(json.dumps(item,sort_keys=True))
            if action=="read":
                return jsonify(item=item,base=base),200,{"Cache-Control":"no-store"}
            if request.form.get("base")!=base:
                return jsonify(message="模板已变化，请重新打开"),409
        try:
            if action in ("preview","sync"):
                url = request.form.get("url","").strip()
                upstream = fetch_github_compose(url)
                target = upstream["spec"]
                digest = fingerprint(target)
                if action=="preview":
                    diff = list(difflib.unified_diff(service_summary(item["spec"]),service_summary(target),
                                                     fromfile="本地",tofile="上游",lineterm=""))
                    return jsonify(diff=diff,target=digest,source=upstream["raw_url"])
                if digest != request.form.get("target"):
                    return jsonify(message="上游版本已变化，请重新预览"),409
                if item.get("synced") and item["synced"]!=fingerprint(item["spec"]):
                    return jsonify(message="本地模板已修改，请另存后再同步"),409
                item.update(url=url,synced=digest,spec=target)
            elif action=="edit":
                result=validate_and_format_compose(request.form.get("spec",""))
                if not result["valid"]: raise ValueError(result["error"])
                if item.get("url") and item["spec"]!=result["formatted"]:
                    item.setdefault("synced",fingerprint(item["spec"]))
                item["spec"]=result["formatted"]
            elif action=="delete":
                state["custom_apps"].remove(item)
                state["favorites"]=[f for f in state["favorites"] if f!="custom-"+name]
            else:
                abort(404)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,yaml.YAMLError):
            return jsonify(message="读取或校验失败，原模板未更改"),400
        with store_lock:
            if load_custom_store(m.data)!=original:
                return jsonify(message="模板或收藏已变化，请重新预览"),409
            save_custom_store(m.data,state)
        return jsonify(message="已保存，仅影响模板，已安装项目保持原状")

def image_preflight(engine, image, arch):
    """Reject confirmed mismatches. Incomplete registry metadata is advisory."""
    import docker
    try:
        try:
            attrs = engine.images.get(image).attrs
            platforms = [(attrs.get("Os", "linux"), attrs.get("Architecture"))]
            origin = "本地镜像"
        except docker.errors.ImageNotFound:
            attrs = engine.images.get_registry_data(image).attrs
            platforms = [(p.get("os"), p.get("architecture")) for p in attrs.get("Platforms") or []]
            origin = "远程清单"
    except docker.errors.DockerException as exc:
        status = getattr(exc, "status_code", None)
        reasons = {401:"需要仓库认证", 403:"仓库拒绝访问", 404:"镜像或标签不存在", 429:"仓库限流，请稍后重试"}
        return dict(item=image, status="error" if status in (401, 403, 404) else "warn",
                    detail=reasons.get(status, "无法核实镜像平台，请检查仓库连接或预先拉取"))
    known = sorted({f"{os_name}/{cpu}" for os_name, cpu in platforms
                    if os_name and cpu and "unknown" not in (os_name, cpu)})
    target = "linux/" + arch
    if not known:
        return dict(item=image, status="warn", detail=origin+"未提供平台信息，请核实 "+target)
    if target not in known:
        return dict(item=image, status="error", detail=origin+"仅有 "+", ".join(known)+"，请选择支持 "+target+" 的标签")
    return dict(item=image, status="ok", detail=origin+"支持 "+target)


def helper_image(engine):
    import socket
    mounts = Path("/proc/self/mountinfo").read_text()
    match = re.search(r"/containers/([a-f0-9]{64})/hostname /etc/hostname ", mounts)
    panel_id = match[1] if match else socket.gethostname()
    if not re.fullmatch("[a-f0-9]{12,64}", panel_id):
        raise ValueError("无法定位面板镜像")
    return engine.containers.get(panel_id).attrs["Image"]


def inspect_bind(engine, path, readonly=False, destination=None):
    """Inspect directory metadata in a read-only helper, never create host paths."""
    import docker
    image=helper_image(engine)
    from pathlib import PurePosixPath
    target = PurePosixPath(path)
    if not target.is_absolute() or ".." in target.parts or target == PurePosixPath("/"):
        raise ValueError("仅支持指定的绝对目录")
    probe = ("import os,json,stat; s=os.stat('/probe'); v=os.statvfs('/probe'); "
             "print(json.dumps([stat.S_ISDIR(s.st_mode),s.st_mode & 511,s.st_uid,s.st_gid,v.f_bavail*v.f_frsize]))")
    import store_plan
    clock=readonly and path in ("/etc/localtime","/etc/timezone")
    if clock or store_plan.mount_kind(destination)=="file":
        if not clock and target.parts[1] in {"dev","proc","sys","run","etc","boot"}:
            raise ValueError("系统文件请通过高级安装核对")
        if not clock and destination in store_plan.CLOCK_FILES:
            raise ValueError("时间文件仅允许按原路径只读挂载")
        # Mount only an existing file, without creating missing host paths.
        try:
            output=engine.containers.run(image,["-c","import os; print(int(os.path.isfile('/probe')))"],
                entrypoint=["python"],remove=True,network_mode="none",read_only=True,
                mem_limit="96m",cap_drop=["ALL"],
                mounts=[docker.types.Mount("/probe",path,type="bind",read_only=True)])
        except docker.errors.APIError as exc:
            raise ValueError("挂载文件不存在或无法读取，请检查宿主机文件路径") from exc
        if output.strip()!=b"1":
            raise ValueError("文件挂载需要已存在的普通文件，请勿选择目录")
        return dict(item=path,status="ok",detail="已确认宿主机文件")
    for folder in [target,*target.parents]:
        if folder==Path("/") or folder.parts[1] in {"dev","proc","sys","run","etc","boot"}:
            break
        try:
            output=engine.containers.run(image,["-c",probe],entrypoint=["python"],remove=True,
                network_mode="none",read_only=True,mem_limit="96m",cap_drop=["ALL"],
                mounts=[docker.types.Mount("/probe",str(folder),type="bind",read_only=True)])
        except docker.errors.APIError as exc:
            if "does not exist" in str(exc):
                if readonly:
                    raise ValueError("只读来源目录不存在，请指定已有资源路径") from exc
                continue
            raise
        directory,mode,uid,gid,free=json.loads(output)
        if not directory: raise ValueError("挂载源不是目录")
        if not readonly and (not mode & 0o222 or free < 1048576):
            raise ValueError("目录没有写权限或可用空间不足 1 MiB")
        return dict(item=path,status="ok" if readonly else "warn",
                    detail=f"检查 {folder} · {mode:o} · UID/GID {uid}/{gid} · {free/1024**3:.1f} GiB，注意核对应用用户权限")
    raise ValueError("无法检查父目录，请先在 Docker 主机创建数据目录")
