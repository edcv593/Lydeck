"""Read-only checks for the actual Docker engine. No pulls, builds or helper containers."""
from contextlib import closing
import shutil
import docker
import yaml
import online_store
import ports
import store_compose


def capture(m):
    try:
        with closing(docker.from_env(timeout=8)) as engine:
            info = engine.info()
            with m.status_db() as conn:
                busy = ports.reserved(engine,conn)
            images = {}
            for image in engine.images.list():
                for tag in image.tags:
                    images[tag] = image.attrs.get("Architecture")
            return dict(arch=store_compose._norm_arch(info["Architecture"]),
                        runtimes=set(info.get("Runtimes") or {}), busy=busy, images=images,
                        free=shutil.disk_usage(m.data).free)
    except Exception as error:
        m.app.logger.warning("无法读取商店宿主机环境 %s",type(error).__name__)
        return None


def cached(meta, raw):
    if meta.get("problem") or not raw or len(raw)>524288:
        return None
    try:
        spec = yaml.safe_load(raw)
        doc = spec if meta.get("stack") else {"services":{"app":spec}}
        services = doc["services"]
        online_store.validate_services(services)
        risks, blockers = online_store.deployment_review(doc)
        if risks or blockers or not all(isinstance(s.get("image"),str) and s["image"].strip() for s in services.values()):
            return None
        return doc
    except (KeyError,TypeError,ValueError,AttributeError,yaml.YAMLError,RecursionError):
        return None


def check(doc, host, meta=None):
    if host is None:
        return "unknown","无法读取 Docker 主机，请检查连接"
    if not doc:
        return "unknown","未获取可检查的模板"
    errors, warnings, deferred = [], [], []
    arch = host["arch"]
    services = doc["services"]
    published, mounts, sensitive = store_compose._extract_spec_ports_and_mounts(services)
    if meta and str(meta.get("port","")).isdigit():
        published.append(int(meta["port"]))
    busy = sorted(set(published)&host["busy"])
    if busy:
        warnings.append("默认端口占用 "+", ".join(map(str,busy[:8]))+"，安装时重新分配")
    if host["free"] < 1024**3:
        warnings.append("面板数据分区可用空间不足 1 GiB")
    if mounts or sensitive or (meta or {}).get("mounts"):
        deferred.append("安装时复核挂载路径与权限")
    for svc in services.values():
        platform = str(svc.get("platform") or "").split("/")
        if len(platform)>1 and (platform[0]!="linux" or store_compose._norm_arch(platform[1])!=arch):
            errors.append("模板声明平台不匹配")
        if svc.get("devices") or svc.get("gpus"):
            warnings.append("需核对设备授权")
        if svc.get("network_mode")=="host":
            warnings.append("需确认 Host 监听端口")
        if svc.get("runtime")=="nvidia" and "nvidia" not in host["runtimes"]:
            errors.append("缺少 NVIDIA 运行时")
        elif ("nvidia" in str(svc).lower() or svc.get("gpus")) and "nvidia" not in host["runtimes"]:
            warnings.append("未检测到 NVIDIA 运行时，优先检查 CPU 方案")
        elif "nvidia" in str(svc).lower() or svc.get("gpus"):
            warnings.append("需核对 GPU 硬件及驱动")
        image = svc.get("image")
        if image in host["images"] and host["images"][image]:
            if store_compose._norm_arch(host["images"][image])!=arch:
                errors.append("本地镜像架构不匹配")
        else:
            deferred.append("本地无匹配镜像，远程架构待安装前确认")
    state = "error" if errors else "warn" if warnings else "deferred" if deferred else "ok"
    return state, "linux/"+arch+" · "+"；".join(dict.fromkeys(errors+warnings+deferred or ["基础环境检查通过"]))


def plan_ports(doc, used):
    """Change only conflicting published numbers. Preserve host IP, protocol and target."""
    import re
    taken=set(used)
    entries=[]
    for name,svc in doc.get("services",{}).items():
        if not isinstance(svc,dict) or svc.get("network_mode")=="host":
            continue
        for i,p in enumerate(svc.get("ports") or []):
            if isinstance(p,dict):
                published=str(p.get("published",""))
                target=p.get("target","")
                proto=p.get("protocol","tcp")
                prefix=""
            else:
                match=re.fullmatch(r"(.*:)?([0-9]+):([0-9]+)(/(?:tcp|udp|sctp))?",str(p))
                if not match:
                    continue
                prefix,published,target,proto=match.groups()
                prefix=prefix or ""
                proto=(proto or "/tcp")[1:]
            if not published.isdigit() or not 0<int(published)<=65535:
                continue
            taken.add(int(published))
            entries.append((name,svc,i,p,int(published),prefix,str(target),proto))
    changed={}
    owners={}
    conflicts=set()
    for name,_,_,p,old,prefix,_,proto in entries:
        address=p.get("host_ip","") if isinstance(p,dict) else prefix.rstrip(":")
        owner=owners.setdefault((old,proto,address),name)
        if old in used or owner!=name:
            conflicts.add((name,old))
    notes=[]
    for name,svc,i,p,old,prefix,target,proto in entries:
        if (name,old) not in conflicts:
            continue
        group=(name,old)
        if group not in changed:
            new=ports.pick_random_ports(taken,1)[0]
            taken.add(new)
            changed[group]=new
            notes.append(f"{name} · 宿主机端口 {old} 已占用，已改为 {new}，请核对回调地址和防火墙")
        new=changed[group]
        if isinstance(p,dict):
            svc["ports"][i]={**p,"published":str(new)}
        else:
            suffix="/"+proto if "/" in p else ""
            svc["ports"][i]=f"{prefix}{new}:{target}{suffix}"
    return notes


def verify_advanced(engine,doc,used,root="/srv/docker"):
    published,_,_=store_compose._extract_spec_ports_and_mounts(doc["services"])
    busy=sorted(set(published)&used)
    if busy:
        raise ValueError("端口已被占用，请重新打开高级安装以分配端口："+str(busy))
    for svc in doc["services"].values():
        for volume in svc.get("volumes") or []:
            if isinstance(volume,dict) and volume.get("type")=="bind":
                target=volume.get("target","")
                source=volume.get("source","")
                ro=volume.get("read_only",False)
            elif isinstance(volume,str) and ":" in volume:
                source,target=volume.split(":")[:2]
                ro=volume.endswith(":ro")
            else:
                continue
            import store_plan
            if isinstance(source,str) and source.startswith("/") and (source.startswith(("/srv/docker/",root+"/"))
                    or store_plan.mount_kind(target)=="file"):
                result=store_compose.inspect_bind(engine,source,ro,target)
                if result["status"]=="error":
                    raise ValueError(result["detail"])
