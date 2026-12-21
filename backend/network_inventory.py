"""Docker network and published port summaries."""
from collections import defaultdict
from ipaddress import ip_address

import docker


def identity(c):
    name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
    project = (c.get("Labels") or {}).get("com.docker.compose.project") or name
    state = c.get("State")
    return dict(name=name, project=project, state={
        "running":"运行中", "paused":"已暂停", "exited":"已停止", "created":"已创建",
        "dead":"已失效", "restarting":"重启中"}.get(state, state or "未知"))


def networks(api, containers=None):
    members = defaultdict(list)
    for c in api.containers(all=True) if containers is None else containers:
        for name, endpoint in ((c.get("NetworkSettings") or {}).get("Networks") or {}).items():
            endpoint = endpoint or {}
            addresses = [endpoint.get(k) for k in ("IPAddress", "GlobalIPv6Address")]
            members[endpoint.get("NetworkID") or name].append(
                dict(**identity(c), id=c["Id"], addresses=list(filter(None, addresses))))
    rows = []
    for net in api.networks():
        name = net["Name"]
        config = (net.get("IPAM") or {}).get("Config") or []
        links = members[name] + members.get(net.get("Id"), [])
        rows.append(dict(name=name, id=net.get("Id",""), managed=editable(net), driver=net["Driver"], internal=bool(net.get("Internal")),
                         subnets=[(v["Subnet"], v.get("Gateway")) for v in config if v.get("Subnet")],
                         links=sorted(links,key=lambda m:m["name"])))
    return sorted(rows,key=lambda v:(-len(v["links"]),v["name"]))


def overlaps(a,b):
    if not a or not b:
        return True
    left, right = ip_address(a), ip_address(b)
    return left.version == right.version and (left == right or left.is_unspecified or right.is_unspecified)


def ports(api, listeners=None):
    owners = {}
    rows, groups = [], defaultdict(list)
    incomplete = False
    for c in api.containers(all=True):
        who = identity(c)
        owners[c["Id"]] = who
        mode = (c.get("HostConfig") or {}).get("NetworkMode","")
        if mode == "host" or mode.startswith("container:"):
            rows.append(dict(**who,kind="shared",mode=mode.split(":")[0],peers=set()))
            continue
        live = c.get("State") in ("running","paused")
        bindings = set()
        if live:
            for p in c.get("Ports") or []:
                if p.get("PublicPort"):
                    bindings.add((p.get("IP") or "",int(p["PublicPort"]),p["PrivatePort"],p["Type"]))
        else:
            try:
                config = api.inspect_container(c["Id"]).get("HostConfig") or {}
            except (docker.errors.DockerException, OSError):
                incomplete = True
                continue
            for target, values in (config.get("PortBindings") or {}).items():
                port, _, proto = target.partition("/")
                for item in values or []:
                    bindings.add((item.get("HostIp") or "",int(item.get("HostPort") or 0),int(port),proto or "tcp"))
        for address, public, private, proto in sorted(bindings):
            row = dict(**who,kind="live" if live else "saved",address=address,
                       public=public,private=private,proto=proto,peers=set())
            rows.append(row)
            if not public:
                continue
            group = groups[public,proto]
            for other in group:
                if overlaps(address,other["address"]):
                    row["peers"].add(other["name"])
                    other["peers"].add(row["name"])
            group.append(row)
    for listener in listeners or []:
        who = owners.get(listener["cid"])
        matches = [r for r in groups[listener["public"],listener["proto"]] if overlaps(listener["address"],r["address"])]
        process = listener["process"] or "进程不可见"
        if listener["pid"]:
            process += " · PID " + listener["pid"]
        live = [r for r in matches if r["kind"]=="live"]
        if live and listener["process"]=="docker-proxy":
            for row in live:
                row["process"] = process
                row["proxy"] = True
            continue
        label = who["name"] if who else process
        peers = set()
        for row in matches:
            if row["kind"]=="saved" or (row["kind"]=="live" and listener["process"]):
                peers.add(row["name"])
                row["peers"].add(label)
        rows.append(dict(**{**listener,"process":process},kind="host",name=label,
                         project=who["project"] if who else "", state="监听中", peers=peers))
    return sorted(rows,key=lambda r:(not r["peers"],r.get("public",65536),r["name"])), incomplete


def editable(net):
    return (net.get("Name") not in ("bridge","host","none","docker_gwbridge","ingress")
            and net.get("Scope","local")=="local" and not net.get("Ingress")
            and net.get("Driver") in ("bridge","macvlan","ipvlan")
            and "com.docker.compose.project" not in (net.get("Labels") or {}))


def candidates(containers):
    import socket
    return [dict(id=c["Id"],name=identity(c)["name"]) for c in containers
            if c.get("State")=="running" and not c["Id"].startswith(socket.gethostname())
            and (c.get("HostConfig") or {}).get("NetworkMode","").split(":")[0] not in ("host","none","container")]


def create(api, form):
    import re
    from ipaddress import ip_network
    name = form.get("name","").strip()
    driver = form.get("driver","bridge")
    subnet = form.get("subnet","").strip()
    gateway = form.get("gateway","").strip()
    parent = form.get("parent","").strip()
    if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", name) or name in ("host","bridge","none","ingress","docker_gwbridge"):
        raise ValueError("网络名称无效或为保留名称")
    if driver not in ("bridge","macvlan","ipvlan"):
        raise ValueError("不支持该驱动")
    options = {}
    if driver != "bridge":
        if not subnet or not re.fullmatch("[a-zA-Z0-9_-]{1,15}",parent) or parent=="lo":
            raise ValueError("请指定已有物理网卡和 IPv4 子网")
        options["parent"] = parent
    nets = api.networks()
    if any(n["Name"]==name for n in nets):
        raise ValueError("网络已存在")
    ipam = None
    if subnet or gateway:
        try:
            block = ip_network(subnet)
            gw = ip_address(gateway) if gateway else None
        except ValueError:
            raise ValueError("请输入有效的 IPv4 网络地址及前缀长度") from None
        if block.version!=4 or block.prefixlen>30 or (gw and (gw not in block or gw in (block.network_address,block.broadcast_address))):
            raise ValueError("请检查子网大小与网关范围")
        for net in nets:
            for pool in (net.get("IPAM") or {}).get("Config") or []:
                if pool.get("Subnet") and block.overlaps(ip_network(pool["Subnet"],strict=False)):
                    raise ValueError("子网与已有网络重叠 · "+net["Name"])
        ipam = docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=str(block), gateway=gateway or None)])
    api.create_network(name,driver=driver,options=options,ipam=ipam,internal=form.get("internal")=="1",
                       check_duplicate=True,labels={"docker-manger.network":"manual"})
    return "网络已创建 · "+name


def change(api, action, form):
    import re
    if action=="create":
        return create(api,form)
    nid = form.get("network","")
    if not re.fullmatch("[0-9a-f]{64}",nid) or action not in ("connect","disconnect","delete"):
        raise ValueError("操作或网络 ID 无效")
    net = api.inspect_network(nid)
    if net["Id"]!=nid or net["Name"]!=form.get("name") or not editable(net):
        raise ValueError("网络已变化，或由系统、Compose 管理")
    containers = api.containers(all=True)
    def member(c):
        return any(k==net["Name"] or (v or {}).get("NetworkID")==nid for k,v in
                   ((c.get("NetworkSettings") or {}).get("Networks") or {}).items())
    if action=="delete":
        if net.get("Containers") or any(member(c) for c in containers):
            raise ValueError("仍有关联容器，包括已停止的容器，无法删除")
        api.remove_network(nid)
        return "已删除空网络 · "+net["Name"]
    cid = form.get("container","")
    if cid not in {c["id"] for c in candidates(containers)}:
        raise ValueError("容器已变化、未运行或使用受保护的网络模式")
    c = next(c for c in containers if c["Id"]==cid)
    if action=="connect":
        if member(c):
            raise ValueError("容器已连接此网络")
        api.connect_container_to_network(cid,nid)
        return "容器已连接 · "+net["Name"]
    attached = (c.get("NetworkSettings") or {}).get("Networks") or {}
    if not member(c) or len(attached)<2 or cid not in (net.get("Containers") or {}):
        raise ValueError("连接已变化或仅剩一个网络，拒绝断开")
    api.disconnect_container_from_network(cid,nid,force=False)
    return "容器已断开 · "+net["Name"]
