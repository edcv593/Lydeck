"""Store deployment grades and reviewable, conservative Compose edits."""
import re
import store_arch

AUTO_DIR = re.compile(r"(data|appdata|config|logs?|cache|uploads|downloads|storage|db|www|icons|media|backups)",re.I)


EXTRA_DIRS={"/var/lib/mysql","/var/lib/postgresql","/var/lib/redis","/var/www/html",
    "/root/.ollama","/home/node/.n8n","/app/.blinko","/meili_data","/opt/adguardhome/work",
    "/opt/adguardhome/conf","/var/opt/memos","/siyuan/workspace","/home/node/.openclaw","/bitnami/discourse","/root/.nanobot","/root/.flowise","/srv/bililive","/var/lib/mongodb","/var/lib/rabbitmq","/var/lib/grafana","/var/lib/influxdb2","/var/lib/mariadb"}
EXTRA_SUFFIX={"books","audiobooks","podcasts","music","metadata","tv","movies","configs",
              "photos","videos","library","documents","models","plugins","thumbnails","originals","shared","backup","working","configdb","conf","assets","workspace","database","databases","persist","state","plugins-data","repositories","extensions","output","outputs","library-data","uploads-data"}


CLOCK_FILES={"/etc/localtime","/etc/timezone"}
RESOURCES={"music":"music","audio":"music","movies":"movies","movie":"movies","films":"movies",
           "tv":"tv","tvshows":"tv","shows":"tv","series":"tv","photos":"photos","pictures":"photos",
           "fonts":"fonts","models":"models","huggingface":"models","modelscope":"models"}
ROOT_KEYS=("root","media","downloads","backup","shared","music","movies","tv","photos","fonts","models")
DEFAULTS={**dict.fromkeys(ROOT_KEYS,""),"root":"/srv/docker","timezone":"Asia/Shanghai","puid":"","pgid":""}


# Only classify container destinations here. Host paths are validated separately.
SERVICE_DIRS = {"/etc/ntfy","/etc/clamav","/etc/prometheus","/etc/pihole","/etc/dnsmasq.d",
                "/etc/motioneye","/etc/influxdb2","/etc/searxng","/etc/puter",
                "/etc/squid","/var/puter",
                "/var/file_drop_files","/var/ts3server","/var/mail","/tmp/docker-mailserver",
                "/mnt/extra-addons","/root/ob","/root/steam/games",
                "/var/www/wallabag/web/assets/images","/usr/src/app/build","/usr/src/app/node_modules"}


def private_target(path):
    return path in SERVICE_DIRS or bool(re.fullmatch(r"/configs/[a-zA-Z0-9][\w-]{0,63}",path))


def mount_kind(target):
    raw=str(target or "")
    path=raw.rstrip("/")
    if path in CLOCK_FILES:
        return "file"
    if (not path.startswith("/") or not path or "//" in path or any(x in (".","..") for x in path.split("/"))
            or re.search(r"[$:{}\x00-\x1f]",path) or path.endswith(".sock")
            or path.split("/")[1] in {"dev","proc","sys","run","boot","bin","sbin","lib","lib64"}
            or any(x in {".ssh",".gnupg",".aws",".kube",".docker"} for x in path.split("/"))
            or re.match(r"^/(var/(run|lib/docker)|root/\.(ssh|docker|aws)|etc/(ssh|ssl/private))(/|$)",path)):
        return "manual"
    name=path.split("/")[-1]
    if path in ("/etc/linkding/data", "/usr/share/kibana/data", "/var/jenkins_home",
                "/usr/src/app/config", "/usr/app/data", "/usr/app/.data", "/usr/src/app/upload",
                "/usr/src/app/public/uploads", "/usr/share/logstash/data", "/var/mail-state",
                "/moviepilot/.cache/ms-playwright", "/romm/resources", "/qdrant/snapshots"):
        return "directory"
    if name in (".env",".htpasswd","Caddyfile","Dockerfile") or re.search(
            r"\.(ini|conf|cnf|cfg|toml|yml|yaml|json|xml|properties|env|txt|db|sqlite3?|pem|key|crt|sh|py|js|jar|log|csv|php|ts|html|htpasswd)$",name,re.I):
        return "file"
    if re.search(r"(?:^|[-_.])(secret|password|passwd|token|credentials|file)$",name,re.I):
        return "manual"
    if name in ("entrypoint","docker-entrypoint","passwd","shadow","hosts","hostname","resolv.conf") or name.endswith("-entrypoint"):
        return "manual"
    if re.fullmatch(r"/var/(?:log|cache|opt)/[A-Za-z0-9][\w-]{0,63}", path):
        return "directory"
    if re.fullmatch(r"/(?:var/www/html|usr/src/[\w-]+)/(?:[\w-]+/){0,3}(?:storage|uploads?|data|search-indexes|export|consume|media|cache|logs?|assets/images|logos)", path):
        return "directory"
    if private_target(path):
        return "directory"
    if path in EXTRA_DIRS or path=="/usr/share/fonts" or (name.endswith(".d") and path.startswith("/app/")):
        return "directory"
    if (path in {"/root","/usr","/opt","/var","/app","/etc","/home","/srv","/tmp","/mnt","/var/lib","/usr/local"}
            or path.startswith(("/usr/","/etc/"))):
        return "manual"
    if AUTO_DIR.fullmatch(name) or name.lower() in EXTRA_SUFFIX or name.lower() in RESOURCES:
        return "directory"
    if re.fullmatch(r"\.?[\w-]{1,96}",name) and (path.count("/")==1 or
            path.startswith(("/var/lib/","/app/","/data/","/opt/","/srv/","/home/","/root/.","/bitnami/","/workspace/"))):
        return "directory"
    return "manual"


def auto_directory(target):
    return target.rstrip("/").split("/")[-1].lstrip(".") if mount_kind(target)=="directory" else ""


def inputs(key,fields,cfg=None):
    required,manual,planned=False,False,False
    for field in fields:
        required |= bool(set(field.get("required_env") or ()) - set(field.get("generated_env") or ()))
        for mount in field.get("mounts") or []:
            if isinstance(mount,dict) and directory(cfg or DEFAULTS,key,mount.get("target"),"0",mount.get("read_only",False)):
                planned=True
            else:
                manual=True
    return required,manual,planned


def settings(values):
    from pathlib import PurePosixPath
    from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
    cfg={k:str(values.get(k,v)).strip() for k,v in DEFAULTS.items()}
    for k in ROOT_KEYS:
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


# Only known application/target pairs. Docker populates a new project volume
# from the image on first use, unlike an empty host bind masking its defaults.
COPY_DIRS = {
    "dify":"/etc/nginx", "nginx-proxy-manager":"/etc/letsencrypt",
    "silo":"/tmp/.minio/certs", "sqlbot":"/opt/sqlbot/data/file",
    "stirling-pdf":"/usr/share/tessdata", "zfile":"/data/file",
}


def copy_directory(key,target):
    source,_,slug=key.partition("-")
    return (source in {"casaos","1panel","curated","fnos"} and isinstance(target,str)
            and COPY_DIRS.get(slug.lower().replace("_","-"))==target.rstrip("/"))


def directory(cfg,key,target,prefix,readonly=False,*,ordinary=True):
    if ordinary and not readonly and copy_directory(key,target):
        return "@volume"
    if readonly and target in CLOCK_FILES:
        return target
    name=auto_directory(target)
    if not name or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*",key):
        return ""
    # Application-internal output directories must not inherit a shared media library.
    if private_target(target.rstrip("/")) or target.rstrip("/").startswith(("/usr/src/","/var/www/","/var/cache/","/var/log/","/var/opt/")):
        return "" if readonly else cfg["root"]+"/"+key+"/"+re.sub(r"[^a-zA-Z0-9_-]","-",prefix)+"-"+name
    role=RESOURCES.get(name.lower())
    if role and cfg.get(role):
        return cfg[role]+("/"+name.lower() if name.lower() in ("huggingface","modelscope") else "")
    group={"media":"media","books":"media","movies":"media","music":"media","tv":"media",
           "videos":"media","photos":"media","downloads":"downloads","backup":"backup",
           "backups":"backup","shared":"shared"}.get(name.lower())
    if group and cfg.get(group):
        return cfg[group]+("/"+name.lower() if group=="media" and name.lower()!="media" else "")
    if readonly or name.lower()=="fonts":
        return ""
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
    elif row["architecture"]=="stale_mismatch":
        level="历史不兼容待复核"
    elif row["status"] in ("advanced","native"):
        level="高级安装"
    elif (row["status"]!="ok" or row["environment"]=="unknown" or required or manual or cautions
          or (row["environment"]=="warn" and not port) or ("挂载" in detail and not planned)):
        level="需填写参数"
    elif row["architecture"]!="verified":
        level="规划通过待验架构"
    elif not planned and not port:
        level="可直接部署"
    else:
        level="可自动安装"
    if row["architecture"] in ("pending","stale") and level!="可直接部署":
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
            if isinstance(vol,dict) and vol.get("type")=="bind":
                source=vol.get("source","")
                target=vol.get("target","")
                ro=vol.get("read_only",False)
            elif isinstance(vol,str) and vol.count(":") in (1,2):
                source,target,*flags=vol.split(":")
                if flags and flags[0] not in ("ro","rw"):
                    continue
                ro=flags==["ro"]
            else:
                continue
            if isinstance(source,str) and re.fullmatch(r"\$\{(?:MEDIA|MUSIC|MOVIES|TV|PHOTOS|MODELS|FONTS|DOWNLOADS|STORAGE|WORK|APP)_(?:DIR|PATH)\}",source):
                folder=directory(cfg,slug,target,str(name)+"_"+str(i),ro,ordinary=False)
                if folder:
                    if isinstance(vol,dict):
                        vol["source"]=folder
                    else:
                        volumes[i]=folder+vol[len(source):]
                    notes.append(f"{name} · 已规划 {target} → {folder}")
                continue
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


def adapt(doc, known, arch, cpu=False, allow_mirror=False):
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
        # Same publisher and tag only. Never cross publishers or unpin a digest.
        mirror=store_arch.alternative(ref)
        if (allow_mirror and arch=="arm64" and ref.startswith("docker.io/linuxserver/")
                and ref.endswith(":latest") and mirror and mirror.startswith("lscr.io/linuxserver/")
                and ref in known and arch not in known[ref] and arch in known.get(mirror,set())):
            svc["image"]=mirror
            notes.append(f"{name} · {ref} 不支持 ARM64，已选同发布方 {mirror}，请确认来源")
            ref=mirror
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
