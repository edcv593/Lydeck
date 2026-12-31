import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

import online_store
import store_repair
import store_routes
import store_environment
import store_arch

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


def _collect_pending_prechecks(m, include_incompatible=False, sources=None, full=False):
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
    ready = set() if full else {m.store_key_parts(key)[0] for key, (meta, _, _) in m.store_entries().items()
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
        if not include_incompatible and not full:
            paths = [path for path in paths if (source, path) not in compat_done]
        if not paths:
            continue
        key = source + "-" + name.lower().replace("_", "-")
        identity = m.store_identity(name)
        if identity in ready and not full:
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
        conn.execute("DELETE FROM store_environment WHERE checked<?",(int(time.time())-7*86400,))
        conn.execute("DELETE FROM store_results WHERE batch<=?", (batch-30,))
        conn.execute("DELETE FROM store_batches WHERE id<=?", (batch-30,))
    with _precheck_lock:
        _precheck_state["batch"] = batch

    host = store_environment.capture(m)
    cache = {}
    with m.status_db() as conn:
        for key, raw, spec in conn.execute("SELECT key,meta,spec FROM online_templates"):
            source, _, slug = key.partition("-")
            cache[source,m.store_identity(slug)] = key,raw,spec
    docs = {}
    rejected = {}

    def check_one(item):
        source, name, paths_or_path, version = item
        candidates = paths_or_path if isinstance(paths_or_path, list) else [paths_or_path]
        results = []
        candidates = sorted(candidates[:4],key=store_routes.version_key,reverse=True) if source=="1panel" and not version else list(candidates[:4])
        entry = cache.get((source,m.store_identity(name)))
        if entry:
            key,raw,spec = entry
            meta = json.loads(raw)
            path = meta.get("upstream_path")
            if not path or path in paths_or_path:
                doc = store_environment.cached(meta,spec)
                if doc:
                    path = store_routes.cache_path(key,raw,spec)
                    docs[source,path] = doc
                    return [("cached",source,name,path,meta,None)]
                rejected[source,name] = store_routes.cache_path(key,raw,spec)
        refreshed = False
        for cand in candidates:
            try:
                if source == "fnos":
                    meta, service = online_store.fetch_template(source, cand, version)
                else:
                    meta, service = online_store.fetch_template(source, cand)
                docs[source,cand] = service if meta.get("stack") else {"services":{"app":service}}
                results.append(("ok", source, name, cand, meta, service))
                break
            except ValueError as exc:
                docs[source,cand] = getattr(exc,"check_doc",None)
                reason = str(exc) or "模板格式无法解析"
                if source == "1panel" and not version and not refreshed and reason == "上游已移除这个模板版本":
                    refreshed = True
                    try:
                        replacement = store_repair.newer(cand)
                        if replacement and replacement not in candidates:
                            candidates.insert(candidates.index(cand)+1,replacement)
                    except Exception as error:
                        desc = {401:"仓库未认证",403:"仓库拒绝访问",429:"请求限流"}.get(getattr(error,"code",None),"版本目录查询失败")
                        results.append(("skip", source, name, cand, desc, None))
                        continue
                results.append(("bad", source, name, cand, reason, getattr(exc, "install_mode", "blocked")))
                continue
            except (TypeError, AttributeError, yaml.YAMLError):
                reason = "模板格式无法解析"
            except Exception as exc:
                code = getattr(exc,"code",None)
                import socket
                cause = getattr(exc, "reason", exc)
                fallback = "域名解析失败" if isinstance(cause,socket.gaierror) else "连接超时" if isinstance(cause,TimeoutError) else "连接超时或来源不可用"
                detail = {401:"仓库未认证",403:"仓库拒绝访问",429:"请求限流"}.get(code,fallback)
                results.append(("skip", source, name, cand, detail, None))
                break
            results.append(("bad", source, name, cand, reason, None))
        return results

    def check_group(group):
        results = []
        for item in group:
            results.extend(check_one(item))
            if results[-1][0] in ("ok","cached"):
                break
        return results

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(check_group, group): m.store_identity(group[0][1]) for group in tasks}
        for fut in as_completed(futures):
            results = fut.result()
            assessments = []
            inspected = []
            for status, source, name, path, payload, _ in results:
                invalid = rejected.pop((source,name),None)
                if invalid:
                    assessments.append((source,invalid,int(time.time()),"invalid","缓存需按当前权限与格式重新校验"))
                try:
                    document = docs.pop((source,path),None)
                    inspected.append((source,path,document))
                    state, detail = store_environment.check(document,host,
                                                            payload if isinstance(payload,dict) else None)
                except Exception:
                    state, detail = "unknown","环境验证未完成，安装时复核"
                assessments.append((source,path,int(time.time()),state,detail))
            with m.status_db() as conn:
                for src,route,document in inspected:
                    store_arch.enqueue(conn,src,route,document,host,int(time.time()))
                conn.executemany("INSERT OR REPLACE INTO store_environment VALUES(?,?,?,?,?)",assessments)
                for status, source, name, path, payload, service in results:
                    if status == "cached":
                        status = "ok"
                        continue
                    if source == "1panel" and status != "skip" and payload != "上游已移除这个模板版本":
                        row = conn.execute("SELECT paths FROM store_index WHERE source=? AND name=?", (source,name)).fetchone()
                        if row:
                            paths = json.loads(row[0])
                            if path not in paths and any(r[4] == "上游已移除这个模板版本" and r[3] in paths for r in results):
                                conn.execute("UPDATE store_index SET paths=? WHERE source=? AND name=?",
                                             (json.dumps(paths+[path]),source,name))
                                store_repair.event(conn,source,name,"失效路径已补充 · "+path.split("/")[-2])
                    if status == "ok" and payload.get("auto_adapted"):
                        store_repair.event(conn,source,name,"自动适配通过 · "+"；".join(payload["auto_adapted"])[:300])
                    if status == "bad" and payload.startswith("自动适配"):
                        store_repair.event(conn,source,name,payload.split("；")[0][:250])
                    if status == "ok":
                        key = source + "-" + payload["name"].lower().replace("_", "-")
                        conn.execute("DELETE FROM store_modes WHERE source=? AND path=?", (source,path))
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
                    alternative = max((r for r in results if r[5] in ("advanced","native")),
                                      key=lambda r:(-store_routes.PRIORITY[r[5]],store_routes.version_key(r[3])),
                                      default=None)
                    if alternative:
                        status, source, name = alternative[5], alternative[1], alternative[2]
                if status == "bad" and any(result[0] == "skip" for result in results):
                    status = "skip"
                reasons = list(dict.fromkeys(f"{src} · {detail}" for state, src, _, _, detail, _ in results
                                             if state == "bad"))
                if status == "bad" and len(reasons)>1:
                    reasons.sort(key=lambda reason: "上游已移除" in reason)
                group = {"ok":"通过", "skip":"暂时跳过", "advanced":"高级安装", "native":"原生 Compose"}.get(status)
                if status == "skip":
                    reasons.insert(0, next((r[4] for r in results if r[0]=="skip" and r[4]), "获取或解析未完成，请检查来源连接后重试"))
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
                    if not _precheck_state["error"]:
                        try:
                            store_routes.record_grades(m,conn,batch)
                        except Exception as exc:
                            m.app.logger.warning("无法记录分级趋势 %s",type(exc).__name__)
                    if _precheck_state["automatic"] and not _precheck_state["error"]:
                        catalog = {m.store_identity(n) for (n,) in conn.execute("SELECT name FROM store_index")}
                        done = {row[0] for row in conn.execute("SELECT identity FROM store_results WHERE batch=?",(batch,))}
                        if catalog and catalog <= done:
                            conn.execute("INSERT OR REPLACE INTO store_rule_runs VALUES(?,?)",(RULE_REVISION,int(time.time())))
                    conn.execute("UPDATE store_batches SET finished=?,error=? WHERE id=?",
                                 (int(time.time()), _precheck_state["error"], batch))
            except Exception as exc:
                m.app.logger.warning("保存预检结束时间失败 %s", type(exc).__name__)
        with _precheck_lock:
            if _pending_sources:
                sources = _pending_sources.copy()
                _pending_sources.clear()
                try:
                    tasks, _ = _collect_pending_prechecks(m, sources=sources, full=True)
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


RULE_REVISION = "smart-planning-v2283"


def upgrade_rules(m):
    """Validate the complete catalog after upgrades and at least daily when sync is enabled."""
    with _precheck_lock:
        if _precheck_state["running"]:
            return
        with m.status_db() as conn:
            if conn.execute("SELECT 1 FROM store_rule_runs WHERE revision=? AND finished>?",
                            (RULE_REVISION,int(time.time())-86400)).fetchone():
                return
            blocked = {(s,p) for s,p in conn.execute("SELECT source,path FROM store_modes WHERE mode='blocked'")}
        tasks, _ = _collect_pending_prechecks(m,include_incompatible=True,full=True)
        for group in tasks:
            for i,(source,name,paths,version) in enumerate(group):
                if isinstance(paths,list):
                    group[i] = (source,name,sorted(paths,key=lambda p:(source,p) not in blocked),version)
        if tasks:
            _begin(tasks, True)
    if tasks:
        _drain(m,tasks)
        if _precheck_state["error"]:
            return
    with m.status_db() as conn:
        conn.execute("INSERT OR REPLACE INTO store_rule_runs VALUES(?,?)",(RULE_REVISION,int(time.time())))


def after_sync(m, sources):
    sources = set(sources).intersection(_SOURCE_LABELS)
    if not sources:
        return ""
    try:
        with _precheck_lock:
            if _precheck_state["running"]:
                _pending_sources.update(sources)
                return "已排队，当前预检结束后自动检查新增模板"
            tasks, _ = _collect_pending_prechecks(m, sources=sources, full=True)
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

    @app.post("/store/architecture-cache")
    def store_architecture_cache():
        from flask import g, session, abort
        if (getattr(g,"current_role",None) or session.get("role"))!="admin":
            abort(403)
        action=request.form.get("action")
        now=int(time.time())
        with m.status_db() as conn:
            if action=="clear":
                count=store_arch.clear_expired(conn,now)
                return jsonify(message=f"已清理 {count} 条过期结果，保留有效缓存与仓库冷却")
            if action=="refresh":
                try:
                    count,total=store_arch.refresh_app(m,conn,request.form.get("identity"),now)
                except ValueError as exc:
                    return jsonify(message=str(exc)),400
                except m.docker.errors.DockerException:
                    return jsonify(message="无法连接 Docker 服务"),503
                return jsonify(message=f"已重新查询 {count}/{total} 个镜像，单次最多 8 个，跳过冷却中或一分钟内已查的镜像")
        abort(400)

    @app.get("/store/precheck/history")
    def store_precheck_history():
        with _precheck_lock:
            active = _precheck_state.get("batch") if _precheck_state["running"] else None
        with m.status_db() as conn:
            report = history(conn, request.args.get("batch", type=int), active)
            report["current"] = store_routes.summary(m,conn)
            state=m.load_store_sync_state()
            queue=report["current"]["queue"]
            queue["deep"]=state.get("deep_scan") is True
            queue["smart"]=not queue["deep"] and state.get("enabled",True) and state.get("refresh_expired",True)
            if queue["smart"]:
                now=int(time.time())
                targets=store_arch.priorities(report["current"]["items"])
                active={entry["image"] for item in report["current"]["items"] for entry in item["cache"]}
                todo=finished=0
                for ref,due,checked in conn.execute("SELECT ref,due,checked FROM store_arch_queue WHERE seen>=?",(now-172800,)):
                    if ref in targets and due<=now:
                        todo+=1
                    elif ref in active and checked and due>now:
                        finished+=1
                queue["todo"]=todo
                queue["smart_total"]=finished+todo
                queue["smart_percent"]=round(100*finished/(finished+todo),1) if finished+todo else 0
                queue["eta"]=round(queue["eta"]*todo/queue["pending"]) if queue["eta"] and queue["pending"] and todo else None
            return jsonify(report)

    @app.post("/store/precheck")
    def post_store_precheck():
        with _precheck_lock:
            if _precheck_state["running"]:
                return jsonify({**_precheck_state, "message": "后台预检正在进行中"}), 200
            recheck = (request.form.get("recheck") == "1") or (request.args.get("recheck") == "1")
            tasks, compat_cached = _collect_pending_prechecks(m, include_incompatible=recheck or "batch" in request.form)
            if "identity" in request.form:
                targets = set(request.form.getlist("identity"))
                tasks = [g for g in tasks if m.store_identity(g[0][1]) in targets]
                if not tasks:
                    return jsonify(running=False,total=0,message="所选应用已就绪或不在目录中")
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
