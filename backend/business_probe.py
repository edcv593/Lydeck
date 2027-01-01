"""Bounded, container-scoped business checks. No host port or URL inputs."""
import hashlib
import ipaddress
import json
import re
import socket
import time

import update_recovery as recovery

LABEL = "io.lydeck.health-helper"
# One ephemeral process per target. Never follow redirects or return response bodies.
METER = """
import atexit,resource,sys
@atexit.register
def usage():
    r=resource.getrusage(resource.RUSAGE_SELF)
    print("usage",round((r.ru_utime+r.ru_stime)*1000000),r.ru_maxrss,file=sys.stderr)
"""

PROGRAM = METER + """
import json,socket,sys,signal
errors=(OSError,)
signal.alarm(12)
hosts,rules=json.loads(sys.argv[1])
for index,(kind,port,path) in enumerate(rules):
    for host in hosts:
        try:
            if kind=="tcp":
                socket.create_connection((host,port),timeout=2).close()
                sys.exit(index)
            import http.client
            errors=(OSError,http.client.HTTPException)
            conn=http.client.HTTPConnection(host,port,timeout=2)
            conn.request("GET",path)
            status=conn.getresponse().status
            conn.close()
            if 200<=status<400:
                sys.exit(index)
            if 500<=status:
                sys.exit(41)
        except errors:
            pass
sys.exit(40)
"""


def context(engine):
    try:
        name = socket.gethostname()
        if not re.fullmatch("[0-9a-f]{12,64}",name):
            return None
        panel = engine.containers.get(name)
        image = panel.attrs["Image"]
        if panel.id.startswith(name) and re.fullmatch("sha256:[0-9a-f]{64}",image):
            return engine,image,set(panel.attrs["NetworkSettings"]["Networks"]),[]
    except Exception:
        pass
    return None


def addresses(c):
    hosts=[]
    for network in c.attrs["NetworkSettings"].get("Networks",{}).values():
        try:
            addr=ipaddress.IPv4Address(network.get("IPAddress"))
        except ValueError:
            continue
        if any(addr in ipaddress.ip_network(n) for n in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")):
            hosts.append(str(addr))
    return hosts


def cleanup(worker):
    # Retry only our own helper, never remove other containers by label.
    for delay in (0, .15, .5):
        if delay:
            time.sleep(delay)
        try:
            worker.remove(force=True, v=True)
            return
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return
    import logging
    logging.getLogger(__name__).warning("探测助手清理失败 %s", worker.id[:12])


def finish(ctx, worker):
    sample = None
    try:
        if len(ctx) > 3:
            marker, cpu, rss = worker.logs(stdout=False, stderr=True, tail=8).splitlines()[-1].split()
            if marker == b"usage" and cpu.isdigit() and rss.isdigit():
                sample = (int(cpu), int(rss))
    except Exception:
        pass  # Some Docker log drivers do not support reading.
    finally:
        if len(ctx) > 3:
            ctx[3].append(sample)
        cleanup(worker)


def helper(ctx,c,rules):
    if not ctx or not addresses(c) or not re.fullmatch("[a-f0-9]{64}",c.id):
        return None
    mode=c.attrs["HostConfig"].get("NetworkMode","")
    if not mode or mode in ("host","none") or mode.startswith("container:"):
        return None
    engine,image,_=ctx[:3]
    worker=None
    try:
        worker=engine.containers.create(image,entrypoint=["/usr/local/bin/python","-I","-S","-B","-c"],
            command=[PROGRAM,json.dumps([addresses(c)[:2]+["127.0.0.1"],rules])],
            network_mode="container:"+c.id, user="65534:65534",read_only=True,
            cap_drop=["ALL"],security_opt=["no-new-privileges:true"],pids_limit=12,
            mem_limit="64m",nano_cpus=250000000,labels={LABEL:"1"})
        worker.start()
        code=worker.wait(timeout=16)["StatusCode"]
        if code==41:
            raise recovery.Failure("HTTP 服务端异常")
        if 0<=code<len(rules):
            return rules[code]
    except recovery.Failure:
        raise
    except Exception:
        return None
    finally:
        if worker is not None:
            finish(ctx,worker)
    return None


def candidates(c, template, manual):
    if manual:
        return [tuple(manual)]
    declared=c.attrs["NetworkSettings"].get("Ports") or {}
    ports=sorted(int(p.split("/")[0]) for p,v in declared.items() if v and p.endswith("/tcp"))
    if not ports:
        ports=sorted(int(p.split("/")[0]) for p in declared if p.endswith("/tcp"))
    if not template:
        return [("tcp",ports[0],"/")] if len(ports)==1 else []
    kind,port,path=template
    if len(ports)==1 and port not in ports:
        port=ports[0]
    return [(kind,port,path),("tcp",port,"/")]


def check(c,result,prev,template,manual,ctx):
    rules=candidates(c,template,manual)
    if not rules:
        result["note"]="未确定唯一业务端口"
        return result
    now=int(time.time())
    nets=c.attrs["NetworkSettings"].get("Networks",{})
    key=hashlib.sha256(json.dumps([c.id,addresses(c),sorted(nets),rules,bool(manual)]).encode()).hexdigest()
    history=prev if prev.get("probe_key")==key else {}
    result["probe_key"]=key
    if history.get("retry",0)>now:
        result.update(retry=history["retry"],note="暂不可达，稍后复查")
        return result
    verified=history.get("verified",False)
    route=history.get("route")
    indirect=bool(ctx and nets and not ctx[2].intersection(nets))
    paths=["隔离助手","直连"] if indirect or route=="隔离助手" else ["直连","隔离助手"]
    if route=="隔离助手" and history.get("route_until",0)<=now and not indirect:
        paths=["直连","隔离助手"]
    # A previously healthy HTTP endpoint must not become healthy solely on a TCP handshake.
    attempts=rules[:1] if verified else rules
    found=None
    note="网络不可达或服务未响应"
    for path in paths:
        if path=="直连" and indirect:
            continue
        if path=="隔离助手":
            try:
                found=helper(ctx,c,attempts)
            except recovery.Failure as exc:
                note=str(exc)
                break
        else:
            for rule in attempts:
                try:
                    recovery.probe(c,rule,timeout=5)
                    found=rule
                    break
                except recovery.Failure as exc:
                    if str(exc).startswith("HTTP 状态 5"):
                        note="HTTP 服务端异常"
                        break
        if found or note=="HTTP 服务端异常":
            break
    if found:
        degraded=found!=rules[0]
        result.update(method=found[0].upper()+" "+str(found[1]),rule=found,
                      route=path,route_until=(history["route_until"] if path==route and
                      history.get("route_until",0)>now else now+1800),verified=not degraded,
                      ok=result.get("ok") is not False,
                      note="HTTP 未验证，仅 TCP 可达" if degraded else "探测通过")
        if result.get("unhealthy"):
            result["note"]="Docker 不健康"
    elif history.get("rule") or manual:
        rule=history.get("rule") or rules[0]
        result.update(method=rule[0].upper()+" "+str(rule[1]),rule=rule,verified=verified,
                      ok=False,note=note)
    else:
        result.update(note=note+"，未启用告警",retry=now+600)
    return result
