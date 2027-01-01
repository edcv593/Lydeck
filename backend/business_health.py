"""Local business probes and explicitly authorised restarts."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sqlite3
import time
import threading

from flask import request, jsonify
import delivery
import smart_updates
import takeover
import update_policy
import update_recovery as recovery

DEFAULT = {"enabled": True, "interval":180, "fail":3, "recover":2, "cooldown":30}
TEMPLATES = {"ntfy": ("http",80,"/v1/health"), "bark-server":("http",8080,"/ping"),
             "komari":("http",25774,"/"), "vaultwarden":("http",80,"/alive"),
             "stirling-pdf":("http",8080,"/"), "nginx":("http",80,"/"),
             "lydeck-cloud-relay":("http",8080,"/health")}
lock = threading.Lock()


def connect(m):
    db = sqlite3.connect(Path(m.data)/"business_health.sqlite", timeout=8)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, payload TEXT);
    CREATE TABLE IF NOT EXISTS grants(cid TEXT PRIMARY KEY, name TEXT);
    CREATE TABLE IF NOT EXISTS current(cid TEXT PRIMARY KEY, name TEXT, stamp INTEGER, payload TEXT);
    CREATE TABLE IF NOT EXISTS samples(stamp INTEGER, ok INTEGER);
    CREATE INDEX IF NOT EXISTS sample_time ON samples(stamp);
    CREATE TABLE IF NOT EXISTS events(stamp INTEGER,name TEXT,detail TEXT,action TEXT);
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


def detect(c, prev, manual, custom):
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
    rule = manual.get(c.name) or prev.get("rule") or TEMPLATES.get(image)
    if not rule and not native:
        ports = [int(p.split("/")[0]) for p,v in (c.attrs["NetworkSettings"].get("Ports") or {}).items()
                 if p.endswith("/tcp") and v]
        if len(ports)==1:
            rule = ("tcp",ports[0],"/")
    if rule and (not native or c.name in manual):
        try:
            recovery.probe(c,rule,timeout=5)
            result.update(rule=rule, method=rule[0].upper()+" "+str(rule[1]), ok=result["ok"] is not False,
                          note="探测通过" if result["ok"] is not False else "Docker 异常")
        except recovery.Failure as exc:
            result["note"]=str(exc)
            if prev.get("rule")==list(rule) or c.name in manual:
                result.update(rule=rule,method=rule[0].upper()+" "+str(rule[1]),ok=False)
            else:
                result["note"]="首次探测未通过，未启用告警"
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
    row["docker_fail"]=old.get("docker_fail",0)+1 if row.get("unhealthy") else 0
    row.update(failed=failed,good=good,alarm=alarm,last=now if event else old.get("last",0),
               attempted=False if event=="recovered" else old.get("attempted",False),
               restart=old.get("restart",0))
    return event


def scan(m):
    with lock, closing(connect(m)) as db, closing(m.docker.from_env(timeout=12)) as engine:
        cfg=config(db)
        if not cfg["enabled"]:
            return
        now=int(time.time())
        old={r["cid"]:json.loads(r["payload"]) for r in db.execute("SELECT * FROM current")}
        manual=recovery.rules(recovery.settings(m.data)["probes"])
        custom=update_policy.load_policy(m.data).get("database_images",[])
        containers=engine.containers.list(all=True)
        def inspect(c):
            try:
                return detect(c,old.get(c.id,{}),manual,custom)
            except Exception:
                return dict(ok=None,can=False,method="未知",note="读取失败")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(inspect,containers))
        alerts=[]
        with db:
            db.execute("DELETE FROM current")
            db.execute("DELETE FROM samples WHERE stamp<?",(now-86400*30,))
            db.execute("DELETE FROM events WHERE stamp<?",(now-86400*30,))
            for c,row in zip(containers,results):
                event=transition(old.get(c.id,{}),row,cfg,now)
                if event=="recovered" and old.get(c.id,{}).get("attempted"):
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,"重启后连续复查通过","verified"))
                if event:
                    alerts.append((event,c.name,row["note"]))
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,row["note"],event))
                if row["ok"] is not None:
                    db.execute("INSERT INTO samples VALUES(?,?)",(now,int(row["ok"])))
                db.execute("INSERT INTO current VALUES(?,?,?,?)",(c.id,c.name,now,json.dumps(row)))
            db.execute("DELETE FROM grants WHERE cid NOT IN (SELECT cid FROM current)")
        for c,row in zip(containers,results):
            if not (row["can"] and row["alarm"] and row["docker_fail"]>=cfg["fail"]
                    and not row["attempted"] and now-row["restart"]>=3600):
                continue
            if not db.execute("SELECT 1 FROM grants WHERE cid=? AND name=?",(c.id,c.name)).fetchone():
                continue
            if not m.operations.acquire(blocking=False):
                continue
            try:
                live=engine.containers.get(c.id)
                if (live.name!=c.name or not eligible(live,custom)
                    or (live.attrs["State"].get("Health") or {}).get("Status")!="unhealthy"):
                    continue
                row.update(attempted=True,restart=now)
                with db:
                    db.execute("UPDATE current SET payload=? WHERE cid=?",(json.dumps(row),c.id))
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,"已触发一次重启，等待连续复查","restart"))
                live.restart(timeout=10)
            except Exception:
                with db:
                    db.execute("INSERT INTO events VALUES(?,?,?,?)",(now,c.name,"重启或复核失败，请手动检查","failure"))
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
                    if "cid" in form:
                        cid=form["cid"]
                        db.execute("DELETE FROM grants WHERE cid=?",(cid,))
                        if form.get("allow")=="1":
                            r=db.execute("SELECT * FROM current WHERE cid=?",(cid,)).fetchone()
                            if not r or not json.loads(r["payload"])["can"]:
                                return jsonify(message="当前容器不允许自动重启"),409
                            db.execute("INSERT INTO grants VALUES(?,?)",(cid,r["name"]))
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
            grants={r[0] for r in db.execute("SELECT cid FROM grants")}
            rows=[dict(json.loads(r["payload"]),cid=r["cid"],name=r["name"],stamp=r["stamp"],
                       allowed=r["cid"] in grants) for r in db.execute("SELECT * FROM current ORDER BY name")]
            rate=db.execute("SELECT avg(ok) FROM samples WHERE stamp>=?",(time.time()-86400,)).fetchone()[0]
            events=[dict(r) for r in db.execute("SELECT * FROM events ORDER BY rowid DESC LIMIT 80")]
            counts=dict(db.execute("SELECT action,count(*) FROM events WHERE stamp>=? GROUP BY action",(time.time()-86400*30,)))
            return jsonify(rows=rows,rate=rate,events=events,counts=counts,config=config(db)),200,{"Cache-Control":"no-store"}
