"""Check platform-specific image config digests without pulling layers."""
import json
import os
import re
from urllib.parse import urlencode
import dockerhub
import requests
import subprocess
from registries import registry_tags


def cli(args, *, port=None, timeout=90, secret_input=None):
    env = {k: v for k, v in os.environ.items() if k in {
        "APP_BIND_IP", "PATH", "HOME", "DOCKER_CONFIG", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "SystemRoot"
    }}
    if port is not None:
        env["APP_PORT"] = str(port)
    result = subprocess.run(["docker", *args], capture_output=True, text=True,
                            timeout=timeout, env=env, input=secret_input)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-500:] or "Docker command failed")
    return result.stdout


def config_digest(manifest, image):
    entries = manifest if isinstance(manifest, list) else [manifest]
    matches = set()
    for entry in entries:
        platform = entry.get("Descriptor", {}).get("platform") or {}
        if not dockerhub.matches_platform(image,platform):
            continue
        for key in ("SchemaV2Manifest", "OCIManifest"):
            digest = (entry.get(key) or {}).get("config", {}).get("digest")
            if digest:
                matches.add(digest)
    if len(matches) != 1:
        raise ValueError("仓库未返回唯一匹配平台的镜像")
    return matches.pop()


def remote_config_digest(reference, platform):
    # Preview and application pin the same platform manifest, never the multi-arch index.
    digest=dockerhub.platform_digest(reference,platform,fresh=True)
    if digest:
        return digest
    return cli_config_digest(reference,platform)


def cli_config_digest(reference,platform):
    manifest = json.loads(cli(["manifest", "inspect", "--verbose", reference], timeout=20))
    return config_digest(manifest, platform)


def check(container, reference=None):
    ref = reference or container.attrs["Config"]["Image"]
    if ref.startswith("sha256:") or "@" in ref:
        return "固定摘要", ""
    if ref.startswith(("docker-manger-local:","docker-manger-rollback/")):
        return "本地镜像", ""
    image = container.image
    # Deployment verification uses an image-only wrapper and must bypass the metadata cache.
    try:
        fast=dockerhub.compare(ref,image,cli,fresh=not hasattr(container,"attrs"))
    except (requests.RequestException,RuntimeError,ValueError) as error:
        # Respect limits and auth failures. Only fail over on transport/metadata errors.
        if not hasattr(container,"attrs") or any(code in str(error) for code in ("429","401","403")):
            raise
        fast=None
    if fast:
        return fast
    remote = cli_config_digest(ref, image.attrs)
    local = image.id
    descriptor = image.attrs.get("Descriptor") or {}
    if descriptor.get("digest") == local and descriptor.get("mediaType") in {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }:
        repository = ref.rsplit(":", 1)[0] if ":" in ref.rsplit("/", 1)[-1] else ref
        installed = json.loads(cli(["manifest", "inspect", "--verbose", repository + "@" + local], timeout=20))
        local = config_digest(installed, image.attrs)
    return ("已是当前版本" if local == remote else "有更新"), remote

def check_error(error):
    """Summarize registry errors without exposing credential or proxy details."""
    message = str(error).lower()
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or "timeout" in message or "timed out" in message:
        return "查询镜像仓库超时"
    if any(word in message for word in ("429", "toomanyrequests", "rate limit")):
        return "镜像仓库限制请求频率"
    if any(word in message for word in ("401", "403", "unauthorized", "denied", "forbidden", "authentication")):
        return "镜像仓库拒绝访问，请检查仓库认证"
    if any(word in message for word in ("name resolution","no such host","getaddrinfo","failed to resolve host")):
        return "仓库域名解析失败，请检查 DNS"
    if any(word in message for word in ("certificate verify failed","x509:","certificate has expired")):
        return "仓库证书验证失败，请检查系统时间和证书"
    if any(word in message for word in ("404", "manifest unknown", "not found", "no such manifest")):
        return "镜像或标签不存在"
    if isinstance(error, ValueError) and "匹配平台" in str(error):
        return str(error)
    return "无法查询镜像仓库"
VERSION_TAG = re.compile(r"^([^0-9]*?)([0-9]+(?:\.[0-9]+){1,3})([-_][A-Za-z0-9_.-]+)?$")


def version_tags(reference, platform, available_registries=None):
    if "@" in reference or ":" not in reference.rsplit("/", 1)[-1]:
        return [], "固定摘要或无数字版本标签，请手动核对。"
    repo, current = reference.rsplit(":", 1)
    version = VERSION_TAG.fullmatch(current)
    if not version:
        return [], "当前标签没有可比较的数字版本，可手动选择目标标签。"
    prefix, number, suffix = version.groups()
    suffix = suffix or ""
    current_version = tuple(map(int, number.split(".")))
    components = repo.split("/")
    registries = {"ghcr.io": "", "quay.io":"", "lscr.io":"", **(available_registries or {})}
    host = components[0].lower()
    docker_hub = host in ("docker.io", "index.docker.io", "registry-1.docker.io")
    explicit = len(components) > 1 and (host == "localhost" or "." in host or ":" in host)
    if explicit:
        components.pop(0)
    if not explicit or docker_hub:
        if len(components) == 1:
            components.insert(0, "library")
        if len(components) != 2:
            return [], "Docker Hub 仓库路径无效。"
    elif host not in registries:
        return [], "仅检测当前标签"
    if not components or any(not re.fullmatch(r"[a-z0-9]+(?:[._-]+[a-z0-9]+)*", part) for part in components):
        return [], "镜像仓库路径无效。"

    entries = []
    if not explicit or docker_hub:
        endpoint = "https://hub.docker.com/v2/namespaces/{}/repositories/{}/tags".format(*components)
        for page in range(1, 4):
            query = urlencode({"page":page, "page_size":100, **({"name":prefix} if prefix else {})})
            data = dockerhub.read(endpoint+"?"+query,ttl=3600)
            entries.extend(data.get("results", []))
            if not data.get("next"):
                break
    else:
        entries = [{"name":tag} for tag in registry_tags(host, "/".join(components), registries[host])]

    candidates = {}
    for entry in entries:
        tag = entry.get("name", "")
        match = VERSION_TAG.fullmatch(tag)
        if not match or match[1] != prefix or (match[3] or "") != suffix:
            continue
        parsed = tuple(map(int, match[2].split(".")))
        if parsed <= current_version or len(parsed) != len(current_version):
            continue
        images = entry.get("images") or []
        platform_images = [image for image in images if image.get("architecture") not in (None, "unknown")]
        if images and not any(dockerhub.matches_platform(platform,image) for image in platform_images):
            continue
        candidates[tag] = parsed
    result = sorted(candidates, key=candidates.get, reverse=True)[:20]
    return result, "" if result else "未找到同类型的更高版本标签。"