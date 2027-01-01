"""Policy evidence shared by scheduled checks and read-only previews."""
import math
import re
import shutil
import time
from contextvars import ContextVar

import update_policy

DDL = """CREATE TABLE IF NOT EXISTS update_evidence(
 name TEXT PRIMARY KEY, cid TEXT, ref TEXT, state TEXT, digest TEXT, first_seen INTEGER, checked INTEGER);
"""
batch = ContextVar("update_batch", default=None)


def observe(conn, c, ref, state, digest):
    if not all(isinstance(s, str) and s for s in (c.name, c.id, ref, state)):
        return
    if state not in ("有更新", "已是当前版本") or not isinstance(digest, str):
        return
    conn.execute(DDL)
    stamp = int(time.time())
    conn.execute("""INSERT INTO update_evidence VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET cid=excluded.cid,ref=excluded.ref,state=excluded.state,
        digest=excluded.digest,checked=excluded.checked,
        first_seen=CASE WHEN cid=excluded.cid AND ref=excluded.ref AND state=excluded.state
        AND digest=excluded.digest THEN first_seen ELSE excluded.first_seen END""",
        (c.name, c.id, ref, state, digest, stamp, stamp))


def evidence(conn, c, ref):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='update_evidence'").fetchone():
        return None
    return conn.execute("SELECT state,digest,first_seen,checked FROM update_evidence WHERE name=? AND cid=? AND ref=?",
                        (c.name, c.id, ref)).fetchone()


def classify(current, target):
    if current == target:
        return "同标签"
    if update_policy.is_prerelease(target):
        return "测试版"
    def parse(s):
        match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)([-_].*)?", s)
        return (tuple(map(int, match.group(1, 2, 3))), match[4]) if match else ((), None)
    a, b = parse(current), parse(target)
    if not a[0] or not b[0] or a[1] != b[1] or b[0] <= a[0]:
        return "需核对"
    return next(label for x, y, label in zip(a[0], b[0], ("大版本", "小版本", "补丁")) if x != y)


def risk(c):
    host = c.attrs.get("HostConfig") or {}
    mounts = c.attrs.get("Mounts") or []
    if host.get("Privileged") or host.get("Devices") or host.get("CapAdd"):
        return "高", "特权、设备或附加权限"
    if any(host.get(k) == "host" for k in ("PidMode", "IpcMode", "NetworkMode")):
        return "高", "共享主机命名空间"
    for mount in mounts:
        source = (mount.get("Source") or "").rstrip("/") or "/"
        if source.endswith(".sock") or (mount.get("RW") and
                (source == "/" or source.startswith(("/etc/", "/dev/", "/sys/", "/proc/", "/root/", "/var/lib/docker/")) or source in ("/etc", "/dev", "/sys", "/proc", "/root", "/var/lib/docker"))):
            return "高", "敏感主机挂载"
    return ("中" if any(m.get("RW") for m in mounts) else "低"), ""


def gate(policy, c, data, record):
    level, danger = risk(c)
    if danger:
        return "高风险，仅手动更新 · " + danger
    state = c.attrs.get("State") or {}
    if state.get("Running") is False or state.get("Paused") or state.get("Restarting") or (state.get("Health") or {}).get("Status") in ("unhealthy", "starting"):
        return "容器健康状态未就绪"
    minimum = policy.get("min_free_mb", 512)
    if minimum:
        try:
            if shutil.disk_usage(data).free < minimum * 1024**2:
                return "备份分区可用空间不足"
        except OSError:
            return "无法检查备份分区"
    hours = policy.get("observe_hours", 0)
    if hours and (not record or record[0] != "有更新" or not record[1]):
        return "等待首次确认更新摘要"
    if hours:
        remaining = record[2] + hours * 3600 - time.time()
        if remaining > 0:
            return f"观察期剩余 {math.ceil(remaining/60)} 分钟"
    return ""


def describe(conn, c, policy, data, ref, cached):
    record = evidence(conn, c, ref)
    level, _ = risk(c)
    status = "待检测"
    tags = []
    stamp = record[3] if record else 0
    if record:
        status = record[0]
    if cached and cached[0] == ref and cached[1]:
        tags = cached[2].get("tags") or []
        if cached[1] >= stamp:
            status = cached[2].get("state") or status
            stamp = cached[1]
    current = update_policy._extract_tag_from_ref(ref)
    candidates = []
    for tag in tags:
        if isinstance(tag, str) and tag != current:
            kind = classify(current, tag)
            if kind != "需核对" and kind not in [t["kind"] for t in candidates]:
                candidates.append(dict(tag=tag, kind=kind))
    if update_policy.database_image(ref, policy.get("database_images")):
        level = "高"
    import update_recovery
    hold = update_recovery.blocked(data, c.name, ref, record[1]) if record and status == "有更新" else ""
    return dict(level=level, status=status, checked=stamp, candidates=candidates,
                hold=hold or gate(policy if status == "有更新" else dict(policy, observe_hours=0), c, data, record))


def ordered(containers):
    """Respect Compose dependency labels within a project, retaining stable order."""
    remaining = list(containers)
    def key(c):
        return (c.labels.get("com.docker.compose.project"), c.labels.get("com.docker.compose.service"))
    while remaining:
        keys = {key(c) for c in remaining}
        for i, c in enumerate(remaining):
            deps = str(c.labels.get("com.docker.compose.depends_on") or "").split(",")
            if not any((key(c)[0], d.split(":")[0]) in keys for d in deps if d):
                yield remaining.pop(i)
                break
        else:
            yield from remaining
            return


def reusable(engine, ref, digest):
    cache = batch.get()
    if cache is None or not digest or (ref, digest) not in cache:
        return False
    try:
        return engine.images.get(ref).id == cache[ref, digest]
    except Exception:
        return False


def remember(ref, digest, image):
    cache = batch.get()
    if cache is not None and digest and isinstance(image.id, str):
        cache[ref, digest] = image.id
