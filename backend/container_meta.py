"""Persistent user-defined container aliases and notes shared across panel pages."""
import json
import os
from pathlib import Path
import re
import tempfile

META_FILE = "container-meta.json"
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def normalize_name(name):
    return str(name or "").strip().lstrip("/")


def load_meta(data_dir):
    if not data_dir:
        return {}
    path = Path(data_dir) / META_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        nk = normalize_name(k)
        if not nk or not isinstance(v, dict):
            continue
        alias = str(v.get("alias") or "").strip()[:48]
        note = str(v.get("note") or "").strip()[:140]
        if alias or note:
            out[nk] = {"alias": alias, "note": note}
    return out


def save_meta(data_dir, container_name, alias="", note=""):
    clean_name = normalize_name(container_name)
    if not clean_name or not _SAFE_NAME_RE.match(clean_name):
        raise ValueError("无效的容器名称")
    clean_alias = str(alias or "").strip()[:48]
    clean_note = str(note or "").strip()[:140]
    meta = load_meta(data_dir)
    if not clean_alias and not clean_note:
        meta.pop(clean_name, None)
    else:
        meta[clean_name] = {"alias": clean_alias, "note": clean_note}
    _atomic_write(Path(data_dir) / META_FILE, meta)
    return {"name": clean_name, "alias": clean_alias, "note": clean_note}


def rename_meta(data_dir, old_name, new_name):
    old_clean = normalize_name(old_name)
    new_clean = normalize_name(new_name)
    if not data_dir or not old_clean or not new_clean or old_clean == new_clean:
        return False
    meta = load_meta(data_dir)
    if old_clean not in meta:
        return False
    entry = meta.pop(old_clean)
    if new_clean not in meta:
        meta[new_clean] = entry
    _atomic_write(Path(data_dir) / META_FILE, meta)
    return True


def enrich_item(item, meta_map):
    name = normalize_name(item.get("name"))
    info = (meta_map or {}).get(name) or {}
    alias = info.get("alias", "")
    note = info.get("note", "")
    item["alias"] = alias
    item["note"] = note
    item["display_name"] = alias or name
    return item
