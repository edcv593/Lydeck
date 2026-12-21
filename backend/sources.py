"""Read portable single-service fnOS Docker sources mounted by an administrator."""
import re
from pathlib import Path
import yaml


def portable_sources(root):
    result = {}
    for folder in sorted(p for p in root.glob("*") if p.is_dir()):
        manifest = folder / "manifest"
        is_fn = manifest.is_file()
        compose = folder / ("app/docker/docker-compose.yaml" if is_fn else "docker-compose.yml")
        if not compose.is_file() or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", folder.name):
            continue
        try:
            spec = yaml.safe_load(compose.read_text(encoding="utf-8"))
            if is_fn:
                info = dict(line.split("=", 1) for line in manifest.read_text(encoding="utf-8-sig").splitlines()
                            if "=" in line and not line.startswith("#"))
                title, description, category = info.get("display_name"), info.get("desc", ""), "飞牛"
            else:
                info = spec.pop("x-casaos", None)
                if not isinstance(info, dict):
                    continue
                title = localized(info.get("title"))
                description = localized(info.get("description"))
                category = str(info.get("category") or "CasaOS")
            if set(spec) - {"name","version","services"} or len(spec["services"]) != 1:
                continue
            service = next(iter(spec["services"].values()))
            if set(service) - {"image","restart","ports","environment","volumes","container_name"}:
                continue
            ports = service.get("ports", [])
            if len(ports) != 1 or not re.fullmatch(r"[0-9]+:[0-9]+", str(ports[0])):
                continue
            if service.get("volumes") or not service.get("image") or "$" in str(service):
                continue
            host, target = str(ports[0]).split(":")
            service["ports"] = ["${APP_PORT}:" + target]
            service.pop("container_name", None)
            key = ("fn-" if is_fn else "casa-") + folder.name
            result[key] = ({"name": title or folder.name,
                            "description": description, "category":category, "port":int(host)},
                           yaml.safe_dump(spec, allow_unicode=True))
        except (OSError, UnicodeError, ValueError, TypeError, AttributeError, KeyError, yaml.YAMLError):
            continue
    return result


def localized(value):
    if isinstance(value, dict):
        return str(value.get("zh_cn") or value.get("en_us") or next(iter(value.values()), ""))
    return str(value or "")