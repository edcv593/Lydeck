"""Local Linux host measurements. One sampler per single-worker panel."""
from collections import deque
from contextlib import closing
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
import brand

WINDOWS = {"live":(300,5), "1h":(3600,60), "24h":(86400,600), "7d":(604800,3600)}
METRICS = ("cpu","memory","disk")
DEFAULT_THRESHOLDS = {"cpu": 90, "memory": 90, "disk": 90}
THRESHOLD_MIN, THRESHOLD_MAX = 50, 99


def load_thresholds(data):
    path = Path(data) / "monitor-thresholds.json"
    result = dict(DEFAULT_THRESHOLDS)
    if not path.exists():
        return result
    try:
        raw = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return result
    if isinstance(raw, dict):
        for key in METRICS:
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and THRESHOLD_MIN <= val <= THRESHOLD_MAX:
                result[key] = val
    return result


def save_thresholds(data, values):
    if not isinstance(values, dict):
        raise ValueError("请提交 CPU、内存和磁盘阈值")
    cleaned = {}
    for key in METRICS:
        raw = values.get(key)
        if not isinstance(raw, (str, int)):
            raise ValueError(f"{key} 阈值必须为整数")
        try:
            num = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 阈值必须为整数")
        if isinstance(raw, bool) or not (THRESHOLD_MIN <= num <= THRESHOLD_MAX):
            raise ValueError(f"{key} 阈值须在 {THRESHOLD_MIN}–{THRESHOLD_MAX}% 之间")
        cleaned[key] = num
    folder = Path(data)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "monitor-thresholds.json"
    with tempfile.NamedTemporaryFile(dir=folder, delete=False, mode="w", encoding="utf8") as tmp:
        json.dump(cleaned, tmp)
    os.replace(tmp.name, path)
    return cleaned


def percentage(pair):
    if pair and pair[1]>0 and 0<=pair[0]<=pair[1]:
        return round(pair[0]*100/pair[1], 2)


def net_rate(previous, current, elapsed):
    if not previous or not current or elapsed <= 0 or elapsed > 15:
        return None
    rx = current[0] - previous[0]
    tx = current[1] - previous[1]
    if rx < 0 or tx < 0:
        return None
    return [round(rx / elapsed, 1), round(tx / elapsed, 1)]


def cpu_percent(previous, current):
    if not previous or not current:
        return None
    total=current[0]-previous[0]
    idle=current[1]-previous[1]
    return percentage((total-idle,total))


def system_details():
    result={}
    try:
        result["uptime"]=int(float(Path("/proc/uptime").read_text().split()[0]))
        result["load"]=[float(x) for x in Path("/proc/loadavg").read_text().split()[:3]]
    except (OSError,ValueError,IndexError):
        pass
    return result


_EXITED_RE = re.compile(r"Exited\s*\((\d+)\)\s*(.*)", re.I)
_RECENT_EXIT_RE = re.compile(r"(?:less than a second|second|minute)", re.I)
_OOM_WINDOW_RE = re.compile(r"(?:less than a second|second|minute|hour)", re.I)


def fleet(containers):
    alerts=[]
    for c in containers:
        state=c.get("State")
        status_text=c.get("Status") or ""
        reason={"dead":"容器失效","restarting":"反复重启"}.get(state)
        if state=="running" and "(unhealthy)" in status_text:
            reason="健康检查失败"
        elif state=="exited":
            m=_EXITED_RE.search(status_text)
            if m:
                code=int(m.group(1))
                ago=m.group(2) or ""
                if code==137 and (not ago or _OOM_WINDOW_RE.search(ago)):
                    reason="疑似 OOM / 强制终止 (退出码 137)"
                elif code not in (0, 143) and (not ago or _RECENT_EXIT_RE.search(ago)):
                    reason=f"异常退出 (退出码 {code})"
        if reason:
            alerts.append(dict(name=(c.get("Names") or [c["Id"][:12]])[0].lstrip("/"),
                               id=c["Id"],reason=reason))
    return dict(alerts=alerts,counts=[len(containers),sum(c["State"]=="running" for c in containers),
                  sum(c["State"] in ("dead","exited") for c in containers)])


class Monitor:
    def __init__(self,data,read):
        self.data=Path(data)
        self.path=self.data/"metrics.sqlite"
        self.read=read
        self.lock=threading.RLock()
        self.last={}
        self.live=deque(maxlen=61)
        self.pending=[]
        self.error=False

    def start(self):
        def loop():
            while True:
                try:
                    self.sample()
                except Exception:
                    logging.exception("Host monitor sampling failed")
                time.sleep(5)
        threading.Thread(target=loop,daemon=True,name="host-monitor").start()

    def sample(self,now=None):
        now=int(time.time() if now is None else now)
        raw=self.read()
        with self.lock:
            old=self.last
            if old and now<=old["time"]:
                return
            cpu=cpu_percent(old.get("cpu"),raw.get("cpu")) if old and now-old["time"]<=15 else None
            values=[cpu,percentage(raw.get("memory")),percentage(raw.get("disk"))]
            nrate=net_rate(old.get("net"),raw.get("net"),now-old["time"]) if old else None
            self.last=dict(raw,time=now,percent=values,net_rate=nrate)
            self.live.append((now,*values))
            if self.pending and self.pending[0][0]//60!=now//60:
                try:
                    self.flush(now)
                    self.error=False
                except (sqlite3.Error,OSError):
                    if not self.error:
                        logging.warning("Cannot write resource history")
                    self.error=True
                self.pending.clear()
            self.pending.append((now,*values))

    def flush(self,now):
        with closing(brand.connect_db(self.path,timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS samples(t INTEGER PRIMARY KEY,cpu REAL,memory REAL,disk REAL)")
            db.executemany("INSERT OR IGNORE INTO samples VALUES(?,?,?,?)",self.pending)
            db.execute("DELETE FROM samples WHERE t<=?",(now-604800,))

    def snapshot(self,window,now=None):
        now=int(time.time() if now is None else now)
        seconds,step=WINDOWS[window]
        with self.lock:
            if not self.last:
                self.sample(now)
            result=dict(self.last,now=now,step=step,seconds=seconds,history_error=self.error)
            live=list(self.live)
            pending=list(self.pending)
        thresholds=load_thresholds(self.data)
        alerts=[]
        for i,(label,threshold,count) in enumerate([
            ("CPU",thresholds["cpu"],12),
            ("内存",thresholds["memory"],12),
            ("数据分区",thresholds["disk"],1),
        ]):
            tail=live[-count:]
            if (len(tail)==count and now-tail[-1][0]<15 and
                    all(v[i+1] is not None and v[i+1]>=threshold for v in tail) and
                    all(b[0]-a[0]<=8 for a,b in zip(tail,tail[1:]))):
                alerts.append(f"{label}使用率达到 {threshold}%" + ("（连续 12 次采样）" if count>1 else ""))
        result["alerts"]=alerts
        result["thresholds"]=thresholds
        if window=="live":
            result["points"]=[[*v,*v[1:]] for v in live if v[0]>now-seconds]
            return result
        rows=[]
        if self.path.exists():
            try:
                with closing(brand.connect_db(self.path,timeout=2)) as db:
                    rows=db.execute("""SELECT max(t),round(avg(cpu),2),round(avg(memory),2),
                        round(avg(disk),2),max(cpu),max(memory),max(disk) FROM samples
                        WHERE t>? AND t<=? GROUP BY t/? ORDER BY 1""",(now-seconds,now,step)).fetchall()
            except sqlite3.Error:
                result["history_error"]=True
        # Show the unfinished minute separately, never fabricate points across downtime.
        if pending and pending[-1][0]>now-seconds:
            columns=[[v[i] for v in pending if v[i] is not None] for i in (1,2,3)]
            rows.append([pending[-1][0],*[round(sum(v)/len(v),2) if v else None for v in columns],
                         *[max(v) if v else None for v in columns]])
        result["points"]=rows
        return result
