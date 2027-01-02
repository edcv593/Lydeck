"""Local Docker inventory. Never pass raw inspect data to the browser."""
import json
import re
import threading
import time
import sys
import uuid
import brand
import automation_ops
import monitor
import container_meta
import container_ops
import container_deps
import container_files
from contextlib import closing
import shutil
import socket
import discovery
import image_pull
import storage
import project_status
import network_inventory
import ports as host_ports
from pathlib import Path
from urllib.parse import urlsplit
from flask import render_template, request, abort, jsonify, Response, session, send_file
import docker

pages = dict(dashboard="仪表盘", protection="应用保护", containers="容器", logs="日志中心", images="本地镜像",
             volumes="数据卷", networks="网络", ports="端口", cleanup="空间清理")


def resources(data):
    result = monitor.system_details()
    try:
        cpu = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
        result["cpu"] = [sum(cpu), cpu[3]+cpu[4]]
    except (OSError, ValueError, IndexError):
        pass
    try:
        memory = {k: int(v.split()[0])*1024 for k,v in
                  (line.split(":") for line in Path("/proc/meminfo").read_text().splitlines())}
        result["memory"] = [memory["MemTotal"]-memory["MemAvailable"],memory["MemTotal"]]
    except (OSError, ValueError, KeyError, IndexError):
        pass
    try:
        disk = shutil.disk_usage(data)
        result["disk"] = [disk.used,disk.total]
    except OSError:
        pass
    try:
        rx_phy = tx_phy = rx_all = tx_all = 0
        has_phy = False
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
            if ":" not in line:
                continue
            iface, stats = line.split(":", 1)
            iface = iface.strip()
            if iface == "lo":
                continue
            cols = stats.split()
            if len(cols) < 9:
                continue
            rx, tx = int(cols[0]), int(cols[8])
            rx_all += rx
            tx_all += tx
            if not iface.startswith(("docker", "br-", "veth")):
                rx_phy += rx
                tx_phy += tx
                has_phy = True
        if has_phy:
            result["net"] = [rx_phy, tx_phy]
        elif rx_all or tx_all:
            result["net"] = [rx_all, tx_all]
    except (OSError, ValueError, IndexError):
        pass
    return result


def events(client):
    now = int(time.time())
    stream = client.events(since=now-86400, until=now-1, decode=True,
                           filters={"type":"container","event":["start","stop","die","destroy","create","restart","oom"]})
    try:
        return [(e["time"],e.get("Action"),e.get("Actor",{}).get("ID") or e.get("id") or "",e.get("Actor",{}).get("Attributes",{}).get("name","—"))
                for e in stream][-30:][::-1]
    finally:
        stream.close()


def images(api, db):
    archived = storage.archived_refs(db)
    with db() as conn:
        cache = discovery.cache(conn)
    users = {}
    for c in api.containers(all=True):
        name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
        project = (c.get("Labels") or {}).get("com.docker.compose.project") or name
        entry = cache.get(c["Id"])
        result = entry[2] if entry and entry[1] else {}
        kind = result.get("kind")
        status = {"both":"同标签及跨版本","same":"同标签更新","upgrade":"跨版本升级"}.get(kind)
        if not status:
            status = "检查异常" if result.get("failure") or result.get("tag_failure") else result.get("state","未检查")
        tags_cand = result.get("tags") or []
        users.setdefault(c["ImageID"],[]).append(dict(
            name=name, project=project, state=c["State"], status=status,
            kind=kind or "", candidate=tags_cand[0] if tags_cand else "",
            reference=entry[0] if result else c["Image"], checked=stamp(entry[1]) if result else "—",
            update=kind in ("same","upgrade","both") or status=="有更新"))
    records = []
    for image in api.images():
        ident = image["Id"]
        links = users.get(ident,[])
        tags = [tag for tag in image.get("RepoTags") or [] if tag!="<none>:<none>"]
        records.append(dict(id=ident, archived=ident in archived or bool(archived.intersection(tags)), tags=tags, digests=image.get("RepoDigests") or [],
            size=image["Size"], created=stamp(image["Created"]), links=links,
            update=any(link["update"] for link in links)))
    return records


SENSITIVE_ENV_RE = re.compile(r"(?:PASS|SECRET|TOKEN|KEY|AUTH|COOKIE|DSN|CREDENTIAL|PRIVATE|PWD)", re.I)


def safe_container_details(attrs):
    cfg = attrs.get("Config") or {}
    hc = attrs.get("HostConfig") or {}
    ns = attrs.get("NetworkSettings") or {}
    rp = hc.get("RestartPolicy") or {}
    rp_name = rp.get("Name") or "no"
    rp_max = rp.get("MaximumRetryCount") or 0
    restart = f"{rp_name}:{rp_max}" if rp_name == "on-failure" and rp_max else rp_name

    nano_cpus = hc.get("NanoCpus") or 0
    cpu_quota = hc.get("CpuQuota") or 0
    cpu_period = hc.get("CpuPeriod") or 100000
    if nano_cpus > 0:
        cpu_cores = round(nano_cpus / 1e9, 2)
    elif cpu_quota > 0 and cpu_period > 0:
        cpu_cores = round(cpu_quota / cpu_period, 2)
    else:
        cpu_cores = None

    mem = hc.get("Memory") or 0
    mem_res = hc.get("MemoryReservation") or 0
    pids = hc.get("PidsLimit")

    env_rows = []
    for item in cfg.get("Env") or []:
        if "=" in item:
            k, v = item.split("=", 1)
        else:
            k, v = item, ""
        masked = bool(SENSITIVE_ENV_RE.search(k)) and bool(v)
        env_rows.append(dict(key=k, value="••••••" if masked else v, masked=masked))

    nets = []
    for name, info in (ns.get("Networks") or {}).items():
        info = info or {}
        nets.append(dict(
            name=name,
            ip=info.get("IPAddress") or "—",
            gateway=info.get("Gateway") or "—",
            aliases=[a for a in (info.get("Aliases") or []) if a][:4],
        ))

    mounts = []
    for m in attrs.get("Mounts") or []:
        mounts.append(dict(
            type=m.get("Type") or "bind",
            source=m.get("Name") or m.get("Source") or "—",
            destination=m.get("Destination") or "—",
            rw=bool(m.get("RW", True)),
        ))

    ports = []
    for cport, bindings in (ns.get("Ports") or {}).items():
        if not bindings:
            ports.append(dict(container=cport, host_ip="—", host_port="未发布"))
            continue
        for b in bindings:
            ports.append(dict(
                container=cport,
                host_ip=b.get("HostIp") or "0.0.0.0",
                host_port=b.get("HostPort") or "—",
            ))

    cmd = cfg.get("Cmd")
    entry = cfg.get("Entrypoint")
    return dict(
        id=attrs.get("Id") or "",
        name=(attrs.get("Name") or "").lstrip("/"),
        image=cfg.get("Image") or "",
        restart_policy=restart,
        network_mode=hc.get("NetworkMode") or "default",
        working_dir=cfg.get("WorkingDir") or "",
        user=cfg.get("User") or "",
        entrypoint=" ".join(entry) if isinstance(entry, list) else (entry or ""),
        cmd=" ".join(cmd) if isinstance(cmd, list) else (cmd or ""),
        limits=dict(
            cpu_cores=cpu_cores,
            memory_bytes=mem if mem > 0 else None,
            memory_reservation_bytes=mem_res if mem_res > 0 else None,
            pids_limit=pids if isinstance(pids, int) and pids > 0 else None,
        ),
        networks=nets,
        mounts=mounts,
        ports=ports,
        env=env_rows,
    )


def container_rows(api, data_dir=None, db=None):
    meta_map = container_meta.load_meta(data_dir) if data_dir else {}
    raw_containers = api.containers(all=True)
    cache = {}
    managed_service_images = {}
    if db is not None:
        try:
            with db() as conn:
                cache = discovery.cache(conn)
                for proj, spec in conn.execute("SELECT project, spec FROM managed"):
                    try:
                        import yaml
                        svcs = (yaml.safe_load(spec) or {}).get("services") or {}
                        for svc_name, svc_cfg in svcs.items():
                            if isinstance(svc_cfg, dict) and svc_cfg.get("image"):
                                managed_service_images[(proj, svc_name)] = str(svc_cfg["image"])
                    except Exception:
                        pass
        except Exception:
            pass
    img_tags_by_id = {}
    if any(str(c.get("Image") or "").startswith(("docker-manger-rollback/", "docker-manger-local:", "lydeck-rollback/")) for c in raw_containers):
        try:
            for im in api.images():
                real = [t for t in (im.get("RepoTags") or []) if t != "<none>:<none>" and not str(t).startswith(("docker-manger-rollback/", "docker-manger-local:", "lydeck-rollback/"))]
                if real:
                    img_tags_by_id[im.get("Id")] = real[0]
        except Exception:
            pass
    rows = []
    for c in raw_containers:
        labels = c.get("Labels") or {}
        name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
        project = labels.get("com.docker.compose.project") or name
        service = labels.get("com.docker.compose.service") or name
        nets = (c.get("NetworkSettings") or {}).get("Networks") or {}
        raw_image = str(c.get("Image") or "")
        is_rb = raw_image.startswith(("docker-manger-rollback/", "docker-manger-local:", "lydeck-rollback/"))
        entry = cache.get(c["Id"])
        result = entry[2] if entry and entry[1] else {}
        cached_ref = entry[0] if entry and entry[0] and not str(entry[0]).startswith(("docker-manger-rollback/", "lydeck-rollback/")) else ""
        resolved_image = (
            managed_service_images.get((project, service))
            or cached_ref
            or img_tags_by_id.get(c.get("ImageID"))
            or raw_image
        ) if is_rb else raw_image
        kind = result.get("kind") or ""
        cand_tags = result.get("tags") or []
        candidate = cand_tags[0] if cand_tags else ""
        has_update = kind in ("same", "upgrade", "both")
        update_label = {"both": "同标签 & 跨版本", "same": "同标签更新", "upgrade": "跨版本升级"}.get(kind, "")
        if not update_label and result:
            if result.get("failure") or result.get("tag_failure"):
                update_label = "检查异常"
            elif result.get("state") == "已是当前版本":
                update_label = "已最新"
        rows.append(dict(
            id=c["Id"],name=name,state=c["State"],image=resolved_image,raw_image=raw_image,is_rollback=is_rb,
            project=project,
            protected=c["Id"][:12]==socket.gethostname(),created=stamp(c.get("Created")),
            health=(c.get("Health") or {}).get("Status") if isinstance(c.get("Health"),dict) else None,
            networks=list(nets) or [(c.get("HostConfig") or {}).get("NetworkMode","—")],
            ports=[f"{p.get('IP') or '*'}:{p['PublicPort']} → {p['PrivatePort']}/{p['Type']}"
                   for p in c.get("Ports") or [] if p.get("PublicPort")],
            mounts=[m["Destination"]+(" · 只读" if not m.get("RW") else " · 可写")
                    for m in c.get("Mounts") or [] if m.get("Destination")],
            alias=(meta_map.get(name) or {}).get("alias", ""),
            note=(meta_map.get(name) or {}).get("note", ""),
            display_name=(meta_map.get(name) or {}).get("alias", "") or name,
            has_update=has_update, update_kind=kind, update_label=update_label, update_candidate=candidate))
    return sorted(rows,key=lambda item:item["name"].lower())


def volume_inventory(api, db):
    report = api.volumes()
    with db() as conn:
        managed = {name for name, in conn.execute("SELECT project FROM managed")}
    refs = {}
    uncertain = bool(report.get("Warnings"))
    for c in api.containers(all=True):
        name = (c.get("Name") or (c.get("Names") or [c["Id"][:12]])[0]).lstrip("/")
        labels = c.get("Labels") or (c.get("Config") or {}).get("Labels") or {}
        project = labels.get("com.docker.compose.project")
        state = c.get("State")
        if isinstance(state, dict):
            state = state.get("Status")
        if "Mounts" not in c:
            uncertain = True
        for m in c.get("Mounts") or []:
            if m.get("Type") != "volume":
                continue
            if not m.get("Name"):
                uncertain = True
                continue
            refs.setdefault(m["Name"], []).append(dict(
                container=name, id=c["Id"], project=project, managed=project in managed,
                state={"running":"运行中","exited":"已停止","created":"已创建",
                       "paused":"已暂停","restarting":"重启中"}.get(state,state or "未知"),
                path=m.get("Destination") or "未知", rw=m.get("RW")))
    rows = []
    for v in report["Volumes"] or []:
        mounts = refs.get(v["Name"], [])
        count = len({m["id"] for m in mounts})
        rows.append(dict(name=v["Name"], driver=v["Driver"], mounts=mounts, count=count,
                         projects=sorted({m["project"] for m in mounts if m["managed"]})))
    return sorted(rows,key=lambda r:(-r["count"],r["name"].lower())), uncertain


def stamp(value):
    return time.strftime("%Y-%m-%d %H:%M",time.gmtime(value+28800)) if value else "—"


def register(app, db, data, revision, operations, notify=None):
    pull = image_pull.register(app)
    cleanup_snapshot = storage.register(app, db, operations, pull, data / "cleanup.sqlite3", notify=notify)

    ACTION_LABELS = {"start": "启动", "stop": "停止", "restart": "重启", "remove": "删除"}
    ca_lock = threading.Lock()
    ca_state = {"state": "idle", "items": []}

    def container_action_snapshot():
        with ca_lock:
            snap = dict(ca_state)
            snap["items"] = [dict(x) for x in ca_state.get("items") or []]
            return snap

    @app.get("/docker/containers/batch/status")
    def container_batch_status():
        return jsonify(container_action_snapshot()), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/batch/<action>")
    def container_batch_action(action):
        if action not in ACTION_LABELS:
            abort(404)
        raw_items = request.form.get("items", "")
        try:
            parsed = json.loads(raw_items) if raw_items else []
        except ValueError:
            return jsonify(message="无效的容器列表参数"), 400
        if not isinstance(parsed, list) or not parsed or len(parsed) > 100:
            return jsonify(message="请选择至少 1 个容器（单次最多 100 个）"), 400

        job_items = []
        for entry in parsed:
            if not isinstance(entry, dict):
                continue
            cid = str(entry.get("id") or "").strip()
            cname = str(entry.get("name") or "").strip()
            cstate = str(entry.get("state") or "").strip()
            if cid and cname:
                job_items.append({
                    "id": cid,
                    "name": cname,
                    "expected_state": cstate,
                    "status": "pending",
                    "message": "排队中",
                    "new_state": cstate,
                })
        if not job_items:
            return jsonify(message="未包含有效容器"), 400

        actor_user = session.get("username", "admin")
        with ca_lock:
            if ca_state.get("state") == "running":
                return jsonify(message="已有容器后台操作正在执行，请等待当前任务完成", job=dict(ca_state)), 409
            job_id = uuid.uuid4().hex[:12]
            ca_state.clear()
            ca_state.update({
                "id": job_id,
                "action": action,
                "action_label": ACTION_LABELS[action],
                "state": "running",
                "total": len(job_items),
                "done": 0,
                "ok": 0,
                "failed": 0,
                "current": job_items[0]["name"],
                "items": job_items,
                "started": time.time(),
                "finished": None,
                "message": "",
            })

        def _run_batch():
            ok_count = 0
            fail_count = 0
            for idx, item in enumerate(job_items):
                with ca_lock:
                    ca_state["current"] = item["name"]
                    ca_state["items"][idx]["status"] = "running"
                    ca_state["items"][idx]["message"] = "执行中…"
                status = "error"
                msg = "Docker 未能完成此操作，请查看容器状态与日志。"
                new_state = item["expected_state"]
                try:
                    with operations, closing(docker.from_env(timeout=30)) as client:
                        container = client.containers.get(item["id"])
                        if (container.id != item["id"] or container.name != item["name"]
                                or (item["expected_state"] and container.status != item["expected_state"])):
                            msg = "容器身份或状态已变化，请刷新。"
                        else:
                            if action == "start":
                                allowed = ("created", "exited")
                            elif action == "remove":
                                allowed = ("created", "exited", "dead")
                            else:
                                allowed = ("running",)
                            c_proj = (container.labels or {}).get("com.docker.compose.project", "")
                            if container.status not in allowed:
                                msg = "请先停止容器再删除。" if action == "remove" else "当前状态不支持此操作。"
                            elif container.short_id == socket.gethostname() or (action == "remove" and brand.is_panel_project(c_proj)):
                                msg = f"请在宿主机上管理 {brand.APP_NAME} 本身。"
                            else:
                                if action == "start":
                                    container.start()
                                    container.reload()
                                    new_state = container.status
                                elif action == "stop":
                                    container.stop(timeout=15)
                                    container.reload()
                                    new_state = container.status
                                elif action == "restart":
                                    container.restart(timeout=15)
                                    container.reload()
                                    new_state = container.status
                                else:
                                    container.remove(v=False, force=False)
                                    new_state = "removed"
                                    try:
                                        automation_ops.record_audit(
                                            data, actor_user, "container", "remove", item["name"], "ok",
                                            f"project={c_proj}; volumes_preserved=true",
                                        )
                                    except Exception:
                                        pass
                                expected_after = "removed" if action == "remove" else ("exited" if action == "stop" else "running")
                                if new_state == expected_after:
                                    status = "ok"
                                    msg = ACTION_LABELS[action] + "成功"
                                else:
                                    msg = f"当前状态 {new_state}，请查看日志"
                except docker.errors.NotFound:
                    msg = "容器已不存在，请刷新工作台。"
                except docker.errors.DockerException as exc:
                    msg = container_ops.explain_docker_error(exc, ACTION_LABELS.get(action, "操作"))
                except Exception as exc:
                    msg = str(exc)[:140] or "执行失败"

                if status == "ok":
                    ok_count += 1
                else:
                    fail_count += 1
                with ca_lock:
                    ca_state["items"][idx]["status"] = status
                    ca_state["items"][idx]["message"] = msg
                    ca_state["items"][idx]["new_state"] = new_state
                    ca_state["done"] = idx + 1
                    ca_state["ok"] = ok_count
                    ca_state["failed"] = fail_count

            with ca_lock:
                ca_state["current"] = ""
                ca_state["state"] = "done" if fail_count == 0 else "error"
                ca_state["finished"] = time.time()
                ca_state["message"] = f"成功 {ok_count} / {len(job_items)}" + (f"，需核对 {fail_count}" if fail_count else "")

        threading.Thread(target=_run_batch, daemon=True, name=f"container-batch-{action}").start()
        return jsonify(container_action_snapshot()), 202, {"Cache-Control": "no-store"}

    @app.get("/docker/tasks/status")
    def global_tasks_status():
        cleanup = cleanup_snapshot()
        pull_state = pull.snapshot()
        ca = container_action_snapshot()
        active = []
        if cleanup.get("state") == "running":
            active.append("cleanup")
        if pull_state.get("state") == "running":
            active.append("pull")
        if ca.get("state") == "running":
            active.append("container_action")
        return jsonify(cleanup=cleanup, pull=pull_state, container_action=ca, active=active), 200, {"Cache-Control": "no-store"}

    # --- Global Custom Wallpaper API (persistent upload or URL, max 10 MiB) ---
    wp_meta_path = data / "wallpaper.json"
    WP_MAX_BYTES = 10 * 1024 * 1024

    def _detect_image_type(raw: bytes):
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png", "image/png"
        if raw.startswith(b"\xff\xd8\xff"):
            return "jpg", "image/jpeg"
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            return "webp", "image/webp"
        if raw.startswith((b"GIF87a", b"GIF89a")):
            return "gif", "image/gif"
        return None, None

    def _load_wp():
        base = {"mode": "none", "url": "", "opacity": 35, "blur": 14, "ext": "", "updated_at": 0}
        if wp_meta_path.is_file():
            try:
                raw = json.loads(wp_meta_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    base.update(raw)
            except (OSError, ValueError):
                pass
        ext = str(base.get("ext") or "")
        img_file = (data / f"custom-wallpaper.{ext}") if ext in ("png", "jpg", "webp", "gif") else None
        has_upload = bool(img_file and img_file.is_file())
        if base.get("mode") == "upload" and not has_upload:
            base["mode"] = "none"
        base["has_upload"] = has_upload
        base["upload_url"] = f"/system/api/wallpaper/image?v={int(base.get('updated_at') or 0)}" if has_upload else ""
        return base

    def _save_wp(cfg):
        out = {
            "mode": cfg.get("mode", "none"),
            "url": str(cfg.get("url") or "")[:1024],
            "opacity": max(0, min(85, int(cfg.get("opacity", 35) or 0))),
            "blur": max(0, min(24, int(cfg.get("blur", 14) or 0))),
            "ext": str(cfg.get("ext") or ""),
            "updated_at": int(cfg.get("updated_at") or time.time()),
        }
        wp_meta_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return _load_wp()

    @app.get("/system/api/wallpaper")
    def get_wallpaper_config():
        return jsonify(_load_wp()), 200, {"Cache-Control": "no-store"}

    @app.get("/system/api/wallpaper/image")
    def get_wallpaper_image():
        cfg = _load_wp()
        ext = cfg.get("ext") or ""
        if ext not in ("png", "jpg", "webp", "gif"):
            abort(404)
        img_file = data / f"custom-wallpaper.{ext}"
        if not img_file.is_file():
            abort(404)
        mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}[ext]
        resp = send_file(img_file, mimetype=mime, max_age=86400)
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    @app.post("/system/api/wallpaper")
    def update_wallpaper_config():
        cfg = _load_wp()
        action = str(request.form.get("action") or "").strip().lower()
        if action == "clear":
            for ext in ("png", "jpg", "webp", "gif"):
                (data / f"custom-wallpaper.{ext}").unlink(missing_ok=True)
            cfg.update({"mode": "none", "url": "", "ext": "", "updated_at": int(time.time())})
            return jsonify(ok=True, message="已清除自定义壁纸", wallpaper=_save_wp(cfg))

        if "opacity" in request.form:
            try:
                cfg["opacity"] = max(0, min(85, int(request.form.get("opacity"))))
            except (TypeError, ValueError):
                pass
        if "blur" in request.form:
            try:
                cfg["blur"] = max(0, min(24, int(request.form.get("blur"))))
            except (TypeError, ValueError):
                pass

        upload = request.files.get("file")
        if upload and upload.filename:
            raw = upload.read(WP_MAX_BYTES + 1)
            if len(raw) > WP_MAX_BYTES:
                return jsonify(ok=False, message="壁纸图片不能超过 10 MB"), 400
            ext, _ = _detect_image_type(raw)
            if not ext:
                return jsonify(ok=False, message="仅支持 PNG / JPG / WebP / GIF 格式图片"), 400
            for old_ext in ("png", "jpg", "webp", "gif"):
                (data / f"custom-wallpaper.{old_ext}").unlink(missing_ok=True)
            (data / f"custom-wallpaper.{ext}").write_bytes(raw)
            cfg.update({"mode": "upload", "ext": ext, "updated_at": int(time.time())})
            return jsonify(ok=True, message="自定义壁纸已上传并生效", wallpaper=_save_wp(cfg))

        if "url" in request.form:
            raw_url = str(request.form.get("url") or "").strip()
            if not raw_url:
                if cfg.get("mode") == "url":
                    cfg["mode"] = "none"
                cfg["url"] = ""
            else:
                u = urlsplit(raw_url)
                if u.scheme not in ("http", "https") or not u.hostname:
                    return jsonify(ok=False, message="请输入合法的 http:// 或 https:// 图片地址"), 400
                cfg.update({"mode": "url", "url": raw_url[:1024], "updated_at": int(time.time())})
            return jsonify(ok=True, message="壁纸设置已更新", wallpaper=_save_wp(cfg))

        return jsonify(ok=True, message="壁纸显示参数已保存", wallpaper=_save_wp(cfg))

    # --- Customizable Navigation Portal Preferences API ---
    nav_prefs_path = data / "nav_prefs.json"
    _NAV_PREFS_DEFAULT = {
        "hero_mode": "minimal",
        "custom_title": "",
        "show_stats": True,
        "show_search": True,
        "show_tools": True,
        "show_bookmarks": True,
        "show_apps": True,
        "hide_no_url_apps": False,
        "section_order": "bookmarks_first",
        "card_style": "tile",
        "columns": "auto",
        "show_status": True,
        "show_subtitle": True,
        "click_card_open": True,
        "hidden_apps": [],
        "app_overrides": {},
    }

    def _clean_nav_url(raw):
        s = str(raw or "").strip()
        if not s:
            return ""
        u = urlsplit(s)
        if u.scheme not in ("http", "https") or not u.hostname:
            return ""
        return s[:512]

    def _sanitize_nav_prefs(raw):
        src = raw if isinstance(raw, dict) else {}
        out = dict(_NAV_PREFS_DEFAULT)
        hm = str(src.get("hero_mode") or "").strip()
        if hm in ("minimal", "stats", "hidden"):
            out["hero_mode"] = hm
        out["custom_title"] = str(src.get("custom_title") or "").strip()[:48]
        for bk in (
            "show_stats",
            "show_search",
            "show_tools",
            "show_bookmarks",
            "show_apps",
            "hide_no_url_apps",
            "show_status",
            "show_subtitle",
            "click_card_open",
        ):
            if bk in src:
                out[bk] = bool(src.get(bk))
        so = str(src.get("section_order") or "").strip()
        if so in ("bookmarks_first", "apps_first"):
            out["section_order"] = so
        cs = str(src.get("card_style") or "").strip()
        if cs in ("tile", "icon", "standard"):
            out["card_style"] = cs
        cols = str(src.get("columns") or "").strip()
        if cols in ("auto", "3", "4", "5", "6"):
            out["columns"] = cols
        hidden_raw = src.get("hidden_apps")
        if isinstance(hidden_raw, list):
            seen = []
            for item in hidden_raw[:200]:
                k = str(item or "").strip()[:120]
                if k and k not in seen:
                    seen.append(k)
            out["hidden_apps"] = seen
        ov_raw = src.get("app_overrides")
        overrides = {}
        if isinstance(ov_raw, dict):
            for k, v in list(ov_raw.items())[:200]:
                key = str(k or "").strip()[:120]
                if not key or not isinstance(v, dict):
                    continue
                entry = {
                    "title": str(v.get("title") or "").strip()[:48],
                    "desc": str(v.get("desc") or "").strip()[:100],
                    "icon": str(v.get("icon") or "").strip()[:300],
                    "url": _clean_nav_url(v.get("url")),
                    "lan_url": _clean_nav_url(v.get("lan_url")),
                }
                if any(entry.values()):
                    overrides[key] = entry
        out["app_overrides"] = overrides
        return out

    def _load_nav_prefs():
        if nav_prefs_path.is_file():
            try:
                raw = json.loads(nav_prefs_path.read_text(encoding="utf-8"))
                return _sanitize_nav_prefs(raw)
            except (OSError, ValueError):
                pass
        return dict(_NAV_PREFS_DEFAULT)

    @app.get("/system/api/nav-prefs")
    def get_nav_prefs():
        return jsonify(ok=True, prefs=_load_nav_prefs()), 200, {"Cache-Control": "no-store"}

    @app.post("/system/api/nav-prefs")
    def update_nav_prefs():
        action = str(request.form.get("action") or "").strip().lower()
        if action == "reset":
            nav_prefs_path.unlink(missing_ok=True)
            return jsonify(ok=True, message="已恢复导航页默认布局", prefs=dict(_NAV_PREFS_DEFAULT))
        raw_payload = request.form.get("payload")
        if raw_payload is None:
            data_in = request.get_json(silent=True)
        else:
            try:
                data_in = json.loads(raw_payload)
            except ValueError:
                return jsonify(ok=False, message="导航配置 JSON 格式无效"), 400
        if not isinstance(data_in, dict):
            return jsonify(ok=False, message="无效的导航配置数据"), 400
        merged = _load_nav_prefs()
        merged.update(data_in)
        saved = _sanitize_nav_prefs(merged)
        nav_prefs_path.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        return jsonify(ok=True, message="导航页设置已保存", prefs=saved)
    @app.post("/docker/networks/<action>")
    def network_change(action):
        from flask import request, flash, redirect
        try:
            with operations, closing(docker.from_env(timeout=15)) as client:
                message = network_inventory.change(client.api,action,request.form)
            flash(message,"success")
        except ValueError as error:
            flash(str(error),"error")
        except (docker.errors.DockerException,OSError):
            flash("Docker 未确认操作，请刷新并检查驱动、网卡和网络占用。","error")
        return redirect("/docker/networks",code=303)

    @app.get("/docker/containers/<cid>/edit")
    def container_edit_spec(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            with closing(docker.from_env(timeout=10)) as client:
                c = client.containers.get(cid)
                attrs = c.attrs or {}
                if container_ops.is_protected(attrs):
                    return jsonify(message="面板自身容器受保护，禁止在线编辑"), 403
                spec = container_ops._public_spec(container_ops.extract_editable_spec(attrs))
                compose_project = str(((attrs.get("Config") or {}).get("Labels") or {}).get("com.docker.compose.project") or "").strip()
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法读取容器配置"), 503
        compose_url = f"/workbench/project/{compose_project}?tab=compose" if compose_project else ""
        return jsonify(spec=spec, compose_project=compose_project, compose_url=compose_url), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/<cid>/edit/preview")
    def container_edit_preview(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        try:
            with closing(docker.from_env(timeout=10)) as client:
                c = client.containers.get(cid)
                plan = container_ops.preview_edit(sampler.data, c.attrs or {}, payload or {})
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法预览容器变更"), 503
        return jsonify(plan), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/<cid>/edit/apply")
    def container_edit_apply(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        token = (payload or {}).get("token", "")
        try:
            with operations, closing(docker.from_env(timeout=30)) as client:
                res = container_ops.apply_edit(client, sampler.data, cid, payload or {}, token)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(message=str(exc)), 409
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="容器重建失败，请刷新核对状态"), 503
        return jsonify(res), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/<cid>/rename")
    def container_rename(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        new_name = (payload or {}).get("name", "").strip()
        try:
            with operations, closing(docker.from_env(timeout=20)) as client:
                res = container_ops.rename_container(client, data, cid, new_name)
            try:
                automation_ops.record_audit(
                    data, session.get("username", "admin"), "container", "rename", res["name"], "ok",
                    f"{res['old_name']} -> {res['name']}",
                )
            except Exception:
                pass
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except docker.errors.DockerException as exc:
            return jsonify(message=container_ops.explain_docker_error(exc, "重命名")), 409
        except OSError:
            return jsonify(message="重命名失败，请稍后重试"), 503
        return jsonify(res), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/<cid>/clone")
    def container_clone(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        new_name = (payload or {}).get("name", "").strip()
        keep_ports = str((payload or {}).get("keep_ports", "")).lower() in ("1", "true", "yes")
        try:
            with operations, closing(docker.from_env(timeout=20)) as client:
                res = container_ops.clone_container(client, cid, new_name, keep_ports=keep_ports)
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="源容器不存在"), 404
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=f"克隆失败：{exc}"), 409
        return jsonify(res), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/compose")
    def container_compose_export(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            with closing(docker.from_env(timeout=10)) as client:
                c = client.containers.get(cid)
                yml = container_ops.container_to_compose(c.attrs or {})
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (c.name or "").lstrip("/")).strip("._") or cid[:12]
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法导出 Compose 配置"), 503
        if request.args.get("download") == "1":
            return Response(yml, mimetype="text/yaml; charset=utf-8", headers={
                "Content-Disposition": f'attachment; filename="{safe_name}-compose.yaml"',
                "Cache-Control": "no-store",
            })
        return jsonify(yaml=yml, filename=f"{safe_name}-compose.yaml"), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/dependencies")
    def container_dependencies(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            with closing(docker.from_env(timeout=10)) as client:
                report = container_deps.inspect_dependencies(client, cid)
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法分析容器依赖关系"), 503
        return jsonify(report), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/files")
    def container_list_files(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            target_path = container_files.normalize_container_path(request.args.get("path", "/"))
            container_files.check_read_allowed(target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        try:
            with closing(docker.from_env(timeout=12)) as client:
                listing = container_files.list_directory(client, cid, target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except FileNotFoundError as exc:
            return jsonify(message=str(exc)), 404
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=str(exc) or "暂时无法读取容器目录"), 503
        return jsonify(listing), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/files/preview")
    def container_preview_file(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            target_path = container_files.normalize_container_path(request.args.get("path", ""))
            container_files.check_read_allowed(target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        try:
            with closing(docker.from_env(timeout=15)) as client:
                result = container_files.preview_file(client, cid, target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="容器或文件不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法预览该文件"), 503
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/files/download")
    def container_download_file(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            target_path = container_files.normalize_container_path(request.args.get("path", ""))
            container_files.check_read_allowed(target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        try:
            with closing(docker.from_env(timeout=30)) as client:
                _path, safe_name, raw = container_files.download_file(client, cid, target_path)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except docker.errors.NotFound:
            return jsonify(message="容器或文件不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法下载该文件"), 503
        return Response(
            raw,
            mimetype="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.post("/docker/containers/<cid>/files/upload")
    def container_upload_file(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        upload = request.files.get("file")
        if not upload or not upload.filename:
            return jsonify(message="请选择要上传的文件"), 400
        custom_name = (request.form.get("filename") or "").strip() or upload.filename
        try:
            target_dir = container_files.normalize_container_path(request.form.get("dir", "/"))
            filename = container_files.validate_filename(custom_name)
            container_files.check_upload_allowed(target_dir, filename)
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        raw_bytes = upload.read(container_files.MAX_UPLOAD_BYTES + 1)
        if len(raw_bytes) > container_files.MAX_UPLOAD_BYTES:
            return jsonify(message=f"上传文件不能超过 {container_files.MAX_UPLOAD_BYTES // (1024 * 1024)} MiB"), 400
        try:
            with operations, closing(docker.from_env(timeout=30)) as client:
                result = container_files.upload_file(client, cid, target_dir, filename, raw_bytes)
            try:
                automation_ops.record_audit(
                    data, session.get("username", "admin"), "container_file", "upload", cid[:12], "ok",
                    f"path={result['path']}; size={result['size']}",
                )
            except Exception:
                pass
        except PermissionError as exc:
            return jsonify(message=str(exc)), 403
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except RuntimeError as exc:
            return jsonify(message=str(exc)), 409
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=container_ops.explain_docker_error(exc, "上传文件")), 409
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/logs/query")
    def query_center_logs():
        raw_ids = [x.strip() for x in request.args.get("containers", "").split(",") if x.strip()][:8]
        q = request.args.get("q", "").strip().lower()
        level = request.args.get("level", "").strip().lower()
        try:
            tail = max(20, min(300, int(request.args.get("tail", "100"))))
        except ValueError:
            return jsonify(message="行数参数无效"), 400
        level_re = re.compile(r"\b(error|err|fatal|panic|exception|oom|warn|warning)\b", re.I)
        err_re = re.compile(r"\b(error|err|fatal|panic|exception|oom)\b", re.I)
        warn_re = re.compile(r"\b(warn|warning)\b", re.I)
        entries = []
        try:
            with closing(docker.from_env(timeout=12)) as client:
                targets = [client.containers.get(cid) for cid in raw_ids if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid)] if raw_ids else client.containers.list(all=False)[:5]
                for c in targets:
                    cname = (c.name or c.id[:12]).lstrip("/")
                    raw_log = c.logs(tail=tail, timestamps=True)
                    text = raw_log.decode("utf-8", errors="replace") if isinstance(raw_log, (bytes, bytearray)) else str(raw_log)
                    for line in text.splitlines():
                        if q and q not in line.lower() and q not in cname.lower():
                            continue
                        sev = "error" if err_re.search(line) else "warn" if warn_re.search(line) else "info"
                        if level == "error" and sev != "error":
                            continue
                        if level == "warn" and sev not in ("error", "warn"):
                            continue
                        entries.append({"container": cname, "severity": sev, "line": line})
        except (docker.errors.DockerException, OSError):
            return jsonify(message="读取日志失败"), 503
        entries.sort(key=lambda e: e["line"], reverse=True)
        return jsonify(entries=entries[:500]), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/volumes/create")
    def create_docker_volume():
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        name = str((payload or {}).get("name", "")).strip()
        driver = str((payload or {}).get("driver", "local")).strip() or "local"
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}", name):
            return jsonify(message="数据卷名称格式无效"), 400
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", driver):
            return jsonify(message="驱动名称无效"), 400
        try:
            with operations, closing(docker.from_env(timeout=10)) as client:
                vol = client.volumes.create(name=name, driver=driver)
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=f"创建数据卷失败：{exc}"), 409
        return jsonify(name=vol.name, message=f"数据卷 {vol.name} 已创建"), 200

    @app.get("/docker/volumes/<name>/inspect")
    def inspect_docker_volume(name):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name):
            return jsonify(message="无效的数据卷名称"), 400
        try:
            with closing(docker.from_env(timeout=8)) as client:
                vol = client.volumes.get(name)
                attrs = vol.attrs or {}
                refs = []
                for c in client.api.containers(all=True):
                    for m in c.get("Mounts") or []:
                        if m.get("Type") == "volume" and m.get("Name") == name:
                            refs.append({
                                "container": (c.get("Names") or [c["Id"][:12]])[0].lstrip("/"),
                                "state": c.get("State") or "unknown",
                                "destination": m.get("Destination") or "—",
                                "rw": bool(m.get("RW", True)),
                            })
        except docker.errors.NotFound:
            return jsonify(message="数据卷不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="无法读取数据卷详情"), 503
        return jsonify(
            name=attrs.get("Name") or name,
            driver=attrs.get("Driver") or "local",
            mountpoint=attrs.get("Mountpoint") or "—",
            created=attrs.get("CreatedAt") or "—",
            refs=refs,
        ), 200, {"Cache-Control": "no-store"}

    def _referenced_volume_names(client):
        used = set()
        for c in client.api.containers(all=True):
            for m in c.get("Mounts") or []:
                if m.get("Type") == "volume" and m.get("Name"):
                    used.add(m["Name"])
        return used

    def _is_anonymous_volume(name):
        return bool(re.fullmatch(r"[0-9a-f]{64}", str(name or "")))

    @app.post("/docker/volumes/delete")
    def delete_docker_volumes():
        names = [n.strip() for n in request.form.getlist("name") if n and n.strip()]
        if not names:
            raw = str(request.form.get("names") or "").strip()
            if raw:
                names = [n.strip() for n in raw.split(",") if n.strip()]
        if not names:
            return jsonify(ok=False, message="请选择要删除的数据卷"), 400
        seen = set()
        clean_names = []
        for n in names:
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", n):
                return jsonify(ok=False, message=f"无效的数据卷名称：{n}"), 400
            if n not in seen:
                seen.add(n)
                clean_names.append(n)
        dry_run = request.form.get("dry_run") in ("1", "true", "yes")
        deleted, skipped, failed = [], [], []
        try:
            with operations, closing(docker.from_env(timeout=20)) as client:
                used = _referenced_volume_names(client)
                deletable = []
                for vname in clean_names:
                    if vname in used:
                        skipped.append({"name": vname, "reason": "容器引用中（含已停止容器），受保护不可删除"})
                    else:
                        deletable.append(vname)
                if dry_run:
                    return jsonify(
                        ok=True,
                        dry_run=True,
                        deletable=deletable,
                        skipped=skipped,
                        message=f"预计删除 {len(deletable)} 个未使用数据卷，跳过 {len(skipped)} 个受保护卷",
                    ), 200
                for vname in deletable:
                    try:
                        client.volumes.get(vname).remove(force=False)
                        deleted.append(vname)
                    except docker.errors.NotFound:
                        skipped.append({"name": vname, "reason": "数据卷已不存在"})
                    except docker.errors.APIError as exc:
                        failed.append({"name": vname, "reason": str(exc)})
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(ok=False, message=f"删除数据卷失败：{exc}"), 503
        msg = f"已删除 {len(deleted)} 个数据卷"
        if skipped:
            msg += f"，跳过 {len(skipped)} 个"
        if failed:
            msg += f"，失败 {len(failed)} 个"
        return jsonify(ok=len(failed) == 0, deleted=deleted, skipped=skipped, failed=failed, message=msg), 200

    @app.post("/docker/volumes/prune-unused")
    def prune_unused_volumes():
        dry_run = request.form.get("dry_run") in ("1", "true", "yes")
        anonymous_only = request.form.get("anonymous_only") in ("1", "true", "yes")
        deleted, failed = [], []
        try:
            with operations, closing(docker.from_env(timeout=30)) as client:
                used = _referenced_volume_names(client)
                all_unused = []
                for vol in client.volumes.list():
                    vname = getattr(vol, "name", "") or (vol.attrs or {}).get("Name", "")
                    if not vname or vname in used:
                        continue
                    is_anon = _is_anonymous_volume(vname)
                    all_unused.append({
                        "name": vname,
                        "driver": (vol.attrs or {}).get("Driver") or "local",
                        "anonymous": is_anon,
                    })
                targets = [v for v in all_unused if (not anonymous_only or v["anonymous"])]
                if dry_run:
                    anon_cnt = sum(1 for v in all_unused if v["anonymous"])
                    named_cnt = len(all_unused) - anon_cnt
                    return jsonify(
                        ok=True,
                        dry_run=True,
                        total_unused=len(all_unused),
                        anonymous_count=anon_cnt,
                        named_count=named_cnt,
                        count=len(targets),
                        targets=targets,
                        message=f"发现 {len(all_unused)} 个未引用数据卷（匿名哈希卷 {anon_cnt} 个，具名卷 {named_cnt} 个）",
                    ), 200
                for item in targets:
                    vname = item["name"]
                    try:
                        client.volumes.get(vname).remove(force=False)
                        deleted.append(vname)
                    except docker.errors.NotFound:
                        pass
                    except docker.errors.APIError as exc:
                        failed.append({"name": vname, "reason": str(exc)})
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(ok=False, message=f"清理未使用数据卷失败：{exc}"), 503
        msg = f"已清理 {len(deleted)} 个未使用数据卷"
        if failed:
            msg += f"，失败 {len(failed)} 个"
        return jsonify(ok=len(failed) == 0, deleted=deleted, failed=failed, message=msg), 200

    @app.get("/docker/containers/<cid>/details")
    def container_safe_details(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        try:
            with closing(docker.from_env(timeout=10)) as client:
                container = client.containers.get(cid)
                details = safe_container_details(container.attrs or {})
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法读取容器详细配置"), 503
        return jsonify(details), 200, {"Cache-Control": "no-store"}

    @app.get("/docker/containers/<cid>/logs/export")
    def export_container_logs(cid):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", cid):
            return jsonify(message="无效的容器标识"), 400
        raw_tail = request.args.get("tail", "500")
        try:
            tail = max(50, min(2000, int(raw_tail)))
        except ValueError:
            return jsonify(message="日志行数参数无效"), 400
        max_bytes = 524288
        try:
            with closing(docker.from_env(timeout=15)) as client:
                container = client.containers.get(cid)
                stream = container.logs(tail=tail, stream=True, follow=False, timestamps=True)
                output = bytearray()
                truncated = False
                try:
                    for chunk in stream:
                        if not chunk:
                            continue
                        remaining = (max_bytes + 1) - len(output)
                        if remaining <= 0:
                            truncated = True
                            break
                        output.extend(chunk[:remaining])
                        if len(output) > max_bytes:
                            truncated = True
                            break
                finally:
                    stream.close()
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (container.name or "").lstrip("/")).strip("._") or cid[:12]
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法读取容器日志"), 503
        notice = "\n--- [已截断：单次导出上限 512 KB] ---\n"
        body = bytes(output[:max_bytes]).decode("utf-8", errors="replace")
        encoded = body.encode("utf-8")
        if truncated or len(encoded) > max_bytes:
            budget = max_bytes - len(notice.encode("utf-8"))
            body = encoded[:budget].decode("utf-8", errors="ignore") + notice
        return Response(
            body,
            mimetype="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}-logs.txt"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/docker/containers/meta")
    def get_containers_meta():
        return jsonify(meta=container_meta.load_meta(data)), 200, {"Cache-Control": "no-store"}

    @app.post("/docker/containers/meta")
    def save_container_meta():
        payload = request.get_json(silent=True) if request.is_json else request.form
        payload = payload or {}
        try:
            saved = container_meta.save_meta(
                data,
                payload.get("name", ""),
                alias=payload.get("alias", ""),
                note=payload.get("note", ""),
            )
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        return jsonify(ok=True, message="容器别名与备注已保存", **saved), 200

    @app.get("/docker/containers/list")
    def list_containers():
        client = None
        try:
            client = docker.from_env(timeout=8)
            return jsonify(container_rows(client.api, data, db=db)),200,{"Cache-Control":"no-store"}
        except docker.errors.DockerException:
            return jsonify(message="Docker 引擎暂不可用"),503,{"Cache-Control":"no-store"}
        finally:
            if client:
                client.close()

    sampler=monitor.Monitor(data,lambda:resources(data))
    app.extensions["monitor"]=sampler
    if "gunicorn" in sys.modules:
        sampler.start()

    @app.get("/docker/dashboard/fleet")
    def dashboard_fleet():
        try:
            with closing(docker.from_env(timeout=6)) as client:
                return jsonify(monitor.fleet(client.api.containers(all=True)))
        except (docker.errors.DockerException,OSError):
            return jsonify(message="暂时无法读取容器状态"),503

    @app.get("/docker/resources")
    def host_metrics():
        window=request.args.get("window","live")
        if window not in monitor.WINDOWS:
            abort(400)
        if "gunicorn" not in sys.modules:
            sampler.sample()
        return jsonify(sampler.snapshot(window)),200,{"Cache-Control":"no-store"}

    @app.post("/docker/monitor-thresholds")
    def update_monitor_thresholds():
        payload = request.get_json(silent=True) if request.is_json else request.form
        try:
            saved = monitor.save_thresholds(sampler.data, payload or {})
        except ValueError as exc:
            return jsonify(message=str(exc)), 400
        except OSError:
            return jsonify(message="保存告警阈值失败"), 500
        return jsonify(thresholds=saved, message="告警阈值已保存"), 200

    @app.post("/docker/images/delete")
    def delete_local_image():
        image_id = (request.form.get("image") or "").strip()
        if not image_id or len(image_id) > 128 or any(ch.isspace() for ch in image_id):
            return jsonify(message="无效的镜像标识"), 400
        client = None
        try:
            client = docker.from_env(timeout=15)
            in_use = {c.get("ImageID") for c in client.api.containers(all=True)}
            if image_id in in_use:
                return jsonify(message="该镜像仍被容器引用，请先移除关联容器"), 409
            try:
                archived = storage.archived_refs(db)
                inspected = None
                if hasattr(client.api, "inspect_image"):
                    try:
                        maybe = client.api.inspect_image(image_id)
                        if isinstance(maybe, dict):
                            inspected = maybe
                    except docker.errors.NotFound:
                        if archived:
                            raise
                        inspected = None
                if archived:
                    if inspected is None:
                        inspected = client.api.inspect_image(image_id)
                    if image_id in archived or inspected["Id"] in archived or archived.intersection(inspected.get("RepoTags") or []):
                        return jsonify(message="镜像由已归档回滚点引用，已阻止删除"), 409
                real_id = (inspected or {}).get("Id") or image_id
                if real_id in in_use:
                    return jsonify(message="该镜像仍被容器引用，请先移除关联容器"), 409
                tags = [
                    t for t in ((inspected or {}).get("RepoTags") or [])
                    if isinstance(t, str) and t and t != "<none>:<none>"
                ]
                if len(tags) > 1:
                    removed_any = False
                    for tag in tags:
                        try:
                            client.api.remove_image(tag, force=False)
                            removed_any = True
                        except docker.errors.NotFound:
                            continue
                    # If the image object somehow still exists untagged after removing all RepoTags, remove by ID.
                    if hasattr(client.api, "inspect_image"):
                        try:
                            rem = client.api.inspect_image(real_id)
                            if isinstance(rem, dict):
                                client.api.remove_image(real_id, force=False)
                                removed_any = True
                        except docker.errors.NotFound:
                            pass
                    if not removed_any:
                        raise docker.errors.NotFound("image already removed")
                else:
                    client.api.remove_image(image_id, force=False)
            except docker.errors.NotFound:
                app.logger.warning("删除镜像时 Docker 返回 404 %.19s", image_id)
                try:
                    client.api.inspect_image(image_id)
                except docker.errors.NotFound:
                    return jsonify(ok=True,missing=True,message="镜像已不存在，已刷新列表")
                return jsonify(message="镜像仍存在，请刷新后重试"),409
            app.logger.info("本地镜像已删除 %.19s",image_id)
            return jsonify(ok=True, message="本地镜像已删除")
        except docker.errors.APIError as exc:
            return jsonify(message=getattr(exc, "explanation", None) or "镜像删除失败，可能仍被容器或子镜像引用"), 409
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=f"Docker 引擎异常: {type(exc).__name__}"), 500
        finally:
            if client:
                client.close()

    @app.post("/docker/images/prune-dangling")
    def prune_dangling_images():
        client = None
        try:
            client = docker.from_env(timeout=30)
            archived = storage.archived_refs(db)
            if archived and any(im["Id"] in archived for im in client.api.images(filters={"dangling": True})):
                return jsonify(message="悬空镜像包含归档回滚点，请改用空间清理逐项检查"), 409
            result = client.api.prune_images(filters={"dangling": True}) or {}
            deleted = [item for item in (result.get("ImagesDeleted") or []) if item.get("Deleted")]
            reclaimed = int(result.get("SpaceReclaimed") or 0)
            return jsonify(
                ok=True,
                count=len(deleted),
                reclaimed=reclaimed,
                message=f"已清理 {len(deleted)} 个悬空镜像，释放 {reclaimed / 1048576:.1f} MiB",
            )
        except (docker.errors.DockerException, OSError) as exc:
            return jsonify(message=f"清理悬空镜像失败: {type(exc).__name__}"), 409
        finally:
            if client:
                client.close()

    @app.get("/docker/<page>")
    def docker_view(page):
        if page not in pages:
            abort(404)
        context = dict(page=page,title=pages[page],panel_revision=revision)
        client = None
        try:
            client = docker.from_env(timeout=60 if page=="cleanup" else 8)
            if page=="dashboard":
                api = client.api
                info = api.info()
                cs = api.containers(all=True)
                context.update(thresholds=monitor.load_thresholds(sampler.data),system=info.get("OperatingSystem"),arch=info.get("Architecture"),
                    kernel=info.get("KernelVersion"),driver=info.get("Driver"),fleet=monitor.fleet(cs),
                    host=info.get("Name"),version=info.get("ServerVersion"),cores=info.get("NCPU"),
                    counts=[len(cs),sum(c["State"]=="running" for c in cs),
                    sum(c["State"] in ("exited","dead") for c in cs),len(api.images()),
                    len(api.volumes().get("Volumes") or []),len(api.networks())])
                try:
                    context["events"] = events(client)
                except Exception:
                    context["events"] = None
            else:
                if page=="protection":
                    states = {}
                    for c in client.containers.list(all=True):
                        name = c.labels.get("com.docker.compose.project") or c.name
                        check = ((c.attrs.get("State") or {}).get("Health") or {}).get("Status")
                        states.setdefault(name,[]).append((c.status,check))
                    with db() as conn:
                        context["projects"] = list(project_status.overview(conn,data,states).values())
                elif page=="containers":
                    context["containers"] = container_rows(client.api, data, db=db)
                elif page=="logs":
                    context["containers"] = container_rows(client.api, data, db=db)
                elif page=="cleanup":
                    context["space"] = storage.inspect_space(client.api,db)
                elif page=="volumes":
                    context["volumes"],context["uncertain"] = volume_inventory(client.api,db)
                elif page=="images":
                    context["images"] = images(client.api,db)
                elif page=="networks":
                    inventory = client.api.containers(all=True)
                    context["networks"] = network_inventory.networks(client.api,inventory)
                    context["candidates"] = network_inventory.candidates(inventory)
                elif page=="ports":
                    listeners = None
                    try:
                        listeners = host_ports.listeners()
                    except RuntimeError as error:
                        context["host_error"] = str(error)
                    context["host_count"] = len(listeners) if listeners is not None else None
                    context["ports"], context["incomplete"] = network_inventory.ports(client.api,listeners)
                    if listeners is not None and not context["incomplete"]:
                        with db() as conn:
                            used = {p for p, in conn.execute("SELECT port FROM managed")}
                        used.update(row.get("public") for row in context["ports"])
                        import secrets
                        free = sorted(set(range(20000,32768))-used)
                        context["suggested"] = secrets.SystemRandom().sample(free,min(3,len(free)))
        except (docker.errors.DockerException,OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            app.logger.warning("Docker inventory: %s",type(exc).__name__)
            context["failed"] = True
        finally:
            if client:
                client.close()
        return render_template("docker.html",**context),200,{"Cache-Control":"no-store"}



