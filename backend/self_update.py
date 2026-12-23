"""In-panel LyDeck self-update engine: version check, background image pull, and safe detached restart with rollback."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
import urllib.request

from flask import abort, g, jsonify, request, session
import registries as reg_mod
import net_accel
import update_policy
import updates as updates_mod

DEFAULT_IMAGE_REPO = os.getenv("PANEL_IMAGE_REPO", "ghcr.io/edcv593/lydeck").strip() or "ghcr.io/edcv593/lydeck"
GITHUB_REPO = os.getenv("PANEL_GITHUB_REPO", "edcv593/Lydeck").strip() or "edcv593/Lydeck"
CHECK_TTL_SECONDS = 6 * 3600
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REPO_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{1,200}$", re.I)

_state_lock = threading.Lock()
_worker_lock = threading.Lock()
_bg_check_lock = threading.Lock()
_pull_thread = None

# Detached helper script executed inside an auto-removing container mounting /var/run/docker.sock.
# It stops the old LyDeck container, recreates it with the prepared target image preserving all
# mounts/ports/env/networks/labels, waits for startup health, and rolls back automatically on failure.
_HELPER_SCRIPT = r"""
import copy, json, os, sys, time
import docker

old_id = os.environ["LYDECK_OLD_ID"]
target_image = os.environ["LYDECK_TARGET_IMAGE"]
client = docker.from_env()
api = client.api

def build_networks(attrs):
    out = {}
    for name, ep in (attrs.get("NetworkSettings", {}).get("Networks") or {}).items():
        cfg = {k: ep[k] for k in ("IPAMConfig", "DriverOpts", "GwPriority") if ep.get(k)}
        aliases = [a for a in (ep.get("Aliases") or []) if a not in (attrs["Id"], attrs["Id"][:12])]
        if aliases and name not in ("bridge", "none", "host"):
            cfg["Aliases"] = sorted(set(aliases))
        out[name] = cfg
    return out

def create_from_attrs(attrs, image, name):
    cfg = copy.deepcopy(attrs["Config"])
    hc = copy.deepcopy(attrs["HostConfig"])
    cfg["Image"] = image
    net_mode = str(hc.get("NetworkMode") or "").strip().lower()
    is_special_net = net_mode in ("host", "none") or net_mode.startswith("container:")
    if is_special_net:
        cfg.pop("Hostname", None)
        cfg.pop("Domainname", None)
        hc.pop("PortBindings", None)
    else:
        if cfg.get("Hostname") == str(attrs.get("Id") or "")[:12]:
            cfg.pop("Hostname", None)
        hc["PublishAllPorts"] = False
        ports = attrs.get("NetworkSettings", {}).get("Ports") or {}
        if ports:
            hc["PortBindings"] = {k: v for k, v in ports.items() if v}
    explicit = {m["Target"]: m for m in (hc.get("Mounts") or []) if isinstance(m, dict) and m.get("Target")}
    binds = list(hc.get("Binds") or [])
    for m in attrs.get("Mounts") or []:
        if m.get("Type") != "volume":
            continue
        dst = m.get("Destination")
        if dst in explicit:
            explicit[dst]["Source"] = m.get("Name")
        elif dst and not any(v.startswith(f"{m['Name']}:{dst}:") or v == f"{m['Name']}:{dst}" for v in binds):
            binds.append(f"{m['Name']}:{dst}:{'rw' if m.get('RW') else 'ro'}")
    hc["Binds"] = binds
    primary_net = {}
    extra_nets = {}
    if not is_special_net:
        nets = build_networks(attrs)
        if nets:
            first_name = next(iter(nets))
            primary_net = {first_name: nets[first_name]}
            for k, v in list(nets.items())[1:]:
                extra_nets[k] = v
    payload = dict(cfg)
    payload["HostConfig"] = hc
    if primary_net:
        payload["NetworkingConfig"] = {"EndpointsConfig": primary_net}
    created = api.create_container_from_config(payload, name=name)
    new_id = created["Id"]
    for net_name, ep_cfg in extra_nets.items():
        try:
            net_obj = client.networks.get(net_name)
            net_obj.connect(new_id, aliases=ep_cfg.get("Aliases") or None)
        except Exception:
            pass
    return client.containers.get(new_id)

def wait_healthy(container, timeout=35):
    stable = 0
    for _ in range(timeout):
        time.sleep(1)
        container.reload()
        state = container.attrs.get("State") or {}
        status = container.status
        health = (state.get("Health") or {}).get("Status", "healthy")
        if status != "running" or container.attrs.get("RestartCount", 0) > 0:
            raise RuntimeError(f"new container exited (status={status})")
        if health == "unhealthy":
            raise RuntimeError("new container unhealthy")
        if health in ("healthy", ""):
            stable += 1
            if stable >= 4:
                return True
    raise RuntimeError("new container startup timeout")

time.sleep(1.6)
old = client.containers.get(old_id)
attrs = copy.deepcopy(old.attrs)
orig_name = old.name
backup_name = f"{orig_name}-pre-upgrade-{int(time.time())}"
old.rename(backup_name)
try:
    old.stop(timeout=15)
except Exception:
    pass

new_c = None
try:
    new_c = create_from_attrs(attrs, target_image, orig_name)
    new_c.start()
    wait_healthy(new_c, timeout=35)
    try:
        old.remove(force=True, v=False)
    except Exception:
        pass
except Exception as exc:
    print(f"self-update failed, rolling back: {exc}", file=sys.stderr, flush=True)
    if new_c is not None:
        try:
            new_c.stop(timeout=8)
        except Exception:
            pass
        try:
            new_c.remove(force=True, v=False)
        except Exception:
            pass
    try:
        old.rename(orig_name)
        old.start()
    except Exception as rb_exc:
        print(f"rollback error: {rb_exc}", file=sys.stderr, flush=True)
    sys.exit(1)

# This runs in the detached helper, strictly outside the rollback block.
try:
    from compose_sync import sync_after_upgrade
    sync_after_upgrade(client, attrs, target_image)
except Exception as exc:
    print(f"Compose sync skipped: {type(exc).__name__}", file=sys.stderr, flush=True)
"""


def _state_path(data_dir):
    return Path(data_dir) / "self-update-state.json"


def _default_state():
    return {
        "auto_check": True,
        "auto_prepare": False,
        "channel": "stable",
        "image_repo": DEFAULT_IMAGE_REPO,
        "last_checked": 0,
        "latest_version": "",
        "release_notes": "",
        "release_url": "",
        "has_update": False,
        "target_version": "",
        "target_image": "",
        "target_digest": "",
        "rollback_tag": "",
        "state": "idle",  # idle | available | preparing | ready | applying | error
        "progress": 0,
        "layers_done": 0,
        "layers_total": 0,
        "message": "",
        "error": "",
        "dismissed_version": "",
        "snoozed_until": 0,
        "just_upgraded_to": "",
        "updated_at": 0,
    }


def load_state(data_dir):
    p = _state_path(data_dir)
    base = _default_state()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base.update(raw)
        except (OSError, ValueError):
            pass
    if str(base.get("image_repo") or "").strip().lower() == "ghcr.io/edcv593/docker-manger":
        base["image_repo"] = DEFAULT_IMAGE_REPO
    return base


def save_state(data_dir, state):
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    p = _state_path(d)
    state["updated_at"] = int(time.time())
    with tempfile.NamedTemporaryFile(dir=d, delete=False, mode="w", encoding="utf-8") as tf:
        json.dump(state, tf, ensure_ascii=False, indent=2)
        tmp_name = tf.name
    os.replace(tmp_name, p)
    return state


def update_state(data_dir, **fields):
    with _state_lock:
        st = load_state(data_dir)
        st.update(fields)
        return save_state(data_dir, st)


def _split_repo(image_repo):
    clean = str(image_repo or DEFAULT_IMAGE_REPO).strip()
    if "/" not in clean:
        return "registry-1.docker.io", f"library/{clean}"
    first, rest = clean.split("/", 1)
    if "." in first or ":" in first or first == "localhost":
        return first, rest
    return "registry-1.docker.io", clean


def _parse_self_mountinfo_ids():
    """Extract 64-char container IDs from /proc/*/mountinfo (reliable on cgroup v2 & host network)."""
    ids = []
    for path in ("/proc/self/mountinfo", "/proc/1/mountinfo"):
        try:
            txt = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in re.findall(r"/containers/([a-f0-9]{64})(?:/|\s)", txt):
            if match not in ids:
                ids.append(match)
        for match in re.findall(r"(?:docker|containerd|podman)[-/a-z0-9]*/([a-f0-9]{64})(?:/|\s)", txt):
            if match not in ids:
                ids.append(match)
    return ids


def _parse_self_cgroup_ids():
    ids = []
    for path in ("/proc/self/cgroup", "/proc/1/cpuset"):
        try:
            txt = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in re.findall(r"([a-f0-9]{64}|[a-f0-9]{12})", txt):
            if match not in ids:
                ids.append(match)
    return ids


def _looks_like_panel_container(c):
    if getattr(c, "status", "running") not in ("running", ""):
        return False
    attrs = getattr(c, "attrs", None) or {}
    cfg = attrs.get("Config") or {}
    mounts = attrs.get("Mounts") or []
    has_sock = any(
        isinstance(m, dict) and str(m.get("Destination") or "").rstrip("/") == "/var/run/docker.sock"
        for m in mounts
    )
    if not has_sock:
        return False
    img = str(cfg.get("Image") or "").lower()
    name = str(getattr(c, "name", "") or "").lower()
    labels = getattr(c, "labels", None) or cfg.get("Labels") or {}
    proj = str(labels.get("com.docker.compose.project") or "").lower()
    hay = f"{img} {name} {proj}"
    repo_tail = DEFAULT_IMAGE_REPO.rsplit("/", 1)[-1].lower()
    return any(tok in hay for tok in ("lydeck", "docker-manger", "docker-manager", repo_tail))


def find_self_container(engine):
    """Locate the Docker container running this LyDeck instance (supports cgroup v1/v2, host net, custom hostname)."""
    candidates = []
    for env_key in ("PANEL_CONTAINER_ID", "PANEL_CONTAINER_NAME"):
        val = (os.getenv(env_key) or "").strip()
        if val and val not in candidates:
            candidates.append(val)
    for cid in _parse_self_mountinfo_ids():
        if cid not in candidates:
            candidates.append(cid)
    host = socket.gethostname().strip()
    if host and host not in candidates:
        candidates.append(host)
    for cid in _parse_self_cgroup_ids():
        if cid not in candidates:
            candidates.append(cid)

    for cid in candidates:
        if not cid:
            continue
        # Only query engine.containers.get directly for explicit env overrides or hex IDs >= 12 chars
        if cid in (os.getenv("PANEL_CONTAINER_ID") or "", os.getenv("PANEL_CONTAINER_NAME") or "") or (
            len(cid) >= 12 and re.fullmatch(r"[a-f0-9]{12,64}", cid)
        ):
            try:
                return engine.containers.get(cid)
            except Exception:
                pass
    try:
        all_c = engine.containers.list(all=True)
    except Exception:
        return None
    for c in all_c:
        cid = str(getattr(c, "id", "") or "")
        cname = str(getattr(c, "name", "") or "")
        if host and (cid.startswith(host) or cname == host):
            return c
        for cand in candidates:
            if cand and (cid.startswith(cand) or cname == cand):
                return c
    # Match by custom Config.Hostname when container sets hostname: <custom>
    if host:
        host_matches = [
            c for c in all_c
            if str(((getattr(c, "attrs", None) or {}).get("Config") or {}).get("Hostname") or "").strip() == host
            and _looks_like_panel_container(c)
        ]
        if len(host_matches) == 1:
            return host_matches[0]
    # Final fallback: single running LyDeck container with docker.sock mounted (handles host-network + non-standard mountinfo)
    panel_candidates = [c for c in all_c if _looks_like_panel_container(c)]
    if len(panel_candidates) == 1:
        return panel_candidates[0]
    if len(panel_candidates) > 1:
        my_lan = (os.getenv("LAN_HOST") or "").strip()
        my_data = (os.getenv("DATA_DIR") or "/data").strip()
        for c in panel_candidates:
            env_list = ((getattr(c, "attrs", None) or {}).get("Config") or {}).get("Env") or []
            env_map = dict(item.split("=", 1) for item in env_list if "=" in str(item))
            if my_lan and env_map.get("LAN_HOST") == my_lan and env_map.get("DATA_DIR", "/data") == my_data:
                return c
    return None


def _current_self_info(module):
    info = {
        "in_docker": Path("/.dockerenv").exists() or Path("/var/run/docker.sock").exists(),
        "docker_socket": Path("/var/run/docker.sock").exists(),
        "container_id": "",
        "container_name": "",
        "current_image": "",
        "current_image_id": "",
        "can_self_restart": False,
        "restart_unavailable_reason": "",
    }
    engine = None
    try:
        engine = module.docker.from_env()
        me = find_self_container(engine)
        if me is None:
            info["restart_unavailable_reason"] = "未定位到当前面板容器（非 Docker 部署或未挂载 docker.sock）"
            return info
        info["container_id"] = str(getattr(me, "id", "") or "")
        info["container_name"] = str(getattr(me, "name", "") or "")
        attrs = getattr(me, "attrs", {}) or {}
        info["current_image"] = str((attrs.get("Config") or {}).get("Image") or "")
        info["current_image_id"] = str(attrs.get("Image") or "")
        info["can_self_restart"] = bool(info["container_id"] and info["docker_socket"])
        if not info["docker_socket"]:
            info["restart_unavailable_reason"] = "未挂载 /var/run/docker.sock，无法自动重建容器"
    except Exception as exc:
        info["restart_unavailable_reason"] = f"Docker 引擎不可用：{exc}"
    finally:
        if engine:
            try:
                engine.close()
            except Exception:
                pass
    return info


def _fetch_github_latest_release(repo=GITHUB_REPO, timeout=6):
    if not repo or "/" not in repo:
        return {}
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "LyDeck-SelfUpdater/1.0",
        },
    )
    try:
        if net_accel.relay_config(scope="store") or net_accel.proxy_map():
            raw = net_accel.fetch_url_bytes(
                url,
                timeout=timeout,
                max_bytes=512 * 1024,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "LyDeck-SelfUpdater/1.0"},
                scope="store",
            )
            data = json.loads(raw.decode("utf-8", errors="ignore"))
        else:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return {}
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return {}
        return {
            "tag": str(data.get("tag_name") or "").strip(),
            "notes": str(data.get("body") or "").strip()[:1200],
            "url": str(data.get("html_url") or "").strip(),
        }
    except Exception:
        return {}


def _is_version_upgraded(current_version, target_version):
    if not target_version:
        return False
    cur_k = update_policy.release_key(current_version)
    tgt_k = update_policy.release_key(target_version)
    if cur_k is not None and tgt_k is not None:
        return cur_k >= tgt_k
    return str(current_version or "").strip() == str(target_version or "").strip()


def _reconcile_post_upgrade(data_dir, current_version):
    with _state_lock:
        st = load_state(data_dir)
        changed = False
        if st.get("state") in ("applying", "ready", "available") and st.get("target_version"):
            if _is_version_upgraded(current_version, st["target_version"]):
                st["just_upgraded_to"] = current_version
                st["state"] = "idle"
                st["has_update"] = False
                st["progress"] = 0
                st["layers_done"] = 0
                st["layers_total"] = 0
                st["message"] = f"已成功升级至 {current_version}"
                st["error"] = ""
                st["target_version"] = ""
                st["target_image"] = ""
                st["target_digest"] = ""
                st["dismissed_version"] = ""
                st["snoozed_until"] = 0
                changed = True
        # Stale applying state (> 180s without reboot) -> reset to ready or error
        if st.get("state") == "applying" and time.time() - int(st.get("updated_at") or 0) > 180:
            st["state"] = "error"
            st["error"] = "重启切换超时或已自动回退至原版本，请查看宿主机容器日志后重试。"
            st["message"] = ""
            changed = True
        if changed:
            save_state(data_dir, st)
        return st


def check_for_update(module, force=False):
    """Query remote registry/GitHub for a newer LyDeck version and update state."""
    data_dir = module.data
    cur = str(getattr(module, "APP_VERSION", os.getenv("APP_VERSION", "v1.6.3")) or "v1.6.3").strip()
    st = _reconcile_post_upgrade(data_dir, cur)
    if not force and st.get("last_checked") and (time.time() - int(st["last_checked"])) < CHECK_TTL_SECONDS:
        return st

    repo = str(st.get("image_repo") or DEFAULT_IMAGE_REPO).strip()
    channel = str(st.get("channel") or "stable").strip()
    reg_host, repo_path = _split_repo(repo)

    latest = ""
    err = ""
    release_notes = st.get("release_notes", "")
    release_url = st.get("release_url", "")

    if channel == "main":
        latest = "main"
    else:
        try:
            tags = reg_mod.registry_tags(reg_host, repo_path, "")
            latest = update_policy.pick_latest_panel_tag(tags)
        except Exception as exc:
            err = updates_mod.check_error(exc)
        gh = _fetch_github_latest_release()
        if gh:
            if gh.get("notes"):
                release_notes = gh["notes"]
            if gh.get("url"):
                release_url = gh["url"]
            if not latest and gh.get("tag"):
                latest = gh["tag"]
                err = ""

    info = update_policy.panel_update_info(cur, module.panel_revision, latest_tag=latest, check_error=err, image_ref=repo)
    has_update = bool(info["has_update"]) if channel != "main" else True
    target_version = info["latest_version"] if channel != "main" else "main"
    target_image = f"{repo}:{target_version}" if target_version else ""

    with _state_lock:
        cur_st = load_state(data_dir)
        cur_st["last_checked"] = int(time.time())
        cur_st["latest_version"] = target_version or cur
        cur_st["has_update"] = has_update
        cur_st["release_notes"] = release_notes
        cur_st["release_url"] = release_url
        cur_st["error"] = err if not has_update and err else ""
        if cur_st.get("state") not in ("preparing", "applying"):
            if has_update:
                # Keep ready state if same target image is already prepared
                if cur_st.get("state") == "ready" and cur_st.get("target_image") == target_image:
                    pass
                else:
                    cur_st["state"] = "available"
                    cur_st["target_version"] = target_version
                    cur_st["target_image"] = target_image
                    cur_st["message"] = f"检测到新版本 {target_version}"
            else:
                cur_st["state"] = "idle"
                cur_st["progress"] = 0
                cur_st["layers_done"] = 0
                cur_st["layers_total"] = 0
                cur_st["target_version"] = ""
                cur_st["target_image"] = ""
                cur_st["message"] = "当前已是最新版本"
        saved = save_state(data_dir, cur_st)

    # Auto-prepare in background if user enabled MoviePilot-style background staging
    if saved.get("auto_prepare") and saved.get("state") == "available" and saved.get("target_image"):
        if saved.get("dismissed_version") != saved.get("target_version"):
            try:
                start_prepare(module, target_version=saved["target_version"])
            except Exception:
                pass
    return load_state(data_dir)


def start_prepare(module, target_version=None, image_repo=None):
    """Pull the target LyDeck image in a background thread and tag a rollback image."""
    global _pull_thread
    data_dir = module.data
    cur = str(getattr(module, "APP_VERSION", os.getenv("APP_VERSION", "v1.6.3")) or "v1.6.3").strip()
    st = load_state(data_dir)
    repo = str(image_repo or st.get("image_repo") or DEFAULT_IMAGE_REPO).strip()
    if not REPO_RE.match(repo):
        raise ValueError("镜像仓库地址格式不合法")
    tag = str(target_version or st.get("target_version") or st.get("latest_version") or "").strip()
    if not tag or not TAG_RE.match(tag):
        raise ValueError("目标版本标签不合法，请先检查更新或输入有效标签")
    target_image = f"{repo}:{tag}"

    with _worker_lock:
        if _pull_thread and _pull_thread.is_alive():
            return load_state(data_dir)

        update_state(
            data_dir,
            state="preparing",
            image_repo=repo,
            target_version=tag,
            target_image=target_image,
            has_update=True,
            progress=5,
            layers_done=0,
            layers_total=0,
            message=f"正在拉取主程序更新镜像 {target_image}…",
            error="",
            dismissed_version="",
            snoozed_until=0,
        )

        def _worker():
            engine = None
            try:
                engine = module.docker.from_env()
                # 1. Preserve current image as a rollback tag (best-effort)
                rollback_tag = ""
                me = find_self_container(engine)
                if me is not None:
                    cur_img_id = (getattr(me, "attrs", {}) or {}).get("Image")
                    if cur_img_id:
                        try:
                            cur_img = engine.images.get(cur_img_id)
                            safe_ver = re.sub(r"[^A-Za-z0-9._-]", "_", cur) or "prev"
                            rb_repo = "lydeck-rollback/panel"
                            rb_t = f"{safe_ver}-{int(time.time())}"
                            cur_img.tag(rb_repo, tag=rb_t)
                            rollback_tag = f"{rb_repo}:{rb_t}"
                        except Exception:
                            rollback_tag = ""

                # 2. Stream pull target image for live progress (via Cloud Relay / Mirrors when configured)
                layer_states = {}
                layer_bytes = {}
                last_flush = 0.0
                net_accel.reset_trace()
                use_accel = bool(net_accel.pull_candidates(target_image))
                pull_iter = (
                    net_accel.pull_image_accelerated(engine, target_image, stream=True)
                    if use_accel
                    else engine.api.pull(repo, tag=tag, stream=True, decode=True)
                )
                for evt in pull_iter:
                    if not isinstance(evt, dict):
                        continue
                    if evt.get("error"):
                        raise RuntimeError(str(evt["error"]))
                    lid = str(evt.get("id") or "")
                    status = str(evt.get("status") or "")
                    if lid and status:
                        done = status in ("Pull complete", "Already exists", "Download complete")
                        layer_states[lid] = done
                        pd = evt.get("progressDetail")
                        if isinstance(pd, dict) and pd.get("total"):
                            cur_b = int(pd.get("current") or 0)
                            tot_b = int(pd.get("total") or 0)
                            if tot_b > 0:
                                layer_bytes[lid] = (min(cur_b, tot_b), tot_b)
                        elif done and lid in layer_bytes:
                            layer_bytes[lid] = (layer_bytes[lid][1], layer_bytes[lid][1])
                    now = time.monotonic()
                    if now - last_flush >= 0.45:
                        last_flush = now
                        total = len(layer_states)
                        done_cnt = sum(1 for v in layer_states.values() if v)
                        cur_sum = sum(v[0] for v in layer_bytes.values())
                        tot_sum = sum(v[1] for v in layer_bytes.values())
                        if tot_sum > 0:
                            layer_frac = (done_cnt / total) if total else 0.0
                            byte_frac = min(1.0, cur_sum / tot_sum)
                            pct = int(10 + (0.35 * layer_frac + 0.65 * byte_frac) * 85)
                            mb_txt = f" · {cur_sum / (1024 * 1024):.1f} / {tot_sum / (1024 * 1024):.1f} MB"
                        else:
                            pct = int(10 + (done_cnt / total) * 85) if total else 15
                            mb_txt = ""
                        update_state(
                            data_dir,
                            state="preparing",
                            progress=min(95, pct),
                            layers_done=done_cnt,
                            layers_total=total,
                            message=f"正在拉取 {target_image}（层 {done_cnt}/{total}{mb_txt}）" if total else f"正在连接仓库拉取 {target_image}…",
                            rollback_tag=rollback_tag,
                        )

                if not use_accel:
                    net_accel.trace_pull("Docker 默认")
                pulled = engine.images.get(target_image)
                digest = ""
                repo_digests = (getattr(pulled, "attrs", {}) or {}).get("RepoDigests") or []
                if repo_digests:
                    digest = str(repo_digests[0]).split("@")[-1][:19]
                else:
                    digest = str(getattr(pulled, "short_id", "") or "")[:19]

                update_state(
                    data_dir,
                    state="ready",
                    progress=100,
                    target_version=tag,
                    target_image=target_image,
                    target_digest=digest,
                    rollback_tag=rollback_tag,
                    message="主程序更新包已准备完成，点击「立即重启」即可平滑切换。" + " 拉取路径 " + net_accel.trace_text(),
                    error="",
                )
            except Exception as exc:
                update_state(
                    data_dir,
                    state="error",
                    progress=0,
                    error=f"更新镜像拉取失败：{exc}",
                    message="",
                )
            finally:
                if engine:
                    try:
                        engine.close()
                    except Exception:
                        pass

        _pull_thread = threading.Thread(target=_worker, daemon=True, name="lydeck-self-update-pull")
        _pull_thread.start()
        return load_state(data_dir)


def apply_self_update(module):
    """Spawn a detached auto-removing helper container to swap and restart LyDeck safely."""
    data_dir = module.data
    st = load_state(data_dir)
    target_image = str(st.get("target_image") or "").strip()
    target_version = str(st.get("target_version") or "").strip()
    if st.get("state") != "ready" or not target_image:
        raise RuntimeError("更新包尚未准备完成，请先下载更新包。")

    engine = None
    try:
        engine = module.docker.from_env()
        # Ensure target image exists locally before stopping ourselves
        try:
            engine.images.get(target_image)
        except Exception:
            raise RuntimeError(f"本地未找到已准备镜像 {target_image}，请重新拉取。")

        me = find_self_container(engine)
        if me is None:
            raise RuntimeError("未检测到当前面板容器（可能非 Docker 容器运行），请使用宿主机命令升级。")

        helper_name = f"lydeck-self-updater-{int(time.time()) % 100000}"
        # Prefer target_image for the helper since we just verified it exists locally and has python3 + docker SDK
        helper_image = target_image
        update_state(
            data_dir,
            state="applying",
            message=f"正在启动独立升级守护容器，切换至 {target_version or target_image} 并重启…",
            error="",
        )
        engine.containers.run(
            helper_image,
            command=["python3", "-c", _HELPER_SCRIPT],
            name=helper_name,
            detach=True,
            auto_remove=True,
            environment={
                "LYDECK_OLD_ID": me.id,
                "LYDECK_TARGET_IMAGE": target_image,
            },
            volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}},
        )
        return {
            "ok": True,
            "state": "applying",
            "target_version": target_version,
            "target_image": target_image,
            "helper": helper_name,
            "message": f"已启动平滑重启升级至 {target_version or target_image}，约 5–15 秒后自动重连。",
        }
    except Exception:
        # Roll back state if helper spawn itself failed before restarting
        cur_st = load_state(data_dir)
        if cur_st.get("state") == "applying":
            update_state(data_dir, state="ready")
        raise
    finally:
        if engine:
            try:
                engine.close()
            except Exception:
                pass


def _is_admin():
    role = getattr(g, "current_role", None) or session.get("role") or "admin"
    return role == "admin"


def _trigger_bg_check_if_stale(module):
    if module.app.config.get("TESTING"):
        return
    st = load_state(module.data)
    if not st.get("auto_check", True):
        return
    if st.get("last_checked") and (time.time() - int(st["last_checked"])) < CHECK_TTL_SECONDS:
        return
    if not _bg_check_lock.acquire(False):
        return

    def _run():
        try:
            check_for_update(module, force=False)
        except Exception:
            pass
        finally:
            _bg_check_lock.release()

    threading.Thread(target=_run, daemon=True, name="lydeck-self-update-check").start()


def build_status_payload(module, check_now=False):
    cur = str(getattr(module, "APP_VERSION", os.getenv("APP_VERSION", "v1.6.3")) or "v1.6.3").strip()
    if check_now:
        st = check_for_update(module, force=True)
    else:
        st = _reconcile_post_upgrade(module.data, cur)
        _trigger_bg_check_if_stale(module)
    self_info = _current_self_info(module)
    now = int(time.time())
    dismissed = bool(st.get("dismissed_version") and st["dismissed_version"] == st.get("target_version"))
    snoozed = bool(int(st.get("snoozed_until") or 0) > now)
    show_card = (
        st.get("state") in ("available", "preparing", "ready", "applying")
        and (st.get("state") in ("preparing", "applying") or (not dismissed and not snoozed))
    )
    return {
        **st,
        "current_version": cur,
        "revision": str(getattr(module, "panel_revision", "") or "")[:12],
        "is_admin": _is_admin(),
        "show_card": show_card,
        "dismissed": dismissed,
        "snoozed": snoozed,
        "self_container": self_info,
        "checked_at_iso": datetime.fromtimestamp(st["last_checked"], timezone.utc).isoformat() if st.get("last_checked") else "",
        "safe_upgrade_cmd": "docker compose pull center && docker compose up -d center",
        "rollback_cmd": f"IMAGE_TAG={cur} docker compose up -d center",
    }


def register(module):
    app = module.app

    @app.get("/system/api/self-update/status")
    def self_update_status():
        check_now = request.args.get("check") == "1"
        payload = build_status_payload(module, check_now=check_now)
        # Clear one-time post-upgrade celebration flag after first read
        if payload.get("just_upgraded_to"):
            update_state(module.data, just_upgraded_to="")
        return jsonify(payload)

    @app.post("/system/api/self-update/check")
    def self_update_check():
        if not _is_admin():
            abort(403, "仅管理员可执行面板更新检查")
        payload = build_status_payload(module, check_now=True)
        return jsonify({"ok": True, **payload})

    @app.post("/system/api/self-update/prepare")
    def self_update_prepare():
        if not _is_admin():
            abort(403, "仅管理员可拉取面板更新包")
        target = request.form.get("target_version", "").strip()
        repo = request.form.get("image_repo", "").strip()
        try:
            start_prepare(module, target_version=target or None, image_repo=repo or None)
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        return jsonify({"ok": True, **build_status_payload(module, check_now=False)})

    @app.post("/system/api/self-update/apply")
    def self_update_apply():
        if not _is_admin():
            abort(403, "仅管理员可执行面板重启升级")
        try:
            result = apply_self_update(module)
            return jsonify(result)
        except RuntimeError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 409
        except Exception as exc:
            return jsonify({"ok": False, "message": f"启动自升级失败：{exc}"}), 500

    @app.post("/system/api/self-update/dismiss")
    def self_update_dismiss():
        if not _is_admin():
            abort(403, "仅管理员可调整更新提醒")
        action = request.form.get("action", "snooze").strip()
        st = load_state(module.data)
        if action == "ignore":
            ver = request.form.get("version", "").strip() or st.get("target_version") or st.get("latest_version") or ""
            update_state(module.data, dismissed_version=ver, snoozed_until=0)
            msg = f"已忽略版本 {ver} 的弹窗提醒，可在左下角版本入口随时恢复"
        else:
            hours = max(1, min(72, int(request.form.get("hours", "4") or "4")))
            update_state(module.data, snoozed_until=int(time.time()) + hours * 3600)
            msg = f"已推迟提醒 {hours} 小时，更新包保留在本地随时可重启"
        return jsonify({"ok": True, "message": msg, **build_status_payload(module, check_now=False)})

    @app.post("/system/api/self-update/settings")
    def self_update_settings():
        if not _is_admin():
            abort(403, "仅管理员可修改面板更新设置")
        auto_check = request.form.get("auto_check", "1") in ("1", "true", "on", "yes")
        auto_prepare = request.form.get("auto_prepare", "0") in ("1", "true", "on", "yes")
        channel = request.form.get("channel", "stable").strip()
        if channel not in ("stable", "main"):
            channel = "stable"
        cur_repo = str(load_state(module.data).get("image_repo") or DEFAULT_IMAGE_REPO).strip()
        repo = request.form.get("image_repo", "").strip() or cur_repo
        if not REPO_RE.match(repo):
            return jsonify({"ok": False, "message": "镜像仓库格式不合法"}), 400
        update_state(
            module.data,
            auto_check=auto_check,
            auto_prepare=auto_prepare,
            channel=channel,
            image_repo=repo,
        )
        return jsonify({"ok": True, "message": "面板更新设置已保存", **build_status_payload(module, check_now=False)})
