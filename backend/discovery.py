"""Read-only background discovery, separate from the policy-driven deployment loop."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import yaml
from flask import jsonify
import delivery
import dockerhub
import net_accel
import random
import registries as reg_mod
import update_policy
from updates import local_build

interval = max(900, int(os.getenv("VERSION_SCAN_SECONDS", "21600")))
active = threading.Lock()
wake = threading.Event()
shared = {}
generation = 0
manual_locks = [threading.Lock() for _ in range(16)]
_cooldown_lock = threading.Lock()
_registry_cooldowns = {}


def host_for(ref):
    return "docker.io" if dockerhub.repository(ref) else ref.split("/")[0]


def invalidate(conn, host):
    global generation
    generation += 1
    shared.clear()
    for cid, (ref, _, _, _) in cache(conn).items():
        if host_for(ref) == host:
            conn.execute("UPDATE version_cache SET stamp=0 WHERE cid=?", (cid,))


def period(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS scan_preferences(id INTEGER PRIMARY KEY,hours INTEGER)")
    row = conn.execute("SELECT hours FROM scan_preferences WHERE id=1").fetchone()
    return row[0] * 3600 if row else interval


def ttl(result, base):
    if result.get("failed"):
        if "rate_limited" in (result.get("error_code"), result.get("tag_error_code")):
            return min(3600, 900 * 2 ** min(2, max(0, result.get("attempt", 1) - 1)))
        return min(86400, 900 * 2 ** min(6, result.get("attempt", 1) - 1))
    return base


def cache(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS version_cache(
        cid TEXT PRIMARY KEY,ref TEXT NOT NULL,stamp INTEGER,result TEXT,notified TEXT)""")
    return {cid: (ref, stamp, json.loads(result), notified) for cid, ref, stamp, result, notified in
            conn.execute("SELECT * FROM version_cache")}


def kind(state, tags):
    if state == "有更新":
        return "both" if tags else "same"
    return "upgrade" if tags else "none"


def reuse_seconds(result):
    if not result.get("failed"):
        return 60
    return 60 if "限制请求频率" in (result.get("failure", "") + result.get("tag_failure", "")) else 10


def registry_cooldown(host):
    now = time.time()
    with _cooldown_lock:
        until = float(_registry_cooldowns.get(host, 0) or 0)
        if until <= now:
            _registry_cooldowns.pop(host, None)
            until = 0.0
    if host == "docker.io":
        until = max(until, float(dockerhub.cooldown or 0))
    return until


def active_registry_cooldowns():
    now = time.time()
    with _cooldown_lock:
        out = {h: int(u + 0.999) for h, u in _registry_cooldowns.items() if u > now}
    if float(dockerhub.cooldown or 0) > now:
        out["docker.io"] = max(out.get("docker.io", 0), int(dockerhub.cooldown + 0.999))
    return out


def record_registry_backoff(host, result):
    if not host:
        return 0
    is_rl = (
        result.get("error_code") == "rate_limited"
        or result.get("tag_error_code") == "rate_limited"
        or "限制请求频率" in (result.get("failure", "") + result.get("tag_failure", ""))
    )
    with _cooldown_lock:
        if not is_rl:
            if not result.get("failed"):
                _registry_cooldowns.pop(host, None)
            return 0
        attempt = max(1, int(result.get("attempt") or 1))
        delay = min(3600, 60 * (2 ** min(5, attempt - 1)))
        until = max(float(_registry_cooldowns.get(host, 0) or 0), time.time() + delay)
        _registry_cooldowns[host] = until
        return int(until + 0.999)


def retry_at(ref, stamp, result):
    until = max(stamp + reuse_seconds(result), result.get("limit_until", 0))
    cd = registry_cooldown(host_for(ref))
    if cd > 0:
        until = max(until, int(cd + 0.999))
    return until


def resolve(m, c, ref, registries):
    if local_build(c, ref):
        return query(m, c, ref, registries)
    # Different installations of a floating tag can be on different images.
    key = (generation, ref, c.attrs.get("Image") or c.id)
    with manual_locks[hash(key) % len(manual_locks)]:
        now = time.monotonic()
        old = shared.get(key)
        if old and now - old[0] < reuse_seconds(old[1]):
            return dict(old[1])
        result = query(m, c, ref, registries)
        record_registry_backoff(host_for(ref), result)
        if len(shared) >= 512:
            shared.pop(next(iter(shared), None), None)
        shared[key] = (time.monotonic(), result)
        return dict(result)


def _classify(m, error):
    fn = getattr(m, "classify_error", None)
    if callable(fn):
        return fn(error)
    label = m.check_error(error)
    retryable = not any(w in label for w in ("限制请求频率", "拒绝访问", "不存在", "匹配平台", "证书"))
    code = "rate_limited" if "限制" in label else "auth_failed" if "拒绝访问" in label else "timeout" if "超时" in label else "unknown"
    return code, label, "", retryable


@net_accel.tracked_check
def query(m, c, ref, registries):
    reg_host, reg_type = reg_mod.registry_host_type(ref)
    if local_build(c, ref):
        return dict(state="本地镜像", tags=[], tag_channels=[], note="本地构建，不查询公共仓库",
                    failed=False, failure="", tag_failure="", error_code="", error_hint="",
                    tag_error_code="", registry=reg_host, registry_type="local")
    failure = tag_failure = error_code = error_hint = tag_error_code = ""
    state = ""
    for attempt in range(2):
        try:
            state, _ = m.check(c, ref)
            failure = error_code = error_hint = ""
            break
        except Exception as error:
            error_code, failure, error_hint, retryable = _classify(m, error)
            state = failure
            if not retryable or attempt == 1:
                break
            time.sleep(0.25)

    tags, note = [], ""
    for attempt in range(2):
        try:
            tags, note = m.version_tags(ref, c.image.attrs, registries)
            tag_failure = tag_error_code = ""
            if not tags and "架构" in (note or ""):
                tag_error_code = "arch_mismatch"
            break
        except Exception as error:
            tags = []
            tag_error_code, tag_failure, tag_hint, retryable = _classify(m, error)
            note = tag_failure
            if not error_code:
                error_code = tag_error_code
                error_hint = tag_hint
            if not retryable or attempt == 1:
                break
            time.sleep(0.25)

    return dict(
        state=state,
        tags=tags,
        tag_channels=update_policy.classify_tags(tags),
        note=note,
        failed=bool(failure or tag_failure),
        failure=failure,
        tag_failure=tag_failure,
        error_code=error_code,
        error_hint=error_hint,
        tag_error_code=tag_error_code,
        registry=reg_host,
        registry_type=reg_type,
    )


def merge(result, old, now):
    result["kind"] = kind(result["state"], result["tags"])
    if result.get("failed"):
        result["attempt"] = old.get("attempt", 0) + 1
        last = old.get("last_good")
        if last:
            result["last_good"] = last
            result["stale"] = True
    else:
        result["last_good"] = {k: result[k] for k in ("state", "tags", "kind")}
        result["last_good"]["stamp"] = now


def save(m, c, ref, result, notify=False):
    with m.status_db() as conn:
        previous = cache(conn).get(c.id)
        last = previous[3] if previous and previous[0] == ref else ""
        merge(result, previous[2] if previous and previous[0] == ref else {}, int(time.time()))
        if result.get('registry_type') != 'local':
            record_registry_backoff(host_for(ref), result)
        now = int(time.time())
        if "rate_limited" in (result.get("error_code"), result.get("tag_error_code")):
            result["limit_until"] = int(registry_cooldown(host_for(ref)) + 0.999)
        result["next"] = max(now + ttl(result, period(conn)), retry_at(ref, now, result))
        # Establish a baseline on first discovery, without flooding existing channels.
        if not previous and result["tags"]:
            last = result["tags"][0]
        conn.execute("INSERT OR REPLACE INTO version_cache VALUES(?,?,?,?,?)",
                     (c.id, ref, int(time.time()), json.dumps(result), last))
    tags = result["tags"]
    if notify and not result.get("stale") and tags and last != tags[0]:
        other = f"（其他可选：{', '.join(tags[1:4])}）" if len(tags) > 1 else ""
        msg = f"{ref} 有新版本 {tags[0]}{other}，容器 {c.name} 可前往「镜像更新中心」查看是否需要更新（LyDeck 镜像监测）"
        sent = delivery.send(m, "available", msg)
        if any(sent.values()):
            with m.status_db() as conn:
                conn.execute("UPDATE version_cache SET notified=? WHERE cid=? AND ref=?", (tags[0], c.id, ref))


def sweep(m):
    if not active.acquire(False):
        return
    engine = None
    try:
        engine = m.docker.from_env()
        live_containers = engine.containers.list(all=True)
        live_cids = {c.id for c in live_containers}
        live_names = {c.name for c in live_containers}
        with m.status_db() as conn:
            regs = dict(conn.execute("SELECT host,token_host FROM registry_settings"))
            specs = {p: yaml.safe_load(spec)["services"] for p, spec in conn.execute("SELECT project,spec FROM managed")}
            adopted = dict(conn.execute("SELECT cid,ref FROM adopted"))
            cached = cache(conn)
            base = period(conn)
            conn.execute("DELETE FROM version_cache WHERE stamp<?", (time.time() - max(base * 3, 604800),))
            if live_containers:
                stale_cids = [cid for cid in cached if cid not in live_cids]
                for stale_cid in stale_cids:
                    conn.execute("DELETE FROM version_cache WHERE cid=?", (stale_cid,))
                stale_checks = [name for (name,) in conn.execute("SELECT name FROM checks").fetchall() if name not in live_names]
                for stale_name in stale_checks:
                    conn.execute("DELETE FROM checks WHERE name=?", (stale_name,))

        def scan(c):
            try:
                p = c.labels.get("com.docker.compose.project")
                s = c.labels.get("com.docker.compose.service")
                ref = specs.get(p, {}).get(s, {}).get("image") or adopted.get(c.id) or c.attrs["Config"]["Image"]
                old = cached.get(c.id)
                if old and not (old[2].get("failed") and local_build(c, ref)) and "kind" in old[2] and old[0] == ref and old[1] and time.time() < max(old[1] + ttl(old[2], base), retry_at(ref, old[1], old[2])):
                    return
                save(m, c, ref, resolve(m, c, ref, regs), True)
            except Exception:
                m.app.logger.warning("镜像检查未完成 %s", c.id[:12])

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(scan, live_containers))
    finally:
        active.release()
        if engine:
            engine.close()


def register(m):
    @m.app.get("/update-center/results")
    def results():
        with m.status_db() as conn:
            entries = cache(conn)
            base = period(conn)
        return jsonify(active=active.locked(), interval=base, cooldown=int(dockerhub.cooldown),
                       registry_cooldowns=active_registry_cooldowns(),
                       rows={k: dict(v[2], next=max(v[1] + ttl(v[2], base), retry_at(v[0], v[1], v[2])), retry_at=retry_at(v[0], v[1], v[2]), ref=v[0], stamp=v[1]) for k, v in entries.items()})

    @m.app.post("/update-center/frequency")
    def frequency():
        hours = m.request.form.get("hours")
        if hours not in ("1", "3", "6", "12", "24"):
            m.abort(400)
        with m.status_db() as conn:
            period(conn)
            conn.execute("INSERT OR REPLACE INTO scan_preferences VALUES(1,?)", (int(hours),))
        wake.set()
        return jsonify(message="检测周期已保存")

    def worker():
        while True:
            try:
                sweep(m)
            except Exception:
                m.app.logger.warning("自动检测暂不可用，将重试")
            wake.wait(random.randint(90, 140))
            wake.clear()

    if "gunicorn" in m.sys.modules:
        threading.Thread(target=worker, daemon=True).start()
    else:
        m.app.config["discovery_worker"] = worker
