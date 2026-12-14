import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

import online_store

_SOURCE_LABELS = {"1panel": "1Panel", "casaos": "CasaOS 在线", "fnos": "飞牛社区"}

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


def _collect_pending_prechecks(m):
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
        if key in existing_keys or (source, path) in compat_done:
            continue
        version = (meta_map.get((source, name)) or {}).get("version")
        tasks.append((source, name, path, version))
    return tasks


def _run_precheck_worker(m, tasks):
    db_lock = threading.Lock()

    def check_one(item):
        source, name, path, version = item
        try:
            if source == "fnos":
                meta, service = online_store.fetch_template(source, path, version)
            else:
                meta, service = online_store.fetch_template(source, path)
            return ("ok", source, name, path, meta, service)
        except OSError:
            return ("skip", source, name, path, None, None)
        except (ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "模板格式无法解析"
            return ("bad", source, name, path, reason, None)
        except Exception:
            return ("skip", source, name, path, None, None)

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
    from flask import jsonify

    app = m.app

    @app.post("/store/precheck")
    def post_store_precheck():
        with _precheck_lock:
            if _precheck_state["running"]:
                return jsonify({**_precheck_state, "message": "后台预检正在进行中"}), 200
            tasks = _collect_pending_prechecks(m)
            if not tasks:
                return jsonify({
                    "running": False,
                    "total": 0,
                    "done": 0,
                    "compatible": 0,
                    "incompatible": 0,
                    "skipped": 0,
                    "last_app": "",
                    "message": "所有社区模板均已完成兼容性准备，无需重复检查",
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
