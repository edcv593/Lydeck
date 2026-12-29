"""Persistent anonymous platform probes for public store images, never pulls layers."""
from collections import defaultdict
from contextlib import closing
from email.utils import parsedate_to_datetime
import re
import time
import docker

PUBLIC = {"docker.io","ghcr.io","quay.io","lscr.io","mcr.microsoft.com","docker.n8n.io",
          "public.ecr.aws","docker.cnb.cool","registry.cn-qingdao.aliyuncs.com","registry.cn-hangzhou.aliyuncs.com","hub.zentao.net"}
DDL = """
CREATE TABLE IF NOT EXISTS store_arch_queue(
 ref TEXT PRIMARY KEY,registry TEXT,checked INTEGER DEFAULT 0,due INTEGER DEFAULT 0,
 platforms TEXT DEFAULT '',result TEXT DEFAULT 'pending',failures INTEGER DEFAULT 0,seen INTEGER);
CREATE TABLE IF NOT EXISTS store_arch_links(
 source TEXT,path TEXT,ref TEXT,arch TEXT,PRIMARY KEY(source,path,ref));
CREATE TABLE IF NOT EXISTS store_arch_limits(
 registry TEXT PRIMARY KEY,resume INTEGER,strikes INTEGER);
"""


def reference(value):
    if not isinstance(value,str) or len(value)>255 or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*(?::[\w.-]{1,128})?(?:@sha256:[a-f0-9]{64})?",value,re.ASCII):
        return None
    first,sep,rest=value.partition("/")
    if sep and ("." in first or first=="localhost"):
        registry={"index.docker.io":"docker.io","registry-1.docker.io":"docker.io"}.get(first,first)
        if registry not in PUBLIC:
            return None
    else:
        registry,rest="docker.io",value
    if registry=="docker.io" and "/" not in rest:
        rest="library/"+rest
    return registry+"/"+rest+(":latest" if ":" not in rest else "")


def enqueue(conn,source,path,doc,host,now):
    conn.execute("DELETE FROM store_arch_links WHERE source=? AND path=?",(source,path))
    if not host or not doc:
        return
    if not isinstance(doc,dict) or not isinstance(doc.get("services"),dict):
        return
    for svc in doc["services"].values():
        ref=reference(svc.get("image")) if isinstance(svc,dict) else None
        if ref:
            schedule(conn,ref,now)
        conn.execute("INSERT OR IGNORE INTO store_arch_links VALUES(?,?,?,?)",
                     (source,path,ref or "?",host["arch"]))


def schedule(conn,ref,now):
    conn.execute("""INSERT INTO store_arch_queue(ref,registry,seen) VALUES(?,?,?)
                    ON CONFLICT(ref) DO UPDATE SET seen=excluded.seen""",(ref,ref.split("/")[0],now))


def retry_after(exc,now):
    raw=getattr(getattr(exc,"response",None),"headers",{}).get("Retry-After","")
    try:
        return int(raw) if raw.isdigit() else int(parsedate_to_datetime(raw).timestamp()-now)
    except (TypeError,ValueError,OverflowError,AttributeError):
        return 0


def candidate(ref):
    repo=ref.split("@")[0].rsplit(":",1)[0]
    return repo+":latest"


def probe(m,engine,job,now):
    ref,registry,failures,strikes=job
    platforms=set()
    pause=0
    try:
        info=engine.api.inspect_distribution(ref,auth_config={})
        for item in info.get("Platforms") or []:
            if item.get("os")=="linux" and re.fullmatch("[a-z0-9_]+",item.get("architecture") or ""):
                if item["architecture"]!="unknown":
                    platforms.add(item["architecture"])
        result="verified" if platforms else "unknown"
        due=now+(86400 if platforms else 21600)
        failures=0
    except Exception as exc:
        failures+=1
        code=getattr(exc,"status_code",0)
        msg=str(exc).lower()
        if code==429 or any(t in msg for t in ("429","toomanyrequests","rate limit","too many requests")):
            pause=max(retry_after(exc,now),min(21600,1800*2**min(strikes,4)))
            result="limited"
        elif code in (401,403,404):
            result="unavailable"
        else:
            result="retry"
        due=now+max(pause,21600 if result=="unavailable" else min(21600,900*2**min(failures-1,5)))
    with m.status_db() as conn:
        conn.execute("UPDATE store_arch_queue SET checked=?,due=?,platforms=?,result=?,failures=? WHERE ref=?",
                     (now,due,",".join(sorted(platforms)),result,failures,ref))
        if pause:
            conn.execute("INSERT OR REPLACE INTO store_arch_limits VALUES(?,?,?)",(registry,now+pause,strikes+1))
        elif platforms:
            conn.execute("DELETE FROM store_arch_limits WHERE registry=?",(registry,))
            if any(arch not in platforms for arch, in conn.execute("SELECT DISTINCT arch FROM store_arch_links WHERE ref=?",(ref,))):
                schedule(conn,candidate(ref),now)
    return bool(pause)


def batch(m,engine,wait=time.sleep):
    now=int(time.time())
    with m.status_db() as conn:
        conn.execute("DELETE FROM store_arch_queue WHERE seen<?",(now-604800,))
        conn.execute("DELETE FROM store_arch_links WHERE NOT EXISTS (SELECT 1 FROM store_environment e WHERE e.source=store_arch_links.source AND e.path=store_arch_links.path)")
        jobs=conn.execute("""SELECT ref,registry,failures,coalesce(strikes,0) FROM store_arch_queue
            LEFT JOIN store_arch_limits USING(registry) WHERE due<=? AND coalesce(resume,0)<=?
            AND seen>=? ORDER BY due,checked,ref""",(now,now,now-172800)).fetchall()
    counts=defaultdict(int)
    sent=0
    # Interleave registries so a long Docker Hub backlog cannot starve others.
    lanes=defaultdict(list)
    for job in jobs:
        lanes[job[1]].append(job)
    capacity={k: (3 if any(j[2] or j[3] for j in lane[:8]) else 8)
              for k,lane in lanes.items()}
    for job in (lane[i] for i in range(8) for lane in lanes.values() if i<len(lane)):
        registry=job[1]
        if counts[registry]>=capacity[registry]:
            continue
        if sent:
            wait(2)
        if probe(m,engine,job,int(time.time())):
            counts[registry]=capacity[registry]
        counts[registry]+=1
        sent+=1
        if sent>=16:
            break
    return sent


def worker(m):
    time.sleep(20)
    while True:
        try:
            if m.load_store_sync_state().get("enabled",True):
                with closing(docker.from_env(timeout=12)) as engine:
                    batch(m,engine)
        except Exception as exc:
            m.app.logger.warning("商店架构队列暂缓 %s",type(exc).__name__)
        time.sleep(30)

def snapshot(conn,now):
    links=defaultdict(list)
    for s,p,ref,arch in conn.execute("SELECT source,path,ref,arch FROM store_arch_links"):
        links[s,p].append((ref,arch))
    known={ref:set(platforms.split(",")) for ref,platforms in conn.execute(
        "SELECT ref,platforms FROM store_arch_queue WHERE result='verified' AND due>?",(now,))}
    return links,known


def annotate(row,key,records):
    links,known=records
    targets=links.get(key,[])
    missing=[(r,a) for r,a in targets if r in known and a not in known[r]]
    verified=bool(targets) and all(r in known for r,a in targets)
    tips=[]
    if missing:
        row["environment"]="error"
        for ref,arch in missing:
            tips.append(ref+" 缺少 linux/"+arch+"，已知 "+", ".join(sorted(known[ref])))
            other=candidate(ref)
            if arch in known.get(other,set()):
                tips.append("同仓库可选 "+other+"，切换前请核对版本和数据兼容性")
    if verified and not missing:
        notes=row["inspection"].replace("本地无匹配镜像，远程架构待安装前确认","").rstrip(" ·；")
        row["inspection"]=notes+"；远程架构已核对"
        if row["environment"]=="deferred" and "挂载" not in notes:
            row["environment"]="ok"
    if "NVIDIA" in row["inspection"] or "GPU" in row["inspection"]:
        if "emby" in row["identity"]:
            tips.append("CPU 方案：选择普通 Emby，关闭硬件转码并移除 NVIDIA 运行时依赖")
        elif "stablediffusion" in row["identity"]:
            tips.append("CPU 方案：选择支持 CPU 的 WebUI 构建，禁用 CUDA，先核对内存与模型要求")
        else:
            tips.append("建议选择同项目 CPU 版，确认支持软件计算后再调整 GPU 配置")
    row["recommendations"]=tips
    row["architecture"]="mismatch" if missing else "verified" if verified else "pending"
    row["direct"]=row["status"]=="ok" and row["environment"]=="ok" and verified and not tips


def stats(conn,now):
    total,verified=conn.execute("""SELECT count(*),coalesce(sum(result='verified' AND due>?),0)
        FROM store_arch_queue WHERE seen>=?""",(now,now-172800)).fetchone()
    pending,failed,last=conn.execute("""SELECT
        count(*) FILTER (WHERE due<=?),
        count(*) FILTER (WHERE due>? AND result!='verified'),max(checked)
        FROM store_arch_queue WHERE seen>=?""",(now,now,now-172800)).fetchone()
    cooling=dict(conn.execute("SELECT registry,resume FROM store_arch_limits WHERE resume>?",(now,)))
    done=total-pending
    elapsed=conn.execute("SELECT min(checked) FROM store_arch_queue WHERE checked>? AND seen>=?",
                         (now-3600,now-172800)).fetchone()[0]
    recent=conn.execute("SELECT count(*) FROM store_arch_queue WHERE checked>? AND seen>=?",
                        (now-3600,now-172800)).fetchone()[0]
    eta=round(pending*(now-elapsed)/recent) if (recent>=16 and elapsed and last>now-180
         and not cooling and pending and now>elapsed) else None
    return dict(total=total,verified=verified,pending=pending,failed=failed,last=last,
                percent=round(done*100/total,1) if total else 0,eta=eta,cooling=cooling)
