"""ID-bound Docker Engine updates. Never persist inspected environment values."""
import copy
import hashlib
import ipaddress
import json
import posixpath
import re
import socket
import time
import uuid

import yaml
import project_backups


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS privileged_grants(
        cid TEXT PRIMARY KEY, project TEXT, service TEXT, name TEXT,
        stamp TEXT, nonce TEXT, actor TEXT, granted INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS adopted(
        project TEXT PRIMARY KEY, cid TEXT UNIQUE NOT NULL, name TEXT UNIQUE NOT NULL,
        ref TEXT NOT NULL, previous TEXT, pin TEXT, pinned_id TEXT, stamp TEXT)""")


def entry(conn, project):
    return conn.execute("SELECT cid,name,ref,previous,pin,pinned_id,stamp FROM adopted WHERE project=?", (project,)).fetchone()


def source(row):
    return yaml.safe_dump({"services":{"container":{"image":row[2]}},"x-container-id":row[0]})


def privileged(c):
    return (getattr(c, "attrs", {}).get("HostConfig") or {}).get("Privileged") is True


def guard_signature(attrs):
    host = attrs["HostConfig"]
    keys = ("Privileged", "Devices", "DeviceRequests", "DeviceCgroupRules", "CapAdd", "CapDrop",
            "SecurityOpt", "GroupAdd", "UsernsMode", "PidMode", "UTSMode", "IpcMode", "NetworkMode",
            "ReadonlyRootfs", "Tmpfs", "Sysctls", "Runtime", "CgroupnsMode")
    mounts = sorted((v["Destination"], v["Type"], v.get("Source"), v.get("Name"), v["RW"], v.get("Propagation"))
                    for v in attrs.get("Mounts") or [])
    return ([host.get(k) or None for k in keys], mounts, attrs["Config"].get("User") or "")


def grant_stamp(c, spec=""):
    payload = [c.id, c.name, c.attrs.get("Image"), fingerprint(c), guard_signature(c.attrs), spec]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def grant(conn, c, project, service, spec=""):
    if not privileged(c):
        return None
    row = conn.execute("SELECT nonce FROM privileged_grants WHERE cid=? AND project=? AND service=? AND stamp=?",
                       (c.id, project, service, grant_stamp(c, spec))).fetchone()
    return row[0] if row else None


def approved(conn, c, project, service, ticket, spec=""):
    return bool(ticket and ticket[0] == c.id and ticket[1] and
                grant(conn, c, project, service, spec) == ticket[1] and not blocked(c, allow_privileged=True))


def blocked(c, allow_privileged=False):
    a = c.attrs
    h = a["HostConfig"]
    if c.id.startswith(socket.gethostname()) or c.name.startswith("dm-rescue-"):
        return "面板或临时恢复容器"
    if c.status != "running" or a["State"].get("Paused"):
        return "仅可接管运行中的容器"
    if c.labels.get("com.docker.swarm.service.id") or c.labels.get("io.kubernetes.pod.name"):
        return "由集群编排器管理"
    if h.get("AutoRemove") or h.get("VolumesFrom") or h.get("Links"):
        return "临时或外部依赖容器不支持接管"
    if any(str(h.get(k,"")).startswith("container:") for k in ("NetworkMode","IpcMode","PidMode","UTSMode")):
        return "共享其他容器命名空间"
    if any(x.get("Type") not in ("bind","volume","tmpfs") or
           x.get("Source","").endswith("/docker.sock") or
           (x.get("RW") and x.get("Source") in ("/","/var/run","/run","/var/lib/docker"))
           for x in a.get("Mounts",[])):
        return "挂载不适合自动迁移"
    if any(x.get("Links") for x in a["NetworkSettings"]["Networks"].values()):
        return "存在外部网络链接"
    if "@" in a["Config"]["Image"] or a["Config"]["Image"].startswith("sha256:"):
        return "固定镜像摘要"
    if privileged(c) and not allow_privileged:
        return "特权容器需管理员单独授权"
    return ""


def networks(a):
    result = {}
    for name, endpoint in a["NetworkSettings"]["Networks"].items():
        settings = {k:endpoint[k] for k in ("IPAMConfig","DriverOpts","GwPriority") if endpoint.get(k)}
        aliases = [v for v in (endpoint.get("Aliases") or []) if v not in (a["Id"],a["Id"][:12])]
        if aliases and name not in ("bridge","none","host"):
            settings["Aliases"] = sorted(set(aliases))
        result[name] = settings
    return result


def binding(v):
    address = v["HostIp"]
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        pass
    return address, str(v["HostPort"])


class ConfigMismatch(RuntimeError):
    """Only expose fixed field names, never runtime values."""


def volume_changes(c, image):
    old = set(c.image.attrs["Config"].get("Volumes") or {})
    new = set(image.attrs["Config"].get("Volumes") or {})
    mounted = {v["Destination"] for v in c.attrs.get("Mounts") or []}
    return dict(added=sorted(new-old), removed=sorted(old-new), pending=sorted(new-old-mounted))


def suggested_paths(c, pending):
    from image_deploy import path
    sources = {m["Source"] for m in c.attrs.get("Mounts") or []
               if m["Type"] == "bind" and m["RW"] and m.get("Source")}
    parents = {posixpath.dirname(s) for s in sources}
    if len(parents) != 1:
        return {}
    parent = parents.pop()
    if parent.count("/") < 2:
        return {}
    suggestions = {}
    for dest in pending:
        name = posixpath.basename(dest)
        candidate = posixpath.join(parent, name)
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name) or candidate in sources
                or ":" in candidate or "," in candidate or candidate in suggestions.values()):
            continue
        try:
            if path(candidate, host=True) == candidate:
                suggestions[dest] = candidate
        except ValueError:
            continue
    return suggestions


def prepare_volumes(c, image, cfg, paths):
    from image_deploy import path
    pending = volume_changes(c, image)["pending"]
    if not isinstance(paths, dict) or not set(paths).issubset(pending):
        raise ValueError("新增挂载已变化，请重新预览")
    existing = [v["Destination"] for v in c.attrs.get("Mounts") or []]
    if pending and privileged(c):
        raise ValueError("特权容器新增挂载需手动核对")
    for dest in pending:
        if (path(dest, host=True) != dest or ":" in dest or "," in dest or
                any(posixpath.commonpath([dest, other]) in (dest, other)
                    for other in existing + [d for d in pending if d != dest])):
            raise ValueError("新增挂载与现有目录重叠或路径受限，请手动核对")
        if dest in paths:
            src = paths[dest]
            if not isinstance(src, str) or path(src, host=True) != src or ":" in src or "," in src:
                raise ValueError("请使用有效的宿主机数据目录")
            host = cfg["HostConfig"]
            host["Mounts"] = list(host.get("Mounts") or []) + [
                {"Type":"bind", "Source":src, "Target":dest, "ReadOnly":False}]
    return {d:paths.get(d) for d in pending}


def mount_changes(before, after, allowed=None):
    def index(attrs):
        mounts = attrs.get("Mounts") or []
        result = {v["Destination"]:v for v in mounts}
        if len(result) != len(mounts):
            raise ConfigMismatch("挂载目标重复")
        return result
    old, new = index(before), index(after)
    allowed = allowed or {}
    differences = []
    names = {v.get("Name") for v in old.values() if v.get("Name")}
    for dest in sorted(set(old) | set(new) | set(allowed)):
        a, b = old.get(dest), new.get(dest)
        if not b:
            reason = "缺失"
        elif a:
            fields = [("Type","类型"), ("RW","读写权限"), ("Propagation","传播模式"),
                      ("Name" if a["Type"]=="volume" else "Source","来源")]
            reason = "、".join(label for key,label in fields if a.get(key)!=b.get(key))
        elif dest not in allowed:
            reason = "意外新增"
        elif b.get("RW") is not True:
            reason = "读写权限"
        elif allowed[dest]:
            reason = "" if (b["Type"]=="bind" and b.get("Source")==allowed[dest]
                             and b.get("Propagation")=="rprivate") else "绑定来源或传播模式"
        else:
            name = b.get("Name") or ""
            valid = (b["Type"]=="volume" and re.fullmatch("[0-9a-f]{64}",name)
                     and name not in names and b.get("Driver","local")=="local" and not b.get("Propagation"))
            reason = "" if valid else "非预期匿名卷"
            names.add(name)
        if reason:
            differences.append(f"{dest[:100]}（{reason}）")
    return "挂载 " + "、".join(differences[:6]) if differences else ""


def verify_runtime(before, after, image_id):
    fields = ("挂载目录或读写权限", "端口映射", "网络连接或别名", "网络模式", "重启策略")
    differences = [key for key, old, new in zip(fields, signature(before), signature(after)) if old != new]
    if fields[0] in differences:
        differences[0] = mount_changes(before, after) or fields[0]
    if after["Image"] != image_id:
        differences.append("镜像 ID")
    if differences:
        raise ConfigMismatch("、".join(differences))


def signature(a):
    mounts = sorted((v["Type"],v.get("Name") or v.get("Source"),v["Destination"],v["RW"],v.get("Propagation"))
                    for v in (a.get("Mounts") or []))
    ports = {k:sorted({binding(v) for v in values})
             for k,values in ((a.get("NetworkSettings") or {}).get("Ports") or {}).items() if values}
    mode = a["HostConfig"]["NetworkMode"]
    nets = networks(a)
    if mode == "default" and set(nets) == {"bridge"}:
        mode = "bridge"
    return [mounts,ports,nets,mode,a["HostConfig"]["RestartPolicy"]]


def inherit_healthcheck(cfg, old, new):
    """Inspect exposes merged values. Carry only overrides across image changes."""
    before = old.get("Healthcheck") or {}
    active = cfg.get("Healthcheck") or {}
    target = copy.deepcopy(new.get("Healthcheck") or {})
    if active.get("Test") != before.get("Test") and active.get("Test"):
        # A custom command (including NONE) owns its timing policy too.
        return
    if not target or target.get("Test") == ["NONE"]:
        cfg.pop("Healthcheck", None)
        return
    for key, value in active.items():
        if key != "Test" and value != before.get(key):
            target[key] = copy.deepcopy(value)
    cfg["Healthcheck"] = target


def workdir(cfg):
    return posixpath.normpath(cfg.get("WorkingDir") or "/")


def inherit_runtime(cfg, old, new):
    if (cfg.get("User") or "") == (old.get("User") or ""):
        cfg["User"] = new.get("User") or ""
    if workdir(cfg) == workdir(old):
        cfg["WorkingDir"] = new.get("WorkingDir") or ""
    def env(config):
        return {item.partition("=")[0]: item for item in config.get("Env") or []}
    defaults, current, result = env(old), env(cfg), env(new)
    for key in defaults.keys() - current.keys():
        result.pop(key, None)
    result.update({k:v for k,v in current.items() if defaults.get(k) != v})
    cfg["Env"] = list(result.values())


def runtime_review(c, image):
    cfg = c.attrs["Config"].copy()
    before = cfg.get("User") or ""
    inherit_runtime(cfg, c.image.attrs["Config"], image.attrs["Config"])
    after = cfg["User"] if "User" in cfg else ""
    if before == after:
        return None
    reminder = "请确认镜像来源可信，已检查可写挂载并备份数据。"
    if "go-music-dl" in str(c.attrs["Config"].get("Image")):
        reminder += "\n新入口会递归修改 /home/appuser/data 的所有权，请核实与 /data 的映射。"
    warning = f"启动用户将从 {before or 'root'} 变为 {after or 'root'}。{reminder}"
    stamp = hashlib.sha256(json.dumps([c.id, fingerprint(c), image.id, before, after]).encode()).hexdigest()
    return dict(name=c.name, warning=warning, reminder=reminder, stamp=stamp, before=before or "root", after=after or "root")


# Store only recognized failure phrases. Free-form output can contain setup credentials.
_FAILURE = re.compile(r"su-exec: setgroups\(\d+\): Operation not permitted|operation not permitted|permission denied|no such file or directory|address already in use|no space left on device|exec format error|read-only file system|out of memory|connection refused|not found|invalid argument|segmentation fault", re.I)


def diagnostic(container):
    lines = []
    try:
        container.reload()
        state = container.attrs["State"]
        lines.append(f"退出码 {int(state.get('ExitCode', 0))} · OOM {bool(state.get('OOMKilled'))}")
        match = _FAILURE.search(str(state.get("Error") or ""))
        if match:
            lines.append(match[0])
    except Exception:
        pass
    try:
        raw = container.logs(tail=50, timestamps=False).decode("utf8", "replace")
        for line in raw.splitlines()[-50:]:
            match = _FAILURE.search(line)
            if match:
                lines.append(match[0])
    except Exception:
        pass
    return "\n".join(lines)


def inherit_startup(cfg, old, new):
    """Compare against the running image by ID, even after pulling a floating tag."""
    inherit_healthcheck(cfg, old, new)
    custom_entry = cfg.get("Entrypoint") != old.get("Entrypoint")
    if not custom_entry:
        cfg["Entrypoint"] = copy.deepcopy(new.get("Entrypoint"))
    if cfg.get("Cmd") == old.get("Cmd") and not (custom_entry and not cfg.get("Cmd")):
        cfg["Cmd"] = copy.deepcopy(new.get("Cmd"))
    # Docker merges an absent command when the entrypoint is unset.
    if not cfg.get("Entrypoint") and not cfg.get("Cmd"):
        raise ValueError("目标镜像缺少启动命令")


def config(a, image):
    cfg = copy.deepcopy(a["Config"])
    h = copy.deepcopy(a["HostConfig"])
    cfg["Image"] = image
    net_mode = str(h.get("NetworkMode") or "").strip().lower()
    is_special_net = net_mode in ("host", "none") or net_mode.startswith("container:")
    if is_special_net:
        # Docker rejects create_container when NetworkMode=host/none is combined with Hostname/Domainname/PortBindings.
        cfg.pop("Hostname", None)
        cfg.pop("Domainname", None)
        cfg.pop("MacAddress", None)
        h.pop("PortBindings", None)
        h["PublishAllPorts"] = False
    else:
        if cfg.get("Hostname") and cfg.get("Hostname") == str(a.get("Id") or "")[:12]:
            cfg.pop("Hostname", None)
        cfg.pop("MacAddress", None)
        # Pin dynamically allocated host ports, including separate IPv4 / IPv6 bindings.
        h["PublishAllPorts"] = False
        h["PortBindings"] = {k:v for k,v in ((a.get("NetworkSettings") or {}).get("Ports") or {}).items() if v}
    explicit = {v["Target"]:v for v in h.get("Mounts") or []}
    binds = list(h.get("Binds") or [])
    for mount in (a.get("Mounts") or []):
        if mount["Type"]!="volume":
            continue
        dst = mount["Destination"]
        if dst in explicit:
            explicit[dst]["Source"] = mount["Name"]
        elif not any(v.startswith(mount["Name"]+":"+dst+":") or v==mount["Name"]+":"+dst for v in binds):
            binds = [v for v in binds if v != dst]
            binds.append(mount["Name"]+":"+dst+(":rw" if mount["RW"] else ":ro"))
    h["Binds"] = binds
    cfg["HostConfig"] = h
    cfg["NetworkingConfig"] = {} if is_special_net else {"EndpointsConfig":networks(a)}
    return cfg


def fingerprint(c):
    return hashlib.sha256(json.dumps(config(c.attrs,c.attrs["Config"]["Image"]),sort_keys=True).encode()).hexdigest()


def ready(c):
    for i in range(90):
        time.sleep(1)
        c.reload()
        state = c.attrs["State"]
        health = state.get("Health",{}).get("Status","healthy")
        if c.status!="running" or c.attrs.get("RestartCount",0):
            raise RuntimeError("exited")
        if health=="unhealthy":
            raise RuntimeError("unhealthy")
        if i>=3 and health=="healthy":
            return
    raise RuntimeError("healthcheck timeout")


def prepare_networks(cfg, engine):
    endpoints = (cfg.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}
    if not endpoints:
        return {}
    mode = cfg["HostConfig"].get("NetworkMode")
    primary = None
    for name in endpoints:
        net = engine.networks.get(name)
        if mode in (name, net.id) or (mode == "default" and name == "bridge"):
            primary = name
    if not primary:
        raise RuntimeError("network mode not found")
    cfg["NetworkingConfig"] = {"EndpointsConfig": {primary: endpoints[primary]}}
    return {k: v for k, v in endpoints.items() if k != primary}


def update(m, conn, engine, project, plan, ticket=None):
    import discovery
    from update_center import stage, reason
    row = entry(conn,project)
    if not row:
        return "接管记录已解除，请刷新后重新预览"
    cid,name,ref,previous,pin,pinned_id,stamp = row
    c = engine.containers.get(cid)
    elevated = privileged(c)
    if elevated and not approved(conn, c, project, "container", ticket):
        return "特权授权已失效，请重新授权并手动确认"
    if c.name!=name or blocked(c, allow_privileged=elevated) or m.managed_project(conn,c):
        return "容器状态或归属已变化，已取消操作"
    if conn.execute("SELECT 1 FROM policies WHERE name=? AND mode='locked'",(name,)).fetchone():
        return "容器已锁定"
    snap = fingerprint(c)
    if plan:
        skip = discovery.skipped(conn, c)
        if skip:
            return f"{skip}，已取消旧更新计划"
        if (plan["base"]!=hashlib.sha256(source(row).encode()).hexdigest() or
                plan["ids"]!={"container":cid} or plan.get("inspect")!=snap):
            return "容器配置已变化，请重新预览"
        target = yaml.safe_load(m.image_spec(source(row),plan["tags"]))["services"]["container"]["image"]
        stage("拉取镜像并核对摘要")
        phase = "拉取镜像"
        try:
            try:
                import smart_updates
                if not smart_updates.reusable(engine, target, plan["digests"]["container"]):
                    m.cli(["pull",target],timeout=300)
            except Exception as pull_error:
                import net_accel
                if not net_accel.transient_pull(pull_error):
                    raise
                stage("网络异常，切换来源并核验预览摘要")
                if not m.recover_verified_image(engine, target, plan["digests"]["container"], m.check):
                    raise
            phase = "读取本地镜像"
            image = engine.images.get(target)
            phase = "核验仓库摘要"
            state,digest = m.check(m.SimpleNamespace(image=image),target)
        except Exception as error:
            return phase + "失败 · " + reason(error)
        if digest != plan["digests"]["container"]:
            return "目标摘要变化，请重新预览"
        if state != "已是当前版本":
            stage("本地镜像摘要不一致，尝试其他来源")
            try:
                image = m.recover_verified_image(engine, target, digest, m.check)
            except Exception as error:
                return "补拉核验失败 · " + reason(error)
            if image is None:
                return "本地镜像与仓库摘要不一致，未找到通过核验的来源，原容器未停止"
        smart_updates.remember(target, digest, image)
    else:
        if not pin or stamp!=snap:
            return "回滚点失效或容器配置已改变"
        target = pin
        image = engine.images.get(pin)
        if image.id!=pinned_id:
            return "回滚镜像已改变，已取消操作"
    a = c.attrs
    cfg = config(a,target)
    try:
        inherit_startup(cfg, c.image.attrs["Config"], image.attrs["Config"])
    except ValueError as error:
        return str(error)
    inherit_runtime(cfg, c.image.attrs["Config"], image.attrs["Config"])
    review = runtime_review(c, image)
    if review and (not ticket or len(ticket) < 3 or ticket[2] != review["stamp"]):
        return "启动用户变化，未停止原容器，请管理员单独重新预览并确认"
    try:
        additions = prepare_volumes(c, image, cfg, (plan or {}).get("volume_paths", {}))
    except ValueError as error:
        return str(error)
    targets = {}
    _SYS_MOUNT_PREFIXES = ("/proc", "/sys", "/dev", "/etc", "/run", "/var/run", "/boot", "/usr", "/lib")
    for v in (a.get("Mounts") or []):
        if v["Type"] in ("bind","volume") and v["RW"]:
            src = v.get("Name") or v["Source"]
            if "," in src or src=="/":
                return "无法安全备份挂载目录"
            if v["Type"] == "bind" and any(src == p or src.startswith(p + "/") for p in _SYS_MOUNT_PREFIXES):
                continue
            key = (v["Type"],src)
            if key in targets:
                targets[key]["destination"] += "、" + v["Destination"]
            else:
                targets[key] = {"type":v["Type"],"source":src,"destination":v["Destination"]}
    for dest, src in additions.items():
        if src:
            if ("bind",src) in targets:
                return f"新增挂载 {dest} 与其他目录共用来源，请单独指定路径，原容器未停止"
            targets[("bind",src)] = {"type":"bind","source":src,"destination":dest,"new":True}
    stage("停机前检查挂载、创建新增目录并验证权限")
    try:
        project_backups.preflight_mounts(engine, list(targets.values()), cfg.get("User"))
    except project_backups.MountError as error:
        return f"挂载预检失败，原容器未停止 · {error}"
    except Exception as error:
        return "挂载预检失败，原容器未停止 · " + reason(error)
    c.reload()
    if plan and discovery.skipped(conn, c):
        return "镜像检测策略已变化，已取消旧更新计划"
    if elevated and not approved(conn, c, project, "container", ticket):
        return "特权配置已变化，已取消切换"
    if c.status!="running" or snap!=fingerprint(c):
        return "容器配置已变化，取消切换"
    stage("核对本地镜像和容器网络")
    create_cfg = copy.deepcopy(cfg)
    try:
        extra_nets = prepare_networks(create_cfg, engine)
    except Exception:
        return "无法核对原容器网络或主网络模式，原容器未停止，请检查 Docker 网络"
    try:
        if engine.images.get(target).id != image.id:
            return "目标镜像已改变，原容器未停止，请重新预览"
    except Exception:
        return "无法读取本地目标镜像，原容器未停止，请检查 Docker 镜像"
    import update_recovery as recovery
    try:
        watch = recovery.prepare(m.data, {"container":c}) if plan else None
    except recovery.Failure as error:
        return "原服务探测失败，取消更新 · " + str(error)
    keep = "docker-manger-rollback/"+uuid.uuid4().hex+":saved"
    if plan and not c.image.tag(keep):
        return "无法保留原镜像"
    rescue = "dm-rescue-"+uuid.uuid4().hex
    fresh = None
    created = None
    phase = "停止原容器"
    stage("停止原容器并备份可写挂载")
    try:
        phase = "停止原容器"
        c.stop(timeout=30)
        phase = "备份挂载"
        backup_key = m.record_snapshot(conn,engine,project,m.backup_root(project),list(targets.values()),None,"","镜像更新前")
        stage("重建容器并检查端口、网络与挂载")
        phase = "保留原容器"
        c.rename(rescue)
        phase = "创建新容器"
        created = engine.api.create_container_from_config(create_cfg,name=name)["Id"]
        phase = "连接附加网络"
        for net_name, net_cfg in extra_nets.items():
            net_obj = engine.networks.get(net_name)
            net_obj.connect(created, aliases=net_cfg.get("Aliases") or None)
        phase = "读取新容器"
        fresh = engine.containers.get(created)
        phase = "核对创建配置"
        if fresh.attrs["Image"] != image.id:
            raise ConfigMismatch("镜像 ID")
        if (fresh.attrs["Config"].get("User") or "") != (cfg.get("User") or ""):
            raise ConfigMismatch("启动用户")
        if workdir(fresh.attrs["Config"]) != workdir(cfg):
            raise ConfigMismatch("工作目录")
        if elevated and guard_signature(fresh.attrs)[:2] != guard_signature(a)[:2]:
            raise ConfigMismatch("特权设置或挂载")
        mismatch = mount_changes(a, fresh.attrs, additions)
        if mismatch:
            raise ConfigMismatch(mismatch)
        expected = dict(a, Mounts=copy.deepcopy(fresh.attrs.get("Mounts") or []))
        phase = "启动新容器"
        fresh.start()
        phase = "健康检查"
        ready(fresh)
        phase = "核对运行配置"
        verify_runtime(expected, fresh.attrs, image.id)
        if elevated and guard_signature(fresh.attrs) != guard_signature(dict(a, Config=cfg)):
            raise ConfigMismatch("特权设置、挂载或用户")
        env = set(fresh.attrs["Config"]["Env"] or [])
        if not set(cfg["Env"] or []).issubset(env):
            raise ConfigMismatch("环境变量")
        if watch:
            phase = "更新后观察"
            stage(phase)
            recovery.observe({"container":fresh}, watch)
        phase = "保存接管信息"
        if elevated:
            conn.execute("DELETE FROM privileged_grants WHERE cid=?", (cid,))
        conn.execute("UPDATE adopted SET cid=?,ref=?,previous=?,pin=?,pinned_id=?,stamp=? WHERE project=?",
                     (created,target if plan else previous,ref if plan else None,keep if plan else None,
                      a["Image"] if plan else None,fingerprint(fresh),project))
        from adoption_health import remember
        from adoption_archive import link_snapshot
        link_snapshot(conn, m.data, project, keep if plan else None, backup_key)
        remember(conn, fresh)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if fresh is not None:
            from update_center import local
            local.diagnostic = diagnostic(fresh)
        tracked = bool(plan and fresh is not None and phase in ("启动新容器","健康检查","更新后观察"))
        cause = (str(exc) if isinstance(exc, recovery.Failure) else
                 recovery.diagnose(fresh, 0) or phase+"失败") if tracked else ""
        stage("恢复原容器")
        try:
            if created:
                engine.api.remove_container(created,force=True,v=False)
            c.reload()
            if c.name==rescue:
                c.rename(name)
            if c.status!="running":
                c.start()
            c.reload()
            if c.status!="running":
                raise RuntimeError("exited")
            if tracked and watch:
                stage("验证原服务")
                recovery.observe({"container":c}, watch, restored=True)
        except Exception:
            if tracked:
                recovery.record(m, name, target, digest, cause, "恢复未通过，请人工检查")
            return "恢复失败，请检查原容器 "+cid[:12]
        if tracked:
            recovery.record(m, name, target, digest, cause, "恢复验证通过" if watch else "原容器已启动")
        m.app.logger.warning("容器 %s %s失败（%s），已自动恢复原容器: %s", name, "更新" if plan else "回滚", phase, exc)
        if isinstance(exc, project_backups.MountError):
            detail = f"挂载备份失败 · {exc}"
        elif isinstance(exc, ConfigMismatch):
            detail = f"运行配置与原容器不一致（{exc}）"
        else:
            detail = reason(exc)
        return ("更新" if plan else "回滚")+"失败，已自动恢复原容器 · "+phase+" · "+detail
    if watch:
        recovery.record(m, name, target, digest, "", "观察通过", False)
    try:
        c.remove(v=False)
    except Exception:
        m.app.logger.warning("旧容器清理待处理 %s",cid[:12])
    return "更新完成" if plan else "回滚完成"

