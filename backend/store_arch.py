"""Persistent anonymous platform probes for public store images, never pulls layers."""
from collections import defaultdict
from contextlib import closing, nullcontext
from email.utils import parsedate_to_datetime
import re
import time
import docker
import json
import subprocess
import tempfile
import os

PUBLIC = {"docker.io","ghcr.io","quay.io","lscr.io","mcr.microsoft.com","docker.n8n.io",
          "public.ecr.aws","docker.cnb.cool","registry.cn-qingdao.aliyuncs.com","registry.cn-hangzhou.aliyuncs.com","hub.zentao.net"}
DDL = """
CREATE TABLE IF NOT EXISTS store_arch_digest(
 digest TEXT PRIMARY KEY, platforms TEXT NOT NULL, checked INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS store_arch_speed(
 registry TEXT PRIMARY KEY, streak INTEGER, resume INTEGER);
CREATE TABLE IF NOT EXISTS store_arch_last(ref TEXT PRIMARY KEY, platforms TEXT, checked INTEGER);
CREATE TABLE IF NOT EXISTS store_arch_origin(ref TEXT PRIMARY KEY,origin TEXT);
CREATE TABLE IF NOT EXISTS store_arch_pace(
 registry TEXT PRIMARY KEY,next_at INTEGER,successes INTEGER);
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
            alt=alternative(ref)
            if alt:
                cached=conn.execute("SELECT platforms FROM store_arch_queue WHERE ref=? AND result='verified' AND due>?",(ref,now)).fetchone()
                if cached and host["arch"] not in cached[0].split(","):
                    schedule(conn,alt,now)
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


# Only suggest explicitly mapped upstream alternatives. Never replace a publisher silently.
ALTERNATIVES={
    "docker.io/ccrisan/motioneye": "ghcr.io/motioneye-project/motioneye:edge",
    "docker.io/linuxserver/emby": "lscr.io/linuxserver/emby:latest",
    "docker.io/linuxserver/sonarr": "lscr.io/linuxserver/sonarr:latest",
    "docker.io/linuxserver/radarr": "lscr.io/linuxserver/radarr:latest",
    "docker.io/linuxserver/qbittorrent": "lscr.io/linuxserver/qbittorrent:latest",
}
ERROR_LABELS={"limited":"仓库限流","unauthorized":"需要认证","forbidden":"拒绝访问",
    "not_found":"镜像或标签不存在","timeout":"连接超时","tls":"TLS 连接失败","dns":"域名解析失败",
    "unknown":"未取得有效架构","retry":"请求失败","unavailable":"仓库不可用","server":"仓库服务异常"}


def alternative(ref):
    return None if "@" in ref else ALTERNATIVES.get(ref.rsplit(":",1)[0])


def classify(code,msg):
    if code==429 or re.search(r"\b429\b",msg) or any(t in msg for t in ("429 too many","toomanyrequests","rate limit","too many requests","status code 429")):
        return "limited"
    for value,kind in ((401,"unauthorized"),(403,"forbidden"),(404,"not_found")):
        if code==value or str(value)+" " in msg:
            return kind
    for kind,words in (("dns",("no such host","name resolution","getaddrinfo")),
                       ("tls",("x509","certificate","tls handshake")),
                       ("timeout",("timeout","timed out","deadline exceeded")),
                       ("not_found",("manifest unknown","manifest_unknown")),
                       ("unauthorized",("unauthorized","authentication required"))):
        if any(w in msg for w in words):
            return kind
    return "server" if str(code).startswith("5") else "retry"


def metadata(ref):
    """Read image config via anonymous Buildx without downloading filesystem layers."""
    if reference(ref)!=ref:
        return set()
    with tempfile.TemporaryDirectory() as tmp:
        result=subprocess.run(["docker","--config",tmp,"buildx","imagetools","inspect",
            "--format","{{json .Image}}",ref],capture_output=True,timeout=15,
            env={k:os.environ[k] for k in ("PATH","HOME","SYSTEMROOT") if k in os.environ})
    if result.returncode:
        raise RuntimeError(result.stderr[:2048].decode(errors="replace"))
    data=json.loads(result.stdout)
    if not isinstance(data,dict):
        return set()
    configs=[data] if "architecture" in data else data.values()
    return {c["architecture"] for c in configs if isinstance(c,dict) and c.get("os")=="linux"
            and isinstance(c.get("architecture"),str) and re.fullmatch("[a-z0-9_]+",c["architecture"])
            and c["architecture"]!="unknown"}


def ttl(ref):
    if "@sha256:" in ref:
        return 365*86400
    tag=ref.rsplit(":",1)[-1]
    return (30 if re.fullmatch(r"v?[0-9]+(?:[.][0-9]+){2}(?:-[a-zA-Z0-9_.-]+)?",tag) else 1)*86400


def remember(conn):
    conn.execute("""INSERT OR REPLACE INTO store_arch_last
        SELECT ref,platforms,checked FROM store_arch_queue
        WHERE result='verified' AND platforms<>'' """)


def on_demand(conn,engine,image,arch,now=None):
    """Use local images and cache first, then inspect just this installation."""
    now=int(time.time()) if now is None else now
    def outcome(status,detail):
        return dict(item=image,status=status,detail=detail)
    try:
        attrs=engine.images.get(image).attrs
        cpu=attrs.get("Architecture")
        if isinstance(cpu,str) and cpu and cpu!="unknown":
            good=cpu==arch and attrs.get("Os","linux")=="linux"
            return outcome("ok" if good else "error","本地镜像 "+cpu+" · 主机 "+arch)
    except docker.errors.ImageNotFound:
        pass
    except docker.errors.DockerException:
        return outcome("error","读取本地镜像失败，请检查 Docker 服务")
    ref=reference(image)
    if not ref:
        return outcome("warn","非公开目录或动态引用，请手动核对架构")
    registry=ref.split("/")[0]
    row=conn.execute("SELECT result,platforms,due,failures FROM store_arch_queue WHERE ref=?",(ref,)).fetchone()
    previous=conn.execute("SELECT platforms FROM store_arch_last WHERE ref=?",(ref,)).fetchone()
    last=row[1] if row and row[0]=="verified" else previous[0] if previous else ""
    incompatible=bool(last and arch not in last.split(","))
    if not row or row[2]<=now:
        pace=conn.execute("SELECT next_at FROM store_arch_pace WHERE registry=?",(registry,)).fetchone()
        limit=conn.execute("SELECT resume,strikes FROM store_arch_limits WHERE registry=?",(registry,)).fetchone()
        if limit and limit[0]>now:
            return outcome("error","仓库限流，冷却后请重新预检")
        if pace and pace[0]>now:
            if incompatible:
                return outcome("error","上次架构不兼容，仓库请求间隔保护中，复核通过后才能安装")
            return outcome("warn","仓库请求间隔保护中，本次未验证架构，请稍后复核")
        probe(None,engine,(ref,registry,row[3] if row else 0,limit[1] if limit else 0),now,conn)
        row=conn.execute("SELECT result,platforms FROM store_arch_queue WHERE ref=?",(ref,)).fetchone()
    result,platforms=row[:2]
    if result!="verified":
        if incompatible:
            return outcome("error","上次架构不兼容，本次未能复核，请稍后重试")
        return outcome("warn" if result=="unknown" else "error",ERROR_LABELS.get(result,"架构尚未确认")+"，请核对镜像")
    return outcome("ok" if arch in platforms.split(",") else "error","镜像架构 "+platforms+" · 主机 "+arch)


def validated_digest(value):
    return value if isinstance(value,str) and re.fullmatch("sha256:[0-9a-f]{64}",value) else ""


def digest_hit(conn,digest):
    if not digest:
        return set()
    row=conn.execute("SELECT platforms FROM store_arch_digest WHERE digest=?",(digest,)).fetchone()
    return set(row[0].split(",")) if row and row[0] else set()


def probe(m,engine,job,now,connection=None):
    ref,registry,failures,strikes=job
    platforms=set()
    origin="Docker 镜像清单"
    pause=0
    pinned=validated_digest(ref.partition("@")[2])
    digest=pinned
    try:
        if pinned:
            with (nullcontext(connection) if connection is not None else m.status_db()) as cache:
                platforms=digest_hit(cache,pinned)
        if platforms:
            info={}
            origin="固定摘要复用"
        else:
            info=engine.api.inspect_distribution(ref,auth_config={})
            remote=validated_digest((info.get("Descriptor") or {}).get("digest"))
            if pinned and remote and pinned!=remote:
                raise ValueError("manifest digest mismatch")
            digest=remote or pinned
            if digest:
                with (nullcontext(connection) if connection is not None else m.status_db()) as cache:
                    platforms=digest_hit(cache,digest)
                if platforms:
                    origin="清单摘要复用"
        for item in ([] if platforms else info.get("Platforms") or []):
            if item.get("os")=="linux" and re.fullmatch("[a-z0-9_]+",item.get("architecture") or ""):
                if item["architecture"]!="unknown":
                    platforms.add(item["architecture"])
        if not platforms:
            try:
                origin="Buildx 镜像配置"
                # Pin the fallback to the exact descriptor even if the mutable tag moves.
                platforms=metadata(ref if not digest or pinned else ref.rsplit(":",1)[0]+"@"+digest)
            except FileNotFoundError:
                platforms=set()
        result="verified" if platforms else "unknown"
        due=now+(ttl(ref) if platforms else 21600)
        failures=0
    except Exception as exc:
        platforms=set()
        failures+=1
        code=getattr(exc,"status_code",0)
        msg=str(exc).lower()
        result=classify(code,msg)
        if result=="limited":
            pause=max(retry_after(exc,now),min(21600,1800*2**min(strikes,4)))
        due=now+max(pause,21600 if result in ("unauthorized","forbidden","not_found") else min(21600,900*2**min(failures-1,5)))
    with (nullcontext(connection) if connection is not None else m.status_db()) as conn:
        if connection is not None:
            schedule(conn,ref,now)
        if platforms and digest:
            conn.execute("INSERT OR REPLACE INTO store_arch_digest VALUES(?,?,?)",
                         (digest,",".join(sorted(platforms)),now))
        if platforms:
            conn.execute("INSERT OR REPLACE INTO store_arch_last VALUES(?,?,?)",
                         (ref,",".join(sorted(platforms)),now))
        else:
            conn.execute("""INSERT OR REPLACE INTO store_arch_last SELECT ref,platforms,checked
                FROM store_arch_queue WHERE ref=? AND result='verified' AND platforms<>'' """,(ref,))
        conn.execute("UPDATE store_arch_queue SET checked=?,due=?,platforms=?,result=?,failures=? WHERE ref=?",
                     (now,due,",".join(sorted(platforms)),result,failures,ref))
        conn.execute("INSERT OR REPLACE INTO store_arch_origin VALUES(?,?)",(ref,origin))
        streak=0
        if registry in ("ghcr.io","lscr.io"):
            row=conn.execute("SELECT successes FROM store_arch_pace WHERE registry=?",(registry,)).fetchone()
            streak=min(20,(row[0] if row else 0)+1) if platforms else 0
            delay=120 if not platforms else 60 if streak<4 else 30 if streak<10 else 12
            conn.execute("INSERT OR REPLACE INTO store_arch_pace VALUES(?,?,?)",(registry,now+max(delay,pause),streak))
        if pause:
            conn.execute("INSERT OR REPLACE INTO store_arch_limits VALUES(?,?,?)",(registry,now+pause,strikes+1))
        elif platforms:
            if registry not in ("ghcr.io","lscr.io") or streak>=4:
                conn.execute("DELETE FROM store_arch_limits WHERE registry=?",(registry,))
            if any(arch not in platforms for arch, in conn.execute("SELECT DISTINCT arch FROM store_arch_links WHERE ref=?",(ref,))):
                if "@" not in ref:
                    schedule(conn,candidate(ref),now)
                if alternative(ref):
                    schedule(conn,alternative(ref),now)
    return bool(pause) or registry in ("ghcr.io","lscr.io")


def batch(m,engine,wait=time.sleep):
    now=int(time.time())
    with m.status_db() as conn:
        conn.execute("DELETE FROM store_arch_queue WHERE seen<?",(now-604800,))
        conn.execute("DELETE FROM store_arch_links WHERE NOT EXISTS (SELECT 1 FROM store_environment e WHERE e.source=store_arch_links.source AND e.path=store_arch_links.path)")
        jobs=conn.execute("""SELECT ref,registry,failures,coalesce(strikes,0) FROM store_arch_queue
            LEFT JOIN store_arch_limits USING(registry) LEFT JOIN store_arch_pace USING(registry) WHERE coalesce(next_at,0)<=? AND due<=? AND coalesce(resume,0)<=?
            AND seen>=? ORDER BY due,checked,ref""",(now,now,now,now-172800)).fetchall()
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
        if hasattr(m,"load_store_sync_state") and m.load_store_sync_state().get("deep_scan") is not True:
            break
        if sent:
            wait(2)
        if probe(m,engine,job,int(time.time())):
            counts[registry]=capacity[registry]
        counts[registry]+=1
        sent+=1
        if sent>=16:
            break
    return sent


def recheck_one(m, now):
    # Only previously verified, still referenced public images. No layer pulls.
    with m.status_db() as conn:
        job=conn.execute("""SELECT q.ref,q.registry,q.failures,coalesce(l.strikes,0)
            FROM store_arch_queue q LEFT JOIN store_arch_last h USING(ref)
            LEFT JOIN store_arch_limits l USING(registry) LEFT JOIN store_arch_pace p USING(registry)
            JOIN store_arch_links a USING(ref)
            WHERE q.checked>0 AND q.due<=? AND q.seen>=? AND coalesce(l.resume,0)<=?
            AND coalesce(p.next_at,0)<=? AND (q.result='verified' OR h.ref IS NOT NULL)
            ORDER BY instr(','||coalesce(nullif(q.platforms,''),h.platforms)||',',','||a.arch||',')>0,
                     q.due,q.ref LIMIT 1""",(now,now-172800,now,now)).fetchone()
    if job and reference(job[0])==job[0]:
        with closing(docker.from_env(timeout=12)) as engine:
            probe(m,engine,job,now)
        return True
    return False


def priorities(rows):
    # Use the same selected templates as the report. One reference can serve many apps.
    ranks={}
    for row in rows:
        grade=row["grade"]
        rank={"规划通过待验架构":0,"历史不兼容待复核":1}.get(grade,2)
        for item in row.get("cache",[]):
            ref=item["image"]
            if rank==2 and not item.get("previous"):
                continue
            if reference(ref)==ref:
                ranks[ref]=min(ranks.get(ref,rank),rank)
    return ranks


def smart_batch(m,engine,wait=time.sleep):
    import store_routes
    now=int(time.time())
    with m.status_db() as conn:
        ranks=priorities(store_routes.snapshot(m,conn))
        jobs=conn.execute("""SELECT ref,registry,failures,coalesce(strikes,0),due,
                 coalesce(streak,0) FROM store_arch_queue
            LEFT JOIN store_arch_limits l USING(registry)
            LEFT JOIN store_arch_pace p USING(registry)
            LEFT JOIN store_arch_speed s USING(registry)
            WHERE seen>=? AND due<=? AND coalesce(l.resume,0)<=?
            AND coalesce(p.next_at,0)<=? AND coalesce(s.resume,0)<=?""",
            (now-172800,now,now,now,now)).fetchall()
    lanes=defaultdict(list)
    for job in sorted((j for j in jobs if j[0] in ranks),key=lambda j:(ranks[j[0]],j[4],j[0])):
        lanes[job[1]].append(job)
    sent=0
    stopped=set()
    for i in range(4):
        for registry,lane in lanes.items():
            if registry in stopped or i>=len(lane):
                continue
            streak=lane[0][5]
            limit=1 if streak<2 else 2 if streak<6 else 4
            if i>=limit:
                continue
            state=m.load_store_sync_state()
            if not state.get("enabled",True) or not state.get("refresh_expired",True) or state.get("deep_scan"):
                return sent
            if sent:
                wait(2)
            ref,reg,failures,strikes=lane[i][:4]
            tick=int(time.time())
            with m.status_db() as conn:
                eligible=conn.execute("""SELECT 1 FROM store_arch_queue
                    LEFT JOIN store_arch_limits USING(registry) LEFT JOIN store_arch_pace USING(registry)
                    WHERE ref=? AND due<=? AND coalesce(resume,0)<=? AND coalesce(next_at,0)<=?""",
                    (ref,tick,tick,tick)).fetchone()
            if not eligible:
                continue
            started=time.monotonic()
            pause=probe(m,engine,(ref,reg,failures,strikes),tick)
            elapsed=time.monotonic()-started
            sent+=1
            with m.status_db() as conn:
                result=conn.execute("SELECT result FROM store_arch_queue WHERE ref=?",(ref,)).fetchone()
                good=result and result[0]=="verified" and elapsed<6
                if not good or pause:
                    stopped.add(registry)
                conn.execute("INSERT OR REPLACE INTO store_arch_speed VALUES(?,?,?)",
                             (reg,min(20,streak+i+1) if good else 0,0 if good else tick+120))
            if sent>=6:
                return sent
    return sent


def worker(m):
    time.sleep(20)
    while True:
        try:
            state=m.load_store_sync_state()
            if state.get("deep_scan") is True:
                with closing(docker.from_env(timeout=12)) as engine:
                    batch(m,engine)
            elif state.get("enabled",True) and state.get("refresh_expired",True):
                with closing(docker.from_env(timeout=12)) as engine:
                    smart_batch(m,engine)
        except Exception as exc:
            m.app.logger.warning("商店架构队列暂缓 %s",type(exc).__name__)
        time.sleep(30)

def clear_expired(conn,now):
    remember(conn)
    # Retain references and active registry limits, so optional deep scans can resume.
    conn.execute("""DELETE FROM store_arch_origin WHERE ref NOT IN
        (SELECT ref FROM store_arch_queue WHERE due>?)""",(now,))
    return conn.execute("""UPDATE store_arch_queue SET checked=0,due=0,platforms='',result='pending',failures=0
        WHERE checked>0 AND due<=?""",(now,)).rowcount


def refresh_app(m,conn,identity,now):
    import store_routes
    row=next((x for x in store_routes.snapshot(m,conn) if x["identity"]==identity),None)
    if not row:
        raise ValueError("应用已变化，请刷新报告")
    refs=[x["image"] for x in sorted(row["cache"],key=lambda x:x["checked"]) if reference(x["image"])==x["image"]]
    count=0
    with closing(docker.from_env(timeout=12)) as engine:
        for ref in refs:
            registry=ref.split("/")[0]
            limit=conn.execute("SELECT resume,strikes FROM store_arch_limits WHERE registry=?",(registry,)).fetchone()
            pace=conn.execute("SELECT next_at FROM store_arch_pace WHERE registry=?",(registry,)).fetchone()
            job=conn.execute("SELECT failures,checked FROM store_arch_queue WHERE ref=?",(ref,)).fetchone()
            if ((limit and limit[0]>now) or (pace and pace[0]>now) or (job and job[1]>now-60)):
                continue
            probe(m,engine,(ref,registry,job[0] if job else 0,limit[1] if limit else 0),int(time.time()),conn)
            conn.commit()
            count+=1
            if count==8:
                break
    return count,len(refs)


def snapshot(conn,now):
    links=defaultdict(list)
    for s,p,ref,arch in conn.execute("SELECT source,path,ref,arch FROM store_arch_links"):
        links[s,p].append((ref,arch))
    known={ref:set(platforms.split(",")) for ref,platforms in conn.execute(
        "SELECT ref,platforms FROM store_arch_queue WHERE result='verified' AND due>?",(now,))}
    errors={ref:(ERROR_LABELS.get(result,"待重试"),due) for ref,result,due in conn.execute(
        "SELECT ref,result,due FROM store_arch_queue WHERE result NOT IN ('pending','verified') AND due>?",(now,))}
    cache={ref:dict(image=ref,checked=checked,expires=due,platforms=platforms,origin=origin or "历史缓存",
                    state=("已过期" if checked and due<=now else "架构已确认" if result=="verified"
                           else ERROR_LABELS.get(result,"未查询")))
            for ref,checked,due,platforms,result,origin in conn.execute(
                 "SELECT ref,checked,due,platforms,result,origin FROM store_arch_queue LEFT JOIN store_arch_origin USING(ref)")}
    for ref,platforms,checked in conn.execute("SELECT ref,platforms,checked FROM store_arch_last"):
        if ref not in known and ref in cache:
            cache[ref].update(previous=platforms, previous_at=checked)
    for ref,item in cache.items():
        if ref not in known and item["platforms"]:
            item.update(previous=item["platforms"],previous_at=item["checked"])
    return links,known,errors,cache


def annotate(row,key,records):
    links,known,errors,cache=records
    targets=links.get(key,[])
    row["cache"]=[cache.get(r,dict(image=r,checked=0,expires=0,state="未查询",platforms=""))
                  for r,a in targets if r!="?"]
    missing=[(r,a) for r,a in targets if r in known and a not in known[r]]
    verified=bool(targets) and all(r in known for r,a in targets)
    row["issues"]=[dict(image=r,reason=errors[r][0],retry=errors[r][1]) for r,a in targets if r in errors]
    tips=[]
    if missing:
        row["environment"]="error"
        for ref,arch in missing:
            tips.append(ref+" 缺少 linux/"+arch+"，已知 "+", ".join(sorted(known[ref])))
            other=candidate(ref)
            alt=alternative(ref)
            if alt and arch in known.get(alt,set()):
                tips.append("跨仓库候选 "+alt+" 支持 "+arch+"，请核对发布方、版本和挂载后在 Compose 中选择")
            if "@" not in ref and arch in known.get(other,set()):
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
    stale=[(r,a,cache[r]["previous"]) for r,a in targets if r not in known and cache.get(r,{}).get("previous")]
    conflicts=[(r,a,old) for r,a,old in stale if a not in old.split(",")]
    local="基础环境检查通过" in row["inspection"] and row["environment"]=="ok" and not conflicts
    row["architecture"]="mismatch" if missing else "verified" if verified or local else "stale_mismatch" if conflicts else "stale" if stale else "pending"
    if conflicts and not local:
        tips.extend(f"{r} 上次仅支持 {old}，缺少 {a}，复核前不计入可自动安装" for r,a,old in conflicts)
    elif stale and not local:
        tips.append("历史架构结论仅供参考，待复核")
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
    reasons={ERROR_LABELS.get(k,k):n for k,n in conn.execute(
        "SELECT result,count(*) FROM store_arch_queue WHERE seen>=? AND due>? AND result!='verified' GROUP BY result",
        (now-172800,now))}
    expired=conn.execute("SELECT count(*) FROM store_arch_queue WHERE checked>0 AND due<=?",(now,)).fetchone()[0]
    reused=conn.execute("""SELECT count(*) FROM store_arch_origin JOIN store_arch_queue USING(ref)
        WHERE origin IN ('固定摘要复用','清单摘要复用') AND due>? AND seen>=?""",(now,now-172800)).fetchone()[0]
    return dict(reused=reused,expired=expired,reasons=reasons,total=total,verified=verified,pending=pending,failed=failed,last=last,
                percent=round(done*100/total,1) if total else 0,eta=eta,cooling=cooling)
