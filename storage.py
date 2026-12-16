"""Disk usage and single-resource, preview-bound cleanup."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import re
import secrets
import threading
import time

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
    rows = []
    for im in images:
        ident = im["Id"]
        tags = [t for item in (im,dangling.get(ident,{})) for t in item.get("RepoTags") or [] if t!="<none>:<none>"]
        size,shared = im.get("Size",-1),im.get("SharedSize",-1)
        if not isinstance(size,int) or not isinstance(shared,int) or not 0<=shared<=size:
            shared = -1
        if ident in used or (im.get("Containers") or 0)>0:
            reason = "容器引用"
        elif tags:
            reason = "保留标签"
        elif ident not in dangling or not re.fullmatch("sha256:[0-9a-f]{64}",ident):
            reason = "非悬空镜像"
        elif ident[7:19] in saved or any(d in saved for d in im.get("RepoDigests") or []):
            reason = "部署或回滚引用"
        elif im.get("Containers")!=0 or shared<0:
            reason = "引用或大小未知"
        elif size==shared:
            reason = "全部共享"
        else:
            reason = ""
        rows.append(dict(kind="image",id=ident,name=tags[0] if tags else ident[7:19],
                         size=amount(size),detail="共享层 "+amount(shared),reason=reason,
                         raw_size=size,raw_shared=shared,recover=0 if reason else size-shared))
    parents = {p for c in cache for p in (c.get("Parents") or c.get(" Parents") or [])+[c.get("Parent")]}
    for c in cache:
        ident = c["ID"]
        last = age(c)
        size = c.get("Size",-1)
        if c.get("InUse") is not False:
            reason = "正在使用" if c.get("InUse") else "使用状态未知"
        elif c.get("Shared") is not False:
            reason = "共享缓存" if c.get("Shared") else "共享状态未知"
        elif ident in parents:
            reason = "其他缓存依赖"
        elif c.get("Mutable",False) is not False or c.get("Type")!="regular":
            reason = "可变或特殊缓存"
        elif not last or last>time.time()-86400:
            reason = "近期使用或时间未知"
        elif not re.fullmatch("[a-zA-Z0-9_-]{6,128}",ident) or size<=0:
            reason = "标识或大小异常"
        elif not isinstance(version,str) or docker.utils.version_lt(version,"1.47"):
            reason = "引擎版本不支持"
        else:
            reason = ""
        stamp = datetime.fromtimestamp(last,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") if last else "未知"
        rows.append(dict(kind="cache",id=ident,name=ident[:16],size=amount(size),
                         detail="最近使用或创建 "+stamp,reason=reason,
                         raw_size=max(0, size), recover=0 if reason else size, last=last, uses=c.get("UsageCount")))
    for row in rows:
        row["estimate"] = amount(row["recover"])
    rows.sort(key=lambda r:(bool(r["reason"]),-r["recover"]))
    def summary(title,items,used,kind):
        recover=sum(r["recover"] for r in rows if r["kind"]==kind)
        return dict(title=title,count=len(items),used=amount(used),recover=amount(recover))
    cards = [
        summary("镜像层",images,report.get("LayersSize"),"image"),
        summary("构建缓存",cache,total([c.get("Size") for c in cache]),"cache"),
        summary("容器可写层",containers,total([c.get("SizeRw") for c in containers]),"container"),
        summary("本地数据卷",volumes,total([(v.get("UsageData") or {}).get("Size") for v in volumes]),"volume")]
    return dict(cards=cards,rows=rows,eligible=sum(not r["reason"] for r in rows),
                estimate=amount(sum(r["recover"] for r in rows)))


def remove(api,row):
    ident = row["id"]
    if row["kind"]=="image":
        result = api.remove_image(ident,force=False,noprune=True)
        if not any(item.get("Deleted")==ident for item in result or []):
            return "Docker 未确认镜像删除，请重新扫描。",409
        return "已删除所选悬空镜像。实际磁盘变化以重新扫描为准。",200
    result = api.prune_builds(filters={"id":"^"+ident+"$","until":"24h"},all=False)
    if result.get("CachesDeleted")!=[ident]:
        return "Docker 未确认仅清除所选记录，请重新扫描。",409
    return "已清除所选缓存，Docker 报告释放 "+amount(result.get("SpaceReclaimed"))+"。",200


def register(app,db,operations,pull):
    previews = {}
    guard = threading.Lock()
    job = dict(state="idle", done=0, total=0, message="")

    @app.get("/docker/cleanup/status")
    def cleanup_status():
        with guard:
            return jsonify(job), 200, {"Cache-Control":"no-store"}

    def worker(items):
        state, message = "done", "后台清理完成，请刷新查看最新占用。"
        try:
            with closing(docker.from_env(timeout=60)) as client:
                for item in items:
                    with operations, pull.lock:
                        if pull.job["state"]=="running":
                            state, message = "stopped", "镜像正在拉取，已停止。"
                            break
                        rows = inspect_space(client.api,db)["rows"]
                        matches = [r for r in rows if (r["kind"],r["id"])==(item["kind"],item["id"])]
                        if matches != [item] or item["reason"]:
                            state, message = "stopped", "资源已变化或受到保护，已停止。"
                            break
                        result, code = remove(client.api,item)
                        if code != 200:
                            state, message = "stopped", result
                            break
                        with guard:
                            job["done"] += 1
        except Exception:
            app.logger.exception("Background cleanup failed")
            state, message = "stopped", "Docker 未确认结果，已停止。请重新扫描。"
        finally:
            with guard:
                job.update(state=state,message=message)



    @app.post("/docker/cleanup")
    def cleanup():
        action = request.form.get("action")
        if action not in ("preview","apply"):
            return jsonify(message="请先预览。"),409
        with guard:
            if job["state"]=="running":
                return jsonify(message="后台清理正在进行。"),409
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
                        job.update(state="running",done=0,total=len(saved[2]),message="可以离开此页面，任务将在后台继续。")
                        try:
                            threading.Thread(target=worker,args=(saved[2],),daemon=True).start()
                        except RuntimeError:
                            job.update(state="stopped",message="启动失败")
                            return jsonify(message="后台任务启动失败。"),503
                        return jsonify(job),202
                with closing(docker.from_env(timeout=60)) as client:
                    stats = inspect_space(client.api,db)
                    if batch:
                        items = [r for r in stats["rows"] if not r["reason"]]
                        if not items:
                            return jsonify(message="暂无可清理资源，请刷新。"),409
                        token=secrets.token_urlsafe(24)
                        if len(previews)>=128:
                            previews.pop(next(iter(previews)))
                        previews[token]=(time.monotonic()+120,session["csrf"],items)
                        return jsonify(token=token,items=items,estimate=stats["estimate"])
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
                    message,code = remove(client.api,row)
                    return jsonify(message=message),code
            finally:
                pull.lock.release()
        except (docker.errors.DockerException,OSError,ValueError,TypeError,KeyError,AttributeError):
            return jsonify(message="Docker 无法确认结果，请重新扫描。不会扩大清理范围或自动重试。"),502
        finally:
            operations.release()


