"""Read-only drift detection and administrator-initiated repair of adoption records."""
from contextlib import ExitStack
from hashlib import sha256
import json
import re
import sqlite3
import docker
import time
from updates import scan_repository

from flask import g, jsonify, request, session
from itsdangerous import BadData, URLSafeTimedSerializer

import automation_ops
import adoption_archive
import discovery
import takeover
import update_center
import update_policy


_CID = re.compile("[a-f0-9]{64}")
_PROJECT = "com.docker.compose.project"
_SERVICE = "com.docker.compose.service"


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _signature(c):
    # Include actual image ID, bind sources, permissions and Compose labels.
    # Never persist the inspect payload, which may contain secrets.
    return _digest([c.name, c.attrs.get("Image"), c.labels, takeover.fingerprint(c),
                    takeover.guard_signature(c.attrs)])


def _details(c):
    """Display only selected values. Never retain host paths, environment or command lines."""
    mounts = []
    for mount in c.attrs.get("Mounts") or []:
        source_id = _digest([mount.get("Source"), mount.get("Name")])[:12]
        access = "读写" if mount.get("RW") else "只读"
        mounts.append(f"{mount.get('Destination')} ({mount.get('Type')} · {access} · 来源 {source_id})")
    ports = []
    for port, bindings in (c.attrs.get("NetworkSettings", {}).get("Ports") or {}).items():
        for item in bindings or []:
            ports.append(f"{item.get('HostIp') or '*'}:{item.get('HostPort')} → {port}")
    return {
        "权限摘要": _digest(takeover.guard_signature(c.attrs)[::2])[:16],
        "网络连接": "、".join(sorted((c.attrs.get("NetworkSettings") or {}).get("Networks") or {})) or "无",
        "镜像仓库": scan_repository(c.attrs["Config"]["Image"]),
        "特权模式": "开启" if takeover.privileged(c) else "关闭",
        "挂载": "、".join(sorted(mounts)) or "无",
        "端口": "、".join(sorted(ports)) or "无",
        "Compose 项目": c.labels.get(_PROJECT) or "无",
        "Compose 服务": c.labels.get(_SERVICE) or "无",
        "镜像 ID": c.attrs.get("Image") or "未知",
        "网络": c.attrs["HostConfig"].get("NetworkMode") or "默认",
    }


def _diff(conn, project, row, candidate):
    before = {"容器名": row[1], "容器 ID": row[0], "镜像": row[2]}
    after = {"容器名": candidate.name, "容器 ID": candidate.id,
             "镜像": candidate.attrs["Config"]["Image"]} if candidate else {}
    if adoption_archive._exists(conn, "adoption_details"):
        saved = conn.execute("SELECT details FROM adoption_details WHERE project=? AND cid=?",
                             (project, row[0])).fetchone()
        if saved:
            before.update(json.loads(saved[0]))
    if candidate:
        after.update(_details(candidate))
    before["旧回滚点"] = "有" if any(row[3:6]) else "无"
    after["旧回滚点"] = "转入归档" if any(row[3:6]) else "无"
    fields = ("容器名", "容器 ID", "镜像", "镜像仓库", "权限摘要", "网络连接", "镜像 ID", "特权模式", "挂载", "端口",
              "网络", "Compose 项目", "Compose 服务", "旧回滚点")
    return [dict(label=k, before=before.get(k, "历史未记录"), after=after.get(k, "无同名容器"),
                 known=k in before and k in after,
                 changed=k in before and k in after and before[k] != after[k]) for k in fields]


def remember(conn, c):
    """Record a baseline only on explicit adoption or successful replacement."""
    try:
        signature = _signature(c)
        details = json.dumps(_details(c), ensure_ascii=False)
    except (AttributeError, KeyError, TypeError, ValueError):
        return  # Incomplete inspect data can never qualify for batch repair.
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_baselines(
        project TEXT PRIMARY KEY, cid TEXT NOT NULL, signature TEXT NOT NULL)""")
    conn.execute("""INSERT OR REPLACE INTO adoption_baselines(project,cid,signature)
                    SELECT project,cid,? FROM adopted WHERE cid=?""", (signature, c.id))
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_details(
        project TEXT PRIMARY KEY, cid TEXT NOT NULL, details TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_history(
        id INTEGER PRIMARY KEY, project TEXT, name TEXT, cid TEXT, ref TEXT, details TEXT, stamp INTEGER)""")
    conn.execute("""INSERT INTO adoption_history(project,name,cid,ref,details,stamp)
        SELECT project,name,cid,ref,?,? FROM adopted WHERE cid=?""", (details, int(time.time()), c.id))
    conn.execute("""INSERT OR REPLACE INTO adoption_details(project,cid,details)
                    SELECT project,cid,? FROM adopted WHERE cid=?""", (details, c.id))


def settings(m):
    with m.status_db() as conn:
        enabled = adoption_archive._exists(conn, "adoption_options") and bool(
            conn.execute("SELECT 1 FROM adoption_options WHERE id=1 AND enabled=1").fetchone())
        history = []
        if adoption_archive._exists(conn, "adoption_history"):
            for name, cid, ref, details, stamp in conn.execute(
                    "SELECT name,cid,ref,details,stamp FROM adoption_history ORDER BY id DESC LIMIT 50"):
                history.append(dict(name=name, cid=cid, ref=ref, details=json.loads(details), stamp=stamp))
    return dict(enabled=enabled, history=history)


def _online(c):
    ref = c.attrs["Config"]["Image"]
    if "@" in ref or ref.startswith(("sha256:", "lydeck-rollback/", "docker-manger-rollback/")):
        return False
    repo = scan_repository(ref)
    if "/" in repo:
        return True
    # Official short names also need evidence of a remote source.
    try:
        return any(scan_repository(d) in (repo, "library/"+repo, "docker.io/library/"+repo)
                   for d in c.image.attrs.get("RepoDigests") or [])
    except (AttributeError, TypeError, OSError, docker.errors.DockerException):
        return False


def _risk(item):
    changes = {d["label"] for d in item["diff"] if d["changed"]}
    if item["mode"] == "blocked" or changes & {"特权模式", "权限摘要"}:
        return "极高"
    if changes & {"挂载", "端口", "网络", "网络连接"}:
        return "高"
    if item["mode"] == "safe":
        return "低"
    if changes & {"镜像仓库", "Compose 项目", "Compose 服务"} or item["has_rollback"]:
        return "中"
    if changes & {"镜像", "镜像 ID"} and all(d["known"] for d in item["diff"]):
        return "较低"
    return "中"


def _signer(m):
    return URLSafeTimedSerializer(m.app.secret_key, salt="adoption-health-v1")


def _assess(m, conn, policy, project, row, c):
    old, name, ref, _, pin, pinned_id, _ = row
    owner = c.labels.get(_PROJECT, "")
    limit = takeover.blocked(c)
    if limit:
        return "blocked", limit, ""
    if m.managed_project(conn, c) or conn.execute(
            "SELECT 1 FROM adopted WHERE cid=?", (c.id,)).fetchone():
        return "blocked", "目标容器已由其他项目管理", ""
    if update_policy.is_locked(policy, conn, name, owner) or update_policy.is_locked(policy, conn, name, project):
        return "blocked", "容器或项目已锁定", ""
    if conn.execute("SELECT 1 FROM privileged_grants WHERE cid IN (?,?)", (old, c.id)).fetchone():
        return "blocked", "存在特权授权，请在更新中心单独核对", ""
    signature = _digest([_signature(c), _details(c)])
    if c.attrs["Config"]["Image"] != ref:
        return "confirm", "镜像引用已变化，请核对镜像与挂载", signature
    if discovery.scan_info(conn, c)["changed"]:
        return "confirm", "镜像检测来源已变化，请确认新仓库", signature
    if pin or pinned_id or row[3]:
        return "confirm", "重新绑定会将旧回滚点转入归档", signature
    if not owner or not c.labels.get(_SERVICE) or not c.attrs.get("Image"):
        return "confirm", "无法核实项目归属或镜像 ID", signature
    saved = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='adoption_baselines'").fetchone():
        saved = conn.execute("SELECT signature FROM adoption_baselines WHERE project=? AND cid=?",
                             (project, old)).fetchone()
    if not saved:
        return "confirm", "缺少旧配置摘要，请核对归属与挂载", signature
    if saved[0] != _signature(c):
        return "confirm", "镜像、挂载、项目归属或运行配置已变化", signature
    details = conn.execute("SELECT details FROM adoption_details WHERE project=? AND cid=?",
                           (project, old)).fetchone() if adoption_archive._exists(conn,"adoption_details") else None
    if details and json.loads(details[0]).get("权限摘要") != _details(c)["权限摘要"]:
        return "confirm", "请核实历史权限和当前配置", signature
    if not details or json.loads(details[0]) != _details(c):
        return "confirm", "身份信息不完整或运行配置变化，请核对差异", signature
    return "safe", "项目、镜像、挂载及运行配置一致", signature


def _inspect(m, conn, policy, project, row, old_container, candidate):
    old, name, ref = row[:3]
    item = dict(project=project, name=name, old_id=old, old_ref=ref,
                has_rollback=any(row[3:6]), can_release=True, diff=_diff(conn, project, row, candidate),
                new_id=candidate.id if candidate else "",
                new_ref=candidate.attrs["Config"]["Image"] if candidate else "",
                mode="blocked", token="", risk="极高", drift="重建" if candidate else "缺失")
    if old_container is not None:
        return dict(item, drift="改名", reason="旧容器已改名为 "+old_container.name+"，请先核对")
    if candidate is None:
        return dict(item, reason="未找到同名容器，保留原接管记录")
    if (not _CID.fullmatch(old) or not _CID.fullmatch(candidate.id)
            or old == candidate.id or candidate.name != name):
        return dict(item, reason="容器标识不匹配")
    mode, reason, signature = _assess(m, conn, policy, project, row, candidate)
    item.update(mode=mode, reason=reason)
    item["risk"] = _risk(item)
    if any(d["changed"] and d["label"] == "挂载" for d in item["diff"]):
        if any((mount.get("Source") or "").startswith(("/etc/", "/root/", "/proc/", "/sys/", "/dev/", "/var/lib/docker/"))
               or mount.get("Source") in ("/", "/etc", "/root", "/proc", "/sys", "/dev")
               for mount in candidate.attrs.get("Mounts") or []):
            item["risk"] = "极高"
    if scan_repository(ref) != scan_repository(item["new_ref"]):
        item["drift"] = "仓库迁移"
    item["online"] = mode != "blocked" and _online(candidate)
    if mode != "blocked":
        item["token"] = _signer(m).dumps([project, _digest(list(row)), candidate.id, signature, mode])
    return item


def scan(m, client, containers=None):
    if containers is None:
        containers = client.containers.list(all=True)
    by_id = {c.id: c for c in containers}
    by_name = {c.name: c for c in containers}
    policy = update_policy.load_policy(m.data)
    with m.status_db() as conn:
        result = []
        for project, old, name in conn.execute("SELECT project,cid,name FROM adopted ORDER BY name"):
            if old in by_id and by_id[old].name == name:
                continue
            result.append(_inspect(m, conn, policy, project, takeover.entry(conn, project),
                                   by_id.get(old), by_name.get(name)))
        return result


class _Conflict(Exception):
    pass


def _repair(m, client, plans, local=False, remote=False, automatic=False):
    policy = update_policy.load_policy(m.data)
    changed = []
    with m.status_db() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if automatic and not conn.execute("SELECT 1 FROM adoption_options WHERE id=1 AND enabled=1").fetchone():
            raise _Conflict("自动恢复已关闭")
        for project, previous, cid, signature, mode in plans:
            row = takeover.entry(conn, project)
            if not row or _digest(list(row)) != previous:
                raise _Conflict("接管记录已变化，请重新体检")
            old, name = row[:2]
            with update_center.queue_lock:
                if {project, "adopt-" + cid[:20]} & update_center.active_projects:
                    raise _Conflict("存在执行中的更新或接管任务，请稍后重试")
            try:
                client.containers.get(old)
            except m.docker.errors.NotFound:
                pass
            else:
                raise _Conflict("旧容器仍存在，请先核对")
            c = client.containers.get(name)
            if c.id != cid or c.name != name:
                raise _Conflict("容器已变化，请重新体检")
            current_mode, _, current_signature = _assess(m, conn, policy, project, row, c)
            if (current_mode, current_signature) != (mode, signature):
                raise _Conflict("容器配置或权限已变化，请重新体检")
            if automatic and (mode != "safe" or (c.attrs["State"].get("Health") or {}).get("Status","healthy") != "healthy"):
                raise _Conflict("当前状态不允许自动恢复")
            if remote and not _online(c):
                raise _Conflict("尚未确认在线镜像来源")
            if (remote or mode != "safe") and (len(plans) != 1 or request.form.get("confirm") != name):
                raise _Conflict("请单独输入完整容器名确认")
            changed.append((project, old, c))
        # Validate every selected item before writing. A race aborts the entire transaction.
        discovery.cache(conn)
        for project, old, c in changed:
            action = ("自动恢复接管" if automatic else "绑定并确认在线来源" if remote else
                      "重新绑定并设为仅本地" if local else "重新绑定")
            adoption_archive.archive(conn, project, takeover.entry(conn, project), action)
            updated = conn.execute(
                "UPDATE adopted SET cid=?,ref=?,previous=NULL,pin=NULL,pinned_id=NULL,stamp=NULL "
                "WHERE project=? AND cid=? AND name=?", (c.id, c.attrs["Config"]["Image"], project, old, c.name))
            if updated.rowcount != 1:
                raise _Conflict("接管记录已变化，请重新体检")
            remember(conn, c)
            conn.execute("DELETE FROM privileged_grants WHERE cid=?", (old,))
            conn.execute("DELETE FROM checks WHERE name=?", (c.name,))
            conn.execute("DELETE FROM version_cache WHERE cid IN (?,?)", (old, c.id))
            if local or remote:
                discovery.set_mode(conn, c, "remote" if remote else "local", c.attrs["Config"]["Image"])
    discovery.wake.set()
    for _, old, c in changed:
        automation_ops.record_audit(m.data, "system" if automatic else getattr(g, "current_user", None) or session.get("username"),
                                    "container", action, c.name, "ok", old[:12] + " → " + c.id[:12])


def _release(m, project, old, name):
    """Forget the registration only. No Docker client is needed or invoked."""
    with m.status_db() as conn:
        row = takeover.entry(conn, project)
        if not row or row[0] != old or row[1] != name:
            raise _Conflict("接管记录已变化或输入的容器名不一致")
        with update_center.queue_lock:
            if {project, "adopt-" + old[:20]} & update_center.active_projects:
                raise _Conflict("接管或更新任务仍在执行，请稍后重试")
        adoption_archive.archive(conn, project, row, "解除接管")
        if conn.execute("DELETE FROM adopted WHERE project=? AND cid=? AND name=?",
                        (project, old, name)).rowcount != 1:
            raise _Conflict("接管记录已变化，请刷新页面")
        for table in ("adoption_baselines", "adoption_details"):
            if adoption_archive._exists(conn, table):
                conn.execute(f"DELETE FROM {table} WHERE project=? AND cid=?", (project, old))
        conn.execute("DELETE FROM privileged_grants WHERE cid=?", (old,))
        conn.execute("DELETE FROM checks WHERE name=?", (name,))
        if adoption_archive._exists(conn, "version_cache"):
            conn.execute("DELETE FROM version_cache WHERE cid=?", (old,))
    automation_ops.record_audit(m.data, getattr(g, "current_user", None) or session.get("username"),
                                "container", "解除接管", name, "ok", old[:12])
    discovery.wake.set()


def _reserve(release, operations):
    for lock in (operations, update_center.adopt_lock):
        if not lock.acquire(blocking=False):
            raise _Conflict("容器操作正在进行，请稍后重试")
        release.callback(lock.release)


def reconcile(m):
    """A disabled installation never contacts Docker for this job."""
    try:
        with m.status_db() as conn:
            if not adoption_archive._exists(conn,"adoption_options") or not conn.execute(
                    "SELECT 1 FROM adoption_options WHERE id=1 AND enabled=1").fetchone():
                return
        with ExitStack() as release:
            _reserve(release, m.operations)
            engine = m.docker.from_env(timeout=15)
            release.callback(engine.close)
            for item in scan(m, engine):
                if item["mode"] == "safe" and item["risk"] == "低":
                    plan = _signer(m).loads(item["token"], max_age=900)
                    try:
                        _repair(m, engine, [plan], automatic=True)
                    except _Conflict:
                        # A changed or unhealthy candidate must not starve later projects.
                        continue
    except _Conflict:
        return
    except Exception as exc:
        m.app.logger.warning("自动恢复接管未完成 %s", type(exc).__name__)


def register(m):
    adoption_archive.register(m)

    @m.app.post("/health/adoptions/automatic")
    def automatic_adoption():
        if (getattr(g, "current_role", None) or session.get("role")) != "admin":
            return jsonify(ok=False, message="仅管理员可设置自动恢复"), 403
        value = request.form.get("enabled")
        if value not in ("0","1"):
            return jsonify(ok=False, message="请选择是否开启"), 400
        with m.status_db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS adoption_options(id INTEGER PRIMARY KEY, enabled INTEGER)")
            conn.execute("INSERT OR REPLACE INTO adoption_options VALUES(1,?)", (int(value),))
        automation_ops.record_audit(m.data, getattr(g, "current_user", None) or session.get("username"),
                                    "container", "自动恢复接管设置", "LyDeck", "ok", "开启" if value=="1" else "关闭")
        return jsonify(ok=True, message="自动恢复接管已" + ("开启" if value=="1" else "关闭"))

    @m.app.post("/health/adoptions/release")
    def release_adoption():
        if (getattr(g, "current_role", None) or session.get("role")) != "admin":
            return jsonify(ok=False, message="仅管理员可解除接管"), 403
        project, old, name = (request.form.get(k, "") for k in ("project", "old_id", "confirm"))
        if not project or not _CID.fullmatch(old) or not name:
            return jsonify(ok=False, message="请核对接管记录并输入完整容器名"), 400
        try:
            with ExitStack() as release:
                _reserve(release, m.operations)
                _release(m, project, old, name)
        except _Conflict as exc:
            return jsonify(ok=False, message=str(exc)), 409
        except sqlite3.Error:
            return jsonify(ok=False, message="无法保存接管记录，请稍后重试"), 503
        return jsonify(ok=True, message="已解除接管，未重启或删除容器，已有回滚点转入归档")

    @m.app.post("/health/adoptions/repair")
    def repair_adoptions():
        if (getattr(g, "current_role", None) or session.get("role")) != "admin":
            return jsonify(ok=False, message="仅管理员可修复接管记录"), 403
        tokens = request.form.getlist("token")
        local = request.form.get("local") == "1"
        remote = request.form.get("remote") == "1"
        if remote and (local or len(tokens) != 1):
            return jsonify(ok=False, message="请逐条确认在线来源"), 400
        if local and len(tokens) != 1:
            return jsonify(ok=False, message="仅本地模式需要逐条设置"), 400
        if not 1 <= len(tokens) <= 100:
            return jsonify(ok=False, message="每次请选择 1 至 100 条记录"), 400
        try:
            plans = [_signer(m).loads(t, max_age=900) for t in tokens]
            if len({p[0] for p in plans}) != len(plans):
                return jsonify(ok=False, message="存在重复记录"), 400
            with ExitStack() as release:
                _reserve(release, m.operations)
                client = m.docker.from_env(timeout=15)
                release.callback(client.close)
                _repair(m, client, plans, local, remote)
        except BadData:
            return jsonify(ok=False, message="体检结果已失效，请重新体检"), 409
        except _Conflict as exc:
            return jsonify(ok=False, message=str(exc)), 409
        except m.docker.errors.NotFound:
            return jsonify(ok=False, message="目标容器已变化，请重新体检"), 409
        except (m.docker.errors.DockerException, OSError, sqlite3.Error) as exc:
            m.app.logger.warning("接管修复未完成 %s", type(exc).__name__)
            return jsonify(ok=False, message="无法核对容器或写入接管记录，请稍后重试"), 503
        message = "已重新绑定并设为仅本地，未重启容器" if local else f"已修复 {len(plans)} 条接管记录，未重启容器"
        if remote:
            message = "已确认当前镜像仓库并开启远程检测，未重启容器"
        return jsonify(ok=True, repaired=len(plans), message=message)
