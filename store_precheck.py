import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

import online_store

_SOURCE_LABELS = {"curated": "精选应用", "1panel": "1Panel", "casaos": "CasaOS 在线", "fnos": "飞牛社区"}

_precheck_lock = threading.Lock()
_precheck_state = {
    "running": False,
    "total": 0,
    "done": 0,
    "compatible": 0,
    "incompatible": 0,
    "skipped": 0,
    "last_app": "",
}


def _collect_pending_prechecks(m, include_incompatible=False):
    with m.status_db() as conn:
        existing_keys = {r[0] for r in conn.execute("SELECT key FROM online_templates")}
        compat_done = {(r[0], r[1]) for r in conn.execute("SELECT source, path FROM store_compatibility")}
        meta_map = {}
        for source, name, raw_meta in conn.execute("SELECT source, name, meta FROM store_metadata"):
            try:
                meta_map[(source, name)] = json.loads(raw_meta)
            except Exception:
                meta_map[(source, name)] = {}
        rows = conn.execute("SELECT source, name, paths FROM store_index").fetchall()
    tasks = []
    for source, name, raw_paths in rows:
        if source not in _SOURCE_LABELS:
            continue
        try:
            paths = sorted(json.loads(raw_paths) or [])
        except Exception:
            paths = []
        if not paths:
            continue
        path = paths[-1]
        key = source + "-" + name.lower().replace("_", "-")
        if key in existing_keys or (not include_incompatible and (source, path) in compat_done):
            continue
        version = (meta_map.get((source, name)) or {}).get("version")
        tasks.append((source, name, list(reversed(paths)), version))
    return tasks, len(compat_done)


def _run_precheck_worker(m, tasks):
    db_lock = threading.Lock()

    def check_one(item):
        source, name, paths_or_path, version = item
        candidates = paths_or_path if isinstance(paths_or_path, list) else [paths_or_path]
        primary_path = candidates[0]
        last_reason = "模板格式无法解析"
        for idx, cand in enumerate(candidates[:4]):
            try:
                if source == "fnos":
                    meta, service = online_store.fetch_template(source, cand, version)
                else:
                    meta, service = online_store.fetch_template(source, cand)
                return ("ok", source, name, primary_path, meta, service)
            except OSError:
                return ("skip", source, name, primary_path, None, None)
            except ValueError as exc:
                last_reason = str(exc)
                if "上游已移除" in last_reason and idx + 1 < len(candidates[:4]):
                    continue
                return ("bad", source, name, primary_path, last_reason, None)
            except (TypeError, AttributeError, yaml.YAMLError):
                return ("bad", source, name, primary_path, "模板格式无法解析", None)
            except Exception:
                return ("skip", source, name, primary_path, None, None)
        return ("bad", source, name, primary_path, last_reason, None)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(check_one, item) for item in tasks]
            for fut in as_completed(futures):
                status, source, name, path, payload, service = fut.result()
                with db_lock:
                    if status == "ok":
                        key = source + "-" + payload["name"].lower().replace("_", "-")
                        with m.status_db() as conn:
                            conn.execute("DELETE FROM store_compatibility WHERE source=? AND path=?", (source, path))
                            conn.execute(
                                "INSERT OR REPLACE INTO online_templates VALUES(?,?,?,?)",
                                (key, _SOURCE_LABELS[source], json.dumps(payload), yaml.safe_dump(service)),
                            )
                    elif status == "bad":
                        with m.status_db() as conn:
                            conn.execute(
                                "INSERT OR REPLACE INTO store_compatibility VALUES(?,?,?,?)",
                                (source, path, payload, int(time.time())),
                            )
                with _precheck_lock:
                    _precheck_state["done"] += 1
                    _precheck_state["last_app"] = name
                    if status == "ok":
                        _precheck_state["compatible"] += 1
                    elif status == "bad":
                        _precheck_state["incompatible"] += 1
                    else:
                        _precheck_state["skipped"] += 1
    finally:
        with _precheck_lock:
            _precheck_state["running"] = False


def register(m):
    from flask import jsonify, request

    app = m.app

    @app.post("/store/precheck")
    def post_store_precheck():
        with _precheck_lock:
            if _precheck_state["running"]:
                return jsonify({**_precheck_state, "message": "后台预检正在进行中"}), 200
            recheck = (request.form.get("recheck") == "1") or (request.args.get("recheck") == "1")
            tasks, compat_cached = _collect_pending_prechecks(m, include_incompatible=recheck)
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
            _precheck_state.update({
                "running": True,
                "total": len(tasks),
                "done": 0,
                "compatible": 0,
                "incompatible": 0,
                "skipped": 0,
                "last_app": "",
            })
        threading.Thread(target=_run_precheck_worker, args=(m, tasks), daemon=True, name="store-precheck").start()
        return jsonify({**_precheck_state, "message": f"已启动后台预检（共 {len(tasks)} 个待检查模板）"}), 202

    @app.get("/store/precheck/status")
    def get_store_precheck_status():
        with _precheck_lock:
            return jsonify(dict(_precheck_state))
