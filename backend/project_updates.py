"""Plan whole-project image upgrades and preserve rollback images."""
import re
import uuid

import yaml


def image_spec(spec, tags):
    document = yaml.safe_load(spec)
    for name, tag in tags.items():
        if name not in document["services"]:
            raise ValueError("未知的 Compose 服务")
        if not tag:
            continue
        image = document["services"][name]["image"]
        if "@" in image or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise ValueError("镜像标签无效")
        repository = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
        document["services"][name]["image"] = f"{repository}:{tag}"
    return yaml.safe_dump(document, sort_keys=False)


def service_containers(engine, project, spec):
    services = yaml.safe_load(spec)["services"]
    containers = engine.containers.list(all=True, filters={"label": "com.docker.compose.project="+project})
    result = {}
    for container in containers:
        service = container.labels.get("com.docker.compose.service")
        if service not in services or container.labels.get("com.docker.compose.oneoff", "").lower() == "true":
            continue
        if service in result:
            raise ValueError("暂不支持同一服务存在多个副本")
        result[service] = container
    if result.keys() != services.keys():
        raise ValueError("项目容器不完整，无法创建回滚点")
    return result


def pin_snapshot(spec, containers):
    document = yaml.safe_load(spec)
    label = uuid.uuid4().hex[:8]
    for i, (name, container) in enumerate(containers.items()):
        safe_svc = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in str(name).lower()).strip("._-") or f"svc-{i}"
        tag = f"docker-manger-rollback/{safe_svc}:{label}-{i}"
        if not container.image.tag(tag):
            raise RuntimeError("无法保留当前镜像")
        service = document["services"][name]
        service["image"] = tag
        service["pull_policy"] = "never"
    return yaml.safe_dump(document, sort_keys=False)
