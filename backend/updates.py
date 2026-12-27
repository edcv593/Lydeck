"""Check platform-specific image config digests without pulling layers."""
import json
from types import SimpleNamespace
import os
import re
from urllib.parse import urlencode
import dockerhub
import net_accel
import requests
import subprocess
import time
from registries import registry_tags, registry_host_type


def cli(args, *, port=None, timeout=90, secret_input=None):
    env = {k: v for k, v in os.environ.items() if k in {
        "APP_BIND_IP", "PATH", "HOME", "DOCKER_CONFIG", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
        "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "SystemRoot"
    }}
    env = net_accel.subprocess_proxy_env(env)
    if port is not None:
        env["APP_PORT"] = str(port)
    retry_direct = False
    # Accelerate standalone `docker pull <ref>` via Cloud Relay / Registry Mirrors when configured
    if isinstance(args, (list, tuple)) and len(args) == 2 and args[0] == "pull":
        target = str(args[1] or "").strip()
        cands = net_accel.pull_candidates(target)
        if cands:
            # 1. Prefer Docker Engine API pull with inline X-Registry-Auth (no container-side `docker login` HTTP/proxy dependency)
            try:
                import docker as _docker_sdk
                eng = _docker_sdk.from_env()
                try:
                    net_accel.pull_image_accelerated(eng, target)
                    return ""
                finally:
                    eng.close()
            except Exception as exc:
                retry_direct = net_accel.transient_pull(exc)
            # Retry anonymous mirrors only. Never persist a membership key via docker login.
            for pull_ref, auth_cfg, _label in cands:
                if auth_cfg:
                    continue
                route = "镜像加速源 CLI"
                try:
                    pr = subprocess.run(["docker", "pull", pull_ref], capture_output=True, text=True, timeout=timeout, env=env)
                    if pr.returncode == 0:
                        if pull_ref == target:
                            net_accel.trace_pull(route)
                            return pr.stdout
                        tagged = subprocess.run(["docker", "tag", pull_ref, target], capture_output=True, text=True, timeout=15, env=env)
                        if tagged.returncode:
                            net_accel.trace_pull(route, "retag")
                            continue
                        subprocess.run(["docker", "rmi", pull_ref], capture_output=True, text=True, timeout=15, env=env)
                        net_accel.trace_pull(route)
                        return pr.stdout
                    net_accel.trace_pull(route, pr.stderr)
                except Exception as exc:
                    net_accel.trace_pull(route, exc)
                    continue
    if retry_direct:
        time.sleep(2)
    result = subprocess.run(["docker", *args], capture_output=True, text=True,
                            timeout=timeout, env=env, input=secret_input)
    if args and args[0] == "pull":
        net_accel.trace_pull("Docker 默认 CLI", result.stderr if result.returncode else None)
        if result.returncode and not retry_direct and net_accel.transient_pull(result.stderr):
            time.sleep(2)
            result = subprocess.run(["docker", *args], capture_output=True, text=True,
                                    timeout=timeout, env=env, input=secret_input)
            net_accel.trace_pull("Docker CLI 重试", result.stderr if result.returncode else None)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-500:] or "Docker command failed")
    return result.stdout


def config_digest(manifest, image):
    entries = manifest if isinstance(manifest, list) else [manifest]
    matches = set()
    for entry in entries:
        platform = entry.get("Descriptor", {}).get("platform") or {}
        if not dockerhub.matches_platform(image, platform):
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
    digest = dockerhub.platform_digest(reference, platform, fresh=True)
    if digest:
        return digest
    return cli_config_digest(reference, platform, fresh=True)


def _is_relay_upstream_auth_error(error):
    msg = str(error or "").lower()
    if "云加速会员" in msg or "授权 key" in msg:
        return False
    return any(w in msg for w in (
        "upstream auth failed", "returned http 401", "returned http 403",
        "unauthorized", "denied", "forbidden",
    ))


def cli_config_digest(reference, platform, fresh=False):
    relay_private_auth = False
    if net_accel.relay_config(scope="inspect"):
        try:
            rel = net_accel.relay_inspect(reference, platform=platform, need_tags=False, fresh=fresh)
            if isinstance(rel, dict):
                cd = str(rel.get("config_digest") or "").strip()
                if re.fullmatch(r"sha256:[0-9a-f]{64}", cd):
                    return cd
        except Exception as exc:
            if _is_relay_upstream_auth_error(exc):
                relay_private_auth = True
                net_accel.trace_route("需鉴权回退")
    net_accel.trace_route("Docker CLI")
    try:
        manifest = json.loads(cli(["manifest", "inspect", "--verbose", reference], timeout=20))
    except Exception as exc:
        if relay_private_auth:
            code, _, _, _ = classify_error(exc)
            if code == "timeout":
                raise RuntimeError(f"relay_private_timeout: {exc}") from exc
            if code != "auth_failed":
                raise RuntimeError(f"relay_private_fallback: {exc}") from exc
        raise
    return config_digest(manifest, platform)


def scan_repository(ref):
    """Strip only the tag/digest. Preserve registry host, port and repository path."""
    repo = str(ref or "").split("@", 1)[0]
    if repo.startswith("sha256:"):
        return repo
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    return repo.lower()


def image_origin(container, ref):
    """Conservative source classification. No registry calls and no Docker socket writes."""
    if not ref or "@" in ref or ref.startswith("sha256:"):
        return "", ""
    if ref.startswith(("docker-manger-local:", "docker-manger-rollback/", "lydeck-rollback/")):
        return "本地镜像", "面板构建或回滚镜像"
    repo = scan_repository(ref)
    prefix = "com.docker.compose."
    if "/" in repo:
        return "", ""
    def labels_of(obj):
        attrs = getattr(obj, "attrs", None)
        config = attrs.get("Config") if isinstance(attrs, dict) else None
        labels = config.get("Labels") if isinstance(config, dict) else None
        return labels if isinstance(labels, dict) else {}
    labels = labels_of(container)
    project, service = (labels.get(prefix + key) for key in ("project", "service"))
    compose = all(isinstance(v,str) and v for v in (project,service))
    generated = compose and repo in {project+"-"+service, project+"_"+service}
    local_tag = ref.endswith(":local")
    if not (local_tag or compose):
        return "", ""
    try:
        image = getattr(container, "image", None)
        attrs = getattr(image, "attrs", None)
        if not isinstance(attrs,dict):
            return "来源待确认", "无法读取镜像元数据，请核对镜像来源"
    except Exception:
        return "来源待确认", "无法读取镜像元数据，请核对镜像来源"
    built = labels_of(image)
    if (compose and built.get(prefix+"project") == project
            and built.get(prefix+"service") == service):
        return "本地镜像", "Compose 构建标签与容器所属项目及服务一致"
    if not (local_tag or generated):
        return "", ""
    digests = {scan_repository(item) for item in attrs.get("RepoDigests") or [] if isinstance(item, str)}
    if generated:
        if not digests:
            return "本地镜像", "Compose 默认镜像名且无远程仓库摘要"
        return "来源待确认", "Compose 默认镜像名含仓库摘要，但缺少对应的构建标签"
    aliases = {repo,"library/"+repo, "docker.io/library/"+repo, "registry-1.docker.io/library/"+repo}
    if not digests:
        return "本地镜像", "本地标签且无仓库摘要"
    if compose:
        return "本地镜像", "Compose 服务使用无仓库前缀的本地标签"
    if not digests.intersection(aliases):
        return "本地镜像", "本地标签继承了其他仓库的镜像摘要"
    return "来源待确认", "本地标签含同名仓库摘要，请确认仅本地管理或强制远程检测"


def local_build(container, ref):
    return image_origin(container, ref)[0] == "本地镜像"


def check(container, reference=None, *, force_remote=False):
    ref = reference or container.attrs["Config"]["Image"]
    if ref.startswith("sha256:") or "@" in ref:
        return "固定摘要", ""
    # An image-only wrapper verifies an already-approved pull against the registry.
    if not force_remote and (hasattr(container, "attrs") or not hasattr(container, "image")):
        skip, _ = image_origin(container, ref)
        if skip:
            return skip, ""
    image = container.image
    # Deployment verification uses an image-only wrapper and must bypass the metadata cache.
    try:
        fast = dockerhub.compare(ref, image, cli, fresh=not hasattr(container, "attrs"))
    except (requests.RequestException, RuntimeError, ValueError) as error:
        # Respect limits and auth failures. Only fail over on transport/metadata errors.
        if not hasattr(container, "attrs") or any(code in str(error) for code in ("429", "401", "403")):
            raise
        fast = None
    if fast:
        return fast
    remote = cli_config_digest(ref, image.attrs, fresh=not hasattr(container, "attrs"))
    local = image.id
    descriptor = image.attrs.get("Descriptor") or {}
    if descriptor.get("digest") == local and descriptor.get("mediaType") in {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }:
        repository = ref.rsplit(":", 1)[0] if ":" in ref.rsplit("/", 1)[-1] else ref
        local = cli_config_digest(repository + "@" + local, image.attrs)
    return ("已是当前版本" if local == remote else "有更新"), remote


def recover_verified_image(engine, reference, expected, verify):
    """Never promote an alternate image unless it matches the original preview."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", expected or ""):
        return None
    repository = reference.rsplit(":", 1)[0] if ":" in reference.rsplit("/", 1)[-1] else reference
    for alternate, auth, label in net_accel.recovery_sources(reference):
        repo, tag = alternate.rsplit(":", 1)
        try:
            image = engine.images.pull(repo, tag=tag, auth_config=auth)
        except Exception as exc:
            net_accel.trace_pull(label + "补拉", exc)
            continue
        state, digest = verify(SimpleNamespace(image=image), reference)
        if digest != expected:
            net_accel.trace_pull(label, status="目标摘要变化")
            raise RuntimeError("目标摘要变化，请重新预览")
        if state != "已是当前版本":
            net_accel.trace_pull(label, status="摘要不匹配")
            continue
        if not image.tag(repository, tag=tag) or engine.images.get(reference).id != image.id:
            raise RuntimeError("image retag failed")
        net_accel.trace_pull(label, status="补拉核验通过")
        return image
    return None


def classify_error(error):
    """Classify registry errors into (code, label, hint, retryable) without leaking secrets."""
    message = str(error).lower()
    if "relay_private_timeout:" in message:
        return (
            "timeout",
            "私有镜像直连检测超时",
            "私有镜像无法通过云中继匿名检测，回退本机 Docker CLI 后连接超时；可先在仓库认证绑定对应账号、改为公开镜像、配置本地代理或在检测设置中暂停检测",
            True,
        )
    if "relay_private_fallback:" in message:
        return (
            "unknown",
            "私有镜像直连检测失败",
            "私有镜像无法通过云中继匿名检测，回退本机 Docker CLI 仍连接失败；可先在仓库认证绑定对应账号、改为公开镜像、配置本地代理或在检测设置中暂停检测",
            True,
        )
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired, requests.Timeout)) or "timeout" in message or "timed out" in message:
        return "timeout", "查询镜像仓库超时", "网络连接超时，请检查代理或稍后重试", True
    if any(word in message for word in ("429", "toomanyrequests", "rate limit")):
        return "rate_limited", "镜像仓库限制请求频率", "触发仓库请求限流 (429)，请等待冷却或配置仓库账号", False
    if any(word in message for word in ("401", "403", "unauthorized", "denied", "forbidden", "authentication")):
        return "auth_failed", "镜像仓库拒绝访问，请检查仓库认证", "认证失败 (401/403)，请在仓库设置中核对用户名与密码/令牌", False
    if any(word in message for word in ("name resolution", "no such host", "getaddrinfo", "failed to resolve host")):
        return "dns_error", "仓库域名解析失败，请检查 DNS", "无法解析仓库域名，请检查宿主机 DNS 设置", True
    if any(word in message for word in ("certificate verify failed", "x509:", "certificate has expired")):
        return "tls_error", "仓库证书验证失败，请检查系统时间和证书", "TLS 证书验证失败，请核对系统时间与私有仓库证书", False
    if any(word in message for word in ("404", "manifest unknown", "not found", "no such manifest")):
        return "not_found", "镜像或标签不存在", "仓库未返回该镜像或标签，请检查镜像名称或标签是否已被移除", False
    if (isinstance(error, ValueError) and "匹配平台" in str(error)) or "no matching manifest" in message or "arch_mismatch" in message:
        msg = str(error) if isinstance(error, ValueError) and "匹配平台" in str(error) else "仓库未返回唯一匹配平台的镜像"
        return "arch_mismatch", msg, "远程仓库缺少与当前主机架构匹配的镜像清单", False
    if any(word in message for word in ("500", "502", "503", "504", "connectionerror", "connection reset", "temporarily unavailable")):
        return "unknown", "无法查询镜像仓库", "仓库临时不可用或连接中断，稍后将自动重试", True
    return "unknown", "无法查询镜像仓库", "查询失败，请检查网络连通性与仓库状态", True


def check_error(error):
    """Summarize registry errors without exposing credential or proxy details."""
    return classify_error(error)[1]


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
    registries = {"ghcr.io": "", "quay.io": "", "lscr.io": "", **(available_registries or {})}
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
        try:
            for page in range(1, 4):
                query = urlencode({"page": page, "page_size": 100, **({"name": prefix} if prefix else {})})
                data = dockerhub.read(endpoint + "?" + query, ttl=3600)
                entries.extend(data.get("results", []))
                if not data.get("next"):
                    break
        except Exception:
            if not entries and net_accel.relay_config(scope="inspect"):
                rel = net_accel.relay_inspect(reference, platform=platform, need_tags=True)
                if isinstance(rel, dict) and isinstance(rel.get("tags"), list):
                    entries = [{"name": t} for t in rel["tags"] if isinstance(t, str)]
                else:
                    raise
            else:
                raise
    else:
        entries = [{"name": tag} for tag in registry_tags(host, "/".join(components), registries[host])]

    candidates = {}
    arch_skipped = 0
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
        if images and not any(dockerhub.matches_platform(platform, image) for image in platform_images):
            arch_skipped += 1
            continue
        candidates[tag] = parsed
    result = sorted(candidates, key=candidates.get, reverse=True)[:20]
    if result:
        return result, ""
    if arch_skipped:
        return [], "更高版本暂无匹配当前主机架构的镜像。"
    return [], "未找到同类型的更高版本标签。"


def image_details(container, ref, target_tag="", available_registries=None, *, skip_reason="", force_remote=False):
    """Collect version diff, size, publish time, architecture, and OCI label links."""
    attrs = getattr(container, "image", None) and container.image.attrs or {}
    cfg = attrs.get("Config") or {}
    labels = cfg.get("Labels") or {}
    current_repo, current_tag = (ref.rsplit(":", 1) if ":" in ref.rsplit("/", 1)[-1] else (ref, "latest"))
    target_tag = (target_tag or current_tag).strip()
    reg_host, reg_type = registry_host_type(ref)
    arch = "/".join(filter(None, [attrs.get("Os"), attrs.get("Architecture"), attrs.get("Variant")])) or "unknown"
    local_digest = (attrs.get("Descriptor") or {}).get("digest") or getattr(container.image, "id", "")
    info = {
        "ref": ref,
        "registry": reg_host,
        "registry_type": reg_type,
        "current_tag": current_tag,
        "target_tag": target_tag,
        "update_type": "同标签更新" if target_tag == current_tag else "跨版本升级",
        "architecture": arch,
        "local_digest": local_digest,
        "local_size": int(attrs.get("Size") or 0),
        "remote_digest": "",
        "remote_size": 0,
        "size_delta": None,
        "size_delta_pct": None,
        "last_updated": "",
        "changelog_url": labels.get("org.opencontainers.image.source") or labels.get("org.opencontainers.image.url") or "",
        "oci_version": labels.get("org.opencontainers.image.version") or "",
        "oci_revision": labels.get("org.opencontainers.image.revision") or "",
        "detail_error": "",
    }
    if not skip_reason and not force_remote:
        skip_reason, _ = image_origin(container, ref)
    if skip_reason:
        info["detail_error"] = skip_reason + "，仅展示本机信息"
        return info
    repo_tuple = dockerhub.repository(f"{current_repo}:{target_tag}")
    if repo_tuple:
        try:
            tag_data = dockerhub.read(
                "https://hub.docker.com/v2/namespaces/{}/repositories/{}/tags/{}".format(*repo_tuple),
                ttl=300,
            )
            info["last_updated"] = tag_data.get("tag_last_pushed") or tag_data.get("last_updated") or ""
            for img in tag_data.get("images") or []:
                if dockerhub.matches_platform(attrs, img):
                    info["remote_digest"] = img.get("digest") or ""
                    info["remote_size"] = int(img.get("size") or 0)
                    break
            if not info["changelog_url"]:
                ns, name, _ = repo_tuple
                info["changelog_url"] = f"https://hub.docker.com/r/{ns}/{name}/tags"
        except Exception as exc:
            info["detail_error"] = check_error(exc)
    elif reg_host == "ghcr.io" and not info["changelog_url"]:
        parts = current_repo.split("/")
        if len(parts) >= 3:
            info["changelog_url"] = f"https://github.com/{parts[1]}/{parts[2]}/releases"
    if info["local_size"] > 0 and info["remote_size"] > 0:
        delta = info["remote_size"] - info["local_size"]
        info["size_delta"] = delta
        info["size_delta_pct"] = round(delta * 100.0 / info["local_size"], 1)
    return info