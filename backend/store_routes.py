"""Current per-application choices, kept separate from historical attempt results."""
import store_arch
import store_plan
import hashlib
import json
import re
import time
from collections import Counter

PRIORITY = {"ok":0, "advanced":1, "native":2, "skip":3, "pending":4, "bad":5}
LABELS = {"ok":"普通安装","advanced":"高级安装","native":"原生 Compose",
          "skip":"暂时跳过","pending":"待检测","bad":"需处理"}


def version_key(path):
    version = path.split("/")[-2] if "/" in path else path
    return (not re.search(r"(?:alpha|beta|preview|nightly|rc\d*)",version,re.I),
            tuple(int(n) for n in re.findall(r"\d{1,12}",version)), path)


def best_path(source, paths, modes, blocked):
    options = [p for p in paths if (source,p) in blocked and modes.get((source,p)) in ("advanced","native")]
    return max(options,key=lambda p:(-PRIORITY[modes[source,p]],version_key(p)),default=None)


def cache_path(key,raw,spec):
    return "cache/"+key+"/"+hashlib.sha256((raw+"\n"+spec).encode()).hexdigest()


def choose(options,records,order):
    def fit(x):
        targets=records[0].get(x["route"],[])
        missing=any(r in records[1] and a not in records[1][r] for r,a in targets)
        incompatible=missing or x["environment"]=="error" or "未检测到 NVIDIA" in x["inspection"]
        verified=bool(targets) and all(a in records[1].get(r,set()) for r,a in targets)
        stale_conflict=any(r not in records[1] and records[3].get(r,{}).get("previous")
                           and a not in records[3][r]["previous"].split(",") for r,a in targets)
        return (PRIORITY[x["status"]]<3,not incompatible and not stale_conflict,
                -PRIORITY[x["status"]],verified,-order.get(x["source"],9),version_key(x["path"]))
    return max(options,key=fit)


def snapshot(m, conn):
    now = int(time.time())
    records = store_arch.snapshot(conn,now)
    checks = {(s,p):(kind,reason,ts) for s,p,kind,reason,ts in conn.execute(
        """SELECT source,path,mode,reason,checked_at FROM store_modes JOIN store_compatibility
           USING(source,path) WHERE checked_at>?""",(now-86400,))}
    env = {(s,p):(ts,state,detail) for s,p,ts,state,detail in conn.execute(
        "SELECT source,path,checked,state,detail FROM store_environment")}
    ready,legacy = {},{}
    needs_input = {}
    cfg=m.load_store_sync_state().get("planning",{}) if hasattr(m,"load_store_sync_state") else {}
    for key,raw,spec in conn.execute("SELECT key,meta,spec FROM online_templates"):
        meta = json.loads(raw)
        source,_,slug = key.partition("-")
        cached = cache_path(key,raw,spec)
        fields=(meta.get("stack") or {}).values() if isinstance(meta.get("stack"),dict) else [meta]
        needs_input[source,m.store_identity(slug)] = store_plan.inputs(key,fields,{**store_plan.DEFAULTS,**cfg})
        if not meta.get("problem") and env.get((source,cached),(0,"", ""))[1]!="invalid":
            if meta.get("upstream_path"):
                ready[meta.get("upstream_source"),meta["upstream_path"]] = (meta.get("auto_adapted") or [],cached)
            elif (source,cached) in env:
                legacy[source,m.store_identity(slug)] = cached
    latest = {}
    for ident, batch, state, reason, started in conn.execute(
            """SELECT identity,batch,status,reason,started FROM store_results JOIN store_batches
               ON id=batch ORDER BY batch DESC"""):
        latest.setdefault(ident,(batch,state,reason,started))
    groups = {}
    for source,name,raw,meta in conn.execute(
            "SELECT source,name,paths,meta FROM store_index LEFT JOIN store_metadata USING(source,name)"):
        ident = m.store_identity(name)
        batch,last,detail,ts = latest.get(ident,(0,"pending","",0))
        if (source,ident) in legacy:
            key = source,legacy[source,ident]
            checked,state,info = env[key]
            if checked<now-86400:
                state,info = "unknown","等待环境复检"
            groups.setdefault(ident,[]).append(dict(identity=ident,name=name,source=source,path="已验证本地模板（旧缓存）",
                version=None,status="ok",reason="缓存结构已检查，原始版本路径未记录",time=checked,
                batch=batch,category=LABELS["ok"],adapted=False,environment=state,inspection=info,legacy=True,route=key))
        for path in json.loads(raw) or [""]:
            key = source,path
            state,reason,checked = checks.get(key, ("pending","",0))
            if key in ready:
                notes,cached = ready[key]
                state,reason,checked = "ok","；".join(notes),ts
                if (source,cached) in env:
                    key = source,cached
            elif state=="blocked":
                state = "bad"
            elif state=="pending" and last=="skip" and ts>now-86400:
                state,reason,checked = "skip",detail,ts
            measured,health,detail_env = env.get(key,(0,"unknown","等待环境验证"))
            if health=="invalid" or measured<now-86400:
                health,detail_env = "unknown","等待环境验证"
            groups.setdefault(ident,[]).append(dict(identity=ident,name=name,source=source,path=path,
                environment=health,inspection=detail_env,legacy=False,route=key,
                version=json.loads(meta or "{}").get("version"),status=state,reason=reason or "",
                time=checked,batch=batch,category=LABELS[state],adapted=bool(ready.get(key)) or
                (reason or "").startswith("自动适配")))
    rows = []
    for options in groups.values():
        best=choose(options,records,m.STORE_SOURCE_ORDER)
        best["alternatives"] = len(options)-1
        best["fallback"] = PRIORITY[best["status"]]<3 and any(x["status"]=="bad" for x in options)
        store_arch.annotate(best,best.pop("route"),records)
        store_plan.grade(best, needs_input.get((best["source"],best["identity"]),(False,False,False)))
        rows.append(best)
    verified={x["identity"]:x for x in rows if x["architecture"]=="verified"
              and x["environment"] in ("ok","deferred") and x["status"]=="ok"
              and not x["recommendations"]}
    for row in rows:
        if "NVIDIA" in row["inspection"] or "GPU" in row["inspection"]:
            base=re.sub(r"(nvidia|gpu|cuda)$","",row["identity"])
            other=verified.get(base+"cpu") or (verified.get(base) if base!=row["identity"] else None)
            if other:
                row["recommendations"].insert(0,"已匹配同名普通版 "+other["name"]+"，架构已确认，请核对 CPU 模式和资源要求")
    return sorted(rows,key=lambda x:(-PRIORITY[x["status"]],x["name"].lower()))


AUTO = {"可直接部署","可自动安装"}


def record_grades(m, conn, batch):
    rows = snapshot(m,conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS store_grade_history(
        batch INTEGER, identity TEXT, grade TEXT, PRIMARY KEY(batch,identity))""")
    conn.executemany("INSERT OR REPLACE INTO store_grade_history VALUES(?,?,?)",
                     [(batch,row["identity"],row["grade"]) for row in rows
                      if row["batch"]==batch and row["environment"]!="unknown"])
    conn.execute("DELETE FROM store_grade_history WHERE batch<=?",(batch-30,))


def trends(conn,rows):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='store_grade_history'").fetchone():
        return
    history={}
    for ident,batch,grade in conn.execute("SELECT identity,batch,grade FROM store_grade_history ORDER BY batch DESC"):
        history.setdefault(ident,[]).append((batch,grade))
    for row in rows:
        grades=history.get(row["identity"],[])
        if len(grades)<2:
            continue
        (_,current),(previous,old)=grades[:2]
        if (old in AUTO)!=(current in AUTO):
            row["trend"]="lost" if old in AUTO else "gained"
            row["change"]=f"第 {previous} → {grades[0][0]} 批 · {old} → {current}"


def summary(m,conn):
    rows = snapshot(m,conn)
    trends(conn,rows)
    counts = Counter(x["status"] for x in rows)
    available = sum(counts[k] for k in ("ok","advanced","native"))
    architecture=Counter(x["architecture"] for x in rows)
    return dict(architecture=architecture,automatic=sum(x["automatic"] for x in rows),grades=Counter(x["grade"] for x in rows),total=len(rows),available=available,counts=counts,queue=store_arch.stats(conn,int(time.time())),direct=sum(x["direct"] for x in rows),
                legacy=sum(x["legacy"] for x in rows),environment=Counter(x["environment"] for x in rows),
                adapted=sum(x["adapted"] and PRIORITY[x["status"]]<3 for x in rows),
                fallback=sum(x["fallback"] for x in rows),items=rows)
