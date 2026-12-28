import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

import online_store

_SOURCE_LABELS = {"curated": "精选应用", "1panel": "1Panel", "casaos": "CasaOS 在线", "fnos": "飞牛社区"}

_precheck_lock = threading.Lock()
_pending_sources = set()
_precheck_state = {
    "running": False,
    "total": 0,
    "done": 0,
    "compatible": 0,
    "incompatible": 0,
    "skipped": 0,
    "last_app": "",
}


def _collect_pending_prechecks(m, include_incompatible=False, sources=None):
    with m.status_db() as conn:
        installed = {r[0].removeprefix("center-") for r in conn.execute("SELECT project FROM managed")}
        compat_done = {(r[0], r[1]): r[2] for r in conn.execute(
            "SELECT source,path,checked_at FROM store_compatibility JOIN store_modes USING(source,path) WHERE checked_at>?",
            (int(time.time()) - 86400,))}
        meta_map = {}
        for source, name, raw_meta in conn.execute("SELECT source, name, meta FROM store_metadata"):
            try:
                meta_map[(source, name)] = json.loads(raw_meta)
            except Exception:
                meta_map[(source, name)] = {}
        rows = conn.execute("SELECT source, name, paths FROM store_index").fetchall()
    ready = {m.store_key_parts(key)[0] for key, (meta, _, _) in m.store_entries().items()
             if not meta.get("problem")}
    groups = {}
    for source, name, raw_paths in rows:
        if source not in _SOURCE_LABELS or (sources is not None and source not in sources):
            continue
        try:
            paths = sorted(json.loads(raw_paths) or [], key=lambda path: [
                int(part) if i % 2 else part.lower() for i, part in enumerate(re.split(r"([0-9]+)", path))
            ])
        except Exception:
            paths = []
        if not paths:
            continue
        if not include_incompatible:
            paths = [path for path in paths if (source, path) not in compat_done]
        if not paths:
            continue
        key = source + "-" + name.lower().replace("_", "-")
        identity = m.store_identity(name)
        if identity in ready:
            continue
        version = (meta_map.get((source, name)) or {}).get("version")
        rank = (key not in installed, m.STORE_SOURCE_ORDER[source], key)
        # Within the four-attempt budget prefer untested versions, then retry oldest failures.
        candidates = sorted(reversed(paths), key=lambda path: compat_done.get((source, path), 0))
        groups.setdefault(identity, []).append((rank, (source, name, candidates, version)))
    return [[task for _, task in sorted(group)] for group in groups.values()], len(compat_done)


def category(reason):
    for pattern, label in [
        ("privileged|devices|cap_add", "特权与设备"),
        ("network_mode|网络", "网络模式"),
        ("ports|端口", "端口映射"),
        ("挂载|卷驱动|volumes", "目录与卷"),
        ("healthcheck|环境变量|env_file|environment", "变量与健康检查"),
        ("image|build|镜像|移除", "镜像与版本"),
    ]:
        if re.search(pattern, reason):
            return label
    return "其他配置"


def history(conn, selected, active):
    columns = ("id","started","automatic","total","finished","error","compatible","incompatible","skipped","advanced","native")
    rows = conn.execute("""
        SELECT b.id,b.started,b.automatic,b.total,b.finished,b.error,
               count(CASE WHEN r.status='ok' THEN 1 END),
               count(CASE WHEN r.status='bad' THEN 1 END),
               count(CASE WHEN r.status='skip' THEN 1 END),
               count(CASE WHEN r.status='advanced' THEN 1 END),
               count(CASE WHEN r.status='native' THEN 1 END)
        FROM store_batches b LEFT JOIN store_results r ON r.batch=b.id
        GROUP BY b.id ORDER BY b.id DESC LIMIT 30""")
    batches = [dict(zip(columns, row)) for row in rows]
    for b in batches:
        b["running"] = active == b["id"] and not b["finished"]
        if not b["finished"] and not b["running"]:
            b["error"] = "批次中断，以下仅统计已完成项"
    if not selected and batches:
        selected = batches[0]["id"]
    items = conn.execute("""SELECT name,source,status,category,reason FROM store_results
                            WHERE batch=? ORDER BY status,category,name""", (selected,))
    return dict(batches=batches, selected=selected, items=[dict(zip(
        ("name","source","status","category","reason"), row)) for row in items])


def _run_precheck_worker(m, tasks):

    with m.status_db() as conn:
        batch = conn.execute("INSERT INTO store_batches(started,automatic,total) VALUES(?,?,?)",
                             (int(time.time()), _precheck_state["automatic"], len(tasks))).lastrowid
        conn.execute("DELETE FROM store_results WHERE batch<=?", (batch-30,))
        conn.execute("DELETE FROM store_batches WHERE id<=?", (batch-30,))
    with _precheck_lock:
        _precheck_state["batch"] = batch

    def check_one(item):
        source, name, paths_or_path, version = item
        candidates = paths_or_path if isinstance(paths_or_path, list) else [paths_or_path]
        results = []
        for cand in candidates[:4]:
            try:
                if source == "fnos":
                    meta, service = online_store.fetch_template(source, cand, version)
                else:
                    meta, service = online_store.fetch_template(source, cand)
                results.append(("ok", source, name, cand, meta, service))
                break
            except ValueError as exc:
                reason = str(exc) or "模板格式无法解析"
                results.append(("bad", source, name, cand, reason, getattr(exc, "install_mode", "blocked")))
                continue
            except (TypeError, AttributeError, yaml.YAMLError):
                reason = "模板格式无法解析"
            except Exception:
                results.append(("skip", source, name, cand, None, None))
                break
            results.append(("bad", source, name, cand, reason, None))
        return results

    def check_group(group):
        results = []
        for item in group:
            results.extend(check_one(item))
            if results[-1][0] == "ok":
                break
        return results

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(check_group, group): m.store_identity(group[0][1]) for group in tasks}
        for fut in as_completed(futures):
            results = fut.result()
            with m.status_db() as conn:
                for status, source, name, path, payload, service in results:
                    if status == "ok":
                        key = source + "-" + payload["name"].lower().replace("_", "-")
                        conn.execute("DELETE FROM store_compatibility WHERE source=? AND path=?", (source, path))
                        conn.execute(
                            "INSERT OR REPLACE INTO online_templates VALUES(?,?,?,?)",
                            (key, _SOURCE_LABELS[source], json.dumps(payload), yaml.safe_dump(service)),
                        )
                    elif status == "bad":
                        conn.execute("INSERT OR REPLACE INTO store_modes VALUES(?,?,?)",
                                     (source, path, service or "blocked"))
                        conn.execute(
                            "INSERT OR REPLACE INTO store_compatibility VALUES(?,?,?,?)",
                            (source, path, payload, int(time.time())),
                        )
                if status != "ok":
                    alternative = next((r for r in results if r[5] in ("advanced","native")), None)
                    if alternative:
                        status, source, name = alternative[5], alternative[1], alternative[2]
                if status == "bad" and any(result[0] == "skip" for result in results):
                    status = "skip"
                reasons = list(dict.fromkeys(f"{src} · {detail}" for state, src, _, _, detail, _ in results
                                             if state == "bad"))
                group = {"ok":"通过", "skip":"暂时跳过", "advanced":"高级安装", "native":"原生 Compose"}.get(status)
                if status == "skip":
                    reasons.insert(0, "获取或解析未完成，请检查来源连接后重试")
                conn.execute("INSERT INTO store_results VALUES(?,?,?,?,?,?,?)", (
                    batch, futures[fut], name, source, status, group or category(reasons[0]),
                    "\n".join(reasons)[:1200]))
            with _precheck_lock:
                _precheck_state["done"] += 1
                _precheck_state["last_app"] = name
                if status == "ok":
                    _precheck_state["compatible"] += 1
                elif status in ("advanced", "native"):
                    _precheck_state[status] += 1
                elif status == "bad":
                    _precheck_state["incompatible"] += 1
                else:
                    _precheck_state["skipped"] += 1


def _begin(tasks, automatic):
    _precheck_state.update(batch=None, advanced=0, native=0, running=True, total=len(tasks), done=0, compatible=0,
                           incompatible=0, skipped=0, last_app="", automatic=automatic,
                           error="", finished=0)


def _drain(m, tasks):
    while True:
        try:
            _run_precheck_worker(m, tasks)
        except Exception as exc:
            m.app.logger.warning("商店预检未完成 %s", type(exc).__name__)
            with _precheck_lock:
                _precheck_state["error"] = "预检未完成，请手动重试"
        batch = _precheck_state.get("batch")
        if batch:
            try:
                with m.status_db() as conn:
                    conn.execute("UPDATE store_batches SET finished=?,error=? WHERE id=?",
                                 (int(time.time()), _precheck_state["error"], batch))
            except Exception as exc:
                m.app.logger.warning("保存预检结束时间失败 %s", type(exc).__name__)
        with _precheck_lock:
            if _pending_sources:
                sources = _pending_sources.copy()
                _pending_sources.clear()
                try:
                    tasks, _ = _collect_pending_prechecks(m, sources=sources)
                    if tasks:
                        _begin(tasks, True)
                        continue
                except Exception as exc:
                    m.app.logger.warning("同步后预检排队失败 %s", type(exc).__name__)
                    _precheck_state["error"] = "同步后预检排队失败，请手动重试"
            _precheck_state.update(running=False, finished=int(time.time()))
            return


def _launch(m, tasks, automatic):
    # Called under the same lock for manual and scheduled requests.
    _begin(tasks, automatic)
    try:
        threading.Thread(target=_drain, args=(m, tasks), daemon=True, name="store-precheck").start()
    except RuntimeError:
        _precheck_state.update(running=False, error="无法启动预检，请重试")
        raise


def after_sync(m, sources):
    sources = set(sources).intersection(_SOURCE_LABELS)
    if not sources:
        return ""
    try:
        with _precheck_lock:
            if _precheck_state["running"]:
                _pending_sources.update(sources)
                return "已排队，当前预检结束后自动检查新增模板"
            tasks, _ = _collect_pending_prechecks(m, sources=sources)
            if not tasks:
                return "无待预检模板"
            _launch(m, tasks, True)
            return f"已自动启动后台预检（{len(tasks)} 个模板）"
    except Exception as exc:
        m.app.logger.warning("同步后预检启动失败 %s", type(exc).__name__)
        return "自动预检未启动，请手动重试"


def register(m):
    from flask import jsonify, request

    app = m.app

    @app.get("/store/precheck/history")
    def store_precheck_history():
        with _precheck_lock:
            active = _precheck_state.get("batch") if _precheck_state["running"] else None
        with m.status_db() as conn:
            return jsonify(history(conn, request.args.get("batch", type=int), active))

    @app.post("/store/precheck")
    def post_store_precheck():
        with _precheck_lock:
            if _precheck_state["running"]:
                return jsonify({**_precheck_state, "message": "后台预检正在进行中"}), 200
            recheck = (request.form.get("recheck") == "1") or (request.args.get("recheck") == "1")
            tasks, compat_cached = _collect_pending_prechecks(m, include_incompatible=recheck or "batch" in request.form)
            if "batch" in request.form:
                batch = request.form.get("batch", type=int)
                reason = request.form.get("category", "")
                with m.status_db() as conn:
                    retry = {identity for identity, label in conn.execute(
                        "SELECT identity,category FROM store_results WHERE batch=? AND status!='ok'", (batch,))
                        if not reason or label == reason}
                tasks = [g for g in tasks if m.store_identity(g[0][1]) in retry]
                if not tasks:
                    return jsonify(running=False, total=0, message="所选应用已就绪或已移出当前目录")
            if not tasks:
                return jsonify({
                    "running": False,
                    "total": 0,
                    "done": 0,
                    "compatible": 0,
                    "incompatible": 0,
                    "skipped": 0,
                    "incompatible_cached": compat_cached,
                    "last_app": "",
                    "message": (
                        f"所有社区模板均已检查（含 {compat_cached} 个已标记不兼容，可点击重检）"
                        if compat_cached
                        else "所有社区模板均已完成兼容性准备，无需重复检查"
                    ),
                }), 200
            _launch(m, tasks, False)
            return jsonify({**_precheck_state, "message": f"已启动后台预检（共 {len(tasks)} 个待检查模板）"}), 202

    @app.get("/store/precheck/status")
    def get_store_precheck_status():
        with _precheck_lock:
            return jsonify(dict(_precheck_state))
