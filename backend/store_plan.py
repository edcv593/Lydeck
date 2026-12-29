"""Store deployment grades and reviewable, conservative Compose edits."""
import re
import store_arch

AUTO_DIR = re.compile(r"(data|appdata|config|logs?|cache|uploads|downloads|storage|db|www|icons|media|backups)",re.I)


EXTRA_DIRS={"/var/lib/mysql","/var/lib/postgresql","/var/lib/redis","/var/www/html",
    "/root/.ollama","/home/node/.n8n","/app/.blinko","/meili_data","/opt/adguardhome/work",
    "/opt/adguardhome/conf","/var/opt/memos","/siyuan/workspace","/home/node/.openclaw","/bitnami/discourse","/root/.nanobot","/root/.flowise","/srv/bililive","/var/lib/mongodb","/var/lib/rabbitmq","/var/lib/grafana","/var/lib/influxdb2","/var/lib/mariadb"}
EXTRA_SUFFIX={"books","audiobooks","podcasts","music","metadata","tv","movies","configs",
              "photos","videos","library","documents","models","plugins","thumbnails","originals","shared","backup","working","configdb","conf","assets","workspace","database","databases","persist","state","plugins-data","repositories","extensions","output","outputs","library-data","uploads-data"}


def auto_directory(target):
    target=str(target or "").rstrip("/")
    if not target.startswith("/") or ".." in target.split("/") or target.startswith(("/dev/","/proc/","/sys/","/run/","/var/run/")):
        return ""
    name=target.split("/")[-1]
    if target in EXTRA_DIRS or AUTO_DIR.fullmatch(name) or name.lower() in EXTRA_SUFFIX:
        return name.lstrip(".")
    return ""


CLOCK_FILES={"/etc/localtime","/etc/timezone"}


def inputs(key, fields):
    required, manual, planned = False, False, False
    for field in fields:
        required |= bool(field.get("required_env"))
        for mount in field.get("mounts") or []:
            if isinstance(mount,dict) and mount.get("read_only") and mount.get("target") in CLOCK_FILES:
                planned=True
            elif (isinstance(mount,dict) and not mount.get("read_only")
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]*",key,re.I)
                    and auto_directory(mount.get("target"))):
                planned=True
            else:
                manual=True
    return required,manual,planned


DEFAULTS={"root":"/srv/docker","media":"","downloads":"","backup":"","shared":"",
          "timezone":"Asia/Shanghai","puid":"","pgid":""}


def settings(values):
    from pathlib import PurePosixPath
    from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
    cfg={k:str(values.get(k,v)).strip() for k,v in DEFAULTS.items()}
    for k in ("root","media","downloads","backup","shared"):
        path=cfg[k].rstrip("/")
        if not path and k!="root" and not cfg[k]:
            continue
        parts=PurePosixPath(path).parts
        if (path in ("/var","/var/lib","/var/lib/docker") or path.startswith("/var/lib/docker/") or len(parts)<2 or parts[0]!="/" or ".." in parts or
                parts[1] in {"dev","run","etc","proc","sys","boot","root","bin","usr","lib"} or
                path.startswith("/var/run") or len(path)>512 or
                not re.fullmatch(r"/[\w./ -]+",path)):
            raise ValueError("请使用非系统目录的绝对路径，不能包含上级目录或特殊变量")
        cfg[k]=str(PurePosixPath(path))
    for k in ("puid","pgid"):
        if cfg[k] and not re.fullmatch("[1-9][0-9]{0,8}",cfg[k]):
            raise ValueError("PUID / PGID 请填写非零正整数或留空")
    try:
        ZoneInfo(cfg["timezone"])
    except (ZoneInfoNotFoundError,ValueError):
        if cfg["timezone"] not in ("UTC","Asia/Shanghai"):
            raise ValueError("时区无效，请使用 Asia/Shanghai 等时区名称")
    return cfg


def directory(cfg,key,target,prefix,readonly=False):
    if readonly and target in CLOCK_FILES:
        return target
    name=auto_directory(target)
    if not name or readonly or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*",key):
        return ""
    group={"media":"media","books":"media","movies":"media","music":"media","tv":"media",
           "videos":"media","photos":"media","downloads":"downloads","backup":"backup",
           "backups":"backup","shared":"shared"}.get(name.lower())
    if group and cfg.get(group):
        return cfg[group]+("/"+name.lower() if group=="media" and name.lower()!="media" else "")
    return cfg["root"]+"/"+key+"/"+re.sub(r"[^a-zA-Z0-9_-]","-",prefix)+"-"+name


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
        level="当前不兼容"
    elif row["status"] in ("advanced","native"):
        level="高级安装"
    elif (row["status"]!="ok" or row["environment"]=="unknown" or required or manual or cautions
          or (row["environment"]=="warn" and not port) or ("挂载" in detail and not planned)):
        level="需填写参数"
    elif (row["architecture"]=="verified" or (row["environment"]=="ok" and "基础环境检查通过" in detail)) and not planned and not port:
        level="可直接部署"
    else:
        level="可自动安装"
    if row["architecture"]=="pending" and level!="可直接部署":
        reasons.append("安装时核对镜像架构")
    row.update(grade=level,direct=level=="可直接部署",automatic=level=="可自动安装",
               plan=" · ".join(reasons))


def advanced_defaults(doc, slug, cfg=None):
    """Resolve only known non-secret placeholders in an editable installation draft."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}",slug):
        return []
    cfg=cfg or dict(DEFAULTS,timezone="UTC")
    notes=[]
    for name,svc in doc["services"].items():
        if not isinstance(svc,dict) or not re.fullmatch(r"[a-zA-Z0-9_-]+",str(name)):
            continue
        env=svc.get("environment")
        for key,value in (("TZ",cfg["timezone"]),("TIMEZONE",cfg["timezone"]),("APP_NAME",slug),("PROJECT_NAME",slug),("PUID",cfg["puid"]),("PGID",cfg["pgid"])):
            if not value:
                continue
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
            folder=cfg["root"]+"/"+slug+"/"+parts[0][2:-1].lower()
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
