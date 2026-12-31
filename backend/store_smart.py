"""Conservative local Compose adaptations."""
import re
import hmac
from collections import defaultdict

PASSWORDS = {"POSTGRES_PASSWORD","MYSQL_PASSWORD","MYSQL_ROOT_PASSWORD",
             "MARIADB_PASSWORD","MARIADB_ROOT_PASSWORD","REDIS_PASSWORD"}
KEYS = {"SECRET_KEY","JWT_SECRET","SESSION_SECRET","SECRET_ENCRYPTION_KEY"}


def dependencies(services):
    notes = []
    for name, svc in services.items():
        if not isinstance(svc,dict) or not isinstance(svc.get("environment"),dict):
            continue
        deps = svc.get("depends_on")
        if not isinstance(deps,(dict,list)) or svc.get("network_mode"):
            continue
        hosts = {"REDIS_HOST":{"redis"}, "POSTGRES_HOST":{"postgres"},
                 "MYSQL_HOST":{"mysql","mariadb"},"DB_HOST":{"mysql","postgres","mariadb"}}
        for key, allowed in hosts.items():
            if svc["environment"].get(key) != "$"+"{"+key+"}":
                continue
            options = []
            for dep in deps:
                other = services.get(dep) if isinstance(dep,str) else None
                if not isinstance(other,dict) or other.get("network_mode"):
                    continue
                networks = [s.get("networks") or ["default"] for s in (svc,other)]
                if not all(isinstance(net,(dict,list)) and all(isinstance(k,str) for k in net) for net in networks):
                    continue
                if set(networks[0]).isdisjoint(networks[1]):
                    continue
                img = str(other.get("image","")).split("@")[0].split("/")[-1].split(":")[0]
                if img in allowed:
                    options.append(dep)
            if len(options)==1:
                svc["environment"][key] = options[0]
                notes.append(f"{name} · {key} 使用依赖服务 {options[0]}")
    return notes


def mark_secrets(meta, services):
    links = defaultdict(list)
    blocked = set()
    local_passwords = set()
    for name, svc in services.items():
        env = svc.get("environment") or {}
        if isinstance(env,list):
            env = {s.partition("=")[0]:s.partition("=")[2] for s in env}
        part = meta["stack"][name] if meta.get("stack") else meta
        for key,val in env.items():
            match = re.fullmatch(r"\$\{(\w+)(?::?\?[^{}]*)?\}",str(val))
            if match and key in part.get("env",{}):
                links[match[1]].append((part,key))
                image = str(svc.get("image","")).split("@")[0].split("/")[-1].split(":")[0]
                if key in PASSWORDS and key.startswith(image.upper()+"_"):
                    local_passwords.add(match[1])
            else:
                blocked.update(re.findall(r"\$\{?(\w+)",str(val)))
        for k in ("command","entrypoint","healthcheck"):
            blocked.update(re.findall(r"\$\{?(\w+)",str(svc.get(k,""))))
    for token, entries in links.items():
        names = {k for _,k in entries}
        if token in blocked or not (token in local_passwords or (len(entries)==1 and token in KEYS and token in names)):
            continue
        if names - PASSWORDS - KEYS - {"DB_PASSWORD","DB_PASS","DATABASE_PASSWORD"}:
            continue
        for part,key in entries:
            part.setdefault("generated_env",{})[key] = token


def generate(meta, fields, secret, project):
    groups = defaultdict(list)
    for name,part in (meta.get("stack") or {"":meta}).items():
        for key,token in part.get("generated_env",{}).items():
            groups[token].append((name+"_" if name else "")+"env_"+key)
    for token,keys in groups.items():
        nonce = fields.get("install_nonce","")
        if not re.fullmatch("[a-f0-9]{32}",nonce):
            raise ValueError("请重新打开安装表单以生成随机凭据")
        values = {fields[k] for k in keys if fields.get(k,"").strip()}
        if len(values)>1:
            raise ValueError("关联的数据库密码填写不一致")
        seed = ("store-v1/"+project+"/"+nonce+"/"+token).encode()
        value = next(iter(values)) if values else hmac.digest(
            secret.encode() if isinstance(secret,str) else secret,seed,"sha256").hex()[:32]
        for key in keys:
            fields[key] = value


def portable(services):
    """Simplify only inert options and internal exposed ports, preserving security flags."""
    notes = []
    for name,svc in services.items():
        if not isinstance(svc,dict):
            continue
        for key in ("privileged","devices","cap_add","security_opt","device_cgroup_rules","gpus"):
            if key in svc and (svc[key] == [] or (key=="privileged" and svc[key] is False)):
                del svc[key]
                notes.append(f"{name} · 移除未启用的 {key}")
        if svc.get("network_mode")=="default" and not svc.get("networks"):
            del svc["network_mode"]
            notes.append(f"{name} · 使用默认网络")
        ports=svc.get("ports")
        if isinstance(ports,list):
            for i,v in enumerate(ports):
                if isinstance(v,str) and re.fullmatch(r"\$\{(?:HOST_PORT|APP_PORT|HTTP_PORT|HTTPS_PORT|PANEL_APP_PORT_\w+)\}:[1-9]\d{0,4}(/tcp)?",v):
                    target=v.split(":")[1]
                    ports[i]=target.split("/")[0]+":"+target
                    notes.append(f"{name} · 由安装表单分配端口")
    return notes


def inline_configs(doc):
    """Only portable, inline, read-only Compose configs; no host file access."""
    import copy
    configs=doc.get("configs")
    if not isinstance(configs,dict) or not configs or len(configs)>12:
        return None
    for k,v in configs.items():
        if (not isinstance(k,str) or not re.fullmatch(r"[\w.-]+",k)
                or not isinstance(v,dict) or set(v)!={"content"} or not isinstance(v["content"],str)
                or not v["content"].strip() or "$" in v["content"] or len(v["content"])>65536):
            return None
    clean=copy.deepcopy(doc)
    clean.pop("configs")
    refs={}
    for name,svc in clean["services"].items():
        if not isinstance(svc,dict):
            return None
        items=svc.pop("configs",[])
        if not isinstance(items,list):
            return None
        for ref in items:
            if (not isinstance(ref,dict) or set(ref)!={"source","target"}
                    or not isinstance(ref["source"],str) or ref["source"] not in configs
                    or not config_target(ref["target"])):
                return None
        if items:
            refs[name]=items
    return (clean,refs) if refs else None


def config_target(target):
    return (isinstance(target,str) and bool(re.fullmatch(
        r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:ini|cnf|conf|toml|ya?ml|json|properties|xml)",target))
        and not re.search(r"(?i)(?:secret|password|credential|token|private[-_]?key)",target)
        and not target.startswith(("/proc/","/sys/","/dev/","/run/","/root/","/etc/ssh/")))


def image_default(engine,image,target,owner=None):
    """Inspect a stopped, isolated local image without running its entrypoint."""
    import tarfile,io
    if not config_target(target):
        raise ValueError("仅允许读取常规配置文件")
    local=engine.images.get(image)
    container=engine.containers.create(local.id,entrypoint=["/bin/false"],network_mode="none",
                                       read_only=True,cap_drop=["ALL"])
    try:
        chunks,stat=container.get_archive(target)
        if stat.get("linkTarget") or not 0 < stat.get("size",0) <= 65536:
            raise ValueError("镜像配置不是可用的小型文件")
        raw=bytearray()
        for chunk in chunks:
            raw.extend(chunk)
            if len(raw)>131072:
                raise ValueError("镜像配置归档超限")
        with tarfile.open(fileobj=io.BytesIO(raw),mode="r:") as tar:
            entry=tar.next()
            if not entry or not entry.isfile() or entry.size!=stat["size"] or entry.name!=target.split("/")[-1]:
                raise ValueError("无法确认镜像配置文件")
            text=tar.extractfile(entry).read().decode("utf8")
            if not text.strip() or "\x00" in text:
                raise ValueError("配置内容无效")
            if owner is not None:
                if not (0<=entry.uid<65536 and 0<=entry.gid<65536):
                    raise ValueError("文件属主超出支持范围")
                owner.extend([entry.uid,entry.gid])
                return text
            return text.replace("$","$$")
    finally:
        container.remove(v=True)


def fill_configs(doc,engine,seeds=None):
    import docker,tarfile
    notes=[]
    for svc in doc["services"].values():
        for mount in list(svc.get("volumes") or []):
            if not isinstance(mount,dict) or not mount.pop("_image_default",False):
                continue
            target=mount["target"]
            writable=not mount.get("read_only")
            if len(notes)>=6 or (writable and seeds is None):
                raise ValueError("最多初始化六个配置文件，请使用安装预览")
            owner=[] if writable else None
            try:
                text=image_default(engine,svc["image"],target,owner)
            except (docker.errors.DockerException,ValueError,tarfile.TarError,OSError) as exc:
                raise ValueError(f"{target} 未找到可用的本地镜像默认配置，请手动指定已有文件") from exc
            key="lydeck_default_"+str(len(notes))
            if writable:
                import hashlib
                volumes=doc.setdefault("volumes",{})
                if key in volumes:
                    raise ValueError("配置卷名称冲突")
                version=hashlib.sha256(repr((text,owner)).encode()).hexdigest()
                volumes[key]={"external":True,"name":"lydeck-preview-"+version}
                seeds[key]=(text.encode(),owner)
                mount.clear()
                mount.update(type="volume",source=key,target=target,
                             volume={"subpath":"config","nocopy":True})
                notes.append(f"{target} 确认后初始化独立可写卷，请核对镜像文件属主 {owner[0]}:{owner[1]}")
                continue
            configs=doc.setdefault("configs",{})
            if key in configs:
                raise ValueError("配置名称冲突")
            configs[key]={"content":text}
            svc["volumes"].remove(mount)
            svc.setdefault("configs",[]).append({"source":key,"target":target})
            notes.append(f"{target} 使用本地镜像默认配置的只读副本")
    return notes


def initialize(engine,doc,seeds,project):
    """Seed fresh volumes only, without executing target code or exposing content in argv."""
    import io, tarfile, uuid
    import store_compose
    image=store_compose.helper_image(engine)
    created=[]
    try:
        for key,(data,(uid,gid)) in seeds.items():
            name="lydeck-config-"+uuid.uuid4().hex
            vol=engine.volumes.create(name=name,driver="local",labels={"lydeck.config.project":project})
            created.append(vol)
            container=engine.containers.create(image,entrypoint=["/bin/false"],network_mode="none",
                volumes={name:{"bind":"/seed","mode":"rw"}},cap_drop=["ALL"])
            try:
                buf=io.BytesIO()
                with tarfile.open(fileobj=buf,mode="w") as archive:
                    info=tarfile.TarInfo("config")
                    info.size,info.mode,info.uid,info.gid=len(data),0o600,uid,gid
                    archive.addfile(info,io.BytesIO(data))
                # Docker SDK put_archive defaults to root ownership. Request copyUIDGID explicitly.
                api=engine.api
                url=api._url("/containers/{0}/archive",container.id)
                response=api._put(url,params={"path":"/seed","copyUIDGID":"true","noOverwriteDirNonDir":"true"},
                                  data=buf.getvalue())
                api._raise_for_status(response)
                chunks,stat=container.get_archive("/seed/config")
                for chunk in chunks:
                    pass
                if stat["size"]!=len(data):
                    raise ValueError("配置文件未完整写入")
            finally:
                container.remove(v=True)
            doc["volumes"][key]["name"]=name
    except Exception:
        for vol in created:
            try:
                vol.remove()
            except Exception:
                pass
        raise
