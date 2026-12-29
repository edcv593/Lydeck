"""Current per-application choices, kept separate from historical attempt results."""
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


def snapshot(m, conn):
    now = int(time.time())
    checks = {(s,p):(kind,reason,ts) for s,p,kind,reason,ts in conn.execute(
        """SELECT source,path,mode,reason,checked_at FROM store_modes JOIN store_compatibility
           USING(source,path) WHERE checked_at>?""",(now-86400,))}
    ready = {}
    for (raw,) in conn.execute("SELECT meta FROM online_templates"):
        meta = json.loads(raw)
        if not meta.get("problem"):
            ready[meta.get("upstream_source"),meta.get("upstream_path")] = meta.get("auto_adapted") or []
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
        for path in json.loads(raw) or [""]:
            key = source,path
            state,reason,checked = checks.get(key, ("pending","",0))
            if key in ready:
                state,reason,checked = "ok","；".join(ready[key]),ts
            elif state=="blocked":
                state = "bad"
            elif state=="pending" and last=="skip" and ts>now-86400:
                state,reason,checked = "skip",detail,ts
            groups.setdefault(ident,[]).append(dict(identity=ident,name=name,source=source,path=path,
                version=json.loads(meta or "{}").get("version"),status=state,reason=reason or "",
                time=checked,batch=batch,category=LABELS[state],adapted=bool(ready.get(key)) or
                (reason or "").startswith("自动适配")))
    rows = []
    for options in groups.values():
        best = max(options,key=lambda x:(-PRIORITY[x["status"]],-m.STORE_SOURCE_ORDER.get(x["source"],9),
                                          version_key(x["path"])))
        best["alternatives"] = len(options)-1
        best["fallback"] = PRIORITY[best["status"]]<3 and any(x["status"]=="bad" for x in options)
        rows.append(best)
    return sorted(rows,key=lambda x:(-PRIORITY[x["status"]],x["name"].lower()))


def summary(m,conn):
    rows = snapshot(m,conn)
    counts = Counter(x["status"] for x in rows)
    available = sum(counts[k] for k in ("ok","advanced","native"))
    return dict(total=len(rows),available=available,counts=counts,
                adapted=sum(x["adapted"] and PRIORITY[x["status"]]<3 for x in rows),
                fallback=sum(x["fallback"] for x in rows),items=rows)
