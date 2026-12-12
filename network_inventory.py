"""Read-only Docker network and published port summaries."""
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


def networks(api):
    members = defaultdict(list)
    for c in api.containers(all=True):
        for name, endpoint in ((c.get("NetworkSettings") or {}).get("Networks") or {}).items():
            endpoint = endpoint or {}
            addresses = [endpoint.get(k) for k in ("IPAddress", "GlobalIPv6Address")]
            members[endpoint.get("NetworkID") or name].append(
                dict(**identity(c), addresses=list(filter(None, addresses))))
    rows = []
    for net in api.networks():
        name = net["Name"]
        config = (net.get("IPAM") or {}).get("Config") or []
        links = members[name] + members.get(net.get("Id"), [])
        rows.append(dict(name=name, driver=net["Driver"], internal=bool(net.get("Internal")),
                         subnets=[(v["Subnet"], v.get("Gateway")) for v in config if v.get("Subnet")],
                         links=sorted(links,key=lambda m:m["name"])))
    return sorted(rows,key=lambda v:(-len(v["links"]),v["name"]))


def overlaps(a,b):
    if not a or not b:
        return True
    left, right = ip_address(a), ip_address(b)
    return left.version == right.version and (left == right or left.is_unspecified or right.is_unspecified)


def ports(api):
    rows, groups = [], defaultdict(list)
    incomplete = False
    for c in api.containers(all=True):
        who = identity(c)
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
    return sorted(rows,key=lambda r:(not r["peers"],r.get("public",65536),r["name"])), incomplete
