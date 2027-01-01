"""Passive socket checks. Host results describe ports, not process ownership."""
import json
import re

import business_probe
import update_policy

# Interpret only requested ports. Never connect to host services or export socket tables.
SCRIPT = business_probe.METER + """
import json,sys,signal
signal.alarm(6)
wanted=set(json.loads(sys.argv[1]))
active=set()
for proto,state in [('tcp','0A'),('udp','07')]:
    for suffix in ('','6'):
        try:
            with open('/proc/net/'+proto+suffix) as stream:
                next(stream)
                for line in stream:
                    fields=line.split()
                    if fields[3]==state:
                        key=proto+'/'+str(int(fields[1].split(':')[1],16))
                        if key in wanted:
                            active.add(key)
        except FileNotFoundError:
            if not suffix:
                raise
print(json.dumps(sorted(active)))
"""


def declared(c):
    ports=c.attrs.get("NetworkSettings",{}).get("Ports") or {}
    keys=[k for k,v in ports.items() if v] or list(ports)
    return sorted({proto+"/"+num for key in keys if re.fullmatch(r"\d{1,5}/(tcp|udp)",key)
                   for num,proto in [key.split("/")] if 0<int(num)<=65535},
                  key=lambda k:(k[:3],int(k[4:])))[:16]


def plan(c):
    cfg=c.attrs.get("Config",{})
    image=update_policy._repository(cfg.get("Image")).split("/")[-1]
    args=[str(c.attrs.get("Path",""))]+list(c.attrs.get("Args") or [])
    ids={a.rsplit("/",1)[-1].lower() for a in args}
    service=(c.labels.get("com.docker.compose.service") or "").lower()
    ids.add(service)
    ports=declared(c)
    if image=="frps" or ("frp" in image and "frps" in ids):
        name,base="FRPS",7000
    elif "rustdesk" in image or image in ("hbbs","hbbr"):
        role=next((r for r in ("hbbs","hbbr") if r in ids or r==image or
                   re.search(r"(^|[-_])"+r+r"($|[-_])",c.name.lower())),None)
        if not role:
            return None
        name,base=("HBBS",21116) if role=="hbbs" else ("HBBR",21117)
    else:
        # Preserve application-level HTTP checks for known templates.
        if image in ("ntfy","bark-server","komari","vaultwarden","stirling-pdf","nginx","lydeck-cloud-relay"):
            return None
        if len(ports)<2 and not any(p.startswith("udp/") for p in ports):
            return None
        return ("多端口" if len(ports)>1 else "UDP",ports,[])
    flags=("--bind-port","--bind_port","--bindPort") if name=="FRPS" else ("-p","--port")
    for i,arg in enumerate(args):
        key,_,val=arg.partition("=")
        if key in flags:
            val=val or (args[i+1] if i+1<len(args) else "")
            if val.isdigit() and 1<=int(val)<=65535:
                base=int(val)
    core=["tcp/"+str(base)]
    extra=[]
    if name=="HBBS":
        core.append("udp/"+str(base))
        extra=["tcp/"+str(base-1),"tcp/"+str(base+2)]
    elif name=="HBBR":
        extra=["tcp/"+str(base+2)]
    return name,core,[p for p in extra if 0<int(p[4:])<=65535]


def read(ctx,mode,ports):
    if not ctx or not ports:
        return None
    engine,image,_=ctx[:3]
    worker=None
    try:
        worker=engine.containers.create(image,entrypoint=["/usr/local/bin/python","-I","-S","-B","-c"],
            command=[SCRIPT,json.dumps(sorted(ports))],network_mode=mode,user="65534:65534",
            read_only=True,cap_drop=["ALL"],security_opt=["no-new-privileges:true"],
            pids_limit=8,mem_limit="32m",nano_cpus=200000000,labels={business_probe.LABEL:"1"})
        worker.start()
        if worker.wait(timeout=10)["StatusCode"]!=0:
            return None
        # Docker may apply tail before filtering stderr (the final usage line).
        output = worker.logs(stdout=True,stderr=False,tail=8)
        return set(json.loads(output)) & ports
    except Exception:
        return None
    finally:
        if worker is not None:
            business_probe.finish(ctx,worker)


def inspect_ports(ctx,containers,manual):
    groups={}
    for c in containers:
        state=c.attrs.get("State") or {}
        if c.status!="running" or state.get("OOMKilled") or state.get("Restarting") or state.get("Health") or c.name in manual or state.get("Paused"):
            continue
        item=plan(c)
        mode=c.attrs.get("HostConfig",{}).get("NetworkMode","")
        if not item or mode=="none" or mode.startswith("container:"):
            continue
        if mode!="host":
            if not re.fullmatch("[a-f0-9]{64}",c.id):
                continue
            mode="container:"+c.id
        groups.setdefault(mode,[]).append((c,item))
    results={}
    for mode,items in groups.items():
        ports={p for _,(_,core,extra) in items for p in core+extra}
        active=read(ctx,mode,ports)
        for c,(name,core,extra) in items:
            if active is None:
                results[c.id]=dict(ok=None,can=False,method="仅进程",note="无法读取监听状态")
                continue
            missing=[p for p in core if p not in active]
            details=["主端口 "+"、".join(core)]
            if missing:
                details.append("未监听 "+"、".join(missing))
            if extra:
                details.append("辅助 "+"、".join(p+(" ✓" if p in active else " —") for p in extra))
            results[c.id]=dict(ok=not missing,can=False,method=name+" 监听",level="监听",
                route="主机共享" if mode=="host" else "隔离助手",note=" · ".join(details))
    return results
