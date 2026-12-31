"""Update jobs run asynchronously in a background FIFO queue inside the panel's Gunicorn worker."""
from collections import deque
import json
import os
import re
import brand
import sqlite3
import threading
import time
import uuid
from hashlib import sha256
from flask import g, abort, jsonify, render_template, request, session
from itsdangerous import BadData
import yaml
import takeover
import automation_ops
import discovery
import smart_updates as smart
import delivery
import registries as reg_mod
import container_meta
import update_policy
import updates as updates_mod

busy = threading.Lock()
adopt_lock = threading.Lock()
queue_lock = threading.Lock()
pending_queue = deque()
active_projects = set()
local = threading.local()
cancel_lock = threading.Lock()
cancelled_jobs = set()


def stage(message):
    if getattr(local, "report", None):
        local.report(message)


def reason(error):
    text = str(error).lower()
    for words, label in [
        (("privileged config mismatch",), "特权权限、设备或挂载与更新前不一致"),
        (("unhealthy", "healthcheck"), "容器健康检查未通过"),
        (("exited", "exit code", "stopped"), "容器启动后退出，请检查启动命令和日志"),
        (("port is already allocated", "address already in use"), "宿主机端口已占用"),
        (("conflicting options",), "容器网络与主机名配置冲突，请刷新后重试"),
        (("cannot be connected to network endpoints",), "容器多网络连接冲突，请刷新后重试"),
        (("数据库导出或卷归档操作失败",), "更新前挂载备份失败，请检查备份工具和存储空间"),
        (("invalid mount config", "mount path must be absolute"), "容器挂载配置无效"),

        (("目标摘要变化",), "目标摘要变化，请重新预览"),
        (("image retag failed",), "本地镜像标签写入失败"),
        (("tls handshake timeout",), "仓库 TLS 握手超时"),
        (("timeout", "timed out"), "操作超时"),
        (("no space left",), "磁盘空间不足"),
        (("denied", "unauthorized"), "仓库或文件访问被拒绝"),
        (("toomanyrequests", "rate limit", "429"), "镜像仓库触发请求限流 (429)，请稍后重试"),
        (("proxyconnect", "socks5", "socks4", "bad gateway"), "代理连接失败，请检查本地代理配置"),
        (("x509:", "tls:", "certificate"), "镜像仓库 TLS 证书校验失败"),
        (("no such host", "name resolution", "lookup "), "镜像仓库域名解析失败，请检查 DNS"),
        (("connection refused",), "无法连接到镜像仓库（连接被拒绝）"),
        (("connection reset", "unexpected eof", "broken pipe"), "拉取镜像时连接被中断，请稍后重试"),
        (("no such container",), "未找到目标容器或辅助备份容器，请刷新后重试"),
        (("无法识别面板容器镜像",), "无法识别面板容器镜像以执行更新前备份"),
        (("executable file not found", "exec: "), "容器启动程序不存在或无法执行，请检查入口和命令"),
        (("no such file or directory",), "挂载路径或文件不存在"),
        (("manifest unknown", "no such image", "manifest not found"), "镜像或标签不存在"),
        (("network not found", "no such network"), "容器网络不存在"),
        (("not found",), "Docker 未找到所需资源，请查看对应阶段的面板日志"),
        (("摘要",), "拉取结果与预览摘要不一致"),
    ]:
        if any(word in text for word in words):
            return label
    expl = str(getattr(error, "explanation", "") or "").strip()
    if expl:
        safe = re.sub(r"https?://\S+", "[url]", expl)
        safe = re.sub(r"(?i)(token|password|secret|bearer|key)\s*[:=]\s*\S+", r"\1=***", safe)
        safe = " ".join(safe.split())[:100]
        if safe:
            return f"Docker 操作失败：{safe}"
    return "Docker 操作失败，请检查服务日志和仓库连接"


def failure_group(message):
    for category, words in [
        ("恢复与备份", ("备份", "恢复", "回滚")),
        ("版本与配置", ("变化", "摘要", "过期", "配置", "版本", "失效")),
        ("访问与限流", ("限流", "拒绝", "权限", "认证", "429")),
        ("网络与仓库", ("超时", "连接", "仓库", "镜像", "标签")),
        ("容器与资源", ("端口", "空间", "容器", "健康", "启动")),
    ]:
        if any(word in message for word in words):
            return category
    return "其他"


def checkpoint(conn, project):
    adopted = takeover.entry(conn, project)
    if adopted and adopted[4]:
        return sha256(json.dumps(adopted).encode()).hexdigest()
    row = conn.execute("SELECT rollback_spec,rollback_source,spec FROM stack_updates JOIN managed USING(project) WHERE project=?", (project,)).fetchone()
    if row and row[0]:
        return sha256(json.dumps(row).encode()).hexdigest()
    return ""


def _display_target(conn, project):
    """Return human-friendly (kind, name) for update notifications; resolves adopt-* hashes to real container names."""
    proj = str(project or "").strip()
    if proj.startswith("adopt-") and conn is not None:
        try:
            row = takeover.entry(conn, proj)
            if row and row[1]:
                return "容器", str(row[1]).strip()
        except Exception:
            pass
    return "项目", proj


def _open_history_db(m):
    db = brand.connect_db(m.data / "update-jobs.sqlite", factory=m.Connection)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY,batch TEXT,project TEXT,action TEXT,changes TEXT,
        started INTEGER,status TEXT,message TEXT,point TEXT DEFAULT '',delivery TEXT DEFAULT '')""")
    db.execute("CREATE TABLE IF NOT EXISTS diagnostics(job INTEGER PRIMARY KEY,detail TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS retry_targets(job INTEGER PRIMARY KEY,base TEXT,tags TEXT)")
    return db


def record_external(m, conn, project, action, message, title):
    """Include actions started on project pages or by the scheduler."""
    if getattr(local, "report", None):
        return
    ok = message in ("更新完成", "回滚完成")
    if action == "scheduled" and not ok and "失败" not in message:
        return
    point = checkpoint(conn, project) if message in ("更新完成", "恢复失败") else ""
    with _open_history_db(m) as db:
        db.execute("INSERT INTO jobs(batch,project,action,changes,started,status,message,point) VALUES(?,?,?,?,?,?,?,?)",
                   (uuid.uuid4().hex, project, "回滚" if action == "rollback" else "更新",
                    ("定时任务" if action == "scheduled" else "项目操作") + " · " + title,
                    int(time.time()), "成功" if ok else "无需更新" if "当前版本" in message else "失败", message, point))


def register(m):
    app = m.app

    def history():
        return _open_history_db(m)

    with history() as db:
        db.execute("UPDATE jobs SET status='失败',message='面板重启，操作结果待核实，请检查项目状态' WHERE status IN ('等待','进行中')")

    @app.post("/update-center/privilege")
    def privilege():
        if getattr(g, "current_role", session.get("role")) != "admin":
            abort(403)
        cid = request.form.get("id", "")
        actor = getattr(g, "current_user", session.get("username"))
        action = request.form.get("action")
        if action not in ("grant", "revoke"):
            abort(400)
        with m.operations, adopt_lock, m.status_db() as conn:
            if action == "revoke":
                conn.execute("DELETE FROM privileged_grants WHERE cid=?", (cid,))
                automation_ops.record_audit(m.data, actor, "container", "privilege_revoke", cid[:12], "ok")
                return jsonify(ok=True)
            engine = m.docker.from_env()
            try:
                c = engine.containers.get(cid)
                if c.id != cid or not takeover.privileged(c) or request.form.get("confirm") != c.name:
                    abort(409, "容器身份或特权状态已变化")
                limit = takeover.blocked(c, allow_privileged=True)
                if limit:
                    abort(409, limit)
                p = c.labels.get("com.docker.compose.project", "")
                if update_policy.is_locked(update_policy.load_policy(m.data), conn, c.name, p):
                    abort(409, "请先解除更新锁定")
                managed = m.managed_project(conn, c)
                spec = ""
                if managed:
                    p, _, spec = managed
                    svc = c.labels.get("com.docker.compose.service")
                    if (yaml.safe_load(spec)["services"].get(svc, {}).get("privileged") is not True
                            or c.labels.get("com.docker.compose.oneoff", "").lower() == "true"):
                        abort(409, "运行权限与托管 Compose 不一致")
                else:
                    svc = "container"
                    old = conn.execute("SELECT cid,project FROM adopted WHERE name=? OR cid=?", (c.name, cid)).fetchall()
                    if old and (len(old) != 1 or old[0][0] != cid):
                        abort(409, "同名容器已被替换")
                    p = old[0][1] if old else "adopt-" + cid[:20]
                    if not old:
                        conn.execute("INSERT INTO adopted(project,cid,name,ref) VALUES(?,?,?,?)",
                                     (p, cid, c.name, c.attrs["Config"]["Image"]))
                conn.execute("INSERT OR REPLACE INTO privileged_grants VALUES(?,?,?,?,?,?,?,?)",
                             (cid, p, svc, c.name, takeover.grant_stamp(c, spec), uuid.uuid4().hex, actor, int(time.time())))
                automation_ops.record_audit(m.data, actor, "container", "privilege_grant", c.name, "ok", cid[:12])
                return jsonify(ok=True)
            finally:
                engine.close()

    def adopt_one(cid, expected_name=None, replace_id=None):
        from adoption_archive import archive
        from adoption_health import remember
        engine = m.docker.from_env()
        try:
            c = engine.containers.get(cid)
            with adopt_lock, m.status_db() as conn:
                if c.id != cid or (expected_name and c.name != expected_name) or m.managed_project(conn, c):
                    abort(409, "容器已变化或已有托管项目")
                limit = takeover.blocked(c)
                if limit:
                    abort(409, limit)
                owner = (c.labels or {}).get("com.docker.compose.project", "")
                if update_policy.is_locked(update_policy.load_policy(m.data), conn, c.name, owner):
                    abort(409, "容器已锁定")
                matches = conn.execute("SELECT cid,name,project FROM adopted WHERE cid=? OR name=?",
                                       (cid, c.name)).fetchall()
                if matches:
                    old, name, project = matches[0]
                    if len(matches) != 1 or name != c.name:
                        abort(409, "接管记录名称冲突，请核对原容器")
                    if old == cid:
                        return project, "已接管，跳过重复操作"
                    if replace_id != old:
                        abort(409, "同名容器 ID 已变化，请刷新后单独确认重新绑定")
                    try:
                        engine.containers.get(old)
                    except m.docker.errors.NotFound:
                        pass
                    else:
                        abort(409, "旧容器仍存在，请核对后再操作")
                    if engine.containers.get(c.name).id != cid:
                        abort(409, "容器再次变化，请刷新")
                    archive(conn, project, takeover.entry(conn, project), "重新绑定")
                    changed = conn.execute(
                        "UPDATE adopted SET cid=?,ref=?,previous=NULL,pin=NULL,pinned_id=NULL,stamp=NULL "
                        "WHERE project=? AND cid=? AND name=?", (cid, c.attrs["Config"]["Image"], project, old, name))
                    if changed.rowcount != 1:
                        abort(409, "接管记录已变化，请刷新")
                    conn.execute("DELETE FROM privileged_grants WHERE cid=?", (old,))
                    conn.execute("DELETE FROM checks WHERE name=?", (c.name,))
                    discovery.cache(conn)
                    conn.execute("DELETE FROM version_cache WHERE cid IN (?,?)", (old,cid))
                    remember(conn, c)
                    discovery.wake.set()
                    return project, "已重新绑定，历史保留，已有回滚点转入归档"
                project = "adopt-" + cid[:20]
                conn.execute("INSERT INTO adopted(project,cid,name,ref) VALUES(?,?,?,?)",
                             (project, cid, c.name, c.attrs["Config"]["Image"]))
                remember(conn, c)
            return project, "已接管，未重启或更新容器"
        finally:
            engine.close()

    @app.post("/update-center/adopt")
    def adopt():
        return jsonify(project=adopt_one(request.form["id"])[0])

    @app.post("/update-center/adopt-queue")
    def queue_adoption():
        ids, names = request.form.getlist("id"), request.form.getlist("name")
        if not 1 <= len(ids) <= 100 or len(ids) != len(names):
            abort(400, "每次可提交 1 至 100 个容器")
        replace_id = request.form.get("replace_id")
        if replace_id:
            if len(ids) != 1 or not re.fullmatch("[a-f0-9]{64}", replace_id):
                abort(400, "重新绑定需要单独确认")
            if getattr(g, "current_role", session.get("role")) != "admin":
                abort(403, "重新绑定需要管理员权限")
        batch = uuid.uuid4().hex
        queue = []
        seen = set()
        with history() as db, queue_lock:
            for cid, name in zip(ids, names):
                if not re.fullmatch("[a-f0-9]{64}", cid) or not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
                    abort(400, "容器标识无效，请刷新列表")
                project = "adopt-" + cid[:20]
                if project in active_projects or project in seen:
                    continue
                seen.add(project)
                key = db.execute("INSERT INTO jobs(batch,project,action,changes,started,status,message) "
                                 "VALUES(?,?,'接管',?,?,'等待','已排队')",
                                 (batch, project, name, int(time.time()))).lastrowid
                queue.append((key, project, (cid, name, replace_id), None))
            if not queue:
                abort(409, "所选容器已在队列中")
            db.commit()
            pending_queue.extend(queue)
            active_projects.update(seen)
            start = busy.acquire(False)
        if start:
            try:
                threading.Thread(target=run, daemon=True).start()
            except Exception:
                with history() as failed, queue_lock:
                    while pending_queue:
                        key, project, *_ = pending_queue.popleft()
                        failed.execute("UPDATE jobs SET status='失败',message='后台任务启动失败' WHERE id=?", (key,))
                        active_projects.discard(project)
                    busy.release()
                raise
        return jsonify(batch=batch, queued=len(queue), skipped=len(ids)-len(queue),
                       jobs={item[2][0]:item[0] for item in queue}), 202

    @app.get("/update-center")
    def overview():
        engine = None
        rows = []
        policy = update_policy.load_policy(m.data)
        meta_map = container_meta.load_meta(m.data)
        try:
            engine = m.docker.from_env()
            with m.status_db() as conn:
                specs = dict(conn.execute("SELECT project,spec FROM managed"))
                locked_projects = {p for p, in conn.execute("SELECT project FROM stack_updates WHERE mode='locked'")}
                policies = dict(conn.execute("SELECT name,mode FROM policies"))
                previous_ids = dict(conn.execute("SELECT name,cid FROM adopted"))
                adoption_names = {cid:name for name,cid in previous_ids.items()}
                adopted = {cid: (p, r) for cid, p, r in conn.execute("SELECT cid,project,ref FROM adopted")}
                for c in engine.containers.list(all=True):
                    p = (getattr(c, "labels", None) or {}).get("com.docker.compose.project", "")
                    s = c.labels.get("com.docker.compose.service", "")
                    ref = c.attrs["Config"]["Image"]
                    source = specs.get(p)
                    owned = source and s in yaml.safe_load(source)["services"] and c.labels.get("com.docker.compose.oneoff", "").lower() != "true"
                    limit = ""
                    native = c.id in adopted and not source
                    is_locked = update_policy.is_locked(policy, conn, c.name, p)
                    if native:
                        p, ref = adopted[c.id]
                        s = "container"
                        limit = "已锁定" if is_locked or policies.get(c.name) == "locked" else takeover.blocked(c)
                    elif not owned:
                        limit = "项目内其他服务" if source else takeover.blocked(c) or "未托管"
                    else:
                        ref = yaml.safe_load(source)["services"][s]["image"]
                        if is_locked or p in locked_projects or policies.get(c.name) == "locked":
                            limit = "已锁定"
                        elif c.status != "running":
                            limit = "未运行"
                    admin = getattr(g, "current_role", session.get("role")) == "admin"
                    elevated = takeover.privileged(c)
                    granted = eligible = False
                    if elevated:
                        granted = bool(takeover.grant(conn, c, p, s, source or ""))
                        reason_text = takeover.blocked(c, allow_privileged=True)
                        if source and (not owned or yaml.safe_load(source)["services"][s].get("privileged") is not True):
                            reason_text = "托管配置与运行权限不一致"
                        eligible = admin and not reason_text and not is_locked and limit != "已锁定"
                        limit = reason_text or ("仅管理员可操作" if not admin else
                                 "已锁定" if not eligible else "" if granted else "待单独授权")
                    release_id = (c.id if native else previous_ids.get(c.name, "")) if admin else ""
                    row = dict(
                        release_project=adopted[release_id][0] if release_id else "",
                        release_name=adoption_names.get(release_id, ""), release_old_id=release_id,
                        replace_id=previous_ids.get(c.name, "") if limit == "未托管" and admin else "",
                        admin_user=admin, elevated=elevated, granted=granted, eligible=eligible, managed=bool(source),
                        name=c.name, project=p, service=s, ref=ref, limit=limit,
                        scan=discovery.scan_info(conn,c),
                        id=c.id, native=native, locked=(limit == "已锁定" or is_locked),
                        ignored=policy.get("ignored_versions", {}).get(c.name, []),
                    )
                    container_meta.enrich_item(row, meta_map)
                    rows.append(row)
        except Exception:
            app.logger.warning("Docker engine unavailable on /update-center")
        finally:
            if engine:
                engine.close()
        if request.args.get("snapshot") == "1":
            return jsonify(rows=[{k: row[k] for k in ("id", "project", "service", "name", "ref", "locked", "limit", "elevated")}
                                 for row in rows if row["managed"]])
        return render_template(
            "updates.html",
            rows=sorted(rows, key=lambda r: r["name"]),
            telegram=bool(m.telegram_config()),
            revision=m.panel_revision,
            panel_version=getattr(m, "APP_VERSION", os.getenv("APP_VERSION", "v0.30.0-beta.1")),
            policy=policy,
        )

    @app.post("/update-center/scan-mode")
    def set_scan_mode():
        if getattr(g, "current_role", session.get("role")) != "admin":
            abort(403)
        mode = request.form.get("mode", "")
        cid = request.form.get("id", "")
        if mode not in discovery.SCAN_MODES or not cid:
            return jsonify(message="请选择检测方式和容器"),400
        if not m.operations.acquire(blocking=False):
            return jsonify(message="操作正在执行，请稍后修改检测方式"),409
        engine = None
        try:
            engine = m.docker.from_env(timeout=15)
            c = engine.containers.get(cid)
            if c.id != cid or c.name != request.form.get("name") or engine.containers.get(c.name).id != cid:
                return jsonify(message="容器已变化，请刷新页面"),409
            with m.status_db() as conn:
                ref = c.attrs["Config"]["Image"]
                managed = m.managed_project(conn, c)
                if managed:
                    service = c.labels.get("com.docker.compose.service")
                    ref = yaml.safe_load(managed[2])["services"].get(service, {}).get("image", ref)
                else:
                    adopted = conn.execute("SELECT ref FROM adopted WHERE cid=?", (cid,)).fetchone()
                    if adopted:
                        ref = adopted[0]
                if ref != request.form.get("ref"):
                    return jsonify(message="镜像已变化，请刷新页面"),409
                if discovery.scan_info(conn,c)["changed"] and request.form.get("confirm_ref") != ref:
                    return jsonify(message="镜像仓库已改变，请刷新后确认新来源"),409
                discovery.set_mode(conn, c, mode, ref)
            discovery.wake.set()
            automation_ops.record_audit(m.data, getattr(g,"current_user",session.get("username")),
                                        "container","修改镜像检测方式",c.name,detail=mode)
            return jsonify(message="镜像检测方式已保存")
        except m.docker.errors.NotFound:
            return jsonify(message="容器已被替换或移除，请刷新页面"),409
        except (m.docker.errors.DockerException, OSError):
            return jsonify(message="Docker 暂时不可用，请刷新后重试"),503
        finally:
            m.operations.release()
            if engine is not None:
                engine.close()

    @app.post("/update-center/check")
    def scan():
        engine = m.docker.from_env()
        try:
            c = engine.containers.get(request.form["id"])
            ref = c.attrs["Config"]["Image"]
            with m.status_db() as conn:
                managed = m.managed_project(conn, c)
                if managed:
                    service = c.labels.get("com.docker.compose.service")
                    ref = yaml.safe_load(managed[2])["services"].get(service, {}).get("image", ref)
                adopted = conn.execute("SELECT ref FROM adopted WHERE cid=?", (c.id,)).fetchone()
                if adopted and not managed:
                    ref = adopted[0]
                registries = dict(conn.execute("SELECT host,token_host FROM registry_settings"))
            if ref != request.form["ref"]:
                abort(409, "镜像已变化，请刷新页面")
            with m.status_db() as conn:
                old = discovery.cached_entry(conn,c.id)
                info = discovery.scan_info(conn, c)
            mode = info["mode"]
            if info["skip"]:
                result = discovery.skip_result(info["skip"],mode,info["reason"],info["changed"])
                discovery.save(m, c, ref, result)
                return jsonify(**result, stamp=int(time.time()), retry_at=0)
            if (old and old[1] and "kind" in old[2] and old[0] == ref and old[2].get("registry_type")!="local"
                    and old[2].get("scan_mode","auto") == mode):
                retry = discovery.retry_at(ref, old[1], old[2])
                if time.time() < retry:
                    return jsonify(**old[2], stamp=old[1], retry_at=retry, cached=True)
            result = discovery.resolve(m,c,ref,registries,force_remote=mode=="remote")
            discovery.save(m, c, ref, result)
            stamp = int(time.time())
            return jsonify(**result, stamp=stamp, retry_at=discovery.retry_at(ref, stamp, result))
        finally:
            engine.close()

    @app.get("/update-center/details")
    def details():
        cid = request.args.get("id", "").strip()
        target = request.args.get("target", "").strip()
        if not cid:
            abort(400, "缺少容器 ID")
        engine = m.docker.from_env()
        try:
            c = engine.containers.get(cid)
            ref = request.args.get("ref", "").strip() or c.attrs["Config"]["Image"]
            with m.status_db() as conn:
                registries = dict(conn.execute("SELECT host,token_host FROM registry_settings"))
                policy = update_policy.load_policy(m.data)
                locked = update_policy.is_locked(policy, conn, c.name, (getattr(c, "labels", None) or {}).get("com.docker.compose.project", ""))
                scan = discovery.scan_info(conn,c)
            info = updates_mod.image_details(c,ref,target,registries,skip_reason=scan["skip"],
                                             force_remote=scan["mode"]=="remote")
            info["container_name"] = c.name
            info["locked"] = locked
            info["ignored_tags"] = policy.get("ignored_versions", {}).get(c.name, [])
            info["target_prerelease"] = update_policy.is_prerelease(info["target_tag"])
            return jsonify(info)
        finally:
            engine.close()

    @app.get("/update-center/policies")
    def get_policies():
        from datetime import datetime
        import runtime_logs
        policy = update_policy.load_policy(m.data)
        now = update_policy.panel_now(m.data)
        try:
            upcoming = update_policy.next_run(policy["schedule_cron"], now) if policy["auto_update_enabled"] else ""
        except ValueError:
            upcoming = "Cron 无效"
        sch = dict(getattr(m, "schedule_status", {}) or {})
        if not sch.get("last"):
            latest = runtime_logs.latest_schedule(m.data)
            if latest and latest.get("stamp"):
                try:
                    sch["last"] = datetime.fromtimestamp(int(latest["stamp"]), now.tzinfo).isoformat(timespec="minutes")
                except (OSError, OverflowError, ValueError, TypeError):
                    pass
                if latest.get("result"):
                    sch["result"] = latest["result"]
                if latest.get("action"):
                    sch["last_action"] = latest["action"]
        sch["running"] = sch.get("result") == "正在检查" or (
            hasattr(m, "schedule_run_lock") and m.schedule_run_lock.locked()
        )
        scope = {"managed": 0, "adopted": 0, "locked": 0}
        try:
            with m.status_db() as conn:
                managed_rows = [r[0] for r in conn.execute("SELECT project FROM managed")]
                adopted_rows = list(conn.execute("SELECT project, name FROM adopted"))
                locked_names = set((policy.get("locked_containers") or {}).keys())
                for (n,) in conn.execute("SELECT name FROM policies WHERE mode='locked'"):
                    locked_names.add(n)
                locked_projects = {r[0] for r in conn.execute("SELECT project FROM stack_updates WHERE mode='locked'")}
                scope["locked"] = len(locked_names) + len(locked_projects)
                if policy.get("auto_update_enabled"):
                    if policy.get("auto_managed", True):
                        scope["managed"] = sum(
                            1 for p in managed_rows
                            if p not in locked_projects and p not in (policy.get("blocklist") or [])
                            and (not policy.get("allowlist") or p in policy["allowlist"])
                        )
                    if policy.get("auto_adopted"):
                        scope["adopted"] = sum(
                            1 for proj, cname in adopted_rows
                            if cname not in locked_names and cname not in (policy.get("blocklist") or [])
                            and proj not in (policy.get("blocklist") or [])
                            and (not policy.get("allowlist") or cname in policy["allowlist"] or proj in policy["allowlist"])
                        )
        except Exception:
            pass
        return jsonify(**policy, scope=scope, scheduler=dict(sch, timezone=str(now.tzinfo), upcoming=upcoming))

    def policy_draft():
        current = update_policy.load_policy(m.data)
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            merged = {**current, **data}
        else:
            form = request.form
            merged = dict(current)
            if "auto_update_enabled" in form:
                merged["auto_update_enabled"] = form.get("auto_update_enabled") in ("1", "true", "on", "yes")
            for key in ("observe_hours", "min_free_mb", "scan_workers"):
                if key in form:
                    merged[key] = form[key]
            if "database_images" in form:
                merged["database_images"] = form["database_images"].replace("，", ",").replace("\n", ",").split(",")
            if "protect_databases" in form:
                merged["protect_databases"] = form.get("protect_databases") == "1"
            if "auto_managed" in form:
                merged["auto_managed"] = form.get("auto_managed") in ("1", "true", "on", "yes")
            if "auto_adopted" in form:
                merged["auto_adopted"] = form["auto_adopted"] == "1"
            if "allow_prerelease" in form:
                merged["allow_prerelease"] = form.get("allow_prerelease") in ("1", "true", "on", "yes")
            if "schedule_cron" in form:
                merged["schedule_cron"] = form.get("schedule_cron", "").strip()
            mw = dict(current.get("maintenance_window") or {})
            if "maintenance_enabled" in form:
                mw["enabled"] = form.get("maintenance_enabled") in ("1", "true", "on", "yes")
            if "maintenance_start" in form:
                mw["start"] = form.get("maintenance_start", "").strip()
            if "maintenance_end" in form:
                mw["end"] = form.get("maintenance_end", "").strip()
            merged["maintenance_window"] = mw
            if "allowlist" in form:
                merged["allowlist"] = [x.strip() for x in form.get("allowlist", "").replace("，", ",").split(",") if x.strip()]
            if "blocklist" in form:
                merged["blocklist"] = [x.strip() for x in form.get("blocklist", "").replace("，", ",").split(",") if x.strip()]
            if "tag_locks_json" in form:
                try:
                    parsed_tl = json.loads(form.get("tag_locks_json") or "{}")
                    if isinstance(parsed_tl, dict):
                        merged["tag_locks"] = parsed_tl
                except ValueError:
                    pass
        return merged

    @app.post("/update-center/policies")
    def set_policies():
        merged = policy_draft()
        from automation_ops import validate_cron
        try:
            validate_cron(merged["schedule_cron"])
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        saved = update_policy.save_policy(m.data, merged)
        return jsonify(policy=saved, message="更新策略已保存")

    @app.post("/update-center/policies/preview")
    def preview_policy_scope():
        import socket
        import adoption_health
        from contextlib import closing
        policy = update_policy.normalize_policy(policy_draft())
        now = update_policy.panel_now(m.data)
        rows = []
        with closing(m.docker.from_env()) as engine, m.status_db() as conn:
            adopted = {cid: (p, name, ref) for cid, p, name, ref in
                       conn.execute("SELECT cid,project,name,ref FROM adopted")}
            stacks = dict(conn.execute("SELECT project,mode FROM stack_updates"))
            modes = dict(conn.execute("SELECT name,mode FROM policies"))
            containers = engine.containers.list(all=True)
            cache = discovery.cache(conn) if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='version_cache'").fetchone() else {}
            drift = adoption_health.scan(m, engine, containers)
            by_name = {item["name"]: item for item in drift}
            by_id = {item["old_id"]: item for item in drift}
            for c in containers:
                managed = m.managed_project(conn, c)
                ref = c.attrs["Config"]["Image"]
                project = c.labels.get("com.docker.compose.project", "")
                reason = ""
                item = by_id.get(c.id) or by_name.get(c.name)
                if c.id.startswith(socket.gethostname()):
                    reason = "面板自身，请使用内置更新"
                elif item:
                    reason = "接管失效 · " + item["drift"] + " · " + item["reason"]
                    if item["mode"] == "safe":
                        reason += "，可低风险重绑"
                    elif item["mode"] == "confirm":
                        reason += "，需人工确认"
                elif managed:
                    try:
                        services = yaml.safe_load(managed[2])["services"]
                    except (yaml.YAMLError, TypeError, KeyError):
                        services = {}
                    if not isinstance(services, dict) or c.labels.get("com.docker.compose.service") not in services:
                        reason = "未托管的服务"
                    elif not policy["auto_managed"] and "auto" not in (modes.get(c.name), stacks.get(project)):
                        reason = "未开启项目自动更新"
                elif c.id in adopted:
                    key, name, previous = adopted[c.id]
                    project = project or key
                    if (name, previous) != (c.name, ref):
                        reason = "接管配置已变化"
                    elif not policy["auto_adopted"]:
                        reason = "未开启接管容器自动更新"
                    else:
                        reason = takeover.blocked(c)
                else:
                    reason = "未接管，不参与自动更新"
                if not reason and takeover.privileged(c):
                    reason = "特权容器"
                if not reason and c.status != "running":
                    reason = "容器未运行"
                if not reason:
                    ok, why = update_policy.can_auto_update(
                        policy, conn, c.name, project=project, current_ref=ref,
                        target_tag=update_policy._extract_tag_from_ref(ref) or "latest", now_dt=now)
                    reason = "" if ok else why
                if not reason:
                    reason = discovery.skipped(conn, c)
                info = smart.describe(conn, c, policy, m.data, ref, cache.get(c.id))
                rows.append(dict(name=c.name, reason=reason or info["hold"], group=project if managed else "",
                                 **info))
        blocked = {r["group"] for r in rows if r["group"] and r["reason"]}
        for row in rows:
            if row["group"] in blocked and not row["reason"]:
                row["reason"] = "同项目其他服务受限，整组更新会跳过"
        return jsonify(rows=rows, identities=[
            {k: item[k] for k in ("name", "drift", "reason", "risk", "old_ref", "new_ref")}
            for item in drift])

    @app.post("/update-center/policies/run-now")
    def run_policies_now():
        policy = update_policy.load_policy(m.data)
        if not policy.get("auto_update_enabled"):
            return jsonify(ok=False, message="请先勾选「启用自动更新」并保存策略后再执行"), 400
        if getattr(m, "schedule_status", {}).get("result") == "正在检查" or (
            hasattr(m, "schedule_run_lock") and m.schedule_run_lock.locked()
        ):
            return jsonify(ok=False, message="自动更新任务正在运行中，请稍候查看结果"), 409
        threading.Thread(
            target=m.run_scheduled_cycle,
            args=("scheduled",),
            daemon=True,
            name="manual-auto-update-run",
        ).start()
        return jsonify(ok=True, message="已触发一次自动更新检查，后台正在执行…"), 202

    @app.post("/update-center/lock")
    def lock_container():
        name = request.form.get("name", "").strip()
        if not name:
            abort(400, "缺少容器名称")
        locked = request.form.get("locked", "1") in ("1", "true", "on", "yes")
        ref = request.form.get("ref", "").strip()
        with m.status_db() as conn:
            update_policy.set_container_lock(m.data, conn, name, locked, ref=ref)
        return jsonify(name=name, locked=locked, message="已锁定版本" if locked else "已解锁版本")

    @app.post("/update-center/ignore")
    def ignore_version():
        name = request.form.get("name", "").strip()
        tag = request.form.get("tag", "").strip()
        if not name or not tag:
            abort(400, "缺少容器或版本标签")
        ignore = request.form.get("ignore", "1") in ("1", "true", "on", "yes")
        saved = update_policy.toggle_ignored_version(m.data, name, tag, ignore=ignore)
        return jsonify(name=name, tag=tag, ignored=saved.get("ignored_versions", {}).get(name, []))

    @app.get("/update-center/panel-version")
    def panel_version():
        cur = getattr(m, "APP_VERSION", os.getenv("APP_VERSION", "v0.30.0-beta.1"))
        latest = ""
        err = ""
        if request.args.get("check") == "1":
            try:
                tags = reg_mod.registry_tags("ghcr.io", "edcv593/lydeck", "")
                if tags:
                    latest = update_policy.pick_latest_panel_tag(tags)
            except Exception as exc:
                err = updates_mod.check_error(exc)
        return jsonify(update_policy.panel_update_info(cur, m.panel_revision, latest_tag=latest, check_error=err))

    @app.get("/update-center/history")
    def jobs():
        with history() as db, m.status_db() as conn:
            records = [dict(r) for r in db.execute("SELECT * FROM jobs WHERE status IN ('等待','进行中') OR id IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 200) ORDER BY id DESC")]
            adopted = dict(conn.execute("SELECT cid,project FROM adopted"))
            adopted_refs = dict(conn.execute("SELECT cid,ref FROM adopted"))
            seen = set()
            diagnostics = {}
            if getattr(g, "current_role", session.get("role")) == "admin":
                diagnostics = dict(db.execute("SELECT job,detail FROM diagnostics"))
            for r in records:
                if r["id"] in diagnostics:
                    r["diagnostic"] = diagnostics[r["id"]]
                project = r["project"]
                if r["status"] == "失败":
                    r["category"] = failure_group(r["message"] or "")
                    if project not in seen and r["action"] == "接管":
                        r["retry"] = {"adopt": True}
                    if (project not in seen and r["action"] == "更新" and
                            not r["point"] and not any(x in r["message"] for x in ("恢复失败", "待核实"))):
                        saved = db.execute("SELECT base,tags FROM retry_targets WHERE job=?", (r["id"],)).fetchone()
                        if saved:
                            r["retry"] = dict(base=saved["base"], tags=json.loads(saved["tags"]))
                seen.add(project)
                point = r.pop("point")
                if point:
                    sel = conn.execute("SELECT services FROM stack_image_selection WHERE project=?", (project,)).fetchone()
                    r["rollback_services"] = json.loads(sel[0]) if sel else ["container"]
                r["rollback"] = bool(point and point == checkpoint(conn, r["project"]))
        running_count = sum(1 for r in records if r["status"] == "进行中")
        queued_count = sum(1 for r in records if r["status"] == "等待")
        with queue_lock:
            active_list = sorted(active_projects)
        return jsonify(
            jobs=records, adopted=adopted, adopted_refs=adopted_refs,
            busy=busy.locked() or running_count > 0 or queued_count > 0,
            running_count=running_count,
            queued_count=queued_count,
            active_projects=active_list,
        )

    @app.post("/update-center/cancel")
    def cancel_jobs():
        job_id = request.form.get("id", "").strip()
        batch = request.form.get("batch", "").strip()
        with history() as db, cancel_lock, queue_lock:
            if job_id and job_id.isdigit():
                rows = db.execute("SELECT id,project FROM jobs WHERE id=? AND status='等待'", (int(job_id),)).fetchall()
            elif batch:
                rows = db.execute("SELECT id,project FROM jobs WHERE batch=? AND status='等待'", (batch,)).fetchall()
            else:
                rows = db.execute("SELECT id,project FROM jobs WHERE status='等待'").fetchall()
            ids = [r["id"] for r in rows]
            id_set = set(ids)
            for jid in ids:
                cancelled_jobs.add(jid)
                db.execute("UPDATE jobs SET status='已取消',message='用户已取消排队任务' WHERE id=? AND status='等待'", (jid,))
            if id_set:
                remaining = deque(item for item in pending_queue if item[0] not in id_set)
                pending_queue.clear()
                pending_queue.extend(remaining)
                still_queued = {item[1] for item in pending_queue}
                for r in rows:
                    if r["project"] not in still_queued:
                        active_projects.discard(r["project"])
        return jsonify(cancelled=len(ids), message=f"已取消 {len(ids)} 项排队任务" if ids else "没有可取消的排队任务")

    def run(initial_items=None):
        if initial_items:
            with queue_lock:
                existing_ids = {x[0] for x in pending_queue}
                for item in initial_items:
                    if item[0] not in existing_ids:
                        pending_queue.append(item)
                        active_projects.add(item[1])
        batch_token = smart.batch.set({})
        try:
            while True:
                with queue_lock:
                    if not pending_queue:
                        if busy.locked():
                            busy.release()
                        return
                    job, project, plan, point, *approval = pending_queue.popleft()
                    local.privilege = approval[0] if approval else None
                try:
                    with cancel_lock:
                        if job in cancelled_jobs:
                            cancelled_jobs.discard(job)
                            continue
                    with history() as db:
                        row = db.execute("SELECT status FROM jobs WHERE id=?", (job,)).fetchone()
                        if row and row["status"] == "已取消":
                            continue

                    def report(msg):
                        with history() as db:
                            db.execute("UPDATE jobs SET status='进行中',message=? WHERE id=?", (msg, job))
                    # Only adoption jobs carry a tuple. Update plans are signed dictionaries.
                    if isinstance(plan, tuple):
                        from werkzeug.exceptions import Conflict
                        report("核对容器状态与接管权限")
                        try:
                            _, message = adopt_one(*plan)
                            status = "成功"
                        except Conflict as exc:
                            status, message = "失败", exc.description
                        except Exception as exc:
                            status, message = "失败", reason(exc)
                        with history() as db:
                            db.execute("UPDATE jobs SET status=?,message=? WHERE id=?", (status, message, job))
                        continue
                    local.diagnostic = ""
                    updates_mod.net_accel.reset_trace()
                    local.report = report
                    engine = None
                    new_point = ""
                    target_kind, display_name = "项目", project
                    try:
                        report("等待项目操作锁")
                        with m.operations, m.status_db() as conn:
                            target_kind, display_name = _display_target(conn, project)
                            engine = m.docker.from_env()
                            before = checkpoint(conn, project)
                            report("核对项目和镜像摘要")
                            if point and before != point:
                                message = "回滚点已变化，请刷新后重试"
                            else:
                                action = "rollback" if point else "upgrade"
                                if takeover.entry(conn, project):
                                    message = takeover.update(m, conn, engine, project, plan, local.privilege)
                                else:
                                    message = m.stack_action(conn, engine, project, action, plan=plan)
                                after = checkpoint(conn, project)
                                if after and after != before and message in ("更新完成", "恢复失败"):
                                    new_point = after
                                if message in ("更新完成", "回滚完成"):
                                    try:
                                        if target_kind == "容器" and display_name:
                                            conn.execute("DELETE FROM checks WHERE name=?", (display_name,))
                                        else:
                                            for container_obj in engine.containers.list(all=True):
                                                if (container_obj.labels or {}).get("com.docker.compose.project") == project:
                                                    conn.execute("DELETE FROM checks WHERE name=?", (container_obj.name,))
                                        conn.commit()
                                    except Exception:
                                        m.app.logger.warning("更新后清理检查缓存失败: %s", project)
                    except Exception as error:
                        message = reason(error)
                    finally:
                        local.report = None
                        local.privilege = None
                        if engine:
                            engine.close()
                    ok = message in ("更新完成", "回滚完成")
                    trace = updates_mod.net_accel.trace_text()
                    if trace:
                        message += " · 拉取路径 " + trace
                    if ok:
                        discovery.wake.set()
                    try:
                        with history() as db:
                            info = db.execute("SELECT changes,started,action FROM jobs WHERE id=?", (job,)).fetchone()
                        event = "failure" if not ok else "rollback" if point else "complete"
                        elapsed = max(0, int(time.time()) - info["started"])
                        changes_txt = str(info["changes"] or "").strip()
                        if target_kind == "容器" and display_name and " · container " in changes_txt:
                            changes_txt = changes_txt.replace(" · container ", f" · {display_name} ", 1)
                        if event == "complete":
                            detail = f"{target_kind} {display_name} 已完成更新（#{job} · 耗时 {elapsed} 秒）"
                            if changes_txt:
                                detail += f"\n镜像变更：{changes_txt}"
                            if new_point:
                                detail += "\n已自动保留回滚点，可随时在「镜像更新中心」一键回滚"
                        elif event == "rollback":
                            detail = f"{target_kind} {display_name} 已安全回滚至上一版本（#{job} · 耗时 {elapsed} 秒）"
                            if changes_txt:
                                detail += f"\n版本变更：{changes_txt}"
                        else:
                            detail = f"{target_kind} {display_name} 更新失败（#{job} · 耗时 {elapsed} 秒）：{message}"
                            if changes_txt:
                                detail += f"\n目标变更：{changes_txt}"
                        if trace and ok:
                            detail += "\n拉取路径 " + trace
                        results = delivery.send(m, event, detail)
                        report_text = " · ".join(delivery.ALL_CHANNELS.get(k, k) + (" 已发送" if v else " 失败") for k, v in results.items()) or "未订阅通知"
                    except Exception:
                        report_text = "通知发送失败"
                    with history() as db:
                        if not ok and local.diagnostic:
                            db.execute("INSERT OR REPLACE INTO diagnostics VALUES(?,?)", (job, local.diagnostic))
                            db.execute("DELETE FROM diagnostics WHERE job NOT IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 200)")
                        db.execute("UPDATE jobs SET status=?,message=?,point=?,delivery=? WHERE id=?",
                                   ("成功" if ok else "失败", message, new_point, report_text, job))
                finally:
                    with queue_lock:
                        if not any(x[1] == project for x in pending_queue):
                            active_projects.discard(project)
        except BaseException:
            with queue_lock:
                if busy.locked():
                    try:
                        busy.release()
                    except RuntimeError:
                        pass
            raise
        finally:
            smart.batch.reset(batch_token)

    @app.post("/update-center/submit")
    def submit():
        plans = request.form.getlist("plan")
        rollback = request.form.get("rollback")
        if bool(plans) == bool(rollback) or len(plans) > 100:
            abort(400)
        batch = uuid.uuid4().hex
        items = []
        with history() as db, m.status_db() as conn:
            if rollback:
                row = db.execute("SELECT project,point FROM jobs WHERE id=?", (rollback,)).fetchone()
                if not row or not row["point"] or checkpoint(conn, row["project"]) != row["point"]:
                    abort(409, "回滚点已失效")
                items.append((row["project"], None, row["point"], "恢复上次镜像及配置"))
            seen = set()
            for token in plans:
                try:
                    plan = m.preview_serializer().loads(token, max_age=900)
                except BadData:
                    abort(409, "预览已失效，请重新预览")
                p = plan["project"]
                if plan["csrf"] != session["csrf"] or p in seen:
                    abort(409)
                seen.add(p)
                row = conn.execute("SELECT spec FROM managed WHERE project=?", (p,)).fetchone()
                if not row and takeover.entry(conn, p):
                    row = (takeover.source(takeover.entry(conn, p)),)
                if not row or sha256(row[0].encode()).hexdigest() != plan["base"]:
                    abort(409, "项目配置已变化")
                refs = yaml.safe_load(row[0])["services"]
                targets = yaml.safe_load(m.image_spec(row[0], plan["tags"]))["services"]

                def label(service):
                    image = refs[service]["image"]
                    current = image if ":" in image.split("/")[-1] else image + ":latest"
                    return "同标签更新" if current == targets[service]["image"] else "跨版本升级"

                changes = " · ".join(f"{label(s)} · {s} {refs[s]['image']} → {targets[s]['image']} ({plan['digests'][s][:19]})" for s in plan["tags"])
                items.append((p, plan, "", changes))

            if request.form.get("volume_paths"):
                if len(items) != 1 or rollback or getattr(g, "current_role", session.get("role")) != "admin":
                    abort(403, "宿主机路径仅允许管理员单独设置")
                project, plan, _, _ = items[0]
                try:
                    paths = json.loads(request.form["volume_paths"])
                    if not isinstance(paths, dict) or not set(paths).issubset(plan.get("bind_targets", [])):
                        abort(400, "仅允许配置预览中新增的挂载")
                    for src in paths.values():
                        if not isinstance(src, str) or m.image_deploy.path(src, host=True) != src or any(x in src for x in ":,"):
                            abort(400, "请填写有效的宿主机数据目录")
                except ValueError:
                    abort(400, "请核对新增挂载路径")
                plan["volume_paths"] = paths

            ticket = None
            cid = request.form.get("privileged_id")
            if cid:
                if getattr(g, "current_role", session.get("role")) != "admin" or len(items) != 1:
                    abort(403)
                project, plan, point, changes = items[0]
                grant = conn.execute("SELECT nonce,service,name FROM privileged_grants WHERE cid=? AND project=?",
                                     (cid, project)).fetchone()
                if not grant or request.form.get("confirm") != grant[2]:
                    abort(409, "请核对授权和容器名")
                if plan and (list(plan["tags"]) != [grant[1]] or plan["ids"].get(grant[1]) != cid):
                    abort(409, "特权容器必须单独预览")
                ticket = (cid, grant[0])
                automation_ops.record_audit(m.data, getattr(g, "current_user", session.get("username")), "container",
                                            "privilege_rollback" if point else "privilege_update",
                                            grant[2], "ok", "手动确认 " + cid[:12])
            else:
                for project, plan, point, changes in items:
                    for service, in conn.execute("SELECT service FROM privileged_grants WHERE project=?", (project,)):
                        rollback_sel = conn.execute("SELECT services FROM stack_image_selection WHERE project=?", (project,)).fetchone()
                        if (service in plan["tags"] if plan else not rollback_sel or service in json.loads(rollback_sel[0])):
                            abort(403, "特权操作需要管理员单独确认")

            # A newly pulled image may be absent here. The worker always checks again before stopping.
            if len(items) == 1:
                project, plan, point, changes = items[0]
                adopted = takeover.entry(conn, project)
                if adopted:
                    target = (yaml.safe_load(m.image_spec(takeover.source(adopted), plan["tags"]))
                              ["services"]["container"]["image"] if plan else adopted[4])
                    engine = m.docker.from_env()
                    try:
                        candidate = engine.images.get(target)
                        review = takeover.runtime_review(engine.containers.get(adopted[0]), candidate)
                    except m.docker.errors.ImageNotFound:
                        review = None
                    finally:
                        engine.close()
                    if review:
                        if getattr(g, "current_role", session.get("role")) != "admin":
                            abort(403, "启动用户变化，需要管理员确认")
                        if (request.form.get("runtime_confirm") != review["name"] or
                                request.form.get("runtime_stamp") != review["stamp"]):
                            return jsonify(runtime_review=review)
                        ticket = (*(ticket or (None, None)), review["stamp"])

            with queue_lock:
                for p, _plan, _point, _changes in items:
                    if p in active_projects:
                        _k, disp = _display_target(conn, p)
                        abort(409, f"{disp} 已在后台更新队列中，请勿重复提交")
                queue = []
                for p, plan, point, changes in items:
                    key = db.execute("INSERT INTO jobs(batch,project,action,changes,started,status,message) VALUES(?,?,?,?,?,'等待','已排队')",
                                     (batch, p, "回滚" if point else "更新", changes, int(time.time()))).lastrowid
                    if plan:
                        db.execute("INSERT INTO retry_targets VALUES(?,?,?)",
                                   (key, plan["base"], json.dumps(plan["tags"])))
                    entry = (key, p, plan, point, ticket) if ticket else (key, p, plan, point)
                    queue.append(entry)
                    pending_queue.append(entry)
                    active_projects.add(p)
                started_worker = busy.acquire(False)
        if started_worker:
            try:
                threading.Thread(target=run, args=(None,), daemon=True).start()
            except Exception:
                with queue_lock:
                    if busy.locked():
                        busy.release()
                raise
        return jsonify(batch=batch, queued=len(queue), appended=not started_worker), 202
