"""Store deployment grades and reviewable, conservative Compose edits."""
import re
import store_arch

AUTO_DIR = re.compile(r"(data|appdata|config|logs?|cache|uploads|downloads|storage|db|www|icons|media|backups)",re.I)


EXTRA_DIRS={"/var/lib/mysql","/var/lib/postgresql","/var/lib/redis","/var/www/html",
    "/root/.ollama","/home/node/.n8n","/app/.blinko","/meili_data","/opt/adguardhome/work",
    "/opt/adguardhome/conf","/var/opt/memos","/siyuan/workspace","/home/node/.openclaw"}
EXTRA_SUFFIX={"books","audiobooks","podcasts","music","metadata","tv","movies","configs",
              "photos","videos","library","documents","models","plugins","thumbnails","originals"}


def auto_directory(target):
    target=str(target or "").rstrip("/")
    if not target.startswith("/") or ".." in target.split("/") or target.startswith(("/dev/","/proc/","/sys/","/run/","/var/run/")):
        return ""
    name=target.split("/")[-1]
    if target in EXTRA_DIRS or AUTO_DIR.fullmatch(name) or name.lower() in EXTRA_SUFFIX:
        return name.lstrip(".")
    return ""


def inputs(key, fields):
    required, manual, planned = False, False, False
    for field in fields:
        required |= bool(field.get("required_env"))
        for mount in field.get("mounts") or []:
            if (isinstance(mount,dict) and not mount.get("read_only")
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]*",key,re.I)
                    and auto_directory(mount.get("target"))):
                planned=True
            else:
                manual=True
    return required,manual,planned


def grade(row, fields):
    required, manual, planned = fields
    detail=row["inspection"]
    reasons=[]
    if required:
        reasons.append("需填写环境变量")
    if manual:
        reasons.append("需选择挂载路径")
    if planned:
        reasons.append("已规划数据目录，部署前复核权限")
    port="默认端口占用" in detail
    if port:
        reasons.append("安装预览时重新分配端口")
    cautions=any(s in detail for s in ("Host","设备授权","GPU","NVIDIA","可用空间不足"))
    if row["status"]=="bad" or row["environment"]=="error":
        level="冲突待处理"
    elif row["status"] in ("skip","pending") or row["environment"]=="unknown" or row["architecture"]!="verified":
        level="等待检测"
    elif row["status"]!="ok" or required or manual or cautions or (row["environment"]=="warn" and not port):
        level="需配置"
    elif "挂载" in detail and not planned:
        level="需配置"
    elif planned or port:
        level="自动适配"
    elif row["direct"]:
        level="直接部署"
    else:
        level="需配置"
    row.update(grade=level,direct=level in ("自动适配","直接部署"),
               plan=" · ".join(reasons))


def advanced_defaults(doc, slug):
    """Resolve only known non-secret placeholders in an editable installation draft."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}",slug):
        return []
    notes=[]
    for name,svc in doc["services"].items():
        if not isinstance(svc,dict) or not re.fullmatch(r"[a-zA-Z0-9_-]+",str(name)):
            continue
        env=svc.get("environment")
        for key,value in (("TZ","UTC"),("TIMEZONE","UTC"),("APP_NAME",slug),("PROJECT_NAME",slug)):
            tokens=("$"+key,"${"+key+"}")
            if isinstance(env,dict) and env.get(key) in tokens:
                env[key]=value
            elif isinstance(env,list) and any(key+"="+t in env for t in tokens):
                env[:]=[key+"="+value if v in [key+"="+t for t in tokens] else v for v in env]
            else:
                continue
            notes.append(f"{name} · 已预填 {key}={value}")
        volumes=svc.get("volumes")
        if not isinstance(volumes,list):
            continue
        for i,vol in enumerate(volumes):
            if not isinstance(vol,str):
                continue
            parts=vol.split(":")
            if len(parts)!=2 or parts[0] not in ("${CONFIG_DIR}","${CACHE_DIR}","${LOG_DIR}","${UPLOAD_DIR}"):
                continue
            target=auto_directory(parts[1])
            if not target:
                continue
            folder="/srv/docker/"+slug+"/"+parts[0][2:-1].lower()
            volumes[i]=folder+":"+parts[1]
            notes.append(f"{name} · {parts[0]} 已规划到 {folder}，请核对共享目录与权限")
    return notes


def adapt(doc, known, arch, cpu=False):
    """Only edit drafts. Never change a pinned digest, build or explicit platform."""
    notes=[]
    for name,svc in doc["services"].items():
        if not isinstance(svc,dict) or svc.get("build") or svc.get("platform"):
            continue
        ref=store_arch.reference(svc.get("image"))
        if not ref or "@" in ref:
            continue
        other=store_arch.candidate(ref)
        if ref in known and arch not in known[ref] and arch in known.get(other,set()):
            svc["image"]=other
            notes.append(f"{name} · {ref} 不支持 {arch}，已预选 {other}，请核对跨版本兼容性")
            ref=other
        if (not cpu or arch not in known.get(ref,set()) or
                ref.rsplit(":",1)[0] not in ("docker.io/ollama/ollama","docker.io/emby/embyserver",
                                             "lscr.io/linuxserver/emby") or
                any(s in ref.lower() for s in ("cuda","nvidia","rocm"))):
            continue
        if svc.get("devices") or "NVIDIA_" in str(svc.get("environment")) or "CUDA_" in str(svc.get("environment")):
            continue
        deploy=svc.get("deploy") or {}
        if not isinstance(deploy,dict):
            continue
        resources=deploy.get("resources") or {}
        reservations=resources.get("reservations") if isinstance(resources,dict) else None
        devices=reservations.get("devices") if isinstance(reservations,dict) else None
        if devices and not (isinstance(devices,list) and all(
                isinstance(d,dict) and d.get("driver")=="nvidia" and d.get("capabilities")==["gpu"]
                for d in devices)):
            continue
        if devices or svc.get("runtime")=="nvidia" or svc.get("gpus")=="all":
            if svc.get("gpus") not in (None,"all") or svc.get("runtime") not in (None,"nvidia"):
                continue
            if devices:
                reservations.pop("devices")
                if not reservations:
                    resources.pop("reservations")
                if not resources:
                    deploy.pop("resources")
                if not deploy:
                    svc.pop("deploy")
            svc.pop("runtime",None)
            svc.pop("gpus",None)
            notes.append(f"{name} · 未检测到 NVIDIA 运行时，已预选 CPU 模式，请确认性能需求")
    return notes
