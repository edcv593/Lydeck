"""Pick host ports inside the deployment lock; Docker has the final bind decision."""
import json
import os
import socket
import secrets


def reserved(client,conn):
    used={p for p, in conn.execute("SELECT port FROM managed")}
    for c in client.containers.list(all=True):
        for ports in (c.attrs["HostConfig"].get("PortBindings"),c.attrs["NetworkSettings"].get("Ports")):
            for values in (ports or {}).values():
                for v in values or []:
                    if v.get("HostPort","").isdigit():
                        used.add(int(v["HostPort"]))
    used.update(r["public"] for r in listeners() or [])
    return used


def assign(fields,count,used):
    automatic=fields.get("auto_ports")=="1"
    result=fields.copy()
    for i in range(max(1,count)):
        key="port" if not i else "port_"+str(i)
        raw=fields.get(key,"")
        if automatic:
            available=sorted(set(range(20000,32768))-used)
            if not available:
                raise ValueError("自动分配范围内没有可用端口")
            raw=str(secrets.choice(available))
        if not raw.isascii() or not raw.isdigit() or not 1<=int(raw)<=65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        if int(raw) in used:
            raise ValueError(f"端口 {raw} 已被使用，请更换端口或启用自动分配")
        result[key]=raw
        used.add(int(raw))
    return result

def listeners():
    path = os.getenv("DM_LISTENER_SOCKET")
    if not path:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(6)
            client.connect(path)
            with client.makefile("rb") as stream:
                rows = json.loads(stream.read(4194304))["listeners"]
        if not isinstance(rows,list) or any(r["proto"] not in ("tcp","udp") or
                not 1 <= r["public"] <= 65535 for r in rows):
            raise ValueError()
        return rows
    except (ValueError,KeyError,TypeError,OSError) as exc:
        raise RuntimeError("宿主机监听采集不可用，请检查 dm-listeners.socket 后重试") from exc
