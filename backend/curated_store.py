"""Curated personal GitHub store source (4th App Store catalog) for Docker Manger v1.2."""
import json
import os
from pathlib import Path
import re
import tempfile

from flask import flash, jsonify, redirect, request

import online_store

CURATED_CONFIG_FILE = "curated_store.json"
DEFAULT_CURATED_REPO = os.getenv("CURATED_STORE_REPO", "edcv593/docker-manger-store")
DEFAULT_CURATED_BRANCH = os.getenv("CURATED_STORE_BRANCH", "main")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,64}$")


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def validate_repo(repo):
    clean = str(repo or "").strip()
    if clean.startswith("https://github.com/"):
        clean = clean[len("https://github.com/"):].strip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    if not _REPO_RE.match(clean) or ".." in clean:
        raise ValueError("仓库格式应为 owner/repo（例如 edcv593/docker-manger-store）")
    return clean


def validate_branch(branch):
    clean = str(branch or "main").strip() or "main"
    if not _BRANCH_RE.match(clean) or ".." in clean or clean.startswith("/") or clean.endswith("/"):
        raise ValueError("分支名称格式无效")
    return clean


def load_config(data_dir):
    path = Path(data_dir) / CURATED_CONFIG_FILE
    cfg = {"repo": DEFAULT_CURATED_REPO, "branch": DEFAULT_CURATED_BRANCH}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("repo"):
                    cfg["repo"] = validate_repo(raw["repo"])
                if raw.get("branch"):
                    cfg["branch"] = validate_branch(raw["branch"])
        except (OSError, ValueError):
            pass
    online_store.set_curated_repo(cfg["repo"], cfg["branch"])
    return cfg


def save_config(data_dir, repo, branch="main"):
    clean_repo = validate_repo(repo)
    clean_branch = validate_branch(branch)
    cfg = {"repo": clean_repo, "branch": clean_branch}
    _atomic_write(Path(data_dir) / CURATED_CONFIG_FILE, cfg)
    online_store.set_curated_repo(clean_repo, clean_branch)
    return cfg


def sync_curated_catalog(data_dir, status_db_fn):
    cfg = load_config(data_dir)
    listings, metadata, _from_starter = online_store.fetch_curated_catalog()
    with status_db_fn() as conn:
        conn.execute("DELETE FROM store_index WHERE source='curated'")
        conn.execute("DELETE FROM store_compatibility WHERE source='curated'")
        conn.executemany(
            "INSERT INTO store_index VALUES(?,?,?)",
            (("curated", name, json.dumps(sorted(paths))) for name, paths in listings.items()),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO store_metadata VALUES(?,?,?)",
            (("curated", name, json.dumps(info, ensure_ascii=False)) for name, info in metadata.items()),
        )
    return len(listings), len(metadata), cfg["repo"]


def seed_starter_catalog(data_dir, status_db_fn):
    """Auto-seed built-in curated NAS apps on startup when using the default curated repo."""
    cfg = load_config(data_dir)
    if not online_store._is_default_curated_repo(cfg["repo"]):
        return 0
    listings, metadata = online_store.local_curated_catalog()
    if not listings:
        return 0
    changed = 0
    with status_db_fn() as conn:
        existing_idx = {
            row[0]: row[1]
            for row in conn.execute("SELECT name, paths FROM store_index WHERE source='curated'")
        }
        existing_meta = {
            row[0]: row[1]
            for row in conn.execute("SELECT name, meta FROM store_metadata WHERE source='curated'")
        }
        for name, paths in listings.items():
            encoded_paths = json.dumps(sorted(paths))
            info = metadata.get(name) or {}
            encoded_meta = json.dumps(info, ensure_ascii=False)
            if name not in existing_idx:
                conn.execute("INSERT OR REPLACE INTO store_index VALUES('curated',?,?)", (name, encoded_paths))
                conn.execute("INSERT OR REPLACE INTO store_metadata VALUES('curated',?,?)", (name, encoded_meta))
                for p in paths:
                    conn.execute("DELETE FROM store_compatibility WHERE source='curated' AND path=?", (p,))
                changed += 1
            else:
                prev = {}
                try:
                    prev = json.loads(existing_meta.get(name) or "{}")
                except ValueError:
                    prev = {}
                # Refresh starter metadata (e.g., images/keywords) without overwriting a user's real remote curated repo icons
                if not prev or prev.get("starter") or not prev.get("icon"):
                    if prev != info:
                        conn.execute("INSERT OR REPLACE INTO store_metadata VALUES('curated',?,?)", (name, encoded_meta))
                        changed += 1
    return changed


def register(m):
    app = m.app
    load_config(m.data)

    @app.get("/store/curated/config")
    def api_get_curated_config():
        cfg = load_config(m.data)
        return jsonify(default_repo=DEFAULT_CURATED_REPO, **cfg)

    @app.post("/store/curated/config")
    def api_save_curated_config():
        wants_json = "application/json" in request.headers.get("Accept", "") or request.is_json
        raw_repo = request.form.get("repo", "")
        raw_branch = request.form.get("branch", "main")
        if not raw_repo and request.is_json:
            body = request.get_json(silent=True) or {}
            raw_repo = body.get("repo", "")
            raw_branch = body.get("branch", "main")
        try:
            cfg = save_config(m.data, raw_repo, raw_branch)
        except ValueError as exc:
            if wants_json:
                return jsonify(message=str(exc)), 400
            flash(f"精选源配置无效：{exc}", "error")
            return redirect("/#store")
        if wants_json:
            return jsonify(ok=True, message=f"精选源已更新为 {cfg['repo']} ({cfg['branch']})", **cfg)
        flash(f"精选源已更新为 {cfg['repo']} ({cfg['branch']})", "success")
        return redirect("/#store")

    @app.post("/store/sync-curated")
    def sync_curated_store():
        wants_json = "application/json" in request.headers.get("Accept", "")
        try:
            total, meta_count, repo = sync_curated_catalog(m.data, m.status_db)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            msg = f"精选源同步失败：{exc}"
            if wants_json:
                return jsonify(ok=False, message=msg), 409
            flash(msg, "error")
            return redirect("/#store")
        import store_precheck
        note = store_precheck.after_sync(m, ["curated"])
        msg = f"精选源 ({repo}) 已同步 {total} 个应用，读取 {meta_count} 份应用资料 · {note}"
        if wants_json:
            return jsonify(ok=True, total=total, metadata=meta_count, repo=repo, message=msg)
        flash(msg, "success")
        return redirect("/#store")
