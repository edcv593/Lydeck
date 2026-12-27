"""Historical adoption rollback points are read-only, never executable rollback plans."""
from contextlib import closing
import json
import re
import sqlite3
import time

from flask import g, jsonify, request, session

import project_backups


def _exists(conn, table):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _manifest(data, project, key):
    if not re.fullmatch(r"adopt-[a-z0-9_-]+", project) or not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError("无效的归档备份编号")
    root = data / "backups" / project
    path = root / key / "manifest.json"
    if (any(p.is_symlink() for p in (root.parent, root, path.parent, path))
            or not path.is_file() or path.stat().st_size > 1024 * 1024):
        raise ValueError("备份路径异常或清单缺失")
    return path


def link_snapshot(conn, data, project, pin, key):
    """Only a successful update knows which pre-update backup belongs to its pin."""
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_snapshot_links(
        project TEXT PRIMARY KEY, pin TEXT, backup_key TEXT, manifest_sha TEXT)""")
    conn.execute("DELETE FROM adoption_snapshot_links WHERE project=?", (project,))
    if pin and key:
        checksum = project_backups.checksum(_manifest(data, project, key))
        conn.execute("INSERT INTO adoption_snapshot_links VALUES(?,?,?,?)", (project, pin, key, checksum))


def archive(conn, project, row, action):
    """Call inside the same transaction as the rebind or release operation."""
    old, name, ref, previous, pin, pinned_id, stamp = row
    if not (pin or previous or pinned_id):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS adoption_rollback_archive(
        id INTEGER PRIMARY KEY, stamp INTEGER NOT NULL, project TEXT, name TEXT, old_id TEXT,
        ref TEXT, previous TEXT, pin TEXT, pinned_id TEXT, fingerprint TEXT,
        action TEXT, backup_key TEXT, manifest_sha TEXT)""")
    link = None
    if _exists(conn, "adoption_snapshot_links"):
        link = conn.execute("SELECT backup_key,manifest_sha FROM adoption_snapshot_links "
                            "WHERE project=? AND pin=?", (project, pin)).fetchone()
        conn.execute("DELETE FROM adoption_snapshot_links WHERE project=?", (project,))
    conn.execute("""INSERT INTO adoption_rollback_archive(
        stamp,project,name,old_id,ref,previous,pin,pinned_id,fingerprint,action,backup_key,manifest_sha)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (int(time.time()), project, name, old, ref, previous, pin, pinned_id, stamp, action, *(link or ("", ""))))


def protected_ids(conn):
    """Return exact identifiers for storage cleanup, including historical rollback tags."""
    if not _exists(conn, "adoption_rollback_archive"):
        return set()
    return {v for row in conn.execute("SELECT pinned_id,pin FROM adoption_rollback_archive") for v in row if v}


def _verify_backup(data, project, key, checksum):
    try:
        manifest = _manifest(data, project, key)
        if project_backups.checksum(manifest) != checksum:
            return False, "备份清单与更新时不一致"
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        if meta.get("skipped_mounts"):
            return False, "备份不完整，部分挂载未归档"
        if not meta.get("mounts"):
            return False, "只有配置检查点，没有可恢复的挂载数据"
        project_backups.validated_snapshot(manifest.parent.parent, key, meta["mounts"], None, "")
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return False, "备份缺失、损坏或校验不通过"
    return True, "已核对备份清单、文件摘要与挂载归档"


def verify(m, record):
    project, pin, image_id, key, checksum = record
    image_ok = False
    if pin and image_id:
        with closing(m.docker.from_env(timeout=12)) as engine:
            try:
                image_ok = engine.images.get(pin).id == image_id
            except m.docker.errors.NotFound:
                pass
    files = []
    if key:
        valid, reason = _verify_backup(m.data, project, key, checksum)
        files.append(dict(key=key, ok=valid, reason=reason))
    backup_ok = bool(files and files[0]["ok"])
    message = ["原镜像已核对" if image_ok else "原镜像缺失或镜像 ID 不匹配"]
    message.append(files[0]["reason"] if files else "无可确认的关联备份，不能推断为最近一次备份")
    return dict(ok=image_ok and backup_ok, message="。".join(message), image_ok=image_ok,
                backup_count=len(files), backup_ok=backup_ok, backups=files)


def register(m):
    def admin():
        return (getattr(g, "current_role", None) or session.get("role")) == "admin"

    @m.app.get("/health/adoptions/archive")
    def adoption_archives():
        if not admin():
            return jsonify(ok=False, message="仅管理员可查看归档"), 403
        with m.status_db() as conn:
            if not _exists(conn, "adoption_rollback_archive"):
                return jsonify(items=[])
            result = conn.execute("""SELECT id,stamp,project,name,old_id,ref,previous,pin,pinned_id,action,
                                  (backup_key!='') AS backup_count FROM adoption_rollback_archive
                                  ORDER BY id DESC LIMIT 100""")
            fields = [col[0] for col in result.description]
            return jsonify(items=[dict(zip(fields, row)) for row in result])

    @m.app.post("/health/adoptions/archive/check")
    def check_adoption_archive():
        if not admin():
            return jsonify(ok=False, message="仅管理员可校验归档"), 403
        archive_id = request.form.get("id", "")
        if not re.fullmatch("[1-9][0-9]{0,17}", archive_id):
            return jsonify(ok=False, message="归档编号无效"), 400
        with m.status_db() as conn:
            row = _exists(conn, "adoption_rollback_archive") and conn.execute(
                "SELECT project,pin,pinned_id,backup_key,manifest_sha FROM adoption_rollback_archive WHERE id=?",
                (archive_id,)).fetchone()
        if not row:
            return jsonify(ok=False, message="未找到归档记录"), 404
        try:
            return jsonify(verify(m, row))
        except (m.docker.errors.DockerException, OSError, sqlite3.Error):
            return jsonify(ok=False, message="暂时无法校验归档，请稍后重试"), 503
