"""Local business probes and explicitly authorised restarts."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sqlite3
import time
import threading

from flask import request, jsonify, session
import automation_ops as ops
import delivery
import smart_updates
import takeover
import update_policy
import update_recovery as recovery
import business_probe as probes
import business_ports

DEFAULT = {"enabled": True, "interval":180, "fail":3, "recover":2, "cooldown":30}
TEMPLATES = {"ntfy": ("http",80,"/v1/health"), "bark-server":("http",8080,"/ping"),
             "komari":("http",25774,"/"), "vaultwarden":("http",80,"/alive"),
             "stirling-pdf":("http",8080,"/"), "nginx":("http",80,"/"),
             "lydeck-cloud-relay":("http",18095,"/health")}
lock = threading.Lock()


def connect(m):
    db = sqlite3.connect(Path(m.data)/"business_health.sqlite", timeout=8)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, payload TEXT);
    CREATE TABLE IF NOT EXISTS grants(cid TEXT PRIMARY KEY, name TEXT);
    CREATE TABLE IF NOT EXISTS current(cid TEXT PRIMARY KEY, name TEXT, stamp INTEGER, payload TEXT);
    CREATE TABLE IF NOT EXISTS helper_usage(stamp INTEGER PRIMARY KEY, total INTEGER, measured INTEGER, cpu_us INTEGER, rss_kib INTEGER);
    CREATE TABLE IF NOT EXISTS samples(stamp INTEGER, ok INTEGER);
    CREATE INDEX IF NOT EXISTS sample_time ON samples(stamp);
    CREATE TABLE IF NOT EXISTS attempts(cid TEXT, stamp INTEGER, result TEXT, PRIMARY KEY(cid,stamp));
    CREATE INDEX IF NOT EXISTS attempt_time ON attempts(stamp);

    CREATE TABLE IF NOT EXISTS events(stamp INTEGER,name TEXT,detail TEXT,action TEXT);
    CREATE INDEX IF NOT EXISTS event_time ON events(stamp);
    """)
    return db


def config(db):
    row = db.execute("SELECT payload FROM config WHERE id=1").fetchone()
    return dict(DEFAULT, **json.loads(row[0])) if row else DEFAULT.copy()


def eligible(c, custom):
    return (c.status == "running" and not takeover.blocked(c)
            and smart_updates.risk(c)[0] != "高"
            and not update_policy.database_image(c.attrs["Config"]["Image"], custom)
            and not c.labels.get("com.docker.compose.depends_on")
            and not c.attrs["State"].get("OOMKilled"))


def detect(c, prev, manual, custom, ctx=None):
    state = c.attrs["State"]
    native = (state.get("Health") or {}).get("Status")
    label = "Docker" if native else "仅进程"
    result = dict(method=label, ok=None, note="", can=False, rule=None)
    if state.get("OOMKilled") or state.get("Restarting") or c.status=="restarting":
        result.update(ok=False, note="内存不足 OOM" if state.get("OOMKilled") else "重启中")
        return result
    if c.status=="exited" and state.get("ExitCode",0)!=0:
        result.update(ok=False,note="异常退出 · "+str(state["ExitCode"]))
        return result
    if c.status != "running" or state.get("Paused"):
        result["note"] = "未运行，不自动启动"
        return result
    if native == "starting":
        result["note"] = "正在启动"
        return result
    if native:
        result["unhealthy"]=native=="unhealthy"
        result.update(ok=native=="healthy", can=eligible(c,custom), note=native)
    image = update_policy._repository(c.attrs["Config"]["Image"]).split("/")[-1]
    if not native or c.name in manual:
        return probes.check(c,result,prev,TEMPLATES.get(image),manual.get(c.name),ctx)
    return result


def transition(old,row,cfg,now):
    bad = row["ok"] is False
    failed = old.get("failed",0)+1 if bad else 0
    good = old.get("good",0)+1 if row["ok"] else 0
    alarm = old.get("alarm",False)
    event = ""
    if failed >= cfg["fail"] and (not alarm or now-old.get("last",0)>=cfg["cooldown"]*60):
        alarm,event=True,"failure"
    if alarm and good >= cfg["recover"]:
        alarm,event=False,"recovered"
    same_start = old.get("started") == row.get("started")
    row["docker_fail"] = (old.get("docker_fail", 0) if same_start else 0) + 1 if row.get("unhealthy") else 0
    row.update(failed=failed,good=good,alarm=alarm,last=now if event else old.get("last",0),
               attempted=False if event=="recovered" else old.get("attempted",False),
               restart=old.get("restart",0))
    return event


def diagnose(containers, results):
    services = {}
    failures = sum(r["ok"] is False for r in results)
    for c, row in zip(containers, results):
        project = c.labels.get("com.docker.compose.project")
        service = c.labels.get("com.docker.compose.service")
        if project and service and (not row.get("running") or row["ok"] is False):
            services.setdefault(project, set()).add(service)
    for c, row in zip(containers, results):
        if row["ok"] is not False:
            continue
        deps = c.labels.get("com.docker.compose.depends_on", "") or ""
        affected = services.get(c.labels.get("com.docker.compose.project"), set())
        upstream = affected.intersection(x.split(":")[0].strip() for x in deps.split(","))
        if c.attrs["State"].get("OOMKilled"):
            cause = "内存不足，检查内存限制与峰值"
        elif not row.get("running") or c.status == "restarting":
            cause = "进程异常，检查退出码和启动日志"
        elif upstream:
            cause = "疑似依赖故障，先检查 " + "、".join(sorted(upstream))
        elif row.get("level") == "监听":
            cause = "端口未监听，检查服务绑定配置"
        elif row.get("unhealthy"):
            cause = "Docker 健康检查失败，检查应用日志及检查命令"
        elif "HTTP 服务端" in row["note"]:
            cause = "应用返回 5xx，检查服务日志"
        else:
            cause = "疑似网络或服务无响应，检查网络与端口"
        row["cause"] = cause
        if failures > 1:
            row["hold"] = "多容器同时异常，暂缓重启"


def verify(db, cid, name, prev, row, event, now):
    deadline = prev.get("deadline")
    if not deadline:
        return
    if now <= deadline and event == "recovered":
        outcome, detail = "verified", "重启后连续复查通过"
    elif now >= deadline:
        outcome, detail = "timeout", "复查超时，停止本次自动恢复，请人工检查"
    else:
        row["deadline"] = deadline
        return
    db.execute("UPDATE attempts SET result=? WHERE cid=? AND stamp=? AND result='pending'",
               (outcome, cid, prev["restart"]))
    db.execute("INSERT INTO events VALUES(?,?,?,?)", (now, name, detail, outcome))
    return detail if outcome == "timeout" else None


def history(db, now):
    windows = []
    for days in (1, 7, 30):
        start = now - days * 86400
        n, rate = db.execute("SELECT count(*),avg(ok) FROM samples WHERE stamp>=?", (start,)).fetchone()
        results = dict(db.execute("SELECT result,count(*) FROM attempts WHERE stamp>=? GROUP BY result", (start,)))
        closed = sum(results.values()) - results.get("pending", 0)
        windows.append(dict(days=days, samples=n, rate=rate, results=results, closed=closed,
                            verified=results.get("verified", 0)))
    return windows


def guard(row, cfg, allowed, now):
    if not cfg["enabled"]:
        return "巡检已暂停"
    if row.get("hold"):
        return row["hold"]
    if not row.get("can"):
        return "无原生健康检查或触发安全保护"
    if not allowed:
        return "未授权重启"
    if row.get("attempted"):
        return "本次故障已尝试重启"
    if now-row.get("restart",0) < 3600:
        return "重启冷却期"
    if not row.get("alarm") or row.get("docker_fail",0) < cfg["fail"]:
        return "未达到连续失败阈值"
    return ""


def preview(row, cfg, now):
    # Only a copy of persisted state is used. No engine or delivery access.
    out = {}
    for key in ("single", "network", "shared", "repeat"):
        sample = dict(row, ok=False, unhealthy=key!="network")
        if key == "shared":
            sample["hold"] = "多容器同时异常，暂缓重启"
        if key == "repeat":
            sample["attempted"] = True
        prev = sample.copy()
        for _ in range(cfg["fail"]):
            transition(prev, sample, cfg, now)
            prev = sample.copy()
        out[key] = guard(sample, cfg, row["allowed"], now) or "满足策略，执行前仍需复核容器身份与状态"
        if key == "network" and cfg["enabled"]:
            out[key] = "仅网络异常不重启 · 未达到 Docker 连续失败阈值"
    return out


def recommend(row):
    if row.get("allowed"):
        return "已授权 · 建议复核" if not row.get("can") else "已授权 · 仅业务巡检管理"
    if not row.get("can"):
        return "仅监测 · 受保护或无原生检查"
    if row.get("alarm") or row.get("ok") is not True or row.get("good",0)<3:
        return "建议观察 · 等待连续三次健康"
    if any(x in row["name"].lower() for x in ("vault","auth","password","secret")):
        return "敏感服务 · 建议人工处理"
    return "可考虑授权 · 连续健康且通过安全检查"


def usage(db, now, samples):
    measured = [x for x in samples if x]
    db.execute("DELETE FROM helper_usage WHERE stamp<?",(now-30*86400,))
    db.execute("REPLACE INTO helper_usage VALUES(?,?,?,?,?)",
               (now,len(samples),len(measured),sum(x[0] for x in measured) if measured else None,
                max((x[1] for x in measured),default=None)))


def scan(m):
    with lock, closing(connect(m)) as db, closing(m.docker.from_env(timeout=12)) as engine:
        cfg=config(db)
        if not cfg["enabled"]:
            return
        now=int(time.time())
        old={r["cid"]:json.loads(r["payload"]) for r in db.execute("SELECT * FROM current")}
        manual=recovery.rules(recovery.settings(m.data)["probes"])
        custom=update_policy.load_policy(m.data).get("database_images",[])
        ctx=probes.context(engine)
        containers=[c for c in engine.containers.list(all=True) if c.labels.get(probes.LABEL)!="1"]
        listeners=business_ports.inspect_ports(ctx,containers,manual)
        def inspect(c):
            try:
                row=listeners.get(c.id) or detect(c,old.get(c.id,{}),manual,custom,ctx)
                row["started"] = c.attrs["State"].get("StartedAt")
                row.setdefault("level",row["method"].split()[0])
                row["running"]=c.status=="running" and not c.attrs["State"].get("Paused",False)
                return row
            except Exception:
                return dict(ok=None,can=False,method="未知",note="读取失败")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(inspect,containers))
        diagnose(containers, results)
        alerts=[]
        with db:
            usage(db,now,ctx[3] if ctx and len(ctx)>3 else [])
            db.execute("DELETE FROM attempts WHERE stamp<?", (now-86400*30,))
            db.execute("DELETE FROM current")
            db.execute("DELETE FROM samples WHERE stamp<?",(now-86400*30,))
            db.execute("DELETE FROM events WHERE stamp<?",(now-86400*30,))
            for c,row in zip(containers,results):
                event=transition(old.get(c.id,{}),row,cfg,now)
                timeout = verify(db,c.id,c.name,old.get(c.id,{}),row,event,now)
                if old.get(c.id,{}).get("deadline") and not row.get("deadline"):
                    ops.record_audit(m.data,"system","recovery","重启复查",c.name,
                                     "warn" if timeout else "ok",timeout or "连续复查通过")
                if timeout and not event:
                    alerts.append(("failure",c.name,timeout))
                if event:
                    detail = " · ".join(filter(None,[row["note"],row.get("cause"),row.get("hold")]))
                    alerts.append((event,c.name,detail))
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,detail,event))
                if row["ok"] is not None and row["method"]!="仅进程" and row.get("level")!="监听":
                    db.execute("INSERT INTO samples VALUES(?,?)",(now,int(row["ok"])))
                db.execute("INSERT INTO current VALUES(?,?,?,?)",(c.id,c.name,now,json.dumps(row)))
            db.execute("UPDATE attempts SET result='replaced' WHERE result='pending' AND cid NOT IN (SELECT cid FROM current)")
            db.execute("DELETE FROM grants WHERE cid NOT IN (SELECT cid FROM current)")
        for c,row in zip(containers,results):
            allowed = db.execute("SELECT 1 FROM grants WHERE cid=? AND name=?",(c.id,c.name)).fetchone()
            reason = guard(row,cfg,bool(allowed),now)
            if reason:
                if row.get("alarm") and row.get("failed") and row.get("last")==now:
                    ops.record_audit(m.data,"system","recovery","暂缓业务重启",c.name,"warn",reason)
                continue
            if not m.operations.acquire(blocking=False):
                ops.record_audit(m.data,"system","recovery","暂缓业务重启",c.name,"warn","其他运维操作进行中")
                continue
            try:
                live=engine.containers.get(c.id)
                if (live.id!=c.id or live.name!=c.name or live.attrs["State"].get("StartedAt") != c.attrs["State"].get("StartedAt") or not eligible(live,custom)
                    or (live.attrs["State"].get("Health") or {}).get("Status")!="unhealthy"):
                    ops.record_audit(m.data,"system","recovery","取消业务重启",c.name,"warn","身份、启动时间或健康状态已变化")
                    continue
                row.update(attempted=True,restart=now,deadline=int(time.time())+(cfg["recover"]+3)*cfg["interval"]+60)
                with db:
                    db.execute("INSERT INTO attempts VALUES(?,?,'pending')",(c.id,now))
                    db.execute("UPDATE current SET payload=? WHERE cid=?",(json.dumps(row),c.id))
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,"已触发一次重启，等待连续复查","restart"))
                ops.record_audit(m.data,"system","recovery","发起业务重启",c.name,"ok","连续不健康，等待复查")
                live.restart(timeout=10)
            except Exception:
                with db:
                    row.pop("deadline",None)
                    db.execute("UPDATE attempts SET result='error' WHERE cid=? AND stamp=?",(c.id,now))
                    db.execute("UPDATE current SET payload=? WHERE cid=?",(json.dumps(row),c.id))
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,"重启或复核失败，请手动检查","failure"))
                ops.record_audit(m.data,"system","recovery","重启或复核失败",c.name,"error")
                alerts.append(("failure",c.name,"重启或复核失败，请手动检查"))
            finally:
                m.operations.release()
    for event,name,note in alerts:
        try:
            delivery.send(m,event,"业务巡检 · "+name+" · "+note)
        except Exception:
            m.app.logger.warning("业务巡检通知失败")


def loop(m):
    time.sleep(45)
    while True:
        interval=180
        try:
            scan(m)
            with closing(connect(m)) as db:
                interval=config(db)["interval"]
        except Exception as exc:
            m.app.logger.warning("业务巡检未完成 %s",type(exc).__name__)
        time.sleep(interval)


def register(m):
    from system_health import _admin

    @m.app.route("/health/business",methods=["GET","POST"])
    def business_status():
        _admin()
        with closing(connect(m)) as db:
            if request.method=="POST":
                form=request.form
                with lock, db:
                    actor=session.get("user","admin")
                    if form.get("scope")=="global":
                        if form.get("enabled") not in ("0","1"):
                            return jsonify(message="请确认全局策略"),400
                        enabled=form["enabled"]=="1"
                        ops.save_recovery_policy(m.data,{"enabled":enabled})
                        ops.record_audit(m.data,actor,"recovery","全局自动恢复","全局","ok","开启" if enabled else "关闭")
                    elif form.get("scope")=="update":
                        current=recovery.settings(m.data)
                        try:
                            recovery.save(m.data,dict(current,seconds=form["seconds"],quarantine_hours=form["quarantine_hours"],
                                                      notify="1" if current["notify"] else "0"))
                        except (ValueError,KeyError):
                            return jsonify(message="请检查观察与隔离时长"),400
                        ops.record_audit(m.data,actor,"recovery","更新观察策略","更新后","ok",
                                         form["seconds"]+" 秒 / "+form["quarantine_hours"]+" 小时")
                    elif "cid" in form:
                        cid=form["cid"]
                        r=db.execute("SELECT * FROM current WHERE cid=?",(cid,)).fetchone()
                        if form.get("allow")=="1":
                            if not r or not json.loads(r["payload"])["can"]:
                                return jsonify(message="当前容器不允许自动重启"),409
                            db.execute("REPLACE INTO grants VALUES(?,?)",(cid,r["name"]))
                        else:
                            db.execute("DELETE FROM grants WHERE cid=?",(cid,))
                        ops.record_audit(m.data,actor,"recovery","授权重启" if form.get("allow")=="1" else "撤销重启",
                                         r["name"] if r else cid[:12],"ok",cid[:12])
                    else:
                        try:
                            cfg={"enabled":form["enabled"]=="1"}
                            for k,lo,hi in [("interval",60,3600),("fail",2,10),("recover",1,10),("cooldown",5,1440)]:
                                cfg[k]=int(form[k])
                                if not lo<=cfg[k]<=hi:
                                    raise ValueError
                        except (ValueError,KeyError):
                            return jsonify(message="检查巡检周期、连续次数和冷却时间"),400
                        db.execute("REPLACE INTO config VALUES(1,?)",(json.dumps(cfg),))
                        ops.record_audit(m.data,actor,"recovery","修改业务巡检","全局","ok",json.dumps(cfg))
            grants=dict(db.execute("SELECT cid,name FROM grants"))
            rows=[dict(json.loads(r["payload"]),cid=r["cid"],name=r["name"],stamp=r["stamp"],
                       allowed=grants.get(r["cid"])==r["name"]) for r in db.execute("SELECT * FROM current ORDER BY name")]
            windows=history(db,int(time.time()))
            events=[dict(r) for r in db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 80")]
            counts=dict(db.execute("SELECT action,count(*) FROM events WHERE stamp>=? GROUP BY action",(time.time()-86400*30,)))
            policy=ops.load_recovery_policy(m.data)
            policy.pop("history",None)
            update=recovery.settings(m.data)
            update.pop("probes",None)
            cfg=config(db)
            for row in rows:
                row["advice"]=recommend(row)
                row["simulation"]=preview(row,cfg,int(time.time()))
            helpers=[dict(r) for r in db.execute("SELECT * FROM helper_usage ORDER BY stamp DESC LIMIT 20")]
            totals=[dict(db.execute("SELECT count(*) rounds,sum(total) total,sum(measured) measured,sum(cpu_us) cpu_us,max(rss_kib) rss_kib FROM helper_usage WHERE stamp>=?",(time.time()-d*86400,)).fetchone(),days=d) for d in (1,7,30)]
            return jsonify(policy=policy,update=update,helpers=helpers,totals=totals,
                           audit=ops.query_audit(m.data,category="recovery",limit=50),rows=rows,rate=windows[0]["rate"],windows=windows,events=events,counts=counts,config=config(db)),200,{"Cache-Control":"no-store"}
