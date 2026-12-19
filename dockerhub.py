"""Docker Hub metadata lookup. Authentication never follows redirects."""
import os
import re
import threading
import time
from urllib.parse import urlsplit
from email.utils import parsedate_to_datetime

import docker.auth
import requests
import net_accel

HOSTS = {"docker.io","registry-1.docker.io","index.docker.io","hub.docker.com"}
lock = threading.RLock()
cache = {}
token = ""
expires = cooldown = 0
last_request = 0


def clear():
    global token, expires, cooldown
    with lock:
        token = ""
        expires = cooldown = 0
        cache.clear()


def repository(ref):
    if "@" in ref or ref.startswith("sha256:"):
        return None
    parts = ref.split("/")
    if len(parts)>1 and parts[0] in HOSTS:
        parts.pop(0)
    elif len(parts)>1 and ("." in parts[0] or ":" in parts[0] or parts[0]=="localhost"):
        return None
    if len(parts)==1:
        parts.insert(0,"library")
    if len(parts)!=2:
        return None
    name,_,tag = parts[1].partition(":")
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*",v) for v in (parts[0],name)):
        return None
    if tag and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}",tag):
        return None
    return parts[0],name,tag or "latest"


def validate(response):
    global cooldown
    if response.status_code==429:
        raw=response.headers.get("Retry-After","")
        try:
            wait=int(raw) if raw.isdigit() else int(parsedate_to_datetime(raw).timestamp()-time.time())
        except (ValueError,TypeError,OverflowError):
            wait=900
        cooldown=time.time()+max(60,wait)
    if not 200<=response.status_code<300:
        raise RuntimeError(f"Docker Hub HTTP {response.status_code}")
    return response.json()


def bearer():
    global token,expires
    if time.time()<expires:
        return token
    path=os.getenv("DOCKER_CONFIG")
    cfg=docker.auth.load_config(config_path=os.path.join(path,"config.json") if path else None)
    auth=cfg.resolve_authconfig("docker.io") or {}
    if not auth.get("username") or not auth.get("password"):
        return ""
    payload=validate(requests.post("https://hub.docker.com/v2/auth/token",
        json={"identifier":auth["username"],"secret":auth["password"]},
        proxies=net_accel.proxy_map() or None,timeout=10,allow_redirects=False))
    token=payload.get("access_token","")
    if not token:
        raise RuntimeError("Docker Hub HTTP 401")
    expires=time.time()+240
    return token


def read(url,ttl=600):
    global last_request,expires
    if urlsplit(url).netloc!="hub.docker.com" or not url.startswith("https://hub.docker.com/v2/namespaces/"):
        raise ValueError("无效仓库地址")
    with lock:
        now=time.time()
        if ttl and url in cache and now<cache[url][0]:
            return cache[url][1]
        if now<cooldown:
            raise RuntimeError("Docker Hub HTTP 429")
        if net_accel.relay_config(scope="inspect"):
            try:
                data = net_accel.relay_fetch_json(url, timeout=15, scope="inspect")
                if isinstance(data, dict):
                    if len(cache)>=128:
                        cache.pop(next(iter(cache)))
                    cache[url]=(time.time()+(ttl or 600),data)
                    return data
            except RuntimeError:
                raise
            except Exception:
                pass
        time.sleep(max(0,last_request+.35-time.monotonic()))
        auth=bearer()
        headers={"Authorization":"Bearer "+auth} if auth else {}
        last_request=time.monotonic()
        response=requests.get(url,headers=headers,proxies=net_accel.proxy_map() or None,timeout=10,allow_redirects=False)
        if response.status_code==401:
            expires=0
        data=validate(response)
        if len(cache)>=128:
            cache.pop(next(iter(cache)))
        cache[url]=(time.time()+(ttl or 600),data)
        return data


def matches_platform(attrs, remote):
    arch = attrs.get("Architecture")
    default = "v8" if arch == "arm64" else ""
    return bool(arch and attrs.get("Os") and remote.get("os")==attrs["Os"]
                and remote.get("architecture")==arch
                and (remote.get("variant") or default)==(attrs.get("Variant") or default))


def platform_digest(ref,attrs,fresh=False):
    repo=repository(ref)
    if not repo or not (attrs.get("Descriptor") or {}).get("digest"):
        return None
    if net_accel.relay_config(scope="inspect"):
        try:
            rel = net_accel.relay_inspect(ref, platform=attrs, need_tags=False)
            if isinstance(rel, dict):
                d = str(rel.get("manifest_digest") or "").strip()
                if re.fullmatch("sha256:[0-9a-f]{64}", d):
                    return d
        except Exception:
            pass
    tag=read("https://hub.docker.com/v2/namespaces/{}/repositories/{}/tags/{}".format(*repo),ttl=0 if fresh else 600)
    candidates={v["digest"] for v in tag.get("images",[]) if v.get("digest") and matches_platform(attrs,v)}
    if len(candidates)!=1:
        return None
    digest=candidates.pop()
    return digest if re.fullmatch("sha256:[0-9a-f]{64}",digest) else None


def compare(ref,image,cli,fresh=False):
    attrs=image.attrs
    digest=platform_digest(ref,attrs,fresh)
    if not digest:
        return None
    descriptor=attrs["Descriptor"]
    arch=attrs["Architecture"]
    variant=attrs.get("Variant") or ("v8" if arch=="arm64" else "")
    local=descriptor["digest"]
    if "index" in descriptor.get("mediaType","") or "manifest.list" in descriptor.get("mediaType",""):
        platform="/".join(filter(None,[attrs["Os"],arch,variant]))
        try:
            local=cli(["image","inspect","--platform",platform,"--format","{{.Descriptor.digest}}",image.id],timeout=10).strip()
        except RuntimeError:
            return None
    if not re.fullmatch("sha256:[0-9a-f]{64}",local):
        return None
    return ("已是当前版本" if local==digest else "有更新"),digest

