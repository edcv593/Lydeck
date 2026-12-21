"""Preview and launch an independent container from a pinned local image."""
from contextlib import closing
from hashlib import sha256
from ipaddress import ip_address
import hmac
import json
import os
from pathlib import PurePosixPath
import re
import secrets
import time

import docker
from flask import jsonify, request, session

import ports


class Invalid(ValueError):
    pass


def path(value, host=False):
    value = value.strip()
    p = PurePosixPath(value)
    if (not p.is_absolute() or value.startswith("//") or ".." in p.parts or str(p)=="/"
            or any(ord(c)<32 for c in value)):
        raise Invalid("目录必须是有效的 Linux 绝对路径，不能使用根目录或 ..。")
    if host and (p.parts[1] in {"proc","sys","dev","run","etc","boot","root"} or
                 str(p) in {"/var","/var/lib"} or
                 str(p).startswith(("/var/run","/var/lib/docker","/var/lib/containerd")) or
                 p.name.endswith(".sock")):
        raise Invalid("请使用应用数据目录，不能直接挂载系统目录或套接字。")
    return str(p)


def available(client, ident):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}",ident):
        raise Invalid("镜像 ID 无效，请刷新列表。")
    meta = client.api.inspect_image(ident)
    if meta["Id"] != ident:
        raise Invalid("镜像已变更，请刷新列表。")
    networks = {n["Name"]: n["Id"] for n in client.api.networks()
                if n["Driver"]=="bridge" or n["Name"]=="none"}
    return meta, networks


def prepare(client, db, form, fixed=None):
    ident = form.get("image","")
    meta, networks = available(client,ident)
    config = meta.get("Config") or {}
    if not config.get("Cmd") and not config.get("Entrypoint"):
        raise Invalid("镜像没有默认启动命令，请在 Compose 中指定 command 或 entrypoint 后部署。")
    name = form.get("name","").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}",name):
        raise Invalid("容器名需为 2–128 位英文字母、数字、点、横线或下划线，以字母或数字开头。")
    if any("/"+name in c.get("Names",[]) for c in client.api.containers(all=True)):
        raise Invalid("容器名称已被使用，请更换。")
    network = form.get("network","")
    if network not in networks:
        raise Invalid("网络不可用，请重新打开创建窗口。")
    env = {}
    for line in form.get("env","").splitlines():
        if not line.strip():
            continue
        key,sep,value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*",key) or key in env or "\0" in value:
            raise Invalid("环境变量请每行填写一个 KEY=value，名称不能重复。")
        env[key] = value

    mounts = []
    for src,dest,mode in zip(form.getlist("source"),form.getlist("target"),form.getlist("mode"),strict=True):
        if not src and not dest:
            continue
        dest = path(dest)
        if mode not in ("ro","rw") or any(m["target"]==dest for m in mounts):
            raise Invalid("挂载模式无效或容器目录重复。")
        mounts.append(dict(source=path(src,True),target=dest,read_only=mode=="ro"))

    binding = str(ip_address(os.getenv("APP_BIND_IP") or "127.0.0.1"))
    with db() as conn:
        try:
            used = ports.reserved(client,conn)
        except RuntimeError as error:
            raise Invalid(str(error)) from error
    mappings = {}
    rows = list(zip(form.getlist("internal"),form.getlist("protocol"),form.getlist("external"),strict=True))
    if len(rows)>64 or len(mounts)>64 or len(env)>256:
        raise Invalid("请减少端口、目录或变量数量。")
    # Reserve manual selections before picking automatic ones.
    for raw,proto,host in sorted(rows,key=lambda row:not row[2]):
        if network=="none":
            raise Invalid("禁用网络时不能映射端口。")
        if not re.fullmatch(r"[0-9]{1,5}",raw) or not 1<=int(raw)<=65535 or proto not in ("tcp","udp"):
            raise Invalid("请填写有效容器端口和 TCP 或 UDP 协议。")
        key = f"{int(raw)}/{proto}"
        if key in mappings:
            raise Invalid("容器端口与协议重复。")
        if fixed is not None and not host:
            host = str(fixed.get(key,""))
            if not host:
                raise Invalid("端口配置已改变，请重新预览。")
        if len(host)>5:
            raise Invalid("宿主机端口必须在 1 到 65535 之间。")
        try:
            assigned = ports.assign({"auto_ports":"0" if host else "1","port":host},1,used)
        except ValueError as exc:
            raise Invalid(str(exc)) from exc
        mappings[key] = int(assigned["port"])
    return dict(image=ident,name=name,network=network,network_id=networks[network],
                bind=binding,ports=mappings,mounts=mounts,environment=env,
                volumes=sorted((meta.get("Config") or {}).get("Volumes") or {}))


def launch(client,plan):
    api = client.api
    bindings = {key:(plan["bind"],port) for key,port in plan["ports"].items()}
    config = api.create_host_config(network_mode=plan["network"],port_bindings=bindings,
        mounts=[docker.types.Mount(type="bind",**m) for m in plan["mounts"]])
    result = api.create_container(image=plan["image"],name=plan["name"],host_config=config,detach=True,use_config_proxy=False,
        ports=[tuple(k.split("/")) for k in bindings],environment=plan["environment"])
    cid = result["Id"]
    try:
        api.start(cid)
    except (docker.errors.DockerException,OSError) as exc:
        try:
            if api.inspect_container(cid)["State"]["Status"]=="created":
                api.remove_container(cid,v=True,force=False)
                raise Invalid("启动失败，已移除本次未启动的容器。请检查端口冲突、目录和权限后重新预览。") from exc
        except (docker.errors.DockerException,OSError,KeyError):
            pass
        raise Invalid("启动结果不确定，请到容器列表核对。已保留现场。") from exc
    return api.inspect_container(cid)["State"]["Status"]


def register(app, db, operations):
    # A short-lived keyed fingerprint, never the environment values themselves.
    previews = {}

    def fingerprint(plan):
        data = json.dumps([session["csrf"],plan],sort_keys=True).encode()
        return hmac.digest(app.secret_key,data,sha256)

    @app.post("/docker/images/create/<step>")
    def create_image_container(step):
        if step not in ("options","preview","apply"):
            return jsonify(message="未知操作。"),404
        if not operations.acquire(blocking=False):
            return jsonify(message="其他部署正在运行，稍后请重新预览。"),409
        try:
            with closing(docker.from_env(timeout=30)) as client:
                if step=="options":
                    meta, networks = available(client,request.form.get("image",""))
                    config = meta.get("Config") or {}
                    return jsonify(networks=sorted(networks),exposed=sorted(config.get("ExposedPorts") or {}),
                                   volumes=sorted(config.get("Volumes") or {}))
                for key in list(previews):
                    if previews[key][0]<time.monotonic():
                        del previews[key]
                if step=="preview":
                    plan = prepare(client,db,request.form)
                    token = secrets.token_urlsafe(24)
                    if len(previews)>=128:
                        previews.pop(next(iter(previews)))
                    previews[token] = (time.monotonic()+300,fingerprint(plan),plan["ports"])
                    return jsonify(token=token,plan={**plan,"environment":sorted(plan["environment"])})
                saved = previews.pop(request.form.get("token",""),None)
                if not saved:
                    return jsonify(message="预览已过期或已使用，请重新预览。"),409
                plan = prepare(client,db,request.form,saved[2])
                if not hmac.compare_digest(saved[1],fingerprint(plan)):
                    return jsonify(message="配置或网络已变化，请重新预览。"),409
                state = launch(client,plan)
                return jsonify(name=plan["name"],state=state),201
        except ValueError as exc:
            message = str(exc)
            return jsonify(message=message if isinstance(exc,Invalid) else "配置格式错误，请核对各行参数。"),400
        except docker.errors.NotFound:
            return jsonify(message="镜像、网络或容器不存在，请刷新后核对。"),409
        except (docker.errors.DockerException,OSError,KeyError):
            return jsonify(message="Docker 请求失败，请核对容器列表、目录和端口后重试。"),502
        finally:
            operations.release()


