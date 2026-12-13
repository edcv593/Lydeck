"""Local Docker inventory. Never pass raw inspect data to the browser."""
import re
import time
import sys
import monitor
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
from flask import render_template, request, abort, jsonify, Response
import docker

pages = dict(dashboard="仪表盘", protection="应用保护", containers="容器", images="镜像",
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
        users.setdefault(c["ImageID"],[]).append(dict(
            name=name, project=project, state=c["State"], status=status,
            reference=entry[0] if result else c["Image"], checked=stamp(entry[1]) if result else "—",
            update=kind in ("same","upgrade","both") or status=="有更新"))
    records = []
    for image in api.images():
        ident = image["Id"]
        links = users.get(ident,[])
        tags = [tag for tag in image.get("RepoTags") or [] if tag!="<none>:<none>"]
        records.append(dict(id=ident, tags=tags, digests=image.get("RepoDigests") or [],
            size=image["Size"], created=stamp(image["Created"]), links=links,
            update=any(link["update"] for link in links)))
    return records


def container_rows(api):
    rows = []
    for c in api.containers(all=True):
        name = (c.get("Names") or [c["Id"][:12]])[0].lstrip("/")
        nets = (c.get("NetworkSettings") or {}).get("Networks") or {}
        rows.append(dict(
            id=c["Id"],name=name,state=c["State"],image=c["Image"],
            project=(c.get("Labels") or {}).get("com.docker.compose.project") or name,
            protected=c["Id"][:12]==socket.gethostname(),created=stamp(c.get("Created")),
            health=(c.get("Health") or {}).get("Status") if isinstance(c.get("Health"),dict) else None,
            networks=list(nets) or [(c.get("HostConfig") or {}).get("NetworkMode","—")],
            ports=[f"{p.get('IP') or '*'}:{p['PublicPort']} → {p['PrivatePort']}/{p['Type']}"
                   for p in c.get("Ports") or [] if p.get("PublicPort")],
            mounts=[m["Destination"]+(" · 只读" if not m.get("RW") else " · 可写")
                    for m in c.get("Mounts") or [] if m.get("Destination")]))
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


def register(app, db, data, revision, operations):
    storage.register(app, db, operations, image_pull.register(app))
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
                        remaining = max_bytes - len(output)
                        if remaining <= 0:
                            truncated = True
                            break
                        output.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            truncated = True
                            break
                finally:
                    stream.close()
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (container.name or "").lstrip("/")).strip("._") or cid[:12]
        except docker.errors.NotFound:
            return jsonify(message="容器不存在"), 404
        except (docker.errors.DockerException, OSError):
            return jsonify(message="暂时无法读取容器日志"), 503
        body = output.decode("utf-8", errors="replace").encode("utf-8")
        if truncated or len(body) > max_bytes:
            notice = "\n--- [已截断：单次导出上限 512 KB] ---\n".encode()
            body = body[:max_bytes-len(notice)].decode("utf-8", errors="ignore").encode() + notice
        return Response(
            body,
            mimetype="text/plain",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}-logs.txt"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/docker/containers/list")
    def list_containers():
        client = docker.from_env(timeout=8)
        try:
            return jsonify(container_rows(client.api)),200,{"Cache-Control":"no-store"}
        finally:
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
                    context["containers"] = container_rows(client.api)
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
