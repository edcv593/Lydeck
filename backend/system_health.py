"""On-demand and scheduled local health report, 30-day history, and anomaly/recovery alerts."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from flask import abort, g, jsonify, render_template, request, session

import adoption_health
import automation_ops
import delivery
import discovery
import multi_host
import runtime_logs
import update_policy

SCHEDULE_FILE = "health-schedule.json"
ALERT_STATE_FILE = "health-alert-state.json"
HISTORY_DB = "health-history.sqlite"
ALLOWED_INTERVALS = (1, 6, 12, 24)
DEFAULT_SCHEDULE = {"enabled": True, "interval_hours": 6, "cooldown_hours": 24, "notify": True}
HISTORY_RETENTION_DAYS = 30


def _admin():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def load_schedule(data_dir):
    cfg = dict(DEFAULT_SCHEDULE)
    path = Path(data_dir) / SCHEDULE_FILE
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("enabled"), bool):
        cfg["enabled"] = raw["enabled"]
    if isinstance(raw.get("notify"), bool):
        cfg["notify"] = raw["notify"]
    try:
        iv = int(raw.get("interval_hours", cfg["interval_hours"]))
        if iv in ALLOWED_INTERVALS:
            cfg["interval_hours"] = iv
    except (TypeError, ValueError):
        pass
    try:
        cd = int(raw.get("cooldown_hours", cfg["cooldown_hours"]))
        if 1 <= cd <= 168:
            cfg["cooldown_hours"] = cd
    except (TypeError, ValueError):
        pass
    return cfg


def save_schedule(data_dir, values):
    cur = load_schedule(data_dir)
    if not isinstance(values, dict):
        raise ValueError("配置格式无效")
    if "enabled" in values:
        v = values["enabled"]
        cur["enabled"] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    if "notify" in values:
        v = values["notify"]
        cur["notify"] = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
    if "interval_hours" in values and str(values["interval_hours"]).strip() != "":
        try:
            iv = int(values["interval_hours"])
        except (TypeError, ValueError):
            raise ValueError("巡检周期必须是 1、6、12 或 24 小时")
        if iv not in ALLOWED_INTERVALS:
            raise ValueError("巡检周期必须是 1、6、12 或 24 小时")
        cur["interval_hours"] = iv
    if "cooldown_hours" in values and str(values["cooldown_hours"]).strip() != "":
        try:
            cd = int(values["cooldown_hours"])
        except (TypeError, ValueError):
            raise ValueError("告警冷却时间必须是 1–168 小时")
        if not (1 <= cd <= 168):
            raise ValueError("告警冷却时间必须是 1–168 小时")
        cur["cooldown_hours"] = cd
    _atomic_write_json(Path(data_dir) / SCHEDULE_FILE, cur)
    return cur


def _load_alert_state(data_dir):
    path = Path(data_dir) / ALERT_STATE_FILE
    if not path.is_file():
        return {"active": {}, "last_run": 0}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "active": raw.get("active") if isinstance(raw.get("active"), dict) else {},
                "last_run": int(raw.get("last_run") or 0),
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"active": {}, "last_run": 0}


def _save_alert_state(data_dir, state):
    _atomic_write_json(Path(data_dir) / ALERT_STATE_FILE, state)


def _backup_size(root):
    # Never scan symlink targets or other mounted filesystems. Bound the cost on NAS.
    if root.is_symlink():
        return 0, False
    if not root.exists():
        return 0, True
    deadline = time.monotonic() + 1.5
    pending = [root]
    device = root.stat().st_dev
    count = size = 0
    exact = True
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                count += 1
                if count > 30000 or time.monotonic() > deadline:
                    return size, False
                if entry.is_symlink():
                    continue
                stat = entry.stat(follow_symlinks=False)
                if stat.st_dev != device:
                    exact = False
                elif entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    size += stat.st_size
    return size, exact


def _storage(m):
    disk = shutil.disk_usage(m.data)
    size, exact = _backup_size(m.data / "backups")
    with m.status_db() as conn:
        failed = [p for p, in conn.execute("SELECT project FROM backup_settings WHERE state LIKE '%失败%'")]
        count, latest = conn.execute("SELECT count(*),max(created) FROM backups").fetchone()
        overdue = [p for p, in conn.execute(
            "SELECT project FROM backup_plans WHERE hours>0 AND next_run>0 AND next_run<?",
            (int(time.time()) - 3600,))]
    return dict(free=disk.free, total=disk.total, size=size, exact=exact,
                count=count, latest=latest, failed=failed, overdue=overdue)


def _delivery(m, now):
    path = m.data / "delivery.sqlite"
    rows = []
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("""SELECT channel, sum(ok=1), sum(ok=0), sum(ok IS NULL), max(stamp)
                                 FROM attempts WHERE stamp>=? GROUP BY channel ORDER BY channel""",
                              (now - 86400,)).fetchall()
    return [dict(channel=channel, sent=sent or 0, failed=failed or 0, skipped=skipped, last=stamp)
            for channel, sent, failed, skipped, stamp in rows]


def _schedule(m):
    policy = update_policy.load_policy(m.data)
    now = update_policy.panel_now(m.data)
    enabled = policy["auto_update_enabled"]
    upcoming = update_policy.next_run(policy["schedule_cron"], now) if enabled else None
    tasks = [t for t in automation_ops.load_tasks(m.data) if t.get("enabled")]
    return dict(enabled=enabled, adopted=enabled and policy["auto_adopted"],
                zone=str(now.tzinfo), upcoming=upcoming, latest=runtime_logs.latest_schedule(m.data),
                active=m.schedule_status.get("result") == "正在检查", tasks=len(tasks),
                failed=[t.get("name", "") for t in tasks if t.get("last_status") == "失败"])


def _orphans(conn, containers):
    if not containers:
        # A temporarily empty engine is not proof that every record is obsolete.
        return [], []
    ids = {c.id for c in containers}
    names = {c.name for c in containers}
    return ([cid for cid, in conn.execute("SELECT cid FROM version_cache") if cid not in ids],
            [name for name, in conn.execute("SELECT name FROM checks") if name not in names])


def _images(m, containers):
    stats = dict(statuses=[], local=0, paused=0, pending=0, updates=0, errors=[])
    with m.status_db() as conn:
        entries = discovery.cache(conn)
        base = discovery.period(conn)
        stats["orphans"] = sum(map(len, _orphans(conn, containers)))
        for c in containers:
            info = discovery.scan_info(conn, c)
            skip = info["skip"]
            item = dict(name=c.name, mode=info["mode"], reason=info["reason"],
                        ref=(c.attrs.get("Config") or {}).get("Image",""), state="pending")
            stats["statuses"].append(item)
            if skip:
                item["state"] = {"本地镜像":"build", "仅本地管理":"local", "已暂停检测":"paused"}.get(skip,"uncertain")
                if item["state"] != "uncertain":
                    stats["paused" if item["state"] == "paused" else "local"] += 1
                continue
            cached = entries.get(c.id)
            if not cached or not cached[1]:
                stats["pending"] += 1
                continue
            ref, stamp, result, _ = cached
            if result.get("failed") or result.get("failure") or result.get("tag_failure"):
                item["state"] = "failed"
                stats["errors"].append(dict(name=c.name, stamp=stamp, retry=discovery.next_time(ref, stamp, result, base),
                    code=result.get("error_code") or result.get("tag_error_code") or "unknown",
                    good=(result.get("last_good") or {}).get("stamp")))
            elif result.get("kind") in ("same", "upgrade", "both") or result.get("state") == "有更新":
                item["state"] = "update"
                stats["updates"] += 1
            else:
                item["state"] = "latest"
    return stats


def _containers(containers):
    problems = []
    running = 0
    for c in containers:
        state = c.attrs.get("State") or {}
        running += int(c.status == "running")
        if c.status in ("dead", "restarting") or (state.get("Health") or {}).get("Status") == "unhealthy":
            problems.append(c.name)
        elif c.status == "exited" and state.get("ExitCode"):
            problems.append(c.name)
    return dict(total=len(containers), running=running, problems=problems)


def _nodes(m):
    remote = [n for n in multi_host.list_nodes(m.data) if not n.get("is_local")]
    online = [n.get("name") or n.get("id") for n in remote if n.get("status") == "online"]
    offline = [
        n.get("name") or n.get("id")
        for n in remote
        if n.get("status") in ("offline", "timeout", "error", "unauthorized")
    ]
    pending = [
        n.get("name") or n.get("id")
        for n in remote
        if n.get("status") not in ("online", "offline", "timeout", "error", "unauthorized")
    ]
    return dict(total=len(remote), online=len(online), offline=offline, pending=pending)


def evaluate_issues(rpt):
    """Extract normalized active anomaly keys and concise descriptions from a health report."""
    issues = {}
    if not isinstance(rpt, dict):
        return issues
    errs = set(rpt.get("errors") or [])
    if "containers" in errs:
        issues["docker_down"] = "无法连接本机 Docker 守护进程"
    c = rpt.get("containers")
    if isinstance(c, dict) and c.get("problems"):
        names = "、".join(str(x) for x in c["problems"][:6])
        more = f" 等 {len(c['problems'])} 个" if len(c["problems"]) > 6 else ""
        issues["containers"] = f"异常容器：{names}{more}"
    s = rpt.get("storage")
    if isinstance(s, dict):
        total = max(int(s.get("total") or 0), 1)
        free = max(int(s.get("free") or 0), 0)
        used_pct = round(100 * (total - free) / total)
        if used_pct >= 90:
            issues["storage_disk"] = f"面板数据盘使用率达 {used_pct}%"
        if s.get("failed"):
            issues["storage_backup"] = f"项目备份失败：{'、'.join(s['failed'][:5])}"
        elif s.get("overdue"):
            issues["storage_backup"] = f"定时备份超时未执行：{'、'.join(s['overdue'][:5])}"
    sch = rpt.get("schedule")
    if isinstance(sch, dict):
        if sch.get("failed"):
            issues["schedule"] = f"自动化任务失败：{'、'.join(sch['failed'][:5])}"
        elif (sch.get("latest") or {}).get("failures"):
            issues["schedule"] = f"定时镜像检查存在 {sch['latest']['failures']} 项失败"
    dlv = rpt.get("delivery")
    if isinstance(dlv, list):
        failed_chs = [f"{d.get('channel')}({d.get('failed')}次)" for d in dlv if int(d.get("failed") or 0) > 0]
        if failed_chs:
            issues["delivery"] = f"近 24h 通知投递失败：{'、'.join(failed_chs)}"
    img = rpt.get("images")
    if isinstance(img, dict) and img.get("errors"):
        issues["images"] = f"镜像检测异常 {len(img['errors'])} 项"
    ad = rpt.get("adoptions")
    if isinstance(ad, list) and ad:
        issues["adoptions"] = f"{len(ad)} 条容器接管记录发生漂移需核对"
    nd = rpt.get("nodes")
    if isinstance(nd, dict) and nd.get("offline"):
        issues["nodes"] = f"远程节点离线：{'、'.join(nd['offline'][:6])}"
    return issues


def _init_history_db(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            stamp INTEGER NOT NULL,
            trigger TEXT NOT NULL,
            issues_count INTEGER NOT NULL,
            issue_keys TEXT NOT NULL,
            summary TEXT NOT NULL,
            disk_pct INTEGER NOT NULL DEFAULT 0,
            containers_running INTEGER NOT NULL DEFAULT 0,
            containers_total INTEGER NOT NULL DEFAULT 0,
            problems_count INTEGER NOT NULL DEFAULT 0,
            nodes_offline INTEGER NOT NULL DEFAULT 0
        )"""
    )


def record_history(data_dir, rpt, trigger="scheduled", now=None):
    ts = int(now if now is not None else (rpt.get("stamp") if isinstance(rpt, dict) else time.time()))
    issues = evaluate_issues(rpt)
    s = rpt.get("storage") if isinstance(rpt, dict) and isinstance(rpt.get("storage"), dict) else {}
    total = max(int(s.get("total") or 0), 1)
    free = max(int(s.get("free") or 0), 0)
    disk_pct = round(100 * (total - free) / total) if s.get("total") else 0
    c = rpt.get("containers") if isinstance(rpt, dict) and isinstance(rpt.get("containers"), dict) else {}
    nd = rpt.get("nodes") if isinstance(rpt, dict) and isinstance(rpt.get("nodes"), dict) else {}
    summary = "；".join(issues.values())[:300] if issues else "全部体检项正常"
    path = Path(data_dir) / HISTORY_DB
    try:
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            _init_history_db(db)
            db.execute(
                """INSERT INTO runs(stamp,trigger,issues_count,issue_keys,summary,disk_pct,
                                    containers_running,containers_total,problems_count,nodes_offline)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    ts,
                    str(trigger or "scheduled")[:16],
                    len(issues),
                    ",".join(sorted(issues.keys())),
                    summary,
                    disk_pct,
                    int(c.get("running") or 0),
                    int(c.get("total") or 0),
                    len(c.get("problems") or []),
                    len(nd.get("offline") or []),
                ),
            )
            cutoff = ts - HISTORY_RETENTION_DAYS * 86400
            db.execute("DELETE FROM runs WHERE stamp < ?", (cutoff,))
            db.execute("DELETE FROM runs WHERE id <= (SELECT max(id) - 500 FROM runs)")
    except (sqlite3.Error, OSError):
        pass
    return issues, summary


def load_history(data_dir, limit=30):
    path = Path(data_dir) / HISTORY_DB
    if not path.is_file():
        return []
    lim = max(1, min(200, int(limit or 30)))
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                """SELECT stamp,trigger,issues_count,issue_keys,summary,disk_pct,
                          containers_running,containers_total,problems_count,nodes_offline
                   FROM runs ORDER BY id DESC LIMIT ?""",
                (lim,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    keys = (
        "stamp", "trigger", "issues_count", "issue_keys", "summary",
        "disk_pct", "containers_running", "containers_total", "problems_count", "nodes_offline",
    )
    return [dict(zip(keys, r)) for r in rows]


def run_scheduled_check(m, trigger="scheduled", now=None):
    """Execute health check, store 30-day history, and emit cooled-down anomaly/recovery alerts."""
    ts = int(now if now is not None else time.time())
    cfg = load_schedule(m.data)
    rpt = report(m)
    rpt["stamp"] = ts
    issues, summary = record_history(m.data, rpt, trigger=trigger, now=ts)

    state = _load_alert_state(m.data)
    prev_active = dict(state.get("active") or {})
    cooldown_sec = int(cfg.get("cooldown_hours", 24)) * 3600

    due_alerts = []
    next_active = {}
    for key, detail in issues.items():
        old = prev_active.get(key)
        last_notified = int(old.get("notified_at") or 0) if isinstance(old, dict) else 0
        if not old or (ts - last_notified) >= cooldown_sec:
            due_alerts.append(detail)
            next_active[key] = {"detail": detail, "notified_at": ts}
        else:
            next_active[key] = {"detail": detail, "notified_at": last_notified}

    recovered = []
    for key, old in prev_active.items():
        if key not in issues:
            old_detail = old.get("detail") if isinstance(old, dict) else str(old)
            recovered.append(old_detail or key)

    notified = []
    if cfg.get("notify", True):
        if due_alerts:
            body = f"定期系统体检发现 {len(due_alerts)} 项异常：\n" + "\n".join(f"• {x}" for x in due_alerts)
            try:
                delivery.send(m, "failure", body)
                notified.append("failure")
            except Exception:
                pass
        if recovered:
            body = f"系统体检 {len(recovered)} 项异常已恢复：\n" + "\n".join(f"• {x}" for x in recovered)
            try:
                delivery.send(m, "recovered", body)
                notified.append("recovered")
            except Exception:
                pass

    state["active"] = next_active
    state["last_run"] = ts
    try:
        _save_alert_state(m.data, state)
    except OSError:
        pass
    runtime_logs._record(
        m.data,
        "system",
        "warn" if issues else "ok",
        "定时系统体检" if trigger == "scheduled" else "手动记录体检",
        summary,
    )
    return {
        "stamp": ts,
        "trigger": trigger,
        "issues_count": len(issues),
        "issues": issues,
        "due_alerts": due_alerts,
        "recovered": recovered,
        "notified": notified,
        "summary": summary,
        "report": rpt,
    }


def scheduler_loop(m):
    while True:
        time.sleep(60)
        try:
            cfg = load_schedule(m.data)
            if not cfg.get("enabled", True):
                continue
            state = _load_alert_state(m.data)
            now = int(time.time())
            interval_sec = int(cfg.get("interval_hours", 6)) * 3600
            if now - int(state.get("last_run") or 0) >= interval_sec:
                run_scheduled_check(m, trigger="scheduled", now=now)
        except Exception as exc:
            m.app.logger.warning("定时系统体检执行异常 %s", type(exc).__name__)


def report(m):
    now = int(time.time())
    result = {"stamp": now, "errors": []}

    def collect(key, fn):
        try:
            result[key] = fn()
        except Exception as exc:
            # Independent probes must not suppress the rest of the report.
            m.app.logger.warning("体检读取失败 %s %s", key, type(exc).__name__)
            result["errors"].append(key)

    collect("storage", lambda: _storage(m))
    collect("delivery", lambda: _delivery(m, now))
    collect("schedule", lambda: _schedule(m))
    collect("nodes", lambda: _nodes(m))
    try:
        with closing(m.docker.from_env(timeout=8)) as client:
            containers = client.containers.list(all=True)
            collect("containers", lambda: _containers(containers))
            collect("images", lambda: _images(m, containers))
            collect("identity", lambda: adoption_health.settings(m))
            collect("adoptions", lambda: adoption_health.scan(m, client, containers))
    except Exception as exc:
        m.app.logger.warning("体检无法读取 Docker %s", type(exc).__name__)
        result["errors"].extend(["containers", "images", "adoptions"])
    return result


def _schedule_payload(data_dir):
    cfg = load_schedule(data_dir)
    st = _load_alert_state(data_dir)
    last_run = int(st.get("last_run") or 0)
    next_run = (last_run + int(cfg["interval_hours"]) * 3600) if (cfg["enabled"] and last_run) else 0
    return {
        "config": cfg,
        "last_run": last_run,
        "next_run": next_run,
        "active_alerts": st.get("active") or {},
        "history": load_history(data_dir, limit=30),
    }


def register(m):
    @m.app.get("/health")
    def system_health_page():
        _admin()
        return render_template("system_health.html", panel_revision=m.panel_revision)

    @m.app.get("/health/report")
    def system_health_report():
        _admin()
        return jsonify(report(m)), 200, {"Cache-Control": "no-store"}

    @m.app.route("/health/recovery", methods=["GET","POST"])
    def recovery_center():
        _admin()
        import update_recovery as rc
        from contextlib import closing
        if request.method == "POST":
            try:
                if "release" in request.form:
                    with closing(rc.db(m.data)) as conn, conn:
                        conn.execute("DELETE FROM blocks WHERE rowid=? AND digest=? AND name=? AND expires=?",
                                     (int(request.form["release"]), request.form["digest"],
                                      request.form["name"], int(request.form["expires"])))
                else:
                    rc.save(m.data, request.form)
                automation_ops.record_audit(m.data, session.get("user","admin"), "recovery",
                                            "请求解除镜像隔离" if "release" in request.form else "修改更新后保护",
                                            request.form.get("name","全局"))
            except (KeyError, ValueError):
                return jsonify(message="检查观察秒数、隔离时长及探测格式，每个容器只允许一条规则"), 400
        return jsonify(rc.ledger(m.data)), 200, {"Cache-Control":"no-store"}

    @m.app.get("/health/schedule")
    def system_health_schedule_get():
        _admin()
        return jsonify(ok=True, **_schedule_payload(m.data)), 200, {"Cache-Control": "no-store"}

    @m.app.post("/health/schedule")
    def system_health_schedule_post():
        _admin()
        raw = request.get_json(silent=True) if request.is_json else None
        payload = raw if isinstance(raw, dict) else dict(request.form)
        run_now = str(payload.get("run_now") or "").strip().lower() in ("1", "true", "yes")
        try:
            if any(k in payload for k in ("enabled", "interval_hours", "cooldown_hours", "notify")):
                save_schedule(m.data, payload)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        run_result = None
        if run_now:
            run_result = run_scheduled_check(m, trigger="manual")
        actor = getattr(g, "current_user", None) or session.get("username")
        automation_ops.record_audit(
            m.data,
            actor,
            "system",
            "手动记录系统体检" if run_now else "更新定时体检策略",
            detail=run_result["summary"] if run_result else json.dumps(load_schedule(m.data), ensure_ascii=False),
        )
        out = {"ok": True, "message": "已完成体检并写入 30 天历史" if run_now else "定时体检策略已保存", **_schedule_payload(m.data)}
        if run_result:
            out["run"] = {k: v for k, v in run_result.items() if k != "report"}
        return jsonify(**out)

    @m.app.post("/health/cache/cleanup")
    def system_health_cleanup():
        _admin()
        if not m.operations.acquire(blocking=False):
            return jsonify(message="有其他操作正在执行，请稍后重试"), 409
        try:
            with closing(m.docker.from_env(timeout=8)) as client, m.status_db() as conn:
                discovery.cache(conn)
                # Snapshot keys first; never hold a SQLite write lock while Docker is busy.
                prior_ids = {i for i, in conn.execute("SELECT cid FROM version_cache")}
                prior_names = {n for n, in conn.execute("SELECT name FROM checks")}
                containers = client.containers.list(all=True)
                if not containers or not all(c.id and c.name for c in containers):
                    return jsonify(message="容器列表为空或不完整，已取消清理"), 409
                conn.execute("BEGIN IMMEDIATE")
                ids, names = _orphans(conn, containers)
                ids = prior_ids.intersection(ids)
                names = prior_names.intersection(names)
                conn.executemany("DELETE FROM version_cache WHERE cid=?", [(i,) for i in ids])
                conn.executemany("DELETE FROM checks WHERE name=?", [(n,) for n in names])
        except (m.docker.errors.DockerException, OSError, sqlite3.Error):
            return jsonify(message="读取 Docker 或缓存失败，本次清理已取消"), 503
        finally:
            m.operations.release()
        count = len(ids) + len(names)
        automation_ops.record_audit(m.data, getattr(g, "current_user", None) or session.get("username"),
                                    "system", "清理失效检测缓存", detail=str(count))
        return jsonify(ok=True, message=f"已清理 {count} 条失效检测缓存")

