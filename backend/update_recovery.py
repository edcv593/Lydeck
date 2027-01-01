"""Bounded post-deploy observation, scoped quarantine and recovery ledger."""
from contextlib import closing
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import sqlite3
import time

import smart_updates
import update_policy

DEFAULT = dict(seconds=0, quarantine_hours=24, notify=True, probes="")


def db(data):
    conn = sqlite3.connect(Path(data) / "update_recovery.sqlite", timeout=5)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, stamp INTEGER, name TEXT,
        reason TEXT, result TEXT, digest TEXT);
    CREATE TABLE IF NOT EXISTS blocks(name TEXT, ref TEXT, digest TEXT, expires INTEGER,
        PRIMARY KEY(name,ref,digest));
    """)
    return conn


def settings(data):
    if not (Path(data) / "update_recovery.sqlite").is_file():
        return DEFAULT.copy()
    with closing(db(data)) as conn:
        row = conn.execute("SELECT value FROM settings WHERE id=1").fetchone()
        return dict(DEFAULT, **json.loads(row[0])) if row else DEFAULT.copy()


def rules(text):
    entries = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([a-zA-Z0-9][\w.-]{0,127})\s+(http|tcp)\s+(\d{1,5})(?:\s+(/[\w./~-]{0,160}))?", line.strip(), re.ASCII)
        if not match:
            raise ValueError("每行填写容器名、http 或 tcp、容器端口，HTTP 可追加路径")
        name, kind, port, path = match.groups()
        if name in entries or not 1 <= int(port) <= 65535 or (kind == "tcp" and path) or (path and (".." in path or "//" in path)):
            raise ValueError("请检查重复容器名、端口或路径")
        entries[name] = kind, int(port), path or "/"
    return entries


def save(data, form):
    cfg = dict(seconds=int(form["seconds"]), quarantine_hours=int(form["quarantine_hours"]),
               notify=form.get("notify") == "1", probes=form.get("probes", "").strip())
    if not 0 <= cfg["seconds"] <= 300 or not 0 <= cfg["quarantine_hours"] <= 168 or len(cfg["probes"]) > 8192:
        raise ValueError("观察时间或隔离时间超出范围，或规则过长")
    rules(cfg["probes"])
    with closing(db(data)) as conn, conn:
        conn.execute("REPLACE INTO settings VALUES(1,?)", (json.dumps(cfg),))


def blocked(data, name, ref, digest):
    if not digest or not (Path(data) / "update_recovery.sqlite").is_file():
        return ""
    with closing(db(data)) as conn:
        row = conn.execute("SELECT expires FROM blocks WHERE name=? AND ref=? AND digest=? AND expires>?",
                           (name, ref, digest, time.time())).fetchone()
    return "失败摘要隔离中，请在系统体检核对" if row else ""


def ledger(data):
    with closing(db(data)) as conn:
        return dict(settings=settings(data), events=[dict(r) for r in conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT 100")],
            blocks=[dict(r) for r in conn.execute(
            "SELECT rowid AS id,* FROM blocks WHERE expires>? ORDER BY expires DESC", (time.time(),))])


def record(m, name, ref, digest, reason, result, isolate=True):
    try:
        cfg = settings(m.data)
        now = int(time.time())
        with closing(db(m.data)) as conn, conn:
            conn.execute("DELETE FROM events WHERE stamp<?", (now-30*86400,))
            conn.execute("DELETE FROM blocks WHERE expires<=?", (now,))
            conn.execute("INSERT INTO events(stamp,name,reason,result,digest) VALUES(?,?,?,?,?)",
                         (now, name, reason, result, digest or ""))
            if isolate and digest and cfg["quarantine_hours"]:
                conn.execute("REPLACE INTO blocks VALUES(?,?,?,?)",
                             (name, ref, digest, now+3600*cfg["quarantine_hours"]))
        import automation_ops
        automation_ops.record_audit(m.data,"system","recovery","更新恢复结果",name,"warn" if reason else "ok",result)
        if cfg["notify"] and reason:
            import delivery
            delivery.send(m, "recovered" if result == "恢复验证通过" else "failure",
                          f"故障恢复 · {name} · {reason} · {result}")
    except Exception as exc:
        m.app.logger.warning("故障恢复记录或通知失败 %s", type(exc).__name__)


class Failure(RuntimeError):
    pass


def probe(c, rule, timeout=2):
    if not rule:
        return
    kind, port, path = rule
    nets = c.attrs.get("NetworkSettings", {}).get("Networks", {})
    for net in nets.values():
        try:
            addr = ipaddress.IPv4Address(net.get("IPAddress"))
        except ValueError:
            continue
        if not any(addr in ipaddress.ip_network(network) for network in ("10.0.0.0/8","172.16.0.0/12","192.168.0.0/16")):
            continue
        try:
            if kind == "tcp":
                with socket.create_connection((str(addr), port), timeout=timeout):
                    return
            with closing(http.client.HTTPConnection(str(addr), port, timeout=timeout)) as client:
                client.request("GET", path)
                status = client.getresponse().status
                if 200 <= status < 400:
                    return
                raise Failure(f"HTTP 状态 {status}")
        except (OSError, http.client.HTTPException):
            continue
    raise Failure(kind.upper()+" 探测失败，请核对网络与容器端口")


def diagnose(c, initial=None):
    state = c.attrs.get("State") or {}
    if state.get("OOMKilled") is True:
        return "内存不足 OOM"
    count = c.attrs.get("RestartCount", 0)
    if state.get("Restarting") is True or (initial is not None and count > initial):
        return "容器重启循环" if count >= 3 else "容器意外重启"
    if state.get("Running") is False or c.status in ("dead", "exited"):
        return "容器退出，退出码 " + str(state.get("ExitCode", "未知"))
    if (state.get("Health") or {}).get("Status") == "unhealthy":
        return "Docker 健康检查失败"
    return ""


def prepare(data, containers):
    cfg = settings(data)
    if not cfg["seconds"]:
        return None
    policy = update_policy.load_policy(data)
    probes = rules(cfg["probes"])
    if any(smart_updates.risk(c)[0] == "高" or update_policy.database_image(
            c.attrs["Config"]["Image"], policy.get("database_images")) for c in containers.values()):
        return None
    selected = {key: probes.get(c.name) for key, c in containers.items()}
    for key, c in containers.items():
        probe(c, selected[key])
    return cfg["seconds"], selected


def observe(containers, watch, restored=False):
    if not watch:
        return
    seconds, selected = watch
    deadline = time.monotonic() + (min(seconds, 10) if restored else seconds)
    strikes = {}
    while True:
        for key, rule in selected.items():
            c = containers[key]
            try:
                c.reload()
            except Exception as exc:
                raise Failure("无法复查容器状态") from exc
            bad = diagnose(c, None if restored else 0)
            if bad:
                raise Failure(bad)
            try:
                if c.status != "running" or (c.attrs["State"].get("Health") or {}).get("Status","healthy") != "healthy":
                    raise Failure("服务尚未就绪")
                probe(c, rule)
                strikes[key] = 0
            except Failure:
                strikes[key] = strikes.get(key, 0)+1
                if strikes[key] >= 2 and (not restored or time.monotonic() >= deadline):
                    raise
        left = deadline-time.monotonic()
        if left <= 0:
            if any(strikes.values()):
                raise Failure("观察期结束时服务未就绪")
            return
        time.sleep(min(3, max(1, left)))
