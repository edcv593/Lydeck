"""Disk usage and single-resource, preview-bound cleanup."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
import re
import secrets
import threading
import sqlite3
import json
import time

import brand
import docker
from flask import jsonify, request, session


def amount(n):
    if not isinstance(n,int) or n<0:
        return "未知"
    for unit in ("B","KiB","MiB","GiB","TiB"):
        if n<1024 or unit=="TiB":
            return f"{n:.0f} B" if unit=="B" else f"{n:.2f} {unit}"
        n /= 1024


def total(items):
    return sum(items) if all(isinstance(v,int) and v>=0 for v in items) else None


def archived_refs(db):
    from adoption_archive import protected_ids
    with db() as conn:
        return protected_ids(conn)


def pins(db):
    with db() as conn:
        return "\n".join(row[0] or "" for row in conn.execute("""
            SELECT spec FROM managed UNION ALL SELECT pinned FROM compose_releases
            UNION ALL SELECT source FROM compose_releases UNION ALL SELECT spec FROM compose_drafts
            UNION ALL SELECT rollback_spec FROM stack_updates UNION ALL SELECT rollback_source FROM stack_updates
            UNION ALL SELECT pinned_id FROM adopted UNION ALL SELECT previous FROM adopted"""))


def age(record):
    stamp = record.get("LastUsedAt") or record.get("CreatedAt")
    try:
        dt = datetime.fromisoformat(stamp.replace("Z","+00:00"))
        if dt.tzinfo and dt.year>1970:
            return dt.timestamp()
    except (AttributeError,ValueError,OverflowError):
        pass
    return None


ROLLBACK_PREFIXES = ("docker-manger-rollback/", "lydeck-rollback/")


def _is_rollback_tag(tag):
    return str(tag or "").startswith(ROLLBACK_PREFIXES)


def _rollback_group_key(tag):
    repo = _image_repo(tag)
    if re.fullmatch(r"docker-manger-rollback/[0-9a-f]{32}", repo):
        return "docker-manger-rollback/<takeover>"
    return repo or "rollback"


def _is_pinned_image(ident, tags, digests, saved):
    if not saved:
        return False
    if ident[7:19] in saved:
        return True
    if any(d in saved for d in (digests or [])):
        return True
    if any(t in saved for t in (tags or [])):
        return True
    return False


def _cache_parents(record):
    raw = (record.get("Parents") or record.get(" Parents") or [])
    out = [p for p in raw if p]
    if record.get("Parent"):
        out.append(record["Parent"])
    return out


def _cache_base_reason(c, version, now):
    ident = c["ID"]
    last = age(c)
    size = c.get("Size", -1)
    if c.get("InUse") is not False:
        return "正在使用" if c.get("InUse") else "使用状态未知", last, size
    if c.get("Shared") is not False:
        return "共享缓存" if c.get("Shared") else "共享状态未知", last, size
    if c.get("Mutable", False) is not False or c.get("Type") != "regular":
        return "可变或特殊缓存", last, size
    if not last or last > now - 86400:
        return "近期使用或时间未知", last, size
    if not re.fullmatch("[a-zA-Z0-9_-]{6,128}", ident) or size <= 0:
        return "标识或大小异常", last, size
    if not isinstance(version, str) or docker.utils.version_lt(version, "1.47"):
        return "引擎版本不支持", last, size
    return "", last, size


def _peel_cleanable_caches(cache, base_reasons):
    remaining = {c["ID"]: c for c in cache if c.get("ID")}
    wave_map = {}
    order_map = {}
    seq = 0
    wave = 0
    while remaining:
        active_parents = {p for c in remaining.values() for p in _cache_parents(c)}
        leaves = [
            cid for cid in remaining
            if not base_reasons.get(cid) and cid not in active_parents
        ]
        if not leaves:
            break
        leaves.sort(key=lambda cid: (-max(0, int(remaining[cid].get("Size") or 0)), cid))
        for cid in leaves:
            wave_map[cid] = wave
            order_map[cid] = seq
            seq += 1
            remaining.pop(cid, None)
        wave += 1
    return wave_map, order_map


def inspect_space(api,db):
    version = getattr(api, "_version", None)
    if isinstance(version,str) and not docker.utils.version_lt(version,"1.52"):
        # docker-py df() does not expose the verbose query parameter.
        raw = api._result(api._get(api._url("/system/df"),params={"verbose":"true"}),True)
        report = {}
        for key,section in (("Images","ImageUsage"),("Containers","ContainerUsage"),
                            ("Volumes","VolumeUsage"),("BuildCache","BuildCacheUsage")):
            info = raw[section]
            report[key] = info.get("Items") or []
            if info.get("TotalCount",len(report[key])) != len(report[key]):
                raise ValueError("incomplete disk report")
        report["LayersSize"] = raw["ImageUsage"].get("TotalSize",0)
    else:
        report = api.df()
    if not isinstance(report,dict) or not {"Images","Containers","Volumes","BuildCache"}<=report.keys():
        raise ValueError("unsupported disk report")
    images,containers,volumes,cache = (report[k] or [] for k in ("Images","Containers","Volumes","BuildCache"))
    live = api.containers(all=True)
    used = {c["ImageID"] for c in live}
    dangling = {i["Id"]:i for i in api.images(filters={"dangling":True})}
    saved = pins(db)
    archived = archived_refs(db)
    rows = []
    for im in images:
        ident = im["Id"]
        tags = []
        for item in (im, dangling.get(ident, {})):
            for t in item.get("RepoTags") or []:
                if t and t != "<none>:<none>" and t not in tags:
                    tags.append(t)
        size,shared = im.get("Size",-1),im.get("SharedSize",-1)
        if not isinstance(size,int) or not isinstance(shared,int) or not 0<=shared<=size:
            shared = -1
        is_archived = ident in archived or bool(archived.intersection(tags))
        is_used = ident in used or (im.get("Containers") or 0) > 0
        is_rollback = any(_is_rollback_tag(t) for t in tags)
        is_pinned = _is_pinned_image(ident, tags, im.get("RepoDigests") or [], saved)
        valid_sha = bool(re.fullmatch("sha256:[0-9a-f]{64}", ident))
        if is_archived:
            reason = "已归档回滚点引用"
        elif is_used:
            reason = "容器引用"
        elif tags:
            reason = "保留标签"
        elif ident not in dangling or not valid_sha:
            reason = "非悬空镜像"
        elif is_pinned:
            reason = "部署或回滚引用"
        elif im.get("Containers")!=0 or shared<0:
            reason = "引用或大小未知"
        elif size==shared:
            reason = "全部共享"
        else:
            reason = ""
        if not reason:
            unused_category = "dangling"
        elif tags and not is_archived and not is_used and not is_pinned and valid_sha:
            unused_category = "unused_rollback" if is_rollback else "unused_tagged"
        else:
            unused_category = ""
        raw_unique = max(0, size - shared) if (isinstance(size, int) and size >= 0 and shared >= 0) else max(0, size if isinstance(size, int) else 0)
        raw_sz = max(0, size) if isinstance(size, int) else 0
        rows.append(dict(kind="image",id=ident,name=tags[0] if tags else ident[7:19],
                         tags=tags,
                         size=amount(size),detail="共享层 "+amount(shared),reason=reason,
                         raw_size=size,raw_shared=shared,raw_unique=raw_unique,
                         recover=0 if reason else size-shared,
                         unused_category=unused_category,is_rollback=is_rollback,pinned=is_pinned,
                         unused_estimate=amount(raw_sz) if unused_category in ("unused_tagged","unused_rollback") else ""))
    parents = {p for c in cache for p in _cache_parents(c)}
    now = time.time()
    cache_meta = {}
    base_reasons = {}
    for c in cache:
        ident = c["ID"]
        breason, last, size = _cache_base_reason(c, version, now)
        cache_meta[ident] = (breason, last, size)
        base_reasons[ident] = breason
    wave_map, order_map = _peel_cleanable_caches(cache, base_reasons)
    for c in cache:
        ident = c["ID"]
        breason, last, size = cache_meta[ident]
        if c.get("InUse") is not False:
            reason = "正在使用" if c.get("InUse") else "使用状态未知"
        elif c.get("Shared") is not False:
            reason = "共享缓存" if c.get("Shared") else "共享状态未知"
        elif ident in parents:
            reason = "其他缓存依赖"
        else:
            reason = breason
        cwave = wave_map.get(ident)
        batch_ok = (not reason) or (cwave is not None)
        batch_rec = max(0, size) if batch_ok else 0
        stamp = datetime.fromtimestamp(last,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") if last else "未知"
        rows.append(dict(kind="cache",id=ident,name=ident[:16],size=amount(size),
                         detail="最近使用或创建 "+stamp,reason=reason,
                         raw_size=max(0, size), recover=0 if reason else size, last=last, uses=c.get("UsageCount"),
                         cascade_wave=cwave, batch_order=order_map.get(ident, -1),
                         batch_eligible=batch_ok, batch_recover=batch_rec,
                         cascade_estimate=amount(batch_rec) if (cwave is not None and cwave > 0) else "",
                         unused_category="cache" if batch_ok else "", is_rollback=False, pinned=False, unused_estimate=""))
    for row in rows:
        row["estimate"] = amount(row["recover"])
        if row["kind"] == "image":
            row["batch_eligible"] = not row["reason"]
            row["batch_recover"] = row["recover"]
            row["cascade_wave"] = None
            row["batch_order"] = -1
            row["cascade_estimate"] = ""
    rows.sort(key=lambda r:(
        0 if not r["reason"] else (1 if r.get("batch_eligible") else (2 if r.get("unused_category") in ("unused_tagged","unused_rollback") else 3)),
        (r.get("cascade_wave") or 0) if (r["reason"] and r.get("batch_eligible")) else 0,
        -max(r["recover"], r.get("batch_recover") or 0),
        -max(0, r.get("raw_size") or 0),
    ))
    def summary(title,items,used,kind):
        recover=sum(r.get("batch_recover", r["recover"]) for r in rows if r["kind"]==kind)
        return dict(title=title,count=len(items),used=amount(used),recover=amount(recover))
    cards = [
        summary("镜像层",images,report.get("LayersSize"),"image"),
        summary("构建缓存",cache,total([c.get("Size") for c in cache]),"cache"),
        summary("容器可写层",containers,total([c.get("SizeRw") for c in containers]),"container"),
        summary("本地数据卷",volumes,total([(v.get("UsageData") or {}).get("Size") for v in volumes]),"volume")]
    tagged_unused = sum(1 for r in rows if r["kind"] == "image" and r["reason"] == "保留标签")
    dangling_rows = [r for r in rows if r["kind"] == "image" and not r["reason"]]
    cache_rows = [r for r in rows if r["kind"] == "cache" and r.get("batch_eligible")]
    cascade_cache_count = sum(1 for r in cache_rows if (r.get("cascade_wave") or 0) > 0)
    unused_tagged_rows = [r for r in rows if r.get("unused_category") == "unused_tagged"]
    unused_rollback_rows = [r for r in rows if r.get("unused_category") == "unused_rollback"]
    dangling_bytes = sum(max(0, r["recover"]) for r in dangling_rows)
    cache_bytes = sum(max(0, r.get("batch_recover", r["recover"])) for r in cache_rows)
    tagged_bytes = sum(max(0, r["raw_size"]) for r in unused_tagged_rows if isinstance(r.get("raw_size"), int))
    tagged_unique_bytes = sum(max(0, r.get("raw_unique") or 0) for r in unused_tagged_rows)
    rollback_bytes = sum(max(0, r["raw_size"]) for r in unused_rollback_rows if isinstance(r.get("raw_size"), int))
    rollback_unique_bytes = sum(max(0, r.get("raw_unique") or 0) for r in unused_rollback_rows)
    stopped_live = [c for c in live if str(c.get("State") or "").lower() not in ("running", "restarting", "paused")]
    stopped_ids = {c.get("Id") for c in stopped_live if c.get("Id")}
    stopped_bytes = sum(
        max(0, c.get("SizeRw") or 0) for c in containers
        if isinstance(c.get("SizeRw"), int) and (
            (c.get("Id") and c.get("Id") in stopped_ids)
            or (not stopped_ids and str(c.get("State") or "").lower() in ("exited", "dead", "created"))
        )
    )
    unused_vols = [
        v for v in volumes
        if isinstance((v.get("UsageData") or {}).get("RefCount"), int)
        and (v.get("UsageData") or {}).get("RefCount") == 0
    ]
    unused_vol_bytes = sum(
        s for s in ((v.get("UsageData") or {}).get("Size") for v in unused_vols)
        if isinstance(s, int) and s > 0
    )
    eligible = len(dangling_rows) + len(cache_rows)
    safe_bytes = dangling_bytes + cache_bytes
    unused_summary = dict(
        dangling_count=len(dangling_rows),
        dangling_bytes=dangling_bytes,
        dangling_size=amount(dangling_bytes),
        cache_count=len(cache_rows),
        cache_cascade_count=cascade_cache_count,
        cache_bytes=cache_bytes,
        cache_size=amount(cache_bytes),
        tagged_count=len(unused_tagged_rows),
        tagged_bytes=tagged_bytes,
        tagged_unique_bytes=tagged_unique_bytes,
        tagged_size=amount(tagged_bytes),
        tagged_unique_size=amount(tagged_unique_bytes),
        rollback_count=len(unused_rollback_rows),
        rollback_bytes=rollback_bytes,
        rollback_unique_bytes=rollback_unique_bytes,
        rollback_size=amount(rollback_bytes),
        rollback_unique_size=amount(rollback_unique_bytes),
        stopped_containers_count=len(stopped_live),
        stopped_containers_bytes=stopped_bytes,
        stopped_containers_size=amount(stopped_bytes),
        unused_volumes_count=len(unused_vols),
        unused_volumes_bytes=unused_vol_bytes,
        unused_volumes_size=amount(unused_vol_bytes),
        total_unused_images_count=len(dangling_rows) + len(unused_tagged_rows) + len(unused_rollback_rows),
        total_cleanable_count=eligible + len(unused_tagged_rows) + len(unused_rollback_rows),
        total_cleanable_bytes=safe_bytes + tagged_bytes + rollback_bytes,
        total_cleanable_size=amount(safe_bytes + tagged_bytes + rollback_bytes),
    )
    return dict(cards=cards,rows=rows,eligible=eligible,
                tagged_unused=tagged_unused,
                unused_summary=unused_summary,
                estimate=amount(safe_bytes))


def remove_detail(api,row):
    try:
        return _remove_detail(api,row)
    except docker.errors.NotFound:
        if row["kind"] not in ("image","tagged_image"):
            raise
        try:
            api.inspect_image(row["id"])
        except docker.errors.NotFound:
            return "镜像已不存在，未计入释放空间。",200,0
        return "镜像标签已变化，请重新扫描。",409,0


def _remove_detail(api,row):
    ident = row["id"]
    if row["kind"]=="tagged_image":
        tags = [t for t in (row.get("tags") or []) if t and t!="<none>:<none>"]
        if len(tags) > 1:
            deleted_any = False
            for t in tags:
                try:
                    res = api.remove_image(t,force=False)
                except docker.errors.NotFound:
                    continue
                if res:
                    deleted_any = True
            if not deleted_any:
                return "Docker 未确认镜像删除，请重新扫描。",409,0
        else:
            result = api.remove_image(ident,force=False)
            if not any(item.get("Deleted") or item.get("Untagged") for item in result or []):
                return "Docker 未确认镜像删除，请重新扫描。",409,0
        freed = int(row.get("recover") or row.get("raw_size") or 0)
        return "已删除所选未使用镜像。",200,max(0,freed)
    if row["kind"]=="image":
        result = api.remove_image(ident,force=False,noprune=True)
        if not any(item.get("Deleted")==ident for item in result or []):
            return "Docker 未确认镜像删除，请重新扫描。",409,0
        freed = int(row.get("recover") or 0)
        return "已删除所选悬空镜像。实际磁盘变化以重新扫描为准。",200,max(0,freed)
    result = api.prune_builds(filters={"id":"^"+ident+"$","until":"24h"},all=False)
    if result.get("CachesDeleted")!=[ident]:
        return "Docker 未确认仅清除所选记录，请重新扫描。",409,0
    raw = result.get("SpaceReclaimed")
    freed = int(raw) if isinstance(raw,int) and raw>0 else 0
    return "已清除所选缓存，Docker 报告释放 "+amount(raw)+"。",200,freed


def _image_repo(tag):
    if not tag or tag == "<none>:<none>":
        return ""
    pos = tag.rfind(":")
    return tag[:pos] if pos > tag.rfind("/") else tag


def _collect_unused_images(api, db, include_rollback=False):
    used = {c.get("ImageID") for c in api.containers(all=True)}
    saved = pins(db)
    archived = archived_refs(db)
    out = []
    for im in api.images():
        ident = im.get("Id", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", ident):
            continue
        tags = [t for t in (im.get("RepoTags") or []) if t and t != "<none>:<none>"]
        if ident in used or ident in archived or archived.intersection(tags):
            continue
        is_rb = any(_is_rollback_tag(t) for t in tags)
        if is_rb and not include_rollback:
            continue
        if _is_pinned_image(ident, tags, im.get("RepoDigests") or [], saved):
            continue
        size = int(im.get("Size") or 0)
        created = int(im.get("Created") or 0)
        out.append(dict(
            kind="tagged_image",
            id=ident,
            name=tags[0] if tags else ident[7:19],
            tags=tags,
            repo=_image_repo(tags[0]) if tags else "",
            created=created,
            raw_size=max(0, size),
            recover=max(0, size),
            size=amount(size),
            estimate=amount(size),
            is_rollback=is_rb,
            reason="",
        ))
    out.sort(key=lambda r: (-r["raw_size"], r["name"]))
    return out


def select_rollback_prune_candidates(api, db, keep=1):
    keep = max(0, min(20, int(keep)))
    used = {c.get("ImageID") for c in api.containers(all=True)}
    saved = pins(db)
    archived = archived_refs(db)
    by_group = {}
    for im in api.images():
        ident = im.get("Id", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", ident):
            continue
        tags = [t for t in (im.get("RepoTags") or []) if t and t != "<none>:<none>"]
        rb_tags = [t for t in tags if _is_rollback_tag(t)]
        if not rb_tags:
            continue
        group = _rollback_group_key(rb_tags[0])
        by_group.setdefault(group, []).append((int(im.get("Created") or 0), ident, tags, im))

    candidates = []
    seen = set()
    for group, entries in by_group.items():
        entries.sort(key=lambda x: x[0], reverse=True)
        for created, ident, tags, im in entries[keep:]:
            if ident in seen or ident in used or ident in archived or archived.intersection(tags):
                continue
            if _is_pinned_image(ident, tags, im.get("RepoDigests") or [], saved):
                continue
            seen.add(ident)
            size = int(im.get("Size") or 0)
            candidates.append(dict(
                kind="tagged_image",
                id=ident,
                name=tags[0],
                tags=tags,
                repo=group,
                created=created,
                raw_size=max(0, size),
                recover=max(0, size),
                size=amount(size),
                estimate=amount(size),
                is_rollback=True,
                reason="",
            ))
    candidates.sort(key=lambda r: (-r["raw_size"], r["name"]))
    return candidates


def select_keep_recent_candidates(api, db, keep=2, repo_filter=""):
    keep = max(1, min(20, int(keep)))
    used = {c.get("ImageID") for c in api.containers(all=True)}
    saved = pins(db)
    archived = archived_refs(db)
    by_repo = {}
    for im in api.images():
        ident = im.get("Id", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", ident):
            continue
        tags = [t for t in (im.get("RepoTags") or []) if t and t != "<none>:<none>"]
        if not tags:
            continue
        repo = _image_repo(tags[0])
        if not repo:
            continue
        if repo_filter and repo_filter.lower() not in repo.lower():
            continue
        if any(_is_rollback_tag(t) for t in tags):
            continue
        by_repo.setdefault(repo, []).append((int(im.get("Created") or 0), ident, tags, im))

    candidates = []
    seen = set()
    for repo, entries in by_repo.items():
        entries.sort(key=lambda x: x[0], reverse=True)
        for created, ident, tags, im in entries[keep:]:
            if ident in seen or ident in used or ident in archived or archived.intersection(tags):
                continue
            if _is_pinned_image(ident, tags, im.get("RepoDigests") or [], saved):
                continue
            seen.add(ident)
            size = int(im.get("Size") or 0)
            candidates.append(dict(
                kind="tagged_image",
                id=ident,
                name=tags[0],
                tags=tags,
                repo=repo,
                created=created,
                raw_size=max(0, size),
                recover=max(0, size),
                size=amount(size),
                estimate=amount(size),
                is_rollback=False,
                reason="",
            ))
    candidates.sort(key=lambda r: (-r["raw_size"], r["name"]))
    return candidates


def remove(api,row):
    message,code,_ = remove_detail(api,row)
    return message,code


def _same_target(live_row,saved_item):
    if live_row.get("reason") or saved_item.get("reason"):
        return False
    if live_row.get("kind")!=saved_item.get("kind") or live_row.get("id")!=saved_item.get("id"):
        return False
    if live_row.get("raw_size")!=saved_item.get("raw_size"):
        return False
    if live_row.get("kind")=="cache":
        return live_row.get("last")==saved_item.get("last") and live_row.get("uses")==saved_item.get("uses")
    return True


def _format_cleanup_notice(snap):
    state = snap.get("state")
    done = snap.get("done", 0)
    total = snap.get("total", 0)
    reclaimed = snap.get("reclaimed_label") or amount(snap.get("reclaimed", 0))
    if state == "done":
        suffix = "（面板重启后自动恢复）" if snap.get("resumed") else ""
        parts = [f"后台空间清理已完成{suffix}（处理 {done} / {total} 项），共释放磁盘空间 {reclaimed}"]
    else:
        reason = f"：{snap['message']}" if snap.get("message") else ""
        parts = [f"后台空间清理已停止（已处理 {done} / {total} 项，已释放 {reclaimed}）{reason}"]
    if snap.get("skipped"):
        parts.append(f"跳过 {snap['skipped']} 项（中断期间已不存在）")
    return "\n".join(parts)


def register(app,db,operations,pull,path,notify=None):
    db_path = Path(path)
    db_path.parent.mkdir(parents=True,exist_ok=True)
    previews = {}
    guard = threading.Lock()
    job = dict(state="idle",done=0,total=0,skipped=0,reclaimed=0,reclaimed_label="0 B",
               images_done=0,cache_done=0,current="",resumed=False,resumed_count=0,message="")

    def _connect():
        return brand.connect_db(db_path,timeout=5)

    def persist(items=None):
        with closing(_connect()) as conn, conn:
            if items is not None:
                conn.execute("INSERT INTO runs VALUES (?,?,?)",
                             (job["id"],json.dumps(job,ensure_ascii=False),json.dumps(items,ensure_ascii=False)))
                conn.execute("DELETE FROM runs WHERE rowid NOT IN (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT 50)")
            else:
                conn.execute("UPDATE runs SET status=?, items=CASE WHEN ? THEN items ELSE NULL END WHERE id=?",
                             (json.dumps(job,ensure_ascii=False),job["state"]=="running",job["id"]))

    def record_single(row,code,message,freed):
        now = time.time()
        entry = dict(
            id=secrets.token_hex(12),
            mode="single",
            state="done" if code==200 else "stopped",
            done=1 if code==200 else 0,
            total=1,
            skipped=0,
            reclaimed=freed if code==200 else 0,
            reclaimed_label=amount(freed if code==200 else 0),
            images_done=1 if (code==200 and row["kind"]=="image") else 0,
            cache_done=1 if (code==200 and row["kind"]=="cache") else 0,
            target=row.get("name") or row["id"][:16],
            started=now,
            updated=now,
            finished=now,
            resumed=False,
            resumed_count=0,
            message=message,
        )
        try:
            with closing(_connect()) as conn, conn:
                conn.execute("INSERT INTO runs VALUES (?,?,NULL)",(entry["id"],json.dumps(entry,ensure_ascii=False)))
                conn.execute("DELETE FROM runs WHERE rowid NOT IN (SELECT rowid FROM runs ORDER BY rowid DESC LIMIT 50)")
        except sqlite3.Error:
            app.logger.warning("Failed to record single cleanup history")

    @app.get("/docker/cleanup/status")
    def cleanup_status():
        with guard:
            result = job.copy()
            if request.args.get("history"):
                try:
                    with closing(_connect()) as conn:
                        rows_raw = conn.execute("SELECT status FROM runs ORDER BY rowid DESC LIMIT 50").fetchall()
                    history = []
                    for (raw,) in rows_raw:
                        try:
                            history.append(json.loads(raw))
                        except (TypeError,ValueError):
                            continue
                    result["history"] = history
                except sqlite3.Error:
                    result["history"] = []
            return jsonify(result), 200, {"Cache-Control":"no-store"}

    def worker(items):
        state, message = "done", "后台清理完成，请刷新查看最新占用。"
        snap = None
        try:
            with closing(docker.from_env(timeout=60)) as client:
                with guard:
                    start_index = int(job.get("cursor") or 0)
                for index in range(start_index,len(items)):
                    item = items[index]
                    label = item.get("name") or str(item.get("id",""))[:16]
                    with operations, pull.lock:
                        if pull.job["state"]=="running":
                            state, message = "stopped", "镜像正在拉取，已停止。"
                            break
                        if item.get("kind")=="tagged_image":
                            live_unused = {
                                r["id"]: r
                                for r in _collect_unused_images(
                                    client.api, db, include_rollback=bool(item.get("is_rollback"))
                                )
                            }
                            live_item = live_unused.get(item["id"])
                            if live_item is None and job.get("pending")==index:
                                with guard:
                                    job.update(cursor=index+1,pending=None,skipped=job["skipped"]+1,
                                               current="",updated=time.time())
                                    persist()
                                continue
                            if live_item is None:
                                state, message = "stopped", "镜像已被容器或部署引用，或已不存在，已停止。"
                                break
                            target_row = live_item
                        else:
                            rows = inspect_space(client.api,db)["rows"]
                            matches = [r for r in rows if (r["kind"],r["id"])==(item["kind"],item["id"])]
                            if not matches and job.get("pending")==index:
                                # Interrupted after dispatch. Never count an unconfirmed deletion.
                                with guard:
                                    job.update(cursor=index+1,pending=None,skipped=job["skipped"]+1,
                                               current="",updated=time.time())
                                    persist()
                                continue
                            if len(matches)!=1 or not _same_target(matches[0],item):
                                state, message = "stopped", "资源已变化或受到保护，已停止。"
                                break
                            target_row = matches[0]
                        with guard:
                            job.update(pending=index,current=label,updated=time.time())
                            persist()
                        result, code, freed = remove_detail(client.api,target_row)
                        if code != 200:
                            state, message = "stopped", result
                            break
                        with guard:
                            job["done"] += 1
                            if item.get("kind") in ("image","tagged_image"):
                                job["images_done"] = int(job.get("images_done") or 0) + 1
                            else:
                                job["cache_done"] = int(job.get("cache_done") or 0) + 1
                            job["reclaimed"] = int(job.get("reclaimed") or 0) + max(0,freed)
                            job["reclaimed_label"] = amount(job["reclaimed"])
                            job.update(cursor=index+1,pending=None,current="",updated=time.time())
                            persist()
        except Exception:
            app.logger.exception("Background cleanup failed")
            state, message = "stopped", "Docker 未确认结果，已停止。请重新扫描。"
        finally:
            with guard:
                if state=="done" and job.get("done"):
                    if job.get("reclaimed"):
                        message = f"后台清理完成，释放约 {job['reclaimed_label']}，请刷新查看最新占用。"
                    else:
                        message = "后台清理完成，请刷新查看最新占用。"
                if job.get("skipped"):
                    message += f" 另有 {job['skipped']} 项已不存在，未计入成功数。"
                now = time.time()
                job.update(state=state,message=message,current="",finished=now,updated=now)
                try:
                    persist()
                except sqlite3.Error:
                    app.logger.exception("Failed to persist finished cleanup job")
                snap = job.copy()
        if notify and snap and snap.get("id"):
            try:
                notify("cleanup",_format_cleanup_notice(snap))
            except Exception:
                app.logger.warning("Cleanup completion notification failed")

    def launch(items):
        try:
            threading.Thread(target=worker,args=(items,),daemon=True,name="storage-cleanup").start()
        except RuntimeError:
            now = time.time()
            job.update(state="stopped",message="启动失败",current="",finished=now,updated=now)
            persist()
            raise

    with closing(_connect()) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,status TEXT,items TEXT)")
        recent_rows = conn.execute("SELECT status,items FROM runs ORDER BY rowid DESC LIMIT 50").fetchall()
    last = None
    for raw_status, raw_items in recent_rows:
        try:
            parsed = json.loads(raw_status)
        except (TypeError,ValueError):
            continue
        if parsed.get("mode","batch")!="single":
            last = (parsed,raw_items)
            break
    if last:
        parsed, raw_items = last
        job.update(parsed)
        job.setdefault("mode","batch")
        job.setdefault("done",0)
        job.setdefault("total",0)
        job.setdefault("cursor",0)
        job.setdefault("skipped",0)
        job.setdefault("reclaimed",0)
        job.setdefault("reclaimed_label",amount(int(job.get("reclaimed") or 0)))
        job.setdefault("images_done",0)
        job.setdefault("cache_done",0)
        job.setdefault("current","")
        job.setdefault("resumed",False)
        job.setdefault("resumed_count",0)
        if job.get("state")=="running":
            try:
                items = json.loads(raw_items) if raw_items else None
            except (TypeError,ValueError):
                items = None
            started = float(job.get("started") or 0)
            now = time.time()
            if not isinstance(items,list) or not items:
                job.update(state="stopped",current="",message="任务记录不完整，已停止，请重新预览。",finished=now,updated=now)
                persist()
            elif now-started>86400:
                job.update(state="stopped",current="",message="任务已超过 24 小时，请重新预览。",finished=now,updated=now)
                persist()
            else:
                job.update(message="面板已重启，正在复核并继续清理。",resumed=True,
                           resumed_count=int(job.get("resumed_count") or 0)+1,updated=now)
                persist()
                launch(items)

    @app.post("/docker/cleanup")
    def cleanup():
        action = request.form.get("action")
        if action not in ("preview","apply"):
            return jsonify(message="请先预览。"),409
        with guard:
            if job["state"]=="running":
                return jsonify(message="后台清理正在进行。", job=job.copy()),409
        if not operations.acquire(blocking=False):
            return jsonify(message="其他操作正在进行，请稍后重新预览。"),409
        try:
            if not pull.lock.acquire(blocking=False):
                return jsonify(message="镜像操作进行中。"),409
            try:
                if pull.job["state"]=="running":
                    return jsonify(message="请等待拉取完成。"),409
                for key in list(previews):
                    if previews[key][0]<=time.monotonic():
                        del previews[key]
                saved = None
                if action=="apply":
                    saved = previews.pop(request.form.get("token",""),None)
                    if not saved or saved[1]!=session["csrf"]:
                        return jsonify(message="预览失效，请重新扫描。"),409
                batch = request.form.get("kind")=="batch"
                if saved and isinstance(saved[2],list)!=batch:
                    return jsonify(message="预览类型不匹配。"),409
                if batch and saved:
                    with guard:
                        if job["state"]=="running":
                            return jsonify(message="已有清理任务。"),409
                        now = time.time()
                        job.clear()
                        job.update(id=secrets.token_hex(12),mode="batch",state="running",done=0,total=len(saved[2]),
                                   cursor=0,pending=None,skipped=0,reclaimed=0,reclaimed_label="0 B",
                                   images_done=0,cache_done=0,current="",started=now,updated=now,finished=None,
                                   resumed=False,resumed_count=0,
                                   message="可以离开此页面，任务将在后台继续。")
                        try:
                            persist(saved[2])
                            launch(saved[2])
                        except (RuntimeError,sqlite3.Error):
                            job.update(state="stopped",message="无法保存或启动任务",finished=time.time(),updated=time.time())
                            return jsonify(message=job["message"]),503
                        return jsonify(job),202
                with closing(docker.from_env(timeout=60)) as client:
                    stats = inspect_space(client.api,db)
                    if batch:
                        include_safe = request.form.get("include_safe", "1") != "0"
                        include_unused_tagged = request.form.get("include_unused_tagged") == "1"
                        include_rollback = request.form.get("include_rollback") == "1"
                        try:
                            rollback_keep = int(request.form.get("rollback_keep", "0"))
                        except ValueError:
                            return jsonify(message="回滚保留数量参数无效。"), 400
                        items = []
                        seen_keys = set()
                        dangling_cnt = 0
                        cache_cnt = 0
                        unused_tagged_cnt = 0
                        rollback_cnt = 0
                        if include_safe:
                            dangling_items = [r for r in stats["rows"] if r["kind"] == "image" and not r["reason"]]
                            cache_items = sorted(
                                [r for r in stats["rows"] if r["kind"] == "cache" and r.get("batch_eligible")],
                                key=lambda r: (r.get("batch_order", 0), r["id"]),
                            )
                            for r in dangling_items:
                                key = ("image", r["id"])
                                if key not in seen_keys:
                                    seen_keys.add(key)
                                    items.append(r)
                                    dangling_cnt += 1
                            for r in cache_items:
                                key = ("cache", r["id"])
                                if key not in seen_keys:
                                    seen_keys.add(key)
                                    if r["reason"]:
                                        rec = int(r.get("batch_recover") or r.get("raw_size") or 0)
                                        items.append(dict(r, reason="", recover=rec, estimate=amount(rec)))
                                    else:
                                        items.append(r)
                                    cache_cnt += 1
                        if include_unused_tagged:
                            for r in _collect_unused_images(client.api, db, include_rollback=False):
                                if not r.get("tags"):
                                    continue
                                if ("image", r["id"]) in seen_keys or ("tagged_image", r["id"]) in seen_keys:
                                    continue
                                seen_keys.add(("tagged_image", r["id"]))
                                items.append(r)
                                unused_tagged_cnt += 1
                        if include_rollback:
                            for r in select_rollback_prune_candidates(client.api, db, keep=rollback_keep):
                                if ("image", r["id"]) in seen_keys or ("tagged_image", r["id"]) in seen_keys:
                                    continue
                                seen_keys.add(("tagged_image", r["id"]))
                                items.append(r)
                                rollback_cnt += 1
                        if not items:
                            return jsonify(message="当前所选范围暂无可清理资源，请刷新或调整勾选范围。"),409
                        token=secrets.token_urlsafe(24)
                        if len(previews)>=128:
                            previews.pop(next(iter(previews)))
                        previews[token]=(time.monotonic()+120,session["csrf"],items)
                        total_est = amount(sum(max(0, int(r.get("recover") or r.get("raw_size") or 0)) for r in items))
                        breakdown = dict(
                            dangling=dangling_cnt,
                            cache=cache_cnt,
                            unused_tagged=unused_tagged_cnt,
                            rollback=rollback_cnt,
                        )
                        return jsonify(token=token,items=items,estimate=total_est,breakdown=breakdown)
                    matches = [r for r in stats["rows"] if r["id"]==request.form.get("id")
                               and r["kind"]==request.form.get("kind")]
                    if len(matches)!=1 or matches[0]["reason"] or (saved and saved[2]!=matches[0]):
                        return jsonify(message="资源已变化或受到保护，已停止清理。请重新扫描。"),409
                    row = matches[0]
                    if action=="preview":
                        token=secrets.token_urlsafe(24)
                        if len(previews)>=128:
                            previews.pop(next(iter(previews)))
                        previews[token]=(time.monotonic()+120,session["csrf"],row)
                        return jsonify(token=token,row=row)
                    message,code,freed = remove_detail(client.api,row)
                    record_single(row,code,message,freed)
                    return jsonify(message=message),code
            finally:
                pull.lock.release()
        except (docker.errors.DockerException,OSError,ValueError,TypeError,KeyError,AttributeError):
            return jsonify(message="Docker 无法确认结果，请重新扫描。不会扩大清理范围或自动重试。"),502
        finally:
            operations.release()

    @app.post("/docker/images/batch-delete")
    def batch_delete_images():
        action = request.form.get("action")
        if action not in ("preview", "apply"):
            return jsonify(message="请先预览要删除的镜像。"), 409
        with guard:
            if job["state"] == "running":
                return jsonify(message="后台清理任务正在进行，请等待完成后再操作。", job=job.copy()), 409
        if not operations.acquire(blocking=False):
            return jsonify(message="其他操作正在进行，请稍后重试。"), 409
        try:
            if not pull.lock.acquire(blocking=False):
                return jsonify(message="镜像拉取操作进行中，请稍后重试。"), 409
            try:
                if pull.job["state"] == "running":
                    return jsonify(message="请等待镜像拉取完成。"), 409
                for key in list(previews):
                    if previews[key][0] <= time.monotonic():
                        del previews[key]
                if action == "apply":
                    saved = previews.pop(request.form.get("token", ""), None)
                    if not saved or saved[1] != session["csrf"] or not isinstance(saved[2], dict) or saved[2].get("kind") != "image_batch":
                        return jsonify(message="预览已失效，请重新预览。"), 409
                    items = saved[2]["items"]
                    with guard:
                        if job["state"] == "running":
                            return jsonify(message="已有清理任务正在进行。"), 409
                        now = time.time()
                        job.clear()
                        job.update(
                            id=secrets.token_hex(12),
                            mode="image_batch",
                            state="running",
                            done=0,
                            total=len(items),
                            cursor=0,
                            pending=None,
                            skipped=0,
                            reclaimed=0,
                            reclaimed_label="0 B",
                            images_done=0,
                            cache_done=0,
                            current="",
                            started=now,
                            updated=now,
                            finished=None,
                            resumed=False,
                            resumed_count=0,
                            message="正在后台批量删除未使用镜像，可以离开此页面。",
                        )
                        try:
                            persist(items)
                            launch(items)
                        except (RuntimeError, sqlite3.Error):
                            job.update(state="stopped", message="无法保存或启动批量删镜像任务", finished=time.time(), updated=time.time())
                            return jsonify(message=job["message"]), 503
                        return jsonify(job), 202

                mode = request.form.get("mode", "selected")
                with closing(docker.from_env(timeout=30)) as client:
                    if mode == "keep_recent":
                        try:
                            keep = int(request.form.get("keep", "2"))
                        except ValueError:
                            return jsonify(message="保留数量参数无效。"), 400
                        repo_filter = (request.form.get("repo") or "").strip()
                        items = select_keep_recent_candidates(client.api, db, keep=keep, repo_filter=repo_filter)
                        if not items:
                            return jsonify(message=f"每个仓库保留最近 {max(1, min(20, keep))} 个标签后，暂无可清理的未使用旧镜像。"), 409
                    elif mode == "all_unused":
                        items = [r for r in _collect_unused_images(client.api, db, include_rollback=False) if r.get("tags")]
                        if not items:
                            return jsonify(message="当前暂无可清理的未使用带标签镜像。"), 409
                    elif mode == "rollback_prune":
                        try:
                            keep = int(request.form.get("keep", "1"))
                        except ValueError:
                            return jsonify(message="保留数量参数无效。"), 400
                        items = select_rollback_prune_candidates(client.api, db, keep=keep)
                        if not items:
                            k = max(0, min(20, keep))
                            msg = "当前暂无可清理的历史回滚镜像。" if k == 0 else f"每类保留最近 {k} 个回滚点后，暂无可清理的历史回滚镜像。"
                            return jsonify(message=msg), 409
                    else:
                        raw_ids = request.form.getlist("ids")
                        wanted = []
                        for chunk in raw_ids:
                            for part in str(chunk or "").split(","):
                                p = part.strip()
                                if p and p not in wanted:
                                    wanted.append(p)
                        if not wanted:
                            return jsonify(message="请先勾选至少一个未使用的镜像。"), 400
                        include_rb = request.form.get("include_rollback") == "1"
                        unused_map = {r["id"]: r for r in _collect_unused_images(client.api, db, include_rollback=include_rb)}
                        items = [unused_map[i] for i in wanted if i in unused_map]
                        if not items:
                            return jsonify(message="所选镜像均已被容器/回滚引用或不存在，无可删除项。"), 409
                token = secrets.token_urlsafe(24)
                if len(previews) >= 128:
                    previews.pop(next(iter(previews)))
                previews[token] = (time.monotonic() + 120, session["csrf"], {"kind": "image_batch", "items": items})
                est = amount(sum(int(r.get("raw_size") or 0) for r in items))
                return jsonify(token=token, count=len(items), estimate=est, items=items)
            finally:
                pull.lock.release()
        except (docker.errors.DockerException, OSError, ValueError, TypeError, KeyError, AttributeError):
            return jsonify(message="暂时无法读取本地镜像信息，请稍后重试。"), 502
        finally:
            operations.release()

    def get_snapshot():
        with guard:
            return job.copy()

    return get_snapshot



