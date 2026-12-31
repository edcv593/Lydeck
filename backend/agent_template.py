"""Standalone lightweight remote Docker Agent script template for LyDeck multi-host nodes."""


def agent_script():
    """Return a self-contained lightweight Python agent script (v1.1) for remote Docker hosts."""
    return '''#!/usr/bin/env python3
"""LyDeck Lightweight Remote Agent v1.4 (HTTPS reverse-proxy recommended)."""
import base64, hmac, json, os, platform, re, shutil, subprocess, tempfile, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request as _UrlRequest, urlopen as _urlopen

TOKEN = os.environ["DM_AGENT_TOKEN"]
PORT = int(os.getenv("DM_AGENT_PORT", "18443"))
BIND = os.getenv("DM_AGENT_BIND", "127.0.0.1")
AGENT_VERSION = "1.4"
CAPABILITIES = {"containers": True, "images_pull": True, "remote_update": True, "logs": True, "inspect": True, "image_id": True, "target_image": True, "bound_panel_update": True, "smart_pull": True}
_UPDATE_JOBS = {}
_CID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_IMG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
_SAFE_LYDECK_CAPS = {"DAC_READ_SEARCH"}
_DOCKER_HUB_HOSTS = {"docker.io", "index.docker.io", "registry-1.docker.io", "hub.docker.com"}
_RELAY_REGISTRIES = {"docker.io", "registry-1.docker.io", "ghcr.io", "quay.io", "lscr.io", "registry.k8s.io", "gcr.io", "registry.kspeeder.com"}
try:
    _PULL_TIMEOUT = max(30, min(900, int(os.getenv("DM_AGENT_PULL_TIMEOUT", "300") or "300")))
except ValueError:
    _PULL_TIMEOUT = 300


def _self_container_id():
    host = (os.getenv("HOSTNAME") or "").strip()
    for p in ("/proc/self/mountinfo", "/proc/1/mountinfo"):
        try:
            txt = open(p, encoding="utf-8", errors="ignore").read()
            m = re.search(r"/containers/([0-9a-f]{64})(?:/|\\s)", txt)
            if m:
                return m.group(1)
        except OSError:
            pass
    return host if re.fullmatch(r"[0-9a-f]{12,64}", host) else ""


def _same_image_repo(cur_ref, new_ref):
    def _repo(r):
        s = str(r or "").strip().split("@", 1)[0]
        slash = s.rfind("/")
        colon = s.rfind(":")
        return (s[:colon] if colon > slash else s).lower()
    r1, r2 = _repo(cur_ref), _repo(new_ref)
    if not r1 or not r2:
        return False
    if r1 == r2:
        return True
    ly = {"lydeck", "docker-manger", "docker-manager"}
    return r1.rsplit("/", 1)[-1] in ly and r2.rsplit("/", 1)[-1] in ly


def _docker_json(args):
    out = subprocess.check_output(["docker", *args], text=True, timeout=15)
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _host_metrics():
    cpu_pct, mem_pct = 0.0, 0.0
    try:
        load1 = os.getloadavg()[0]
        cores = os.cpu_count() or 1
        cpu_pct = round(min(100.0, (load1 / cores) * 100.0), 1)
    except OSError:
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        if total > 0:
            mem_pct = round(max(0.0, min(100.0, (total - avail) * 100.0 / total)), 1)
    except OSError:
        pass
    return cpu_pct, mem_pct


def _inspect_container(cid):
    out = subprocess.check_output(["docker", "inspect", cid], text=True, timeout=15)
    arr = json.loads(out)
    return arr[0] if arr else {}


def _sanitize_inspect(raw):
    cfg = raw.get("Config") or {}
    host = raw.get("HostConfig") or {}
    net = raw.get("NetworkSettings") or {}
    state = raw.get("State") or {}
    env_keys = [str(e).split("=", 1)[0] for e in (cfg.get("Env") or []) if str(e or "").strip()]
    ports = []
    for cport, bindings in (net.get("Ports") or {}).items():
        if not bindings:
            ports.append(str(cport))
            continue
        for b in bindings:
            hp = (b or {}).get("HostPort") or ""
            hip = (b or {}).get("HostIp") or ""
            ports.append(f"{hip}:{hp}->{cport}" if (hp and hip) else (f"{hp}->{cport}" if hp else str(cport)))
    mounts = [
        {"type": m.get("Type", ""), "source": m.get("Source", ""), "destination": m.get("Destination", ""), "rw": bool(m.get("RW", True))}
        for m in (raw.get("Mounts") or []) if isinstance(m, dict)
    ]
    return {
        "id": str(raw.get("Id") or "")[:12],
        "name": str(raw.get("Name") or "").lstrip("/"),
        "image": str(cfg.get("Image") or raw.get("Image") or ""),
        "state": str(state.get("Status") or ("running" if state.get("Running") else "unknown")),
        "started_at": str(state.get("StartedAt") or ""),
        "restart_policy": str((host.get("RestartPolicy") or {}).get("Name") or ""),
        "env_keys": env_keys,
        "networks": sorted((net.get("Networks") or {}).keys()),
        "ports": ports,
        "mounts": mounts,
        "cmd": cfg.get("Cmd") or [],
        "entrypoint": cfg.get("Entrypoint") or [],
    }


def _image_digest(image_ref):
    try:
        out = subprocess.check_output(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], text=True, timeout=10)
        return out.strip()
    except Exception:
        return ""


def _match_targets(targets):
    items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
    if not targets:
        return []
    wanted = set(targets)
    matched = []
    for c in items:
        cid = str(c.get("ID", ""))[:12]
        name = str(c.get("Names", "")).lstrip("/")
        labels = _parse_labels(c.get("Labels", ""))
        svc = labels.get("com.docker.compose.service", "")
        if cid in wanted or name in wanted or (svc and svc in wanted):
            matched.append((cid, name, str(c.get("Image", "")), svc))
    return matched


def _preview_updates(targets):
    out = []
    for cid, name, image, svc in _match_targets(targets):
        cur_id = _inspect_container(cid).get("Image", "")
        try:
            _pull_image(image, timeout=_PULL_TIMEOUT)
        except Exception:
            pass
        new_id = _image_digest(image)
        out.append({
            "container_id": cid,
            "name": name,
            "service": svc or name,
            "current_image": image,
            "current_digest": cur_id[:19],
            "target_image": image,
            "target_digest": new_id[:19],
            "has_update": bool(cur_id and new_id and cur_id != new_id),
            "backup_plan": f"保留旧镜像 {cur_id[:19] or image} 与原挂载配置，失败自动回滚",
        })
    return out


def _build_run_cmd(info, cname, image_ref, allow_caps=False):
    cfg = info.get("Config") or {}
    host = info.get("HostConfig") or {}
    cmd = ["docker", "create", "--name", cname]
    rp = (host.get("RestartPolicy") or {}).get("Name")
    if rp and rp != "no":
        retries = host["RestartPolicy"].get("MaximumRetryCount")
        cmd.extend(["--restart", f"{rp}:{retries}" if rp == "on-failure" and retries else rp])
    for key, value in (cfg.get("Labels") or {}).items():
        cmd.extend(["--label", f"{key}={value}"])
    for key, flag in (("User", "--user"), ("WorkingDir", "--workdir")):
        if cfg.get(key):
            cmd.extend([flag, cfg[key]])
    for key, flag in (("ReadonlyRootfs", "--read-only"), ("Init", "--init")):
        if host.get(key):
            cmd.append(flag)
    if allow_caps:
        for cap in host.get("CapAdd") or []:
            cmd.extend(["--cap-add", cap])
    for cap in host.get("CapDrop") or []:
        cmd.extend(["--cap-drop", cap])
    for opt in host.get("SecurityOpt") or []:
        cmd.extend(["--security-opt", opt])
    for env in (cfg.get("Env") or []):
        cmd.extend(["-e", env])
    for bind in (host.get("Binds") or []):
        cmd.extend(["-v", bind])
    for cport, bindings in ((host.get("PortBindings") or {}).items()):
        for b in (bindings or []):
            hp = b.get("HostPort") or ""
            hip = b.get("HostIp") or ""
            if hp:
                if ":" in hip:
                    hip = f"[{hip}]"
                spec = f"{hip}:{hp}:{cport}" if hip else f"{hp}:{cport}"
                cmd.extend(["-p", spec])
    net_mode = host.get("NetworkMode")
    if net_mode and net_mode not in ("default", "bridge"):
        cmd.extend(["--network", net_mode])
    cmd.append(image_ref)
    for arg in (cfg.get("Cmd") or []):
        cmd.append(arg)
    return cmd


_update_lock = threading.Lock()


class _DockerCmdError(RuntimeError):
    def __init__(self, op, detail=""):
        super().__init__(op)
        self.op = op
        self.detail = str(detail or "").strip()


def _checked(args, timeout=30, env=None):
    kw = {"capture_output": True, "text": True, "timeout": timeout}
    if env is not None:
        kw["env"] = env
    result = subprocess.run(["docker", *args], **kw)
    if result.returncode:
        err = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
        raise _DockerCmdError(args[0], err[-400:])
    return result.stdout.strip()


def _split_image_ref(reference):
    ref = str(reference or "").strip()
    if not ref or ref.startswith("sha256:"):
        return "", "", ""
    no_digest = ref.split("@", 1)[0]
    last_part = no_digest.rsplit("/", 1)[-1]
    if ":" in last_part:
        repo_part, tag = no_digest.rsplit(":", 1)
    else:
        repo_part, tag = no_digest, "latest"
    parts = repo_part.split("/")
    if len(parts) == 1:
        return "docker.io", f"library/{parts[0]}", tag
    first = parts[0].lower()
    if first in _DOCKER_HUB_HOSTS:
        rest = "/".join(parts[1:])
        if "/" not in rest:
            rest = f"library/{rest}"
        return "docker.io", rest, tag
    if "." in first or ":" in first or first == "localhost":
        return first, "/".join(parts[1:]), tag
    return "docker.io", repo_part, tag


def _lydeck_data_dir():
    cands = []
    env_dir = (os.getenv("DM_AGENT_LYDECK_DATA") or "").strip()
    if env_dir:
        cands.append(env_dir)
    cands.extend(["/lydeck-data", "/data"])
    for p in cands:
        if p and (os.path.isfile(os.path.join(p, "global-settings.json")) or os.path.isfile(os.path.join(p, "registry-auth", "config.json"))):
            return p
    return ""


def _docker_config_dir():
    env_cfg = (os.getenv("DOCKER_CONFIG") or "").strip()
    if env_cfg and os.path.isfile(os.path.join(env_cfg, "config.json")):
        return env_cfg
    ldata = _lydeck_data_dir()
    if ldata:
        reg_dir = os.path.join(ldata, "registry-auth")
        if os.path.isfile(os.path.join(reg_dir, "config.json")):
            return reg_dir
    home_cfg = os.path.expanduser("~/.docker")
    if os.path.isfile(os.path.join(home_cfg, "config.json")):
        return home_cfg
    return ""


def _load_local_net_config():
    st = {}
    ldata = _lydeck_data_dir()
    if ldata:
        try:
            with open(os.path.join(ldata, "global-settings.json"), encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                st = raw
        except (OSError, ValueError):
            st = {}
    relay_url = (os.getenv("DM_AGENT_RELAY_URL") or "").strip().rstrip("/")
    relay_key = (os.getenv("DM_AGENT_RELAY_KEY") or "").strip()
    if not (relay_url and relay_key) and st.get("cloud_relay_enabled"):
        scopes = st.get("cloud_relay_scopes")
        if not isinstance(scopes, list) or not scopes or "pull" in scopes:
            u = str(st.get("cloud_relay_url") or "").strip().rstrip("/")
            k = str(st.get("cloud_relay_key") or "").strip()
            if u and k:
                relay_url, relay_key = u, k
    mirrors = []
    for raw_m in (st.get("registry_mirrors") or []):
        s = str(raw_m or "").strip()
        if not s:
            continue
        target_reg = "docker.io"
        url = s
        if "=" in s and not s.lower().startswith(("http://", "https://")):
            left, right = s.split("=", 1)
            target_reg = left.strip().lower() or "docker.io"
            url = right.strip()
        if target_reg in _DOCKER_HUB_HOSTS:
            target_reg = "docker.io"
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc:
            mirrors.append({"registry": target_reg, "prefix": parsed.netloc + parsed.path.rstrip("/")})
    proxy = {}
    hp = str(st.get("http_proxy") or "").strip()
    hsp = str(st.get("https_proxy") or "").strip() or hp
    np = str(st.get("no_proxy") or "").strip()
    if hp and not (os.getenv("HTTP_PROXY") or os.getenv("http_proxy")):
        proxy["HTTP_PROXY"] = proxy["http_proxy"] = hp
    if hsp and not (os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")):
        proxy["HTTPS_PROXY"] = proxy["https_proxy"] = hsp
    if np and not (os.getenv("NO_PROXY") or os.getenv("no_proxy")):
        proxy["NO_PROXY"] = proxy["no_proxy"] = np
    return {"relay_url": relay_url, "relay_key": relay_key, "mirrors": mirrors, "proxy": proxy}


def _resolve_registry_basic_auth(reg):
    target = str(reg or "").strip().lower()
    cfg_dir = _docker_config_dir()
    if not target or not cfg_dir:
        return ""
    try:
        with open(os.path.join(cfg_dir, "config.json"), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return ""
    auths = doc.get("auths") if isinstance(doc, dict) else None
    if not isinstance(auths, dict):
        return ""
    wanted = {target}
    if target in _DOCKER_HUB_HOSTS:
        wanted.update({"index.docker.io", "registry-1.docker.io", "docker.io", "https://index.docker.io/v1/"})
    for k, entry in auths.items():
        if not isinstance(entry, dict):
            continue
        norm = str(k or "").strip().lower()
        host = urlsplit(norm).netloc if "://" in norm else norm.split("/", 1)[0]
        if norm in wanted or host in wanted:
            raw_auth = str(entry.get("auth") or "").strip()
            if raw_auth:
                return "Basic " + raw_auth
            user = entry.get("username")
            pwd = entry.get("password")
            if user is not None and pwd:
                tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
                return "Basic " + tok
    return ""


def _relay_pull_session(base, tok, reg, repo, upstream_auth, timeout=15):
    if not base.startswith("https://") or not upstream_auth:
        return ""
    try:
        req = _UrlRequest(
            f"{base}/relay/v1/pull-session",
            data=json.dumps({"registry": reg, "repository": repo}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Upstream-Authorization": upstream_auth,
                "Content-Type": "application/json",
                "User-Agent": "LyDeck-Agent/1.4",
            },
            method="POST",
        )
        with _urlopen(req, timeout=timeout) as resp:
            if not 200 <= getattr(resp, "status", 200) < 300:
                return ""
            data = json.loads(resp.read(65536).decode("utf-8"))
        return str(data.get("pull_token") or "").strip()
    except Exception:
        return ""


def _sanitize_error_detail(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    text = re.sub(r"(?i)(basic|bearer)\\s+[A-Za-z0-9._+/=-]+", r"\\1 ***", text)
    text = re.sub(r"://[^/@\\s]+:[^/@\\s]+@", "://***:***@", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = lines[-1] if lines else text
    return tail[:100]


def _pull_error_hint(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    low = text.lower()
    if any(w in low for w in ("unauthorized", "denied", "authentication required", "no basic auth", "401", "403")):
        return "镜像仓库未授权（私有镜像请为 Agent 挂载 LyDeck 数据目录 /lydeck-data:ro 或配置 DOCKER_CONFIG）"
    if any(w in low for w in ("timeout", "timed out", "deadline exceeded")):
        return "连接仓库超时（国内网络建议为 Agent 启用云中继或代理）"
    if any(w in low for w in ("manifest unknown", "not found", "404")):
        return "镜像或标签不存在"
    if any(w in low for w in ("toomanyrequests", "too many requests", "rate limit", "429")):
        return "触发仓库拉取频率限制"
    if any(w in low for w in ("tls", "x509", "certificate", "eof", "connection reset", "connection refused", "no such host", "dial tcp")):
        return "仓库网络连接中断"
    return _sanitize_error_detail(text)


def _pull_with_temp_auth(pull_ref, relay_host, user, password, orig_ref, timeout, extra_env=None):
    tmp_cfg = tempfile.mkdtemp(prefix="dm-agent-auth-")
    try:
        os.chmod(tmp_cfg, 0o700)
        cfg_file = os.path.join(tmp_cfg, "config.json")
        auth_b64 = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump({"auths": {relay_host: {"auth": auth_b64}}}, fh)
        os.chmod(cfg_file, 0o600)
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        env["DOCKER_CONFIG"] = tmp_cfg
        _checked(["pull", pull_ref], timeout, env=env)
        if pull_ref != orig_ref:
            _checked(["tag", pull_ref, orig_ref], 30)
            try:
                subprocess.run(["docker", "rmi", pull_ref], capture_output=True, text=True, timeout=15)
            except Exception:
                pass
    finally:
        shutil.rmtree(tmp_cfg, ignore_errors=True)


def _pull_image(image_ref, timeout=None, relay=None):
    tout = int(timeout or _PULL_TIMEOUT)
    cfg = _load_local_net_config()
    reg, repo, tag = _split_image_ref(image_ref)
    relay_url, relay_key = cfg["relay_url"], cfg["relay_key"]
    if not (relay_url and relay_key) and isinstance(relay, dict):
        ru = str(relay.get("url") or "").strip().rstrip("/")
        rk = str(relay.get("key") or "").strip()
        if ru.startswith("https://") and rk:
            relay_url, relay_key = ru, rk

    last_err = None
    if relay_url and relay_key and reg in _RELAY_REGISTRIES and repo and "@" not in image_ref:
        relay_host = urlsplit(relay_url).netloc
        if relay_host:
            pull_ref = f"{relay_host}/{reg}/{repo}:{tag}"
            try:
                _pull_with_temp_auth(pull_ref, relay_host, "lydeck", relay_key, image_ref, tout)
                return
            except Exception as exc:
                last_err = exc
                detail = getattr(exc, "detail", "") or str(exc)
                low = detail.lower()
                if relay_url.startswith("https://") and any(w in low for w in ("unauthorized", "denied", "401", "403")):
                    up_auth = _resolve_registry_basic_auth(reg)
                    ptok = _relay_pull_session(relay_url, relay_key, reg, repo, up_auth) if up_auth else ""
                    if ptok:
                        try:
                            _pull_with_temp_auth(pull_ref, relay_host, f"lydeck-priv:{ptok}", relay_key, image_ref, tout)
                            return
                        except Exception as priv_exc:
                            last_err = priv_exc

    for m in cfg["mirrors"]:
        if reg and repo and "@" not in image_ref and m["registry"] in (reg, "*"):
            m_ref = f"{m['prefix']}/{reg}/{repo}:{tag}" if m["registry"] == "*" else f"{m['prefix']}/{repo}:{tag}"
            try:
                _checked(["pull", m_ref], tout)
                if m_ref != image_ref:
                    _checked(["tag", m_ref, image_ref], 30)
                    try:
                        subprocess.run(["docker", "rmi", m_ref], capture_output=True, text=True, timeout=15)
                    except Exception:
                        pass
                return
            except Exception as exc:
                last_err = exc

    direct_env = None
    cfg_dir = _docker_config_dir()
    need_cfg = bool(cfg_dir and cfg_dir != (os.getenv("DOCKER_CONFIG") or "").strip())
    if need_cfg or cfg["proxy"]:
        direct_env = dict(os.environ)
        direct_env.update(cfg["proxy"])
        if need_cfg:
            direct_env["DOCKER_CONFIG"] = cfg_dir
    try:
        _checked(["pull", image_ref], tout, env=direct_env)
    except Exception as exc:
        detail = getattr(exc, "detail", "") or (getattr(last_err, "detail", "") if last_err else "")
        if not detail and isinstance(exc, subprocess.TimeoutExpired):
            detail = "timeout"
        raise _DockerCmdError("pull", detail) from None


def _ready(cid):
    for attempt in range(30):
        state = _inspect_container(cid)["State"]
        health = (state.get("Health") or {}).get("Status", "healthy")
        if not state.get("Running") or health == "unhealthy":
            return False
        if health == "healthy":
            return True
        time.sleep(1)
    return False


def _restore(old, name, saved, new):
    try:
        if new:
            _checked(["rm", "-f", new])
        info = _inspect_container(old)
        if info["Name"] == "/" + saved:
            _checked(["rename", old, name])
        elif info["Name"] != "/" + name:
            return False
        if not info["State"]["Running"]:
            _checked(["start", old])
        return _inspect_container(old)["Name"] == "/" + name and _ready(old)
    except Exception:
        return False


def _execute_updates(targets, backup=True, target_images=None, allow_lydeck_caps=False, expected_panel=None, relay=None):
    if not _update_lock.acquire(False):
        return 409, {"ok": False, "status": "busy", "message": "节点正在更新"}
    try:
        return _update_batch(targets, backup, target_images=target_images, allow_lydeck_caps=allow_lydeck_caps, expected_panel=expected_panel, relay=relay)
    finally:
        _update_lock.release()


def _update_batch(targets, backup, target_images=None, allow_lydeck_caps=False, expected_panel=None, relay=None):
    matched = _match_targets(targets)
    if not matched:
        return 400, {"ok": False, "status": "failed", "message": "未找到匹配的更新目标容器"}
    if expected_panel is not None:
        if (not isinstance(expected_panel, dict) or len(matched) != 1
                or not re.fullmatch(r"[0-9a-f]{64}", str(expected_panel.get("container_id") or ""))
                or targets != [expected_panel["container_id"][:12]]
                or tuple(matched[0][:3]) != (
                    expected_panel["container_id"][:12], expected_panel.get("name"), expected_panel.get("current_image")
                )):
            return 409, {"ok": False, "status": "failed", "message": "面板升级目标已变化，请重新检测"}
    self_cid = _self_container_id()
    target_map = target_images if isinstance(target_images, dict) else {}
    results = []
    for cid, name, image, _svc in matched:
        target_image = str(target_map.get(name) or target_map.get(cid) or image).strip()
        if target_image != image:
            if not _IMG_RE.match(target_image) or not _same_image_repo(image, target_image):
                return 400, {"ok": False, "status": "failed", "results": results,
                             "message": f"{name} 目标镜像校验失败：{target_image}"}
        token = uuid.uuid4().hex
        saved = name + "-rollback-" + token
        candidate = "dm-candidate-" + token
        new = None
        touched = False
        stage = "原容器校验"
        try:
            info = _inspect_container(cid)
            old = info["Id"]
            if self_cid and (old == self_cid or old.startswith(self_cid)):
                return 409, {"ok": False, "status": "failed", "results": results,
                             "message": f"{name} 是多主机 Agent 自身容器，无法远程停止自身，请在目标主机更新"}
            if not re.fullmatch("[0-9a-f]{64}", old) or not old.startswith(cid) or info["Name"] != "/" + name:
                raise ValueError()
            if expected_panel is not None and (old != expected_panel.get("container_id")
                    or info.get("Image") != expected_panel.get("image_id")):
                raise ValueError("面板原镜像已变化")
            host = info["HostConfig"]
            if not info["State"]["Running"] or host.get("AutoRemove") or host.get("VolumesFrom"):
                raise ValueError()
            stage = "挂载及网络兼容性检查"
            if len(info.get("NetworkSettings", {}).get("Networks", {})) > 1:
                raise ValueError()
            cap_add = list(host.get("CapAdd") or [])
            safe_caps_ok = bool(
                allow_lydeck_caps and cap_add and
                all(str(c).upper() in _SAFE_LYDECK_CAPS for c in cap_add) and
                _same_image_repo(image, "ghcr.io/edcv593/lydeck:latest")
            )
            blocked_keys = ("Privileged", "Devices", "DeviceRequests", "Memory", "NanoCpus", "CpuQuota")
            if any(host.get(k) for k in blocked_keys) or (cap_add and not safe_caps_ok):
                raise ValueError()
            if any(not b or not all(x.get("HostPort") not in ("", "0", None) for x in b)
                   for b in (host.get("PortBindings") or {}).values()):
                raise ValueError()
            if host.get("Mounts") or host.get("Tmpfs") or len(info.get("Mounts") or []) != len(host.get("Binds") or []):
                raise ValueError()
            if any(len(x.split(":")) < 2 for x in host.get("Binds") or []):
                raise ValueError()
            if backup:
                stage = "保存回滚记录"
                with tempfile.NamedTemporaryFile(mode="w", prefix="dm-agent-", suffix=".json", delete=False) as fh:
                    json.dump({"name": name, "id": old, "image": image, "target_image": target_image, "image_id": info["Image"], "backup": saved}, fh)
            stage = "拉取镜像"
            _pull_image(target_image, timeout=_PULL_TIMEOUT, relay=relay)
            stage = "创建候选容器"
            created = _checked(_build_run_cmd(info, candidate, target_image, allow_caps=safe_caps_ok)[1:], 45)
            if not re.fullmatch("[0-9a-f]{64}", created) or created == old:
                raise ValueError()
            check = _inspect_container(created)
            if check["Name"] != "/" + candidate or check["Id"] != created:
                raise ValueError()
            new = created
            stage = "核对数据挂载"
            def mounts(obj):
                return sorted((x["Type"], x["Source"], x["Destination"], x["RW"]) for x in obj.get("Mounts", []))
            if mounts(check) != mounts(info):
                raise ValueError()
            current = _inspect_container(old)
            if (current["Name"] != "/" + name or not current["State"]["Running"]
                    or (expected_panel is not None and current.get("Image") != expected_panel.get("image_id"))):
                raise ValueError()
            stage = "停止原容器"
            touched = True
            _checked(["stop", old])
            stage = "保留原容器"
            _checked(["rename", old, saved])
            stage = "切换候选容器"
            _checked(["rename", new, name])
            _checked(["start", new])
            stage = "健康检查"
            if not _ready(new) or _inspect_container(new)["Name"] != "/" + name:
                raise RuntimeError()
        except Exception as exc:
            restored = False
            if touched:
                restored = _restore(old, name, saved, new)
                note = "已回滚原容器，未还原卷数据" if restored else "需人工核对原容器 " + old[:12]
            else:
                note = "原容器未停止"
                if new:
                    try:
                        _checked(["rm", "-f", new])
                    except Exception:
                        note += "，需核对候选容器 " + new[:12]
                elif stage == "创建候选容器":
                    note += "，请检查 " + candidate
            hint = _pull_error_hint(getattr(exc, "detail", "") or ("" if isinstance(exc, _DockerCmdError) else str(exc))) if stage == "拉取镜像" else ""
            reason_part = f"（{hint}）" if hint else ""
            return 409, {"ok": False, "status": "failed", "rolled_back": restored, "results": results,
                         "message": f"{name} {stage}失败{reason_part}，{note}"}
        try:
            _checked(["rm", old])
        except Exception:
            return 409, {"ok": False, "status": "cleanup_pending", "rolled_back": False,
                         "message": f"{name} 新容器已运行，原容器 {old[:12]} 清理未确认", "results": results}
        results.append({"name": name, "image": target_image, "status": "succeeded"})
    return 200, {"ok": True, "status": "succeeded", "results": results, "message": f"已完成 {len(results)} 个容器更新"}


def _parse_labels(raw):
    out = {}
    for pair in str(raw or "").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class Handler(BaseHTTPRequestHandler):
    def _auth(self):
        hdr = self.headers.get("Authorization", "")
        return hdr.startswith("Bearer ") and hmac.compare_digest(hdr[7:], TOKEN)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._auth():
            return self._send(401, {"message": "unauthorized"})
        if self.path == "/health":
            return self._send(200, {"ok": True, "agent_version": AGENT_VERSION, "capabilities": CAPABILITIES})
        if self.path == "/summary":
            items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
            running = sum(1 for c in items if c.get("State") == "running")
            cpu_pct, mem_pct = _host_metrics()
            return self._send(200, {
                "containers_total": len(items),
                "containers_running": running,
                "cpu_percent": cpu_pct,
                "memory_percent": mem_pct,
                "arch": platform.machine(),
                "agent_version": AGENT_VERSION,
                "capabilities": CAPABILITIES,
            })
        if self.path == "/containers":
            items = _docker_json(["ps", "-a", "--format", "{{json .}}"])
            self_cid = _self_container_id()
            img_id_map = {}
            cids = [str(c.get("ID", "")) for c in items if c.get("ID")]
            if cids:
                try:
                    raw_ins = subprocess.check_output(
                        ["docker", "inspect", "--format", "{{.Id}}|{{.Image}}", *cids],
                        text=True, timeout=15,
                    )
                    for line in raw_ins.splitlines():
                        if "|" in line:
                            fid, iid = line.split("|", 1)
                            img_id_map[fid[:12]] = (fid.strip(), iid.strip())
                except Exception:
                    pass
            out = []
            for c in items:
                labels = _parse_labels(c.get("Labels", ""))
                short_id = str(c.get("ID", ""))[:12]
                full_id, iid = img_id_map.get(short_id, ("", ""))
                out.append({
                    "id": short_id,
                    "full_id": full_id,
                    "name": str(c.get("Names", "")).lstrip("/"),
                    "image": str(c.get("Image", "")),
                    "image_id": iid,
                    "is_agent": bool(self_cid and full_id and (full_id == self_cid or full_id.startswith(self_cid))),
                    "state": str(c.get("State", "unknown")).lower(),
                    "status": str(c.get("Status", "")),
                    "ports": str(c.get("Ports", "")),
                    "project": labels.get("com.docker.compose.project", ""),
                })
            return self._send(200, {"containers": out})
        parsed = urlsplit(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "containers" and parts[2] in ("logs", "inspect"):
            cid = parts[1]
            if not _CID_RE.match(cid):
                return self._send(400, {"message": "invalid container id"})
            if parts[2] == "logs":
                qs = parse_qs(parsed.query)
                try:
                    tail_n = max(1, min(1000, int((qs.get("tail") or ["100"])[0])))
                except ValueError:
                    tail_n = 100
                res = subprocess.run(["docker", "logs", "--tail", str(tail_n), "--timestamps", cid], capture_output=True, text=True, timeout=15)
                if res.returncode != 0:
                    return self._send(404, {"message": (res.stderr or "container logs failed").strip()[-200:]})
                return self._send(200, {"ok": True, "cid": cid, "tail": tail_n, "lines": (res.stdout or "") + (res.stderr or "")})
            try:
                raw = _inspect_container(cid)
            except Exception as exc:
                return self._send(404, {"message": f"inspect failed: {exc}"})
            if not raw:
                return self._send(404, {"message": "container not found"})
            return self._send(200, {"ok": True, "cid": cid, "inspect": _sanitize_inspect(raw)})
        return self._send(404, {"message": "not found"})

    def do_POST(self):
        if not self._auth():
            return self._send(401, {"message": "unauthorized"})
        if self.path == "/update/preview":
            body = self._read_json()
            targets = [str(x).strip() for x in (body.get("targets") or []) if str(x).strip()]
            items = _preview_updates(targets)
            return self._send(200, {
                "ok": True,
                "backup_supported": True,
                "items": items,
                "message": f"已检查 {len(items)} 个目标容器",
            })
        if self.path == "/update":
            body = self._read_json()
            targets = [str(x).strip() for x in (body.get("targets") or []) if str(x).strip()]
            target_images = body.get("target_images") if isinstance(body.get("target_images"), dict) else None
            allow_lydeck_caps = bool(body.get("allow_lydeck_caps", False))
            idem_key = str(body.get("idempotency_key") or "").strip()
            if idem_key and idem_key in _UPDATE_JOBS:
                code, prev = _UPDATE_JOBS[idem_key]
                return self._send(code, prev)
            code, res = _execute_updates(
                targets,
                backup=bool(body.get("backup", True)),
                target_images=target_images,
                allow_lydeck_caps=allow_lydeck_caps,
                expected_panel=body.get("expected_panel"),
                relay=body.get("relay") if isinstance(body.get("relay"), dict) else None,
            )
            if idem_key:
                _UPDATE_JOBS[idem_key] = (code, res)
            return self._send(code, res)
        if self.path == "/images/pull":
            body = self._read_json()
            image = str(body.get("image", "")).strip()
            if not image or image.startswith("-") or not _IMG_RE.match(image):
                return self._send(400, {"message": "invalid image reference"})
            try:
                _pull_image(image, timeout=_PULL_TIMEOUT, relay=body.get("relay") if isinstance(body.get("relay"), dict) else None)
            except Exception as exc:
                hint = _pull_error_hint(getattr(exc, "detail", "") or str(exc))
                return self._send(409, {"message": hint or "pull failed"})
            return self._send(200, {"ok": True, "message": f"pulled {image}"})
        parts = [p for p in self.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "containers":
            cid, action = parts[1], parts[2]
            if not _CID_RE.match(cid) or action not in ("start", "stop", "restart"):
                return self._send(400, {"message": "invalid container or action"})
            res = subprocess.run(["docker", action, cid], capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                return self._send(409, {"message": (res.stderr or res.stdout or "action failed").strip()[-300:]})
            return self._send(200, {"ok": True, "message": f"container {cid} {action} ok"})
        return self._send(404, {"message": "not found"})


if __name__ == "__main__":
    import ssl
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    tls_cert = os.getenv("DM_AGENT_TLS_CERT", "").strip()
    tls_key = os.getenv("DM_AGENT_TLS_KEY", "").strip()
    if os.getenv("DM_AGENT_SELF_SIGNED") == "1" and not (tls_cert and tls_key):
        cert_dir = os.getenv("DM_AGENT_TLS_DIR", "/tmp/lydeck-agent-tls")
        os.makedirs(cert_dir, exist_ok=True)
        tls_cert = os.path.join(cert_dir, "cert.pem")
        tls_key = os.path.join(cert_dir, "key.pem")
        if not (os.path.isfile(tls_cert) and os.path.isfile(tls_key)):
            subprocess.check_call([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", tls_key, "-out", tls_cert, "-days", "3650",
                "-subj", "/CN=lydeck-agent",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
'''
