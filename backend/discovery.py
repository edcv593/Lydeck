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
from updates import image_origin, scan_repository, classify_error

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


def _ensure_cache(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS version_cache(
        cid TEXT PRIMARY KEY,ref TEXT NOT NULL,stamp INTEGER,result TEXT,notified TEXT)""")


def cached_entry(conn, cid):
    _ensure_cache(conn)
    row = conn.execute("SELECT ref,stamp,result,notified FROM version_cache WHERE cid=?", (cid,)).fetchone()
    return (row[0], row[1], json.loads(row[2]), row[3]) if row else None


def cache(conn):
    _ensure_cache(conn)
    return {cid: (ref, stamp, json.loads(result), notified) for cid, ref, stamp, result, notified in
            conn.execute("SELECT * FROM version_cache")}


def _identity(c):
    name = getattr(c, "name", "")
    attrs = getattr(c, "attrs", {})
    ref = ((attrs.get("Config") or {}).get("Image") or "") if isinstance(attrs, dict) else ""
    return (name, ref) if isinstance(name, str) and isinstance(ref, str) else ("", "")


SCAN_MODES = ("auto", "local", "paused", "remote")


def _preference(conn, c):
    name, ref = _identity(c)
    if not name or not ref:
        return "auto", False
    conn.execute("""CREATE TABLE IF NOT EXISTS image_scan_modes(
        name TEXT PRIMARY KEY, ref TEXT NOT NULL, mode TEXT NOT NULL)""")
    row = conn.execute("SELECT ref,mode FROM image_scan_modes WHERE name=?", (name,)).fetchone()
    if row:
        # v2.17.0 saved a full tag. Compare normalized names for both schemas.
        if scan_repository(row[0]) != scan_repository(ref):
            return "auto", True
        if row[1] in SCAN_MODES:
            return row[1], False
    return "auto", False


def scan_mode(conn, c):
    return _preference(conn, c)[0]


def _info(c, mode, changed=False):
    if changed:
        state, reason = "来源待确认", "同名容器的镜像仓库已变化，请在检测设置中确认新来源"
    elif mode == "paused":
        state, reason = "已暂停检测", "已暂停远程检测及自动更新"
    elif mode == "local":
        state, reason = "仅本地管理", "已指定仅本地管理，不查询远程仓库"
    elif mode == "remote":
        state, reason = "", "已指定强制远程检测"
    else:
        state, reason = image_origin(c, _identity(c)[1])
    return dict(mode=mode,skip=state,reason=reason,changed=changed)


def scan_info(conn, c):
    return _info(c, *_preference(conn,c))


def skipped(conn, c):
    return scan_info(conn,c)["skip"]


def skip_result(state, mode, note="", changed=False):
    return dict(state=state, tags=[], tag_channels=[], note=note, scan_mode=mode, changed=changed,
                failed=False, failure="", tag_failure="", error_code="", error_hint="",
                tag_error_code="", registry="", registry_type="local")


def set_mode(conn, c, mode, ref):
    if mode not in SCAN_MODES or not all(_identity(c)):
        raise ValueError("检测模式或容器信息无效")
    _preference(conn, c)
    conn.execute("INSERT OR REPLACE INTO image_scan_modes VALUES(?,?,?)",
                 (c.name,scan_repository(_identity(c)[1]),mode))
    _ensure_cache(conn)
    conn.execute("DELETE FROM version_cache WHERE cid=?", (c.id,))
    conn.execute("DELETE FROM checks WHERE name=?", (c.name,))
    p = c.labels.get("com.docker.compose.project", "")
    s = c.labels.get("com.docker.compose.service", "")
    if p and s:
        conn.execute("DELETE FROM project_image_checks WHERE project=? AND service=?", (p,s))
    info = _info(c,mode)
    if info["skip"]:
        result = skip_result(info["skip"],mode,info["reason"])
        _save_cache(conn, c, ref, result)
        _reflect_check(conn, c, result)


def backing_off(conn, c):
    ref = _identity(c)[1]
    if not ref or not isinstance(getattr(c, "id", None), str):
        return False
    row = cached_entry(conn, c.id)
    if row and row[0] == ref and row[1] and row[2].get("failed"):
        return time.time() < max(row[1]+ttl(row[2], period(conn)), retry_at(ref,row[1],row[2]))
    return registry_cooldown(host_for(ref)) > time.time()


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


def resolve(m, c, ref, registries, *, force_remote=False):
    if not force_remote:
        skip, reason = image_origin(c,ref)
        if skip:
            return skip_result(skip, "auto", reason)
    # Different installations of a floating tag can be on different images.
    key = (generation, force_remote, ref, c.attrs.get("Image") or c.id)
    with manual_locks[hash(key) % len(manual_locks)]:
        now = time.monotonic()
        old = shared.get(key)
        if old and now - old[0] < reuse_seconds(old[1]):
            return dict(old[1])
        result = query(m, c, ref, registries, force_remote=force_remote)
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
def query(m, c, ref, registries, *, force_remote=False):
    reg_host, reg_type = reg_mod.registry_host_type(ref)
    if not force_remote:
        skip, reason = image_origin(c,ref)
        if skip:
            return skip_result(skip,"auto",reason)
    failure = tag_failure = error_code = error_hint = tag_error_code = ""
    state = ""
    remote_digest = ""
    for attempt in range(2):
        try:
            state, remote_digest = m.check(c,ref,force_remote=True) if force_remote else m.check(c,ref)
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
        digest=str(remote_digest or ""),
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


def next_time(ref, stamp, result, base):
    if result.get("registry_type") == "local":
        return 0
    last = stamp if result.get("failed") else result.get("discovery_stamp",stamp)
    return max(last + ttl(result, base), retry_at(ref,stamp,result))


def _save_cache(conn, c, ref, result):
    import smart_updates
    previous = cached_entry(conn, c.id)
    name, image = _identity(c)
    smart_updates.observe(conn, c, ref, result.get("state"), result.get("digest"))
    if name and image:
        # Remember even implicit auto to block a new repository after replacement.
        conn.execute("INSERT OR IGNORE INTO image_scan_modes VALUES(?,?,?)",
                     (name,scan_repository(image),"auto"))
    last = previous[3] if previous and previous[0] == ref else ""
    merge(result, previous[2] if previous and previous[0] == ref else {}, int(time.time()))
    if result.get('registry_type') != 'local':
        record_registry_backoff(host_for(ref), result)
    now = int(time.time())
    if "rate_limited" in (result.get("error_code"), result.get("tag_error_code")):
        result["limit_until"] = int(registry_cooldown(host_for(ref)) + 0.999)
    result["next"] = next_time(ref, now, result, period(conn))
    # Establish a baseline on first discovery, without flooding existing channels.
    if not previous and result["tags"]:
        last = result["tags"][0]
    conn.execute("INSERT OR REPLACE INTO version_cache VALUES(?,?,?,?,?)",
                 (c.id, ref, int(time.time()), json.dumps(result), last))
    return last


def _reflect_check(conn, c, result):
    # Mirror the latest discovery into the legacy status, keeping the notification dedup key.
    if not _identity(c)[0]:
        return
    error = result.get("failure") or result.get("tag_failure") or ""
    conn.execute("""
        INSERT INTO checks VALUES (?,?,?,?,?)
        ON CONFLICT(name) DO UPDATE SET state=excluded.state,detail=excluded.detail,
            successful=CASE WHEN excluded.successful>0 THEN excluded.successful ELSE checks.successful END
    """, (c.name, result["state"], error, 0 if result.get("failed") else int(time.time()), ""))


def reflect(conn, c, state, detail):
    """Record digest checks without moving the deadline for background tag discovery."""
    ref = _identity(c)[1]
    if not ref or not isinstance(getattr(c, "id", None), str):
        return
    if state not in ("已是当前版本", "有更新", "固定摘要", "检查失败"):
        return
    old = cached_entry(conn, c.id)
    prior = old[2] if old and old[0] == ref else {}
    info = scan_info(conn,c)
    if info["skip"]:
        return
    result = {"state":state,"tags":prior.get("tags", []),"tag_channels":prior.get("tag_channels", []),
              "failed":state=="检查失败", "scan_mode":info["mode"],
              "discovery_stamp":prior.get("discovery_stamp", old[1] if old and old[0]==ref else 0)}
    if result["failed"]:
        # check_error() already reduced the exception to a safe status string.
        signals = {"超时":"timeout","拒绝访问":"denied","限制请求频率":"429","域名解析失败":"getaddrinfo",
                   "证书验证失败":"x509:","标签不存在":"404","匹配平台":"arch_mismatch"}
        code, message, hint, _ = classify_error(next((v for k,v in signals.items() if k in detail), detail))
        result.update(failure=message,error_code=code,error_hint=hint,tags=[],tag_channels=[])
    elif prior.get("tag_failure"):
        result["discovery_stamp"] = 0
    _save_cache(conn, c, ref, result)


def save(m, c, ref, result, notify=False):
    with m.status_db() as conn:
        # A policy can change while a remote request is in flight.
        info = scan_info(conn,c)
        mode = info["mode"]
        if info["skip"]:
            result.clear()
            result.update(skip_result(info["skip"],mode,info["reason"],info["changed"]))
        elif result.get("registry_type") == "local":
            return
        result["scan_mode"] = mode
        last = _save_cache(conn, c, ref, result)
        _reflect_check(conn, c, result)
    tags = result.get("tags") or []
    remote_digest = str(result.get("digest") or "").strip()
    is_same_update = result.get("state") == "有更新"
    if notify and not result.get("stale") and not result.get("failed"):
        notify_key = ""
        msg = ""
        if tags:
            notify_key = tags[0]
            other = f"（其他可选：{', '.join(tags[1:4])}）" if len(tags) > 1 else ""
            same_note = "（当前标签亦有新镜像）" if is_same_update else ""
            msg = f"{ref} 有新版本 {tags[0]}{other}{same_note}，容器 {c.name} 可前往「镜像更新中心」查看是否需要更新（LyDeck 镜像监测）"
        elif is_same_update:
            notify_key = "有更新" + (remote_digest or ref)
            msg = f"{ref} 有新版本，容器 {c.name} 可前往「镜像更新中心」查看是否需要更新（LyDeck 镜像监测）"
        if notify_key and last != notify_key:
            already_notified = False
            locked_or_ignored = False
            with m.status_db() as conn:
                chk = conn.execute("SELECT notified FROM checks WHERE name=?", (c.name,)).fetchone()
                if chk and chk[0] and (
                    chk[0] == notify_key
                    or (remote_digest and chk[0] == "有更新" + remote_digest)
                ):
                    already_notified = True
                data_dir = getattr(m, "data", None)
                if not already_notified and data_dir:
                    try:
                        pol = update_policy.load_policy(data_dir)
                        proj = (getattr(c, "labels", None) or {}).get("com.docker.compose.project", "")
                        if update_policy.is_locked(pol, conn, c.name, proj):
                            locked_or_ignored = True
                        elif tags and update_policy.is_ignored(pol, c.name, tags[0]):
                            locked_or_ignored = True
                    except Exception:
                        pass
            if already_notified:
                with m.status_db() as conn:
                    conn.execute("UPDATE version_cache SET notified=? WHERE cid=? AND ref=?", (notify_key, c.id, ref))
            elif not locked_or_ignored:
                sent = delivery.send(m, "available", msg)
                if any(sent.values()):
                    with m.status_db() as conn:
                        conn.execute("UPDATE version_cache SET notified=? WHERE cid=? AND ref=?", (notify_key, c.id, ref))
                        if is_same_update and remote_digest:
                            conn.execute("UPDATE checks SET notified=? WHERE name=?", ("有更新" + remote_digest, c.name))


def scan_targets(engine):
    """Transient probes can disappear between Docker list and inspect."""
    return [c for c in engine.containers.list(all=True, ignore_removed=True)
            if (getattr(c,"labels",None) or {}).get("io.lydeck.health-helper") != "1"]


def sweep(m):
    if not active.acquire(False):
        return
    engine = None
    try:
        engine = m.docker.from_env()
        live_containers = scan_targets(engine)
        live_cids = {c.id for c in live_containers}
        live_names = {c.name for c in live_containers}
        with m.status_db() as conn:
            regs = dict(conn.execute("SELECT host,token_host FROM registry_settings"))
            specs = {p: yaml.safe_load(spec)["services"] for p, spec in conn.execute("SELECT project,spec FROM managed")}
            adopted = dict(conn.execute("SELECT cid,ref FROM adopted"))
            cached = cache(conn)
            modes = {c.id:_preference(conn,c) for c in live_containers}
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
                info = _info(c,*modes[c.id])
                mode, reason = info["mode"],info["skip"]
                matched = old and old[0] == ref and old[1] and "kind" in old[2]
                if reason:
                    if not matched or old[2].get("state") != reason or old[2].get("scan_mode") != mode:
                        save(m,c,ref,skip_result(reason,mode,info["reason"],info["changed"]))
                    return
                if matched and old[2].get("registry_type") != "local" and old[2].get("scan_mode","auto") == mode:
                    result = old[2]
                    if time.time() < next_time(ref,old[1],result,base):
                        return
                elif registry_cooldown(host_for(ref)) > time.time():
                    return
                save(m, c, ref, resolve(m,c,ref,regs,force_remote=mode=="remote"), True)
            except Exception as exc:
                m.app.logger.warning("镜像检查未完成 %s · %s", c.id[:12], type(exc).__name__)

        policy = update_policy.load_policy(m.data) if getattr(m, "data", None) else {}
        with ThreadPoolExecutor(max_workers=policy.get("scan_workers", 3)) as pool:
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
                       rows={k: dict(v[2], next=next_time(v[0],v[1],v[2],base), retry_at=retry_at(v[0], v[1], v[2]), ref=v[0], stamp=v[1]) for k, v in entries.items()})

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
            except Exception as exc:
                m.app.logger.warning("自动检测暂不可用，将重试 · %s", type(exc).__name__)
            wake.wait(random.randint(90, 140))
            wake.clear()

    if "gunicorn" in m.sys.modules:
        threading.Thread(target=worker, daemon=True).start()
    else:
        m.app.config["discovery_worker"] = worker
