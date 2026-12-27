"""On-demand local health report. Never contact a registry or start an update here."""
from contextlib import closing
import os
import shutil
import sqlite3
import time

from flask import abort, g, jsonify, render_template, session

import adoption_health
import automation_ops
import discovery
import runtime_logs
import update_policy


def _admin():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)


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


def register(m):
    @m.app.get("/health")
    def system_health_page():
        _admin()
        return render_template("system_health.html", panel_revision=m.panel_revision)

    @m.app.get("/health/report")
    def system_health_report():
        _admin()
        return jsonify(report(m)), 200, {"Cache-Control": "no-store"}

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

