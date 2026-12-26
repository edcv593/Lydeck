"""Read-only drift detection and administrator-initiated repair of adoption records."""
from contextlib import ExitStack
from hashlib import sha256
import json
import re
import sqlite3

from flask import g, jsonify, request, session
from itsdangerous import BadData, URLSafeTimedSerializer

import automation_ops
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


def remember(conn, c):
    """Record a baseline only on explicit adoption or successful replacement."""
    try:
        signature = _signature(c)
    except (AttributeError, KeyError, TypeError, ValueError):
        return  # Incomplete inspect data can never qualify for batch repair.
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_baselines(
        project TEXT PRIMARY KEY, cid TEXT NOT NULL, signature TEXT NOT NULL)""")
    conn.execute("""INSERT OR REPLACE INTO adoption_baselines(project,cid,signature)
                    SELECT project,cid,? FROM adopted WHERE cid=?""", (signature, c.id))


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
    signature = _signature(c)
    if c.attrs["Config"]["Image"] != ref:
        return "confirm", "镜像引用已变化，请核对镜像与挂载", signature
    if pin or pinned_id:
        return "confirm", "重新绑定会解除旧回滚点", signature
    if not owner or not c.labels.get(_SERVICE) or not c.attrs.get("Image"):
        return "confirm", "无法核实项目归属或镜像 ID", signature
    saved = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='adoption_baselines'").fetchone():
        saved = conn.execute("SELECT signature FROM adoption_baselines WHERE project=? AND cid=?",
                             (project, old)).fetchone()
    if not saved:
        return "confirm", "缺少旧配置摘要，请核对归属与挂载", signature
    if saved[0] != signature:
        return "confirm", "镜像、挂载、项目归属或运行配置已变化", signature
    return "safe", "项目、镜像、挂载及运行配置一致", signature


def _inspect(m, conn, policy, project, row, old_container, candidate):
    old, name, ref = row[:3]
    item = dict(project=project, name=name, old_id=old, old_ref=ref,
                new_id=candidate.id if candidate else "",
                new_ref=candidate.attrs["Config"]["Image"] if candidate else "",
                mode="blocked", token="")
    if old_container is not None:
        return dict(item, reason="旧容器仍存在，名称已变化，请先核对")
    if candidate is None:
        return dict(item, reason="未找到同名容器，保留原接管记录")
    if (not _CID.fullmatch(old) or not _CID.fullmatch(candidate.id)
            or old == candidate.id or candidate.name != name):
        return dict(item, reason="容器标识不匹配")
    mode, reason, signature = _assess(m, conn, policy, project, row, candidate)
    item.update(mode=mode, reason=reason)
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


def _repair(m, client, plans):
    policy = update_policy.load_policy(m.data)
    changed = []
    with m.status_db() as conn:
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
            if mode != "safe" and (len(plans) != 1 or request.form.get("confirm") != name):
                raise _Conflict("请单独输入完整容器名确认")
            changed.append((project, old, c))
        # Validate every selected item before writing. A race aborts the entire transaction.
        discovery.cache(conn)
        for project, old, c in changed:
            updated = conn.execute(
                "UPDATE adopted SET cid=?,ref=?,previous=NULL,pin=NULL,pinned_id=NULL,stamp=NULL "
                "WHERE project=? AND cid=? AND name=?", (c.id, c.attrs["Config"]["Image"], project, old, c.name))
            if updated.rowcount != 1:
                raise _Conflict("接管记录已变化，请重新体检")
            remember(conn, c)
            conn.execute("DELETE FROM privileged_grants WHERE cid=?", (old,))
            conn.execute("DELETE FROM checks WHERE name=?", (c.name,))
            conn.execute("DELETE FROM version_cache WHERE cid IN (?,?)", (old, c.id))
    discovery.wake.set()
    for _, old, c in changed:
        automation_ops.record_audit(m.data, getattr(g, "current_user", None) or session.get("username"),
                                    "container", "修复接管记录", c.name, "ok", old[:12] + " → " + c.id[:12])


def register(m):
    @m.app.post("/health/adoptions/repair")
    def repair_adoptions():
        if (getattr(g, "current_role", None) or session.get("role")) != "admin":
            return jsonify(ok=False, message="仅管理员可修复接管记录"), 403
        tokens = request.form.getlist("token")
        if not 1 <= len(tokens) <= 100:
            return jsonify(ok=False, message="每次请选择 1 至 100 条记录"), 400
        try:
            plans = [_signer(m).loads(t, max_age=900) for t in tokens]
            if len({p[0] for p in plans}) != len(plans):
                return jsonify(ok=False, message="存在重复记录"), 400
            with ExitStack() as release:
                for lock in (m.operations, update_center.adopt_lock):
                    if not lock.acquire(blocking=False):
                        raise _Conflict("容器操作正在进行，请稍后重试")
                    release.callback(lock.release)
                client = m.docker.from_env(timeout=15)
                release.callback(client.close)
                _repair(m, client, plans)
        except BadData:
            return jsonify(ok=False, message="体检结果已失效，请重新体检"), 409
        except _Conflict as exc:
            return jsonify(ok=False, message=str(exc)), 409
        except m.docker.errors.NotFound:
            return jsonify(ok=False, message="目标容器已变化，请重新体检"), 409
        except (m.docker.errors.DockerException, OSError, sqlite3.Error) as exc:
            m.app.logger.warning("接管修复未完成 %s", type(exc).__name__)
            return jsonify(ok=False, message="无法核对容器或写入接管记录，请稍后重试"), 503
        return jsonify(ok=True, repaired=len(plans), message=f"已修复 {len(plans)} 条接管记录，未重启容器")
