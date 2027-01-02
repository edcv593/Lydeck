from hashlib import sha256
from difflib import unified_diff
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
import hmac
import base64
import json
import logging
import os
import sqlite3
import socket
import shutil
import tempfile
import threading
import yaml
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

import docker
import sys
import update_center as hub
import takeover
import ports as host_ports
import brand
import delivery
import automation_ops, multi_host, system_admin, release_hardening, self_update, nav_discovery, nav_bookmarks, net_accel
import discovery
import adoption_health, runtime_logs, system_health, business_health
import accounts
import console_views
import project_status
import compose_governance
import image_deploy
import dockerhub
from itsdangerous import BadData, URLSafeTimedSerializer
import re
import subprocess
from flask import Flask, g, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from registries import parse_registry_host
from online_store import deployment_review, validate_services, catalog_category, catalog_index, catalog_metadata, configured_spec, configured_stack, fetch_template, fetch_raw_compose, fnos_catalog

APP_VERSION = os.getenv("APP_VERSION", "v2.37.0")
app = Flask(__name__, root_path=str(Path(__file__).resolve().parents[1]))
if "gunicorn" in sys.modules:
    _glog = logging.getLogger("gunicorn.error")
    if _glog.handlers:
        app.logger.handlers = _glog.handlers
        app.logger.setLevel(_glog.level)
        root_logger = logging.getLogger()
        if not root_logger.handlers:
            for _h in _glog.handlers:
                root_logger.addHandler(_h)
            root_logger.setLevel(_glog.level)


def _apply_proxy_fix(flask_app):
    try:
        hops = max(0, min(8, int(os.getenv("DM_TRUST_PROXY", "0") or "0")))
    except ValueError:
        hops = 0
    if hops > 0:
        flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)


_apply_proxy_fix(app)
def _compute_panel_revision():
    static_dir = Path(app.static_folder)
    digest = sha256()
    for p in sorted(static_dir.iterdir()):
        if p.is_file() and p.suffix in (".css", ".js", ".svg"):
            digest.update(p.name.encode("utf-8"))
            digest.update(p.read_bytes())
    return digest.hexdigest()[:12]


panel_revision = _compute_panel_revision()


@app.context_processor
def inject_brand():
    return {"app_name": brand.APP_NAME, "app_slug": brand.APP_SLUG, "app_version": APP_VERSION}
BACKUP_BUNDLE_LIMIT = int(os.getenv("BACKUP_UPLOAD_LIMIT_BYTES", str(1024**3)))
app.config["MAX_CONTENT_LENGTH"] = BACKUP_BUNDLE_LIMIT + 1048576
app.add_template_filter(catalog_category, "catalog_type")
app.add_template_filter(lambda stamp: time.strftime("%m-%d %H:%M", time.gmtime(stamp + 28800)), "check_time")
data = Path(os.getenv("DATA_DIR", "/data"))
data.mkdir(exist_ok=True)
net_accel.configure_data_dir(data)
registry_config = data / "registry-auth"
if registry_config.is_dir():
    os.environ.setdefault("DOCKER_CONFIG", str(registry_config))
app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
password = os.environ["ADMIN_PASSWORD"]
if not password:
    raise RuntimeError("ADMIN_PASSWORD is required")
catalog = Path(os.getenv("CATALOG_DIR", "/app/catalog"))
fn_sources = Path(os.getenv("FN_SOURCES_DIR", "/app/fn-sources"))


class Connection(sqlite3.Connection):
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def db():
    conn = brand.connect_db(data / "center.sqlite", factory=Connection)
    conn.execute("CREATE TABLE IF NOT EXISTS links (name TEXT PRIMARY KEY, lan TEXT, wan TEXT)")
    return conn


@app.template_global()
def instance_catalog():
    """Reuse local Compose store metadata without fetching external catalogs."""
    icons = {}
    try:
        with db() as conn:
            rows = conn.execute("""
                SELECT p.project,m.meta FROM managed p LEFT JOIN store_metadata m
                ON p.project = 'center-' || m.source || '-' || replace(lower(m.name),'_', '-')
            """).fetchall()
        for project, raw in rows:
            meta = json.loads(raw or "{}")
            icons[project] = [meta.get("title") or meta.get("name"), meta.get("icon")]
    except (sqlite3.Error, ValueError, AttributeError):
        app.logger.debug("Container catalog not yet available")
    return icons


@app.errorhandler(HTTPException)
def action_http_error(error):
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return error
    messages = {
        400: "请检查填写的内容后重试。",
        403: "会话已失效，请刷新页面后重试。",
        404: "没有找到对应的项目或备份。",
        409: "当前状态不允许此操作，请检查项目是否已安装或锁定。",
        413: "所选备份包超过上传大小限制。",
    }
    default = type(error).description
    message = error.description if error.code in (400,409) and error.description != default else messages.get(error.code)
    return jsonify(message=message or "服务未能完成操作，请稍后重试。"), error.code


accounts.register(app,data,password,panel_revision)


def safe_link(value):
    if not value:
        return ""
    url = urlsplit(value)
    if url.scheme not in {"http", "https"} or not url.hostname or url.username or "\\" in value:
        abort(400)
    return value


def is_loopback(hostname):
    if hostname == "localhost":
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


@app.post("/favorites")
def save_favorite():
    project = request.form.get("project","")
    group = request.form.get("category","").strip() or "常用"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}", project) or len(group)>24 or not group.isprintable():
        return {"message":"请检查项目名称和分组名称，分组最多 24 个字符。"},400
    with status_db() as conn:
        if request.form.get("action")=="remove":
            conn.execute("DELETE FROM favorites WHERE project=?", (project,))
            flash("已取消收藏","success")
        else:
            conn.execute("INSERT OR REPLACE INTO favorites VALUES(?,?)",(project,group))
            flash("已收藏到「"+group+"」","success")
    return redirect(url_for("home"))


_WEB_CONTAINER_PORTS = {
    80, 443, 3000, 3001, 3002, 4533, 5000, 5006, 5230, 5244, 6806, 7878,
    8000, 8080, 8081, 8082, 8086, 8088, 8090, 8096, 8123, 8181, 8200,
    8443, 8888, 8989, 9000, 9090, 9443, 25774,
}
_TLS_CONTAINER_PORTS = {443, 8443, 9443}
_NON_WEB_PORTS = {22, 25, 53, 143, 587, 993, 3306, 5432, 6379, 10050, 10051, 11211, 27017}


def _published_tcp_ports(ports_map):
    items = []
    seen = set()
    for target, bindings in (ports_map or {}).items():
        if not bindings or not str(target).endswith("/tcp"):
            continue
        try:
            cport = int(str(target).split("/", 1)[0])
        except ValueError:
            continue
        for b in bindings:
            hp = str((b or {}).get("HostPort") or "").strip()
            if not hp.isdigit():
                continue
            hport = int(hp)
            hip = str((b or {}).get("HostIp") or "").strip()
            key = (hport, cport)
            if key not in seen:
                seen.add(key)
                items.append((hip, hport, cport))
    return items


def _guess_container_lan_url(ports_map, link_host, managed_port=""):
    published = _published_tcp_ports(ports_map)
    if not published:
        return ""
    if managed_port and str(managed_port).isdigit():
        mp = int(managed_port)
        for _, hport, cport in published:
            if hport == mp:
                scheme = "https" if cport in _TLS_CONTAINER_PORTS else "http"
                return f"{scheme}://{link_host}:{hport}"
    web_hits = [(hport, cport) for _, hport, cport in published if cport in _WEB_CONTAINER_PORTS]
    if web_hits:
        preferred = (80, 8080, 443, 3000, 3001, 5006, 8096, 25774)
        web_hits.sort(key=lambda pair: (preferred.index(pair[1]) if pair[1] in preferred else 99, pair[0]))
        hport, cport = web_hits[0]
        scheme = "https" if cport in _TLS_CONTAINER_PORTS else "http"
        return f"{scheme}://{link_host}:{hport}"
    non_db = [(hport, cport) for _, hport, cport in published if cport not in _NON_WEB_PORTS]
    if len(non_db) == 1:
        hport, cport = non_db[0]
        scheme = "https" if cport in _TLS_CONTAINER_PORTS else "http"
        return f"{scheme}://{link_host}:{hport}"
    return ""


def _probe_local_http(host_ip, host_port, container_port, timeout=1.2):
    """Probe a local container's published TCP port over loopback to detect live HTTP/HTTPS Web UIs."""
    import ssl
    target_ip = host_ip if host_ip and host_ip not in ("0.0.0.0", "::", "") and is_loopback(host_ip) else "127.0.0.1"
    schemes = ("https", "http") if container_port in _TLS_CONTAINER_PORTS else ("http", "https")
    for scheme in schemes:
        sock = None
        try:
            sock = socket.create_connection((target_ip, int(host_port)), timeout=timeout)
            sock.settimeout(timeout)
            if scheme == "https":
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                sock = ctx.wrap_socket(sock, server_hostname="localhost")
            sock.sendall(f"HEAD / HTTP/1.1\r\nHost: localhost:{host_port}\r\nConnection: close\r\n\r\n".encode("ascii"))
            raw = sock.recv(512)
            head = raw.decode("latin-1", "replace")
            if head.startswith("HTTP/"):
                parts = head.split(" ", 2)
                code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 200
                if scheme == "http" and code == 400 and ("HTTPS" in head or "SSL" in head or "TLS" in head):
                    continue
                return scheme, code
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return None, 0


@app.post("/nav/sniff-lan")
def nav_sniff_lan():
    target_container = (request.form.get("container") or "").strip()
    target_project = (request.form.get("project") or "").strip()
    overwrite = request.form.get("overwrite") == "1" or bool(target_container)
    raw_host = (request.form.get("lan_host") or "").strip().strip("[]").lower().rstrip(".")
    if raw_host and re.fullmatch(r"[a-z0-9._:-]{1,128}", raw_host):
        lan_host = raw_host
    else:
        lan_host = (os.environ.get("LAN_HOST") or urlsplit(request.host_url).hostname or "localhost").strip().strip("[]").lower().rstrip(".")
    link_host = f"[{lan_host}]" if ":" in lan_host else lan_host

    with status_db() as conn:
        existing_links = {n: (l, w) for n, l, w in conn.execute("SELECT name, lan, wan FROM links")}
        managed_ports = dict(conn.execute("SELECT project, port FROM managed"))

    updated = []
    skipped = 0
    client = docker.from_env(timeout=15)
    try:
        all_containers = client.containers.list(all=True)
        try:
            proxy_routes = nav_discovery.collect_proxy_routes(all_containers, force=True, data_dir=data)
        except Exception:
            proxy_routes = []
        candidates = []
        for c in all_containers:
            if c.status != "running":
                continue
            proj = c.labels.get("com.docker.compose.project") or c.name
            if target_container and c.name != target_container:
                continue
            if target_project and proj != target_project:
                continue
            if (not target_container) and (brand.is_panel_project(proj) or c.short_id == socket.gethostname()):
                continue
            cur_lan, cur_wan = existing_links.get(c.name, ("", ""))
            if cur_lan and cur_wan and not overwrite:
                skipped += 1
                continue
            ports_map = (c.attrs.get("NetworkSettings") or {}).get("Ports") or {}
            pub = [(hip, hp, cp) for hip, hp, cp in _published_tcp_ports(ports_map) if cp not in _NON_WEB_PORTS]
            guessed_wan = nav_discovery.guess_container_wan_url(c, proxy_routes=proxy_routes, published_ports=_published_tcp_ports(ports_map))
            guessed_host_lan = nav_discovery.guess_host_network_lan_url(c, link_host)
            if not pub and not guessed_wan and not guessed_host_lan:
                skipped += 1
                continue
            candidates.append((c.name, proj, ports_map, pub, cur_lan, cur_wan, guessed_wan, guessed_host_lan))

        def sniff_one(item):
            cname, proj, ports_map, pub, cur_lan, cur_wan, guessed_wan, guessed_host_lan = item
            lan_url = cur_lan
            hp, scheme, code = 0, "", 0
            if overwrite or not cur_lan:
                best = None
                for hip, hport, cp in pub[:4]:
                    sc, cd = _probe_local_http(hip, hport, cp)
                    if sc:
                        score = (0 if 200 <= cd < 400 else 1 if cd in (401, 403) else 2, 0 if cp in _WEB_CONTAINER_PORTS else 1, hport)
                        if best is None or score < best[0]:
                            best = (score, sc, hport, cd)
                if best:
                    _, scheme, hp, code = best
                    lan_url = f"{scheme}://{link_host}:{hp}"
                else:
                    guessed = _guess_container_lan_url(ports_map, link_host, str(managed_ports.get(proj, ""))) or guessed_host_lan
                    if guessed:
                        parsed = urlsplit(guessed)
                        lan_url, hp, scheme = guessed, parsed.port or 0, parsed.scheme
            wan_url = (guessed_wan or cur_wan) if overwrite else (cur_wan or guessed_wan)
            if (lan_url and (overwrite or lan_url != cur_lan)) or (wan_url and (overwrite or wan_url != cur_wan)):
                return cname, proj, lan_url, wan_url, hp, scheme, code
            return None

        results = []
        if candidates:
            with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
                for res in pool.map(sniff_one, candidates):
                    if res:
                        results.append(res)
                    else:
                        skipped += 1
    finally:
        client.close()

    if results:
        with status_db() as conn:
            for cname, proj, lan_url, wan_url, hp, scheme, code in results:
                conn.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)", (cname, lan_url, wan_url))
                updated.append({"name": cname, "project": proj, "lan": lan_url, "wan": wan_url, "port": hp, "scheme": scheme, "status": code})

    if updated:
        msg = f"已自动识别并更新 {len(updated)} 个应用入口" + (f"（跳过 {skipped} 项）" if skipped else "") + "。"
    else:
        msg = "未发现新的可用内外网入口（可在「管理」中手动填写）。"
    wan_hint = ""
    if target_container and updated and not updated[0].get("wan"):
        if not proxy_routes:
            wan_hint = "未检测到宿主机/容器反代规则（若 Caddy/Nginx 在宿主机运行，请开启 Caddy 2019 接口或只读挂载 /etc/caddy、/etc/nginx 到容器，点导航页 ⚙ 可查看诊断）"
        else:
            wan_hint = f"已扫描 {len(proxy_routes)} 条反代路由，但未匹配到此容器端口或名称，可手动填写外网地址"
    return jsonify(ok=True, updated=updated, skipped=skipped, proxy_route_count=len(proxy_routes), wan_hint=wan_hint, message=msg)


@app.route("/nav/discovery", methods=["GET", "POST"])
def nav_discovery_config():
    if request.method == "POST":
        if not system_admin.role_allows(session.get("role", "admin"), "admin"):
            return jsonify(ok=False, message="仅系统管理员可修改反代嗅探配置"), 403
        raw_paths = request.form.get("proxy_paths", "")
        try:
            saved = nav_discovery.save_discovery_settings(data, raw_paths)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
    else:
        saved = nav_discovery.load_discovery_settings(data)

    routes = []
    client = None
    try:
        client = docker.from_env(timeout=10)
        routes = nav_discovery.collect_proxy_routes(
            client.containers.list(all=True),
            force=(request.method == "POST" or request.args.get("refresh") == "1"),
            data_dir=data,
        )
    except Exception:
        pass
    finally:
        if client is not None:
            client.close()
    summary = nav_discovery.last_discovery_summary()
    return jsonify(
        ok=True,
        proxy_paths=saved["proxy_paths"],
        route_count=len(routes),
        sources=summary["sources"],
        routes=summary["routes"][:20],
        message=f"已保存并重新扫描：识别到 {len(routes)} 条外网反代路由" if request.method == "POST" else "",
    )


@app.route("/nav/bookmarks", methods=["GET", "POST"])
def nav_bookmarks_collection():
    with db() as conn:
        if request.method == "GET":
            items = nav_bookmarks.list_bookmarks(conn)
            return jsonify(
                ok=True,
                bookmarks=items,
                groups=nav_bookmarks.list_groups(items),
                default_groups=nav_bookmarks.DEFAULT_GROUPS,
                presets=nav_bookmarks.QUICK_PRESETS,
            )
        payload = request.get_json(silent=True) if request.is_json else request.form.to_dict()
        try:
            bm = nav_bookmarks.upsert_bookmark(conn, payload or {})
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        items = nav_bookmarks.list_bookmarks(conn)
        return jsonify(
            ok=True,
            bookmark=bm,
            bookmarks=items,
            groups=nav_bookmarks.list_groups(items),
            message="已保存网址书签",
        )


@app.post("/nav/bookmarks/<int:bid>/delete")
def nav_bookmark_delete(bid):
    with db() as conn:
        try:
            nav_bookmarks.delete_bookmark(conn, bid)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 404
        items = nav_bookmarks.list_bookmarks(conn)
        return jsonify(ok=True, bookmarks=items, groups=nav_bookmarks.list_groups(items), message="已删除书签")


@app.post("/nav/bookmarks/<int:bid>/favorite")
def nav_bookmark_favorite(bid):
    with db() as conn:
        try:
            fav = nav_bookmarks.toggle_favorite(conn, bid)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 404
        return jsonify(ok=True, favorite=fav, message="已加入收藏" if fav else "已取消收藏")


@app.post("/nav/bookmarks/reorder")
def nav_bookmarks_reorder():
    payload = request.get_json(silent=True) if request.is_json else {}
    ids = payload.get("ids") if isinstance(payload, dict) else []
    if not ids and request.form.get("ids"):
        ids = [x.strip() for x in request.form.get("ids", "").split(",") if x.strip()]
    with db() as conn:
        count = nav_bookmarks.reorder_bookmarks(conn, ids)
    return jsonify(ok=True, count=count)


@app.post("/nav/bookmarks/import")
def nav_bookmarks_import():
    raw = ""
    if request.is_json:
        body = request.get_json(silent=True)
        items = body.get("bookmarks") if isinstance(body, dict) else body
    else:
        raw = (request.form.get("payload") or "").strip()
        try:
            parsed = json.loads(raw)
            items = parsed.get("bookmarks") if isinstance(parsed, dict) else parsed
        except ValueError:
            return jsonify(ok=False, message="JSON 格式无效，请检查导入内容"), 400
    with db() as conn:
        try:
            added, skipped = nav_bookmarks.import_bookmarks(conn, items)
        except ValueError as exc:
            return jsonify(ok=False, message=str(exc)), 400
        all_items = nav_bookmarks.list_bookmarks(conn)
    return jsonify(
        ok=True,
        added=added,
        skipped=skipped,
        bookmarks=all_items,
        groups=nav_bookmarks.list_groups(all_items),
        message=f"导入完成：新增 {added} 条书签" + (f"，跳过重复/无效 {skipped} 条" if skipped else ""),
    )


@app.get("/")
def home():
    lan_host = (os.environ.get("LAN_HOST") or urlsplit(request.host_url).hostname or "localhost").strip().strip("[]").lower().rstrip(".")
    access_host = (urlsplit(request.host_url).hostname or "").lower().rstrip(".")
    local = access_host == lan_host or (is_loopback(access_host) and is_loopback(lan_host))
    link_host = f"[{lan_host}]" if ":" in lan_host else lan_host
    with status_db() as conn:
        favorites = dict(conn.execute("SELECT project,category FROM favorites"))
        managed_rows = conn.execute("SELECT project,port,spec FROM managed").fetchall()
        managed_ports = {proj: port for proj, port, _ in managed_rows}
        managed_service_images = {}
        for proj, _, spec in managed_rows:
            try:
                svcs = (yaml.safe_load(spec) or {}).get("services") or {}
                for svc_name, svc_cfg in svcs.items():
                    if isinstance(svc_cfg, dict) and svc_cfg.get("image"):
                        managed_service_images[(proj, svc_name)] = str(svc_cfg["image"])
            except Exception:
                pass
        links = {n: (l, w) for n, l, w in conn.execute("SELECT * FROM links")}
    client = None
    rows = []
    installed_groups = {}
    projects = {}
    inventory = {}
    active_ids = {}
    active_meta = {}
    states = {}
    try:
        client = docker.from_env()
        all_containers = client.containers.list(all=True)
        try:
            proxy_routes = nav_discovery.collect_proxy_routes(all_containers, data_dir=data)
        except Exception:
            proxy_routes = []
        req_parts = urlsplit(request.host_url)
        req_origin = f"{req_parts.scheme}://{req_parts.netloc}" if (not local and req_parts.scheme in ("http", "https") and req_parts.netloc) else ""
        my_hostname = socket.gethostname()
        for c in all_containers:
            if c.name.startswith("lydeck-self-updater-") or "-pre-upgrade-" in c.name:
                continue
            active_ids[c.name]=c.id
            project = c.labels.get("com.docker.compose.project", "")
            service = c.labels.get("com.docker.compose.service") or c.name
            active_meta[c.id] = (project or c.name, service, c.name)
            ports = c.attrs["NetworkSettings"].get("Ports") or {}
            published = _published_tcp_ports(ports)
            managed_port = str(managed_ports.get(project, ""))
            saved_lan, saved_wan = links.get(c.name, ("", ""))
            lan = saved_lan or _guess_container_lan_url(ports, link_host, managed_port) or nav_discovery.guess_host_network_lan_url(c, link_host)
            wan = saved_wan or nav_discovery.guess_container_wan_url(c, proxy_routes=proxy_routes, published_ports=published)
            if not wan and req_origin and (brand.is_panel_project(project) or c.short_id == my_hostname):
                wan = req_origin
            entry = (lan or wan) if local else wan
            rows.append((c.name, c.status, lan, wan, entry))
            raw_image = c.attrs.get("Config", {}).get("Image", "")
            if raw_image.startswith(("docker-manger-rollback/", "lydeck-rollback/")):
                image = managed_service_images.get((project, service)) or raw_image
            else:
                image = raw_image
            has_managed_port = bool(managed_port and any(str(hp) == managed_port for _, hp, _ in published))
            installed_groups.setdefault((project, project or c.name), []).append({
                "name": c.name, "service": service, "state": c.status,
                "url": entry, "image": image, "lan": lan, "wan": wan,
                "custom_lan": saved_lan,
                "priority": (local and not lan, not has_managed_port,
                             service.lower() not in {"web", "frontend", "ui"}),
            })
            bindings = [
                (binding.get("HostIp", ""), binding["HostPort"], target)
                for target, published in ports.items()
                for binding in (published or [])
                if binding.get("HostPort")
            ]
            states.setdefault(project or c.name,[]).append((c.status,((c.attrs.get('State') or {}).get('Health') or {}).get('Status')))
            inventory.setdefault(project or c.name, []).append(
                (c.name, c.status, image, sorted(bindings))
            )
            if project.startswith("center-"):
                key = project.removeprefix("center-")
                projects.setdefault(key, "")

    except (docker.errors.DockerException,OSError):
        if request.headers.get("X-Requested-With")=="XMLHttpRequest":
            return jsonify(message="Docker 连接中断，请刷新核对操作结果，避免重复提交。"),503
        return render_template("offline.html",panel_revision=panel_revision),503,{"Cache-Control":"no-store"}
    finally:
        if client is not None:
            client.close()
    apps = [(key, {**meta, "services": preview(spec) if not (meta.get("target") or meta.get("stack")) else [], "source": source})
            for key, (meta, spec, source) in store_entries().items()]
    with status_db() as conn:
        protection = project_status.overview(conn,data,states)
        checks = {r[0]: r[1:] for r in conn.execute("SELECT name,state,detail FROM checks")}
        versions=discovery.cache(conn)
        for name,cid in active_ids.items():
            if cid in versions:
                ref,stamp,v,_=versions[cid]
                if stamp and v.get("kind"):
                    cand_tags = v.get("tags") or []
                    status={"same":"同标签更新","upgrade":"跨版本升级","both":"同标签更新 / 跨版本升级"}.get(v["kind"],v["state"])
                    detail = f"候选 {cand_tags[0]}" if cand_tags else (v.get("failure") or v.get("tag_failure") or "")
                    checks[name]=(status, detail)
        policies = dict(conn.execute("SELECT name,mode FROM policies"))
        listings = [(source, name, json.loads(paths), json.loads(meta or "{}"))
                    for source,name,paths,meta in conn.execute("""
                        SELECT i.source,i.name,i.paths,m.meta FROM store_index i
                        LEFT JOIN store_metadata m ON i.source=m.source AND i.name=m.name
                        ORDER BY lower(i.name),i.source
                    """)]
        blocked = {(source, path): reason for source, path, reason in conn.execute(
            "SELECT source,path,reason FROM store_compatibility WHERE checked_at > ?",
            (int(time.time()) - 86400,))}
        modes = {(s,p): mode for s,p,mode in conn.execute("SELECT source,path,mode FROM store_modes")}
        ranked = store_routes.snapshot(sys.modules[__name__],conn)
        preferred = {(x["source"],x["identity"]):x["path"] for x in ranked if x["status"] in ("advanced","native")}
        grades = {(x["source"],x["identity"]):x["grade"] for x in ranked}
        for key,meta in apps:
            source=key.partition("-")[0]
            meta["grade"]=grades.get(({"fn":"fnos","casa":"casaos"}.get(source,source),store_key_parts(key)[0]),"")
            meta["direct"]=meta["grade"]=="可直接部署"
        compatible_listings = []
        for source, name, paths, meta in listings:
            available = [path for path in paths if (source, path) not in blocked]
            reason = ""
            if not available:
                reason = blocked[(source, paths[0])] if paths else "目录缺少模板路径，请重新同步来源。"
            route = preferred.get((source,store_identity(name)))
            if route not in paths or (source,route) not in blocked:
                route = store_routes.best_path(source, paths, modes, blocked)
            mode = modes[(source,route)] if route else "blocked"
            if route:
                reason = blocked[(source,route)]
            compatible_listings.append((source, name, available, {**meta, "blocked_reason": reason,
                "install_mode":mode, "retry_path":route or (paths[0] if reason and paths else "")}))
        image_checks = {}
        for project, service, reference, state, detail, checked_at in conn.execute(
            "SELECT project,service,reference,state,detail,checked_at FROM project_image_checks"
        ):
            image_checks.setdefault(project, {})[service] = (reference, state, detail, checked_at)
        # Merge discovery cache so Compose update modals stay in sync with Update Center
        for cid, (ref, stamp, v, _) in versions.items():
            if not stamp or cid not in active_meta:
                continue
            proj, svc, _ = active_meta[cid]
            existing = image_checks.get(proj, {}).get(svc)
            if existing and existing[3] >= stamp:
                continue
            kind = v.get("kind") or ""
            cand_tags = v.get("tags") or []
            if kind in ("same", "upgrade", "both"):
                st_label = "有更新"
                det_parts = [{"same": "同标签更新", "upgrade": "跨版本升级", "both": "同标签更新 / 跨版本升级"}[kind]]
                if cand_tags:
                    det_parts.append(f"推荐 {cand_tags[0]}")
                det = " · ".join(det_parts)
            elif v.get("failure") or v.get("tag_failure"):
                st_label = "检查失败"
                det = v.get("failure") or v.get("tag_failure") or ""
            else:
                st_label = v.get("state") or "已是当前版本"
                det = ""
            image_checks.setdefault(proj, {})[svc] = (ref, st_label, det, int(stamp))
        stack_controls = {}
        backup_controls = {}
        backup_settings = {row[0]: row[1:] for row in conn.execute(
            "SELECT project,db_container,db_name,auto,state FROM backup_settings")}
        backup_plans = {project:(hours,keep,alert,time.strftime("%Y-%m-%d %H:%M:%S UTC",time.gmtime(due)) if due else "")
                        for project,hours,keep,alert,due in conn.execute(
                            "SELECT project,hours,keep_count,alert,next_run FROM backup_plans")}
        backup_history = {}
        for project,key,created,kind in conn.execute(
            "SELECT project,key,created,kind FROM backups ORDER BY created DESC"):
            records = backup_history.setdefault(project, [])
            records.append((key, time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(created)), kind))
        settings = {row[0]: row[1:] for row in conn.execute(
            "SELECT project,mode,state,rollback_spec IS NOT NULL,notification FROM stack_updates")}
        for project, spec in conn.execute("SELECT project,spec FROM managed"):
            projects.setdefault(project.removeprefix("center-"), "")
            services = yaml.safe_load(spec)["services"]
            backup_controls[project] = (backup_settings.get(project, ("", "", False, "")), backup_history.get(project, []))
            if len(services) > 1:
                stack_controls[project] = (settings.get(project, ("manual", "未检查", False, "")), services)
    official = {source + "-" + name.lower().replace("_", "-"): meta for source,name,_,meta in listings}
    for key, app_info in apps:
        meta = official.get(key, {})
        categories = meta.get("categories") or app_info.get("categories") or [app_info["category"]]
        app_info.update(title=meta.get("title") or app_info.get("title") or app_info["name"], categories=categories,
                        **{k:meta.get(k) or app_info.get(k) for k in ("homepage","repo_url","screenshots","version")},
                        icon=meta.get("icon"), description=meta.get("description") or app_info["description"])
    for (project, _), services in installed_groups.items():
        services.sort(key=lambda item: (
            not (item["state"] == "running" and item["url"]),
            item["priority"], item["service"], item["name"]))
        if project.startswith("center-"):
            projects[project.removeprefix("center-")] = services[0]["url"] if services[0]["state"] == "running" else ""
    catalog_apps = {**official, **dict(apps)}
    apps, listings, categories = browse_catalog(apps, compatible_listings, projects, request.args.get("configure"))
    installed_by_id = {store_key_parts(k)[0]: (k, url) for k, url in projects.items()}
    for source, name, _paths, meta in listings:
        slug_key = name.lower().replace("_", "-")
        src_key = source + "-" + slug_key
        match = None
        if name in projects:
            match = (name, projects[name])
        elif slug_key in projects:
            match = (slug_key, projects[slug_key])
        elif src_key in projects:
            match = (src_key, projects[src_key])
        else:
            match = installed_by_id.get(store_identity(name))
        if match:
            meta["installed_key"] = match[0]
            meta["installed_url"] = match[1]
    for meta in [v for _,v in apps]+[v for _,_,_,v in listings]:
        meta["categories"] = [store_compose.normalize_category(c) for c in meta.get("categories",[])]
    categories = list(dict.fromkeys(store_compose.normalize_category(c) for c in categories))

    container_ids = {name: index for index, (name, *_) in enumerate(sorted(rows), start=1)}
    installed = []
    for (project, key), services in sorted(installed_groups.items()):
        app_key = key.removeprefix("center-")
        meta = catalog_apps.get(app_key, {})
        default_title = brand.APP_NAME if brand.is_panel_project(project) else app_key.removeprefix("1panel-").replace("-", " ").title()
        running = [s for s in services if s["state"] == "running"]
        routes = {key_type: next((s[key_type] for s in running if s[key_type]), "")
                  for key_type in ("custom_lan", "lan", "wan")}
        installed.append({
            "routes": routes,
            "lan": routes["lan"],
            "wan": routes["wan"],
            "favorite": favorites.get(key,""), "key": key, "title": meta.get("title") or meta.get("name") or default_title,
            "icon": meta.get("icon"), "services": services,
            "running": sum(item["state"] == "running" for item in services),
            "updates": sum(checks.get(item["name"], ("",))[0] in ("有更新","同标签更新","跨版本升级","同标签更新 / 跨版本升级") for item in services),
            "url": next((item["url"] for item in services if item["state"] == "running" and item["url"]), ""),
        })
    with db() as conn:
        bookmarks = nav_bookmarks.list_bookmarks(conn)
    bookmark_groups = nav_bookmarks.list_groups(bookmarks)
    groups = sorted({item["favorite"] for item in installed if item["favorite"]})
    return render_template("index.html", relay_enabled=bool(net_accel.relay_config()), custom_store=store_compose.load_custom_store(data), favorite_groups=groups, bookmarks=bookmarks, bookmark_groups=bookmark_groups, bookmark_default_groups=nav_bookmarks.DEFAULT_GROUPS, bookmark_presets=nav_bookmarks.QUICK_PRESETS, installed=installed, app_by_project={item["key"]: item for item in installed}, container_ids=container_ids, panel_revision=panel_revision, bind_ip=os.getenv("APP_BIND_IP") or "127.0.0.1", projects=projects, inventory=inventory, protection=protection, states=states, health_label=project_status.health, stack_controls=stack_controls, image_checks=image_checks, backup_controls=backup_controls, backup_plans=backup_plans, rows=sorted(rows), apps=apps, listings=listings, categories=categories, checks=checks, policies=policies)


_compose_progress = {}
_compose_progress_lock = threading.Lock()


def _set_compose_progress(project, stage, percent, detail="", state="running"):
    now_ts = time.time()
    with _compose_progress_lock:
        prev = _compose_progress.get(project) or {}
        started = prev.get("started") if (state == "running" and prev.get("state") == "running" and prev.get("started")) else now_ts
        _compose_progress[project] = {
            "project": project,
            "state": state,
            "stage": str(stage or ""),
            "percent": max(0, min(100, int(percent))),
            "detail": str(detail or ""),
            "started": started,
            "updated": now_ts,
        }


def _get_compose_progress(project):
    with _compose_progress_lock:
        item = dict(_compose_progress.get(project) or {})
    if not item:
        return {"active": False, "state": "idle", "stage": "", "percent": 0, "detail": "", "elapsed": 0}
    elapsed = max(0, int((time.time() if item.get("state") == "running" else item.get("updated", time.time())) - item.get("started", time.time())))
    return {
        "active": item.get("state") == "running",
        "state": item.get("state", "idle"),
        "stage": item.get("stage", ""),
        "percent": int(item.get("percent", 0)),
        "detail": item.get("detail", ""),
        "elapsed": elapsed,
    }


@app.get("/workbench/project/<project>/compose-progress")
def compose_progress(project):
    return jsonify(_get_compose_progress(project)), 200, {"Cache-Control": "no-store"}


def _compose_ajax_reply(ok, message="", redirect_url="", status_code=200):
    return jsonify(ok=bool(ok), message=str(message or ""), redirect_url=str(redirect_url or "")), status_code


@app.route("/workbench/project/<project>", methods=["GET", "POST"])
def project_detail(project):
    with status_db() as conn:
        managed = conn.execute("SELECT port,spec FROM managed WHERE project=?", (project,)).fetchone()
        draft = conn.execute("SELECT spec,revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
        saved_base = conn.execute("SELECT digest FROM draft_bases WHERE project=?", (project,)).fetchone()
        checkpoint = conn.execute("SELECT phase,backup_key FROM compose_releases WHERE project=?", (project,)).fetchone()
        backup = conn.execute("SELECT db_container,db_name,auto,state FROM backup_settings WHERE project=?",
                              (project,)).fetchone() or ("", "", False, "")
        plan = conn.execute("SELECT hours,keep_count,alert,next_run FROM backup_plans WHERE project=?",
                            (project,)).fetchone() or (0, 7, True, 0)
        snapshots = [
            (key, time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(created)), kind)
            for key, created, kind in conn.execute(
                "SELECT key,created,kind FROM backups WHERE project=? ORDER BY created DESC,rowid DESC", (project,))
        ]
        image_settings = conn.execute(
            "SELECT mode,state,rollback_spec IS NOT NULL,notification FROM stack_updates WHERE project=?", (project,)
        ).fetchone() or ("manual", "未检查", False, "")
        results = {service: (reference, state, detail, stamp) for service, reference, state, detail, stamp in conn.execute(
            "SELECT service,reference,state,detail,checked_at FROM project_image_checks WHERE project=?", (project,))}
        image_rollback = conn.execute(
            "SELECT 1 FROM stack_updates WHERE project=? AND rollback_spec IS NOT NULL", (project,)
        ).fetchone() is not None
    tab = "compose" if request.method == "POST" else request.args.get("tab", "containers")
    if tab not in {"containers", "logs", "compose", "updates", "backups", "rollback"}:
        tab = "containers"
    plan = (*plan[:3], time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(plan[3])) if plan[3] else "")
    base_hash = sha256(managed[1].encode()).hexdigest() if managed else ""
    stale = bool(managed and draft and draft[0] != managed[1] and (not saved_base or saved_base[0] != base_hash))
    spec, revision = draft or (managed[1] if managed else "", 0)
    error, status = "", 200

    if request.method == "POST":
        if not managed:
            abort(404)
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        applying_now = request.form.get("apply_now") == "1"
        if applying_now:
            _set_compose_progress(project, "正在校验 Compose 语法与配置…", 15, "检查 YAML 结构与 Compose 规则", state="running")
        spec = request.form.get("compose", "")
        submitted_revision = request.form.get("revision", "")
        if request.form.get("base") != base_hash or (stale and request.form.get("reviewed") != "1"):
            error, status = "部署配置已变化或草稿来源未确认。请复制编辑内容，重新打开项目并核对差异。", 409
        elif submitted_revision != str(revision):
            error, status = "这份草稿已有较新的保存。请复制当前编辑内容，再重新打开项目。", 409
        elif len(spec.encode("utf-8")) > 131072:
            error, status = "Compose 配置超过 128 KiB。", 400
        else:
            try:
                document = yaml.safe_load(spec)
                services = document.get("services") if isinstance(document, dict) else None
                if not isinstance(services, dict) or not services:
                    raise ValueError("Compose 配置需要至少一个服务。")
                if "include" in document or any(isinstance(service, dict) and "extends" in service
                                                for service in services.values()):
                    raise ValueError("编辑器支持独立 Compose 配置，请先合并 include 或 extends 引用。")
                with tempfile.TemporaryDirectory() as directory:
                    file = Path(directory) / "compose.yaml"
                    file.write_text(spec, encoding="utf-8")
                    cli(["compose", "-p", project, "-f", str(file), "config", "--quiet", "--no-env-resolution"],
                        port=managed[0], timeout=15)
            except ValueError as exception:
                error, status = str(exception), 400
            except yaml.YAMLError as exception:
                mark = getattr(exception, "problem_mark", None)
                error = f"YAML 格式有误，请检查第 {mark.line + 1} 行。" if mark else "YAML 格式有误。"
                status = 400
            except (OSError, RuntimeError):
                error, status = "Compose 校验失败，请检查服务字段、变量、网络和数据卷引用。", 400
            else:
                with operations, status_db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    current = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
                    saved = bool(current and current[0] == managed[1])
                    if saved:
                        if revision:
                            result = conn.execute("UPDATE compose_drafts SET spec=?, revision=revision+1 WHERE project=? AND revision=?",
                                                  (spec, project, revision))
                        else:
                            result = conn.execute("INSERT OR IGNORE INTO compose_drafts VALUES(?,?,1)", (project, spec))
                        saved = result.rowcount == 1
                    if saved:
                        conn.execute("INSERT OR REPLACE INTO draft_bases VALUES(?,?)", (project, base_hash))
                        compose_governance.ensure_baseline_history(conn, project, managed[1])
                        compose_governance.record_history(
                            conn, project, spec, "save_draft",
                            note="保存并准备部署" if applying_now else "编辑器保存草稿",
                            actor=session.get("username", "admin"),
                        )
                if saved:
                    if applying_now:
                        with operations, status_db() as conn:
                            prev_rel = conn.execute(
                                "SELECT source,pinned,phase,backup_key FROM compose_releases WHERE project=?", (project,)
                            ).fetchone()
                            if prev_rel and prev_rel[2] != "applied":
                                _set_compose_progress(project, "存在未恢复的旧变更，已取消部署", 100, "", state="error")
                                flash("上次 Compose 变更尚未恢复，草稿已保存。请先在回滚页回滚后再重新部署。", "error")
                                target_url = url_for("project_detail", project=project, tab="rollback")
                                return _compose_ajax_reply(False, "上次 Compose 变更尚未恢复，请先回滚。", target_url, 409) if is_ajax else redirect(target_url)
                            live_row = conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()
                            if not live_row:
                                abort(404)
                            _, live_port, live_spec = live_row
                            d_client = docker.from_env()
                            try:
                                _set_compose_progress(project, "正在生成运行镜像回滚点…", 35, "记录当前镜像与配置快照", state="running")
                                pinned = pin_snapshot(live_spec, service_containers(d_client, project, live_spec))
                                _set_compose_progress(project, "正在备份项目数据卷（大目录自动跳过）…", 55, "如挂载了大容量媒体库会自动限额跳过", state="running")
                                backup_key = make_backup(conn, d_client, live_row, "Compose 应用前")
                            except Exception:
                                _set_compose_progress(project, "回滚点或数据备份失败，部署已取消", 100, "", state="error")
                                app.logger.exception("无法创建 Compose 回滚点或备份：%s", project)
                                flash("草稿已保存，但回滚点或数据备份创建失败，部署已取消。", "error")
                                target_url = url_for("project_detail", project=project, tab="compose")
                                return _compose_ajax_reply(False, "草稿已保存，但回滚点或数据备份创建失败，部署已取消。", target_url, 422) if is_ajax else redirect(target_url)
                            finally:
                                d_client.close()
                            conn.execute("INSERT OR REPLACE INTO compose_releases VALUES(?,?,?,?,?)",
                                         (project, live_spec, pinned, backup_key, "applying"))
                            conn.commit()
                            next_port = _extract_first_port(spec) or live_port
                            try:
                                _set_compose_progress(project, "正在重建并启动容器（docker compose up -d）…", 80, "应用新挂载、环境变量与网络配置", state="running")
                                deploy(project, next_port or None, spec, pull=False, offline=False, remove_orphans=True)
                            except Exception:
                                _set_compose_progress(project, "重新部署失败，已保留回滚点", 100, "可前往回滚页恢复原配置", state="error")
                                app.logger.exception("Compose 部署失败：%s", project)
                                conn.execute("UPDATE compose_releases SET phase='failed' WHERE project=?", (project,))
                                flash("重新部署失败，已保留回滚点。请在回滚页点击「回滚 Compose」。", "error")
                                target_url = url_for("project_detail", project=project, tab="rollback")
                                return _compose_ajax_reply(False, "重新部署失败，已保留回滚点。", target_url, 500) if is_ajax else redirect(target_url)
                            conn.execute("UPDATE managed SET port=?, spec=? WHERE project=?", (next_port or 0, spec, project))
                            conn.execute("INSERT OR REPLACE INTO draft_bases VALUES(?,?)", (project, sha256(spec.encode()).hexdigest()))
                            conn.execute("UPDATE compose_releases SET phase='applied' WHERE project=?", (project,))
                            compose_governance.record_history(
                                conn, project, spec, "apply",
                                note="保存并立即重新部署生效",
                                actor=session.get("username", "admin"),
                            )
                        _set_compose_progress(project, "Compose 配置已保存并重新部署生效", 100, "正在刷新页面…", state="done")
                        flash("Compose 配置已保存并重新部署生效（已保留回滚点）。", "success")
                        target_url = url_for("project_detail", project=project, tab="compose")
                        return _compose_ajax_reply(True, "Compose 配置已保存并重新部署生效。", target_url, 200) if is_ajax else redirect(target_url)
                    flash("Compose 草稿已保存。", "success")
                    target_url = url_for("project_detail", project=project, tab="compose")
                    return _compose_ajax_reply(True, "Compose 草稿已保存。", target_url, 200) if is_ajax else redirect(target_url)
                error, status = "这份草稿已有较新的保存。请复制当前编辑内容，再重新打开项目。", 409
        if error:
            if applying_now:
                _set_compose_progress(project, error, 100, "", state="error")
            if is_ajax:
                return _compose_ajax_reply(False, error, "", status)

    client = docker.from_env()
    try:
        containers = client.containers.list(all=True, filters={"label": "com.docker.compose.project=" + project})
        if not containers and not managed:
            try:
                candidate = client.containers.get(project)
            except docker.errors.NotFound:
                abort(404)
            if candidate.name != project or candidate.labels.get("com.docker.compose.project"):
                abort(404)
            containers = [candidate]
        details = []
        for container in sorted(containers, key=lambda item: item.name):
            ports = container.attrs.get("NetworkSettings", {}).get("Ports") or {}
            details.append({
                "name": container.name, "id": container.id,
                "service": container.labels.get("com.docker.compose.service") or container.name,
                "status": container.status,
                "health": ((container.attrs.get("State") or {}).get("Health") or {}).get("Status"),
                "image": container.attrs.get("Config", {}).get("Image", ""),
                "ports": [
                    f"{binding.get('HostIp', '')}:{binding['HostPort']} → {target}"
                    for target, bindings in ports.items() for binding in bindings or []
                    if binding.get("HostPort")
                ],
            })
    finally:
        client.close()
    managed_svcs = (yaml.safe_load(managed[1]) or {}).get("services") or {} if managed else {}
    with status_db() as conn:
        d_versions = discovery.cache(conn)
        drift_state = compose_governance.get_persisted_drift(conn, project) if managed else None
    for item in details:
        svc = item["service"]
        if item["image"].startswith(("docker-manger-rollback/", "lydeck-rollback/")):
            svc_img = (managed_svcs.get(svc) or {}).get("image") if isinstance(managed_svcs.get(svc), dict) else ""
            if svc_img:
                item["image"] = str(svc_img)
        if item["id"] in d_versions:
            ref, stamp, v, _ = d_versions[item["id"]]
            if stamp:
                existing = results.get(svc)
                if not existing or existing[3] < stamp:
                    kind = v.get("kind") or ""
                    cand_tags = v.get("tags") or []
                    if kind in ("same", "upgrade", "both"):
                        st_label = "有更新"
                        det_parts = [{"same": "同标签更新", "upgrade": "跨版本升级", "both": "同标签更新 / 跨版本升级"}[kind]]
                        if cand_tags:
                            det_parts.append(f"推荐 {cand_tags[0]}")
                        det = " · ".join(det_parts)
                    elif v.get("failure") or v.get("tag_failure"):
                        st_label = "检查失败"
                        det = v.get("failure") or v.get("tag_failure") or ""
                    else:
                        st_label = v.get("state") or "已是当前版本"
                        det = ""
                    results[svc] = (ref, st_label, det, int(stamp))
    changes = ""
    if managed and draft:
        changes = "\n".join(unified_diff(managed[1].splitlines(), draft[0].splitlines(),
                                         fromfile="运行配置", tofile="已保存草稿", lineterm=""))
    point_info = {key:project_status.snapshot_info(data,project,key) for key,_,_ in snapshots}
    is_panel_self = brand.is_panel_project(project) or any(item["id"].startswith(socket.gethostname()) for item in details)
    return render_template("project.html", point_info=point_info, diff=project_status.diff_summary(changes),
                           health=project_status.health([(item["status"],item["health"]) for item in details]), project=project, containers=details, managed=managed,
                           is_panel_self=is_panel_self,
                           changes=bool(changes), checkpoint=checkpoint, base_hash=base_hash, stale=stale,
                           impact=project_status.compose_changes(managed[1],draft[0]) if changes else [],
                           spec=spec, revision=request.form.get("revision", revision) if status == 409 else revision,
                           error=error, locked=status == 409, panel_revision=panel_revision,
                           tab=tab, backup=backup, plan=plan, snapshots=snapshots, image_rollback=image_rollback,
                           image_settings=image_settings, image_results=results,
                           drift_state=drift_state,
                           image_services=yaml.safe_load(managed[1])["services"] if managed else {}), status, {"Cache-Control": "no-store"}


@app.post("/workbench/project/<project>/compose/<action>")
def compose_release(project, action):
    if action not in {"apply", "rollback"}:
        abort(404)
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    with operations, status_db() as conn:
        managed = conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()
        if not managed:
            abort(404)
        _, port, live = managed
        previous = conn.execute(
            "SELECT source,pinned,phase,backup_key FROM compose_releases WHERE project=?", (project,)
        ).fetchone()
        if action == "apply":
            _set_compose_progress(project, "正在核对草稿差异与版本…", 15, "", state="running")
            draft = conn.execute("SELECT spec,revision FROM compose_drafts WHERE project=?", (project,)).fetchone()
            if previous and previous[2] != "applied":
                _set_compose_progress(project, "上次 Compose 变更尚未恢复，请先回滚。", 100, "", state="error")
                if is_ajax:
                    return _compose_ajax_reply(False, "上次 Compose 变更尚未恢复，请先回滚。", "", 409)
                abort(409, "上次 Compose 变更尚未恢复，请先回滚。")
            saved_base = conn.execute("SELECT digest FROM draft_bases WHERE project=?", (project,)).fetchone()
            if not saved_base or saved_base[0] != sha256(live.encode()).hexdigest():
                _set_compose_progress(project, "请根据当前部署配置重新核对并保存草稿。", 100, "", state="error")
                if is_ajax:
                    return _compose_ajax_reply(False, "请根据当前部署配置重新核对并保存草稿。", "", 409)
                abort(409, "请根据当前部署配置重新核对并保存草稿。")
            if not draft or draft[0] == live or str(draft[1]) != request.form.get("revision") or (
                sha256(live.encode()).hexdigest() != request.form.get("base")
            ):
                _set_compose_progress(project, "预览版本已变化，请重新打开项目核对差异。", 100, "", state="error")
                if is_ajax:
                    return _compose_ajax_reply(False, "预览版本已变化，请重新打开项目核对差异。", "", 409)
                abort(409, "预览版本已变化，请重新打开项目核对差异。")
            client = docker.from_env()
            try:
                _set_compose_progress(project, "正在生成运行镜像回滚点…", 35, "记录当前镜像与配置快照", state="running")
                pinned = pin_snapshot(live, service_containers(client, project, live))
                _set_compose_progress(project, "正在备份项目数据卷（大目录自动跳过）…", 55, "如挂载了大容量媒体库会自动限额跳过", state="running")
                backup_key = make_backup(conn, client, managed, "Compose 应用前")
            except Exception:
                _set_compose_progress(project, "回滚点或数据备份创建失败，应用已取消。", 100, "", state="error")
                app.logger.exception("无法创建 Compose 回滚点或备份：%s", project)
                flash("回滚点或数据备份创建失败，应用已取消。", "error")
                target_url = url_for("project_detail", project=project, tab="compose")
                return _compose_ajax_reply(False, "回滚点或数据备份创建失败，应用已取消。", target_url, 422) if is_ajax else redirect(target_url)
            finally:
                client.close()
            conn.execute("INSERT OR REPLACE INTO compose_releases VALUES(?,?,?,?,?)",
                         (project, live, pinned, backup_key, "applying"))
            target, rolled_back = draft[0], False
        else:
            if not previous or request.form.get("checkpoint") != previous[3]:
                abort(409, "回滚点已变化，请重新打开项目。")
            _set_compose_progress(project, "正在回滚 Compose 配置与镜像…", 45, "", state="running")
            conn.execute("UPDATE compose_releases SET phase='rolling_back' WHERE project=?", (project,))
            target, rolled_back = previous[1], True
        conn.commit()
        failed = False
        try:
            _set_compose_progress(
                project,
                "正在离线恢复原容器配置…" if rolled_back else "正在重建并启动容器（docker compose up -d）…",
                80,
                "等待容器重建并恢复运行",
                state="running",
            )
            deploy(project, port, target, pull=False, offline=rolled_back, remove_orphans=True)
        except Exception:
            failed = True
            _set_compose_progress(project, "操作失败，已保留回滚点", 100, "请在回滚页点击「回滚 Compose」", state="error")
            app.logger.exception("Compose 部署失败：%s", project)
            conn.execute("UPDATE compose_releases SET phase='failed' WHERE project=?", (project,))
            flash("操作失败，已保留回滚点。请在项目详情页点击「回滚 Compose」。", "error")
        else:
            if rolled_back:
                rb_port = _extract_first_port(previous[0]) or port
                conn.execute("UPDATE managed SET port=?, spec=? WHERE project=?", (rb_port or 0, previous[0], project))
                conn.execute("DELETE FROM compose_releases WHERE project=?", (project,))
                compose_governance.record_history(
                    conn, project, previous[0], "rollback",
                    note="从回滚点恢复配置与镜像",
                    actor=session.get("username", "admin"),
                )
                _set_compose_progress(project, "Compose 配置和运行镜像已回滚", 100, "正在刷新页面…", state="done")
                flash("Compose 配置和运行镜像已回滚。", "success")
            else:
                next_port = _extract_first_port(target) or port
                conn.execute("UPDATE managed SET port=?, spec=? WHERE project=?", (next_port or 0, target, project))
                conn.execute("UPDATE draft_bases SET digest=? WHERE project=?", (sha256(target.encode()).hexdigest(), project))
                conn.execute("UPDATE compose_releases SET phase='applied' WHERE project=?", (project,))
                compose_governance.record_history(
                    conn, project, target, "apply",
                    note="应用草稿并重新部署生效",
                    actor=session.get("username", "admin"),
                )
                _set_compose_progress(project, "Compose 已应用并重新部署生效", 100, "正在刷新页面…", state="done")
                flash("Compose 已应用并重新部署生效，已保存配置和镜像回滚点。", "success")
        target_url = url_for("project_detail", project=project, tab="rollback" if rolled_back or failed else "compose")
        if is_ajax:
            return _compose_ajax_reply(not failed, _get_compose_progress(project)["stage"], target_url, 500 if failed else 200)
        return redirect(target_url)


def _extract_first_port(spec_text):
    try:
        doc = yaml.safe_load(spec_text) or {}
    except yaml.YAMLError:
        return 0
    for sdef in (doc.get("services") or {}).values():
        if not isinstance(sdef, dict):
            continue
        for p in (sdef.get("ports") or []):
            if isinstance(p, dict) and str(p.get("published", "")).isdigit():
                return int(p["published"])
            if isinstance(p, str):
                parts = p.split("/")[0].split(":")
                if len(parts) >= 2 and parts[-2].strip().isdigit():
                    return int(parts[-2].strip())
    return 0


@app.post("/containers/<action>")
def container_action(action):
    if action not in {"start", "stop", "restart", "remove"}:
        abort(404)
    project = request.form.get("return_project")
    with operations:
        client = docker.from_env()
        try:
            expected = request.form.get("expected_id")
            container = client.containers.get(expected or request.form.get("name", ""))
            if expected:
                if (container.id != expected or container.name != request.form.get("name")
                        or container.status != request.form.get("expected_state")):
                    abort(409, "容器身份或状态已变化，请刷新。")
                if action == "start":
                    allowed = ("created", "exited")
                elif action == "remove":
                    allowed = ("created", "exited", "dead")
                else:
                    allowed = ("running",)
                if container.status not in allowed:
                    abort(409, "请先停止容器再删除。" if action == "remove" else "当前状态不支持此操作。")
            elif action == "remove" and container.status not in ("created", "exited", "dead"):
                abort(409, "请先停止容器再删除。")
            c_proj = container_project(container)
            if project and c_proj != project:
                abort(404)
            if container.short_id == socket.gethostname() or (action == "remove" and brand.is_panel_project(c_proj)):
                abort(409, f"请在宿主机上管理 {brand.APP_NAME} 本身。")
            cid = container.id
            cname = container.name
            if action == "start":
                container.start()
            elif action == "stop":
                container.stop(timeout=15)
            elif action == "restart":
                container.restart(timeout=15)
            else:
                container.remove(v=False, force=False)
                try:
                    automation_ops.record_audit(
                        data, session.get("username", "admin"), "container", "remove", cname, "ok",
                        f"project={c_proj}; volumes_preserved=true",
                    )
                except Exception:
                    pass
                if expected and not project:
                    return jsonify(id=cid, state="removed")
            if expected and not project:
                container.reload()
                return jsonify(id=container.id,state=container.status)
        except docker.errors.NotFound:
            abort(409, "容器已不存在，请刷新工作台。")
        except docker.errors.DockerException as exc:
            import container_ops as _cops
            abort(409, _cops.explain_docker_error(exc))
        finally:
            client.close()
    flash({
        "start": "启动请求已完成",
        "stop": "停止请求已完成",
        "restart": "重启请求已完成",
        "remove": "容器已删除（数据卷与宿主机挂载目录均已保留）。",
    }[action], "success")
    if project and action=="remove":
        with status_db() as conn:
            if not conn.execute("SELECT 1 FROM managed WHERE project=?", (project,)).fetchone():
                return redirect("/#workbench")
    if project:
        return redirect(url_for("project_detail", project=project, tab="containers"))
    return redirect("/#workbench")


@app.post("/workbench/project/<project>/uninstall")
def uninstall_project(project):
    if not project or len(project) > 128 or brand.is_panel_project(project):
        abort(409, f"禁止在面板内卸载 {brand.APP_NAME} 自身。")
    confirm_name = request.form.get("confirm_project", "").strip()
    if confirm_name != project:
        flash(f"卸载未执行：请输入完整项目名称「{project}」以确认卸载。", "error")
        return redirect(url_for("project_detail", project=project, tab="containers"), 303)
    remove_volumes = request.form.get("remove_volumes") == "1"
    return_to = request.form.get("return_to", "")
    removed_count = 0
    with operations:
        client = docker.from_env(timeout=30)
        try:
            proj_containers = [c for c in client.containers.list(all=True) if container_project(c) == project]
            if any(c.short_id == socket.gethostname() for c in proj_containers):
                abort(409, f"禁止在面板内卸载 {brand.APP_NAME} 自身。")
            with status_db() as conn:
                managed = conn.execute("SELECT port,spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed and not proj_containers:
                abort(404, "未找到该项目或关联容器。")
            if managed:
                port, spec = managed
                with tempfile.TemporaryDirectory() as tmp:
                    file = Path(tmp) / "compose.yaml"
                    file.write_text(spec, encoding="utf-8")
                    down_args = ["compose", "-p", project, "-f", str(file), "down", "--remove-orphans"]
                    if remove_volumes:
                        down_args.append("--volumes")
                    try:
                        cli(down_args, port=port, timeout=90)
                    except Exception:
                        pass
            # Clean up any remaining containers for this project (unmanaged or fallback)
            remaining = [c for c in client.containers.list(all=True) if container_project(c) == project]
            removed_count = max(0, len(proj_containers) - len(remaining))
            for c in remaining:
                if c.status == "running":
                    c.stop(timeout=15)
                c.remove(v=remove_volumes, force=False)
                removed_count += 1
            # Clean up panel DB registration while preserving backup archives in backups table
            with status_db() as conn:
                for table in (
                    "managed", "favorites", "compose_releases", "draft_bases",
                    "compose_drafts", "stack_image_selection", "project_image_checks",
                    "stack_updates", "backup_settings", "backup_plans",
                ):
                    conn.execute(f"DELETE FROM {table} WHERE project=?", (project,))
            try:
                automation_ops.record_audit(
                    data, session.get("username", "admin"), "project", "uninstall", project, "ok",
                    f"removed_containers={removed_count}; remove_volumes={remove_volumes}",
                )
            except Exception:
                pass
        except docker.errors.DockerException:
            flash("Docker 未能完成卸载，请检查容器与网络占用后重试。", "error")
            return redirect(url_for("project_detail", project=project, tab="containers"), 303)
        finally:
            client.close()
    vol_note = "已同时清理 Compose 命名数据卷，宿主机目录与历史备份保留" if remove_volumes else "已保留数据卷、宿主机目录与历史备份"
    flash(f"已卸载项目「{project}」（移除 {removed_count} 个容器；{vol_note}）。", "success")
    if return_to == "store":
        return redirect("/#store", 303)
    return redirect("/docker/containers", 303)


def container_project(container):
    return container.labels.get("com.docker.compose.project") or container.name


@app.get("/workbench/project/<project>/containers/<name>/stats")
def project_container_stats(project, name):
    client = docker.from_env(timeout=5)
    try:
        container = client.containers.get(name)
        if container_project(container) != project:
            abort(404)
        if container.status != "running":
            return jsonify(running=False)
        sample = container.stats(stream=False, one_shot=True)
        cpu = sample.get("cpu_stats") or {}
        usage = cpu.get("cpu_usage") or {}
        memory = sample.get("memory_stats") or {}
        memory_details = memory.get("stats") or {}
        cache = memory_details.get("total_inactive_file", memory_details.get("inactive_file", 0))
        networks = sample.get("networks") or {}
        block = sample.get("blkio_stats") or {}
        io_entries = block.get("io_service_bytes_recursive") or block.get("io_service_bytes") or []
        io = {}
        for entry in io_entries:
            op = entry.get("op", "").lower()
            if op in ("read", "write"):
                io[op] = io.get(op, 0) + entry.get("value", 0)
        return jsonify(running=True, cpu=usage.get("total_usage"), system=cpu.get("system_cpu_usage"),
                       rx=sum(net.get("rx_bytes", 0) for net in networks.values()) if networks else None,
                       tx=sum(net.get("tx_bytes", 0) for net in networks.values()) if networks else None,
                       read=io.get("read", 0) if io else None,
                       write=io.get("write", 0) if io else None,
                       cpus=cpu.get("online_cpus") or len(usage.get("percpu_usage") or []) or 1,
                       memory=max(0, memory["usage"] - cache) if "usage" in memory else None,
                       limit=memory.get("limit"))
    except docker.errors.NotFound:
        abort(404)
    except docker.errors.DockerException:
        abort(409, "容器暂时无法提供资源数据。")
    finally:
        client.close()


TERMINAL_SHELLS = {
    "auto": 'if command -v bash >/dev/null 2>&1; then exec bash --noprofile --norc -i; fi; if command -v ash >/dev/null 2>&1; then exec ash -i; fi; exec sh -i',
    "bash": 'if command -v bash >/dev/null 2>&1; then exec bash --noprofile --norc -i; fi; exec sh -i',
    "ash": 'if command -v ash >/dev/null 2>&1; then exec ash -i; fi; exec sh -i',
    "sh": 'exec sh -i',
}


@app.post("/workbench/project/<project>/containers/<name>/terminal")
def open_project_terminal(project, name):
    requested_shell = str(request.form.get("shell") or "auto").strip().lower()
    if requested_shell not in TERMINAL_SHELLS:
        requested_shell = "auto"
    client = docker.from_env(timeout=8)
    raw = None
    registered = False
    try:
        container = client.containers.get(name)
        if container_project(container) != project:
            abort(404)
        if container.short_id == socket.gethostname() or container.status != "running":
            abort(409, "请选择运行中的应用容器。")
        with terminal_lock:
            if len(terminals) >= 8:
                abort(409, "终端会话已满，请先关闭闲置终端。")
            shell = TERMINAL_SHELLS[requested_shell]
            exec_id = client.api.exec_create(
                container.id, ["/bin/sh", "-c", shell], stdin=True, tty=True,
                environment={"TERM": "xterm-256color", "HISTFILE": "/dev/null"}
            )["Id"]
            raw = client.api.exec_start(exec_id, tty=True, socket=True)
            connection = getattr(raw, "_sock", raw)
            connection.settimeout(0.1)
            token = os.urandom(24).hex()
            timer = threading.Timer(600, close_project_terminal, args=(token,))
            terminals[token] = (session["csrf"], client, raw, connection, timer, exec_id)
            registered = True
            timer.daemon = True
            timer.start()
        return jsonify(token=token, shell=requested_shell), 201
    except docker.errors.NotFound:
        abort(404)
    except (docker.errors.DockerException, OSError):
        abort(409, "容器终端无法打开，请确认容器内有 /bin/sh。")
    finally:
        if not registered:
            if raw is not None:
                raw.close()
            client.close()


def close_project_terminal(token):
    with terminal_lock:
        terminal = terminals.pop(token, None)
        if terminal:
            _, client, raw, connection, timer, _ = terminal
            timer.cancel()
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            raw.close()
            client.close()


@app.post("/workbench/terminal/<token>")
def project_terminal_exchange(token):
    data = request.form.get("input", "").encode()
    if len(data) > 4096:
        abort(400, "单次终端输入最多 4 KiB。")
    output = b""
    closed = request.form.get("close") == "yes"
    with terminal_lock:
        terminal = terminals.get(token)
        if not terminal or not hmac.compare_digest(terminal[0], session["csrf"]):
            abort(404)
        _, client, _, connection, _, exec_id = terminal
        if not closed and ("rows" in request.form or "cols" in request.form):
            try:
                rows = read_bound(request.form.get("rows", ""), 2, 300)
                cols = read_bound(request.form.get("cols", ""), 2, 500)
                client.api.exec_resize(exec_id, height=rows, width=cols)
            except ValueError as error:
                abort(400, str(error))
            except docker.errors.DockerException:
                closed = True
        if not closed:
            try:
                if data:
                    connection.sendall(data)
            except OSError:
                closed = True
            if not closed:
                try:
                    output = connection.recv(8192)
                    closed = not output
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
        if closed:
            close_project_terminal(token)
    return jsonify(output=base64.b64encode(output).decode(), closed=closed)


@app.get("/containers/logs/<name>")
def container_logs(name):
    try:
        tail_n = max(20, min(1000, int(request.args.get("tail", 150) or 150)))
    except (TypeError, ValueError):
        tail_n = 150
    client = docker.from_env()
    try:
        container = client.containers.get(name)
        stream = container.logs(tail=tail_n, stream=True, follow=False, timestamps=True)
        output = bytearray()
        try:
            for chunk in stream:
                output.extend(chunk[:131072 - len(output)])
                if len(output) >= 131072:
                    break
        finally:
            stream.close()
    except docker.errors.NotFound:
        abort(404)
    except docker.errors.DockerException:
        abort(409, "当前日志驱动未提供可读取的日志。")
    finally:
        client.close()
    return bytes(output).decode("utf-8", errors="replace"), 200, {
        "Content-Type": "text/plain; charset=utf-8",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }


@app.post("/links")
def save_links():
    name = request.form["name"]
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO links VALUES(?,?,?)",
                     (name, safe_link(request.form["lan"]), safe_link(request.form["wan"])))
    flash("访问地址已保存。", "success")
    return redirect("/")


STORE_CATEGORIES = {
    "影音娱乐": ("影音", "media", "video", "music", "entertainment", "photo", "相册"),
    "下载工具": ("下载", "download", "torrent", "云盘", "存储", "storage", "file"),
    "网络服务": ("网络", "network", "proxy", "vpn", "监控", "安全", "security"),
    "开发工具": ("开发", "development", "developer", "数据库", "database"),
    "效率办公": ("效率", "办公", "office", "productivity", "财务", "finance", "笔记"),
    "人工智能": ("人工智能", "ai", "llm"),
    "系统工具": ("系统", "system", "utility", "utilities", "实用", "备份", "backup"),
}


def store_category(name, categories):
    for label, aliases in STORE_CATEGORIES.items():
        for category in categories:
            term = category.casefold().strip()
            if any(term == alias or (not alias.isascii() and alias in term) for alias in aliases):
                return label
    fallback = catalog_category(name)
    for label, aliases in STORE_CATEGORIES.items():
        if any(not alias.isascii() and alias in fallback for alias in aliases):
            return label
    return "其他应用"


@app.template_filter("store_input_type")
def store_input_type(key):
    return "password" if re.search(r"PASS(WD|WORD)?|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|CREDENTIAL",str(key),re.I) else "text"


STORE_SOURCE_ORDER = {"curated": 0, "fnos": 1, "1panel": 2, "casaos": 3}


def store_key_parts(key):
    prefix, _, slug = key.partition("-")
    source = {"fn":"fnos", "casa":"casaos"}.get(prefix, prefix)
    if source in STORE_SOURCE_ORDER and slug:
        return store_identity(slug), STORE_SOURCE_ORDER[source]
    return store_identity(key), -1


def store_identity(slug):
    import unicodedata
    normalized = "".join(char for char in unicodedata.normalize("NFKC", slug).casefold() if char.isalnum())
    aliases = {"actualserver":"actualbudget","jellyfinserver":"jellyfin",
               "embyserver":"emby","plexmediaserver":"plex","navidromeserver":"navidrome",
               "qbittorrentnox":"qbittorrent","jellyfinmediaserver":"jellyfin",
               "plexserver":"plex"}
    return aliases.get(normalized,normalized) or slug.casefold()


def install_failure(error):
    message=str(error).lower()
    for markers,help_text in [
        (("x509:", "certificate verify failed"),"仓库证书校验失败，请核对系统时间、证书链和镜像源地址"),
        (("tls handshake timeout", "connection reset by peer"),"连接镜像仓库中断，请检查代理和镜像加速服务"),
        (("temporary failure in name resolution","no such host","server misbehaving"),"仓库域名解析失败，请检查 Docker 主机 DNS"),
        (("read-only file system", "permission denied", "operation not permitted"),"写入或访问被拒绝，请核对挂载权限及运行用户 UID/GID"),
        (("container name", "already in use by container"),"容器名称冲突，请在容器列表核对同名实例"),
        (("no matching manifest","exec format error"),"镜像与主机架构不匹配，请选择支持当前平台的版本"),
        (("port is already allocated","address already in use","failed to bind host port"),"端口冲突，请启用自动分配或更换宿主机端口"),
        (("unhealthy","dependency failed"),"服务依赖或健康检查失败，请在工作台查看依赖服务日志"),
        (("no space left",),"存储空间不足，请检查 Docker 分区与数据目录"),
        (("bind source path","invalid mount","mkdir "),"请核对宿主机数据目录是否存在及访问权限"),
        (("pull access denied","unauthorized","denied:","toomanyrequests","429","manifest unknown","no such manifest","timeout","no such host"),check_error(error))]:
        if any(marker in message for marker in markers):
            return help_text+"。重试前请在工作台核对是否已创建容器。"
    return "部署未完成，请检查端口、镜像及工作台中的容器状态。"


def browse_catalog(apps, listings, installed, configure):
    """Choose one deployable entry per normalized app slug."""
    chosen = {}
    for key, meta in apps:
        identity, priority = store_key_parts(key)
        rank = (key != configure, key not in installed, 9 if meta.get("problem") else 0, priority, key)
        chosen.setdefault(identity, (rank, (key, meta), None))
        if rank < chosen[identity][0]:
            chosen[identity] = (rank, (key, meta), None)
    for source, name, paths, meta in listings:
        identity = store_identity(name)
        key = source + "-" + name.lower().replace("_", "-")
        rank = (key != configure, key not in installed, {"advanced":1,"native":2}.get(meta.get("install_mode"),3 if paths else 10), STORE_SOURCE_ORDER.get(source, 9), key)
        if identity not in chosen or rank < chosen[identity][0]:
            chosen[identity] = (rank, None, (source, name, paths, meta))

    visible_apps = []
    visible_listings = []
    categories = set()
    for _, app, listing in chosen.values():
        if app:
            key, meta = app
            category = store_category(key, meta["categories"])
            prefix = key.partition("-")[0]
            origin = {"fn": "fnos", "casa": "casaos"}.get(prefix, prefix)
            if meta.get("source") == "内置模板" or origin not in (*STORE_SOURCE_ORDER, "custom"):
                origin = "builtin"
            visible_apps.append((key, {**meta, "categories": [category], "origin": origin}))
        else:
            source, name, paths, meta = listing
            category = store_category(name, meta.get("categories") or [])
            visible_listings.append((source, name, paths, {**meta, "categories": [category]}))
        categories.add(category)
    visible_apps.sort(key=lambda item: (item[0] != configure, item[0] not in installed, 1 if item[1].get("problem") else 0))
    return visible_apps, visible_listings, [label for label in (*STORE_CATEGORIES, "其他应用") if label in categories]


def store_entries():
    entries = {}
    for path in sorted(catalog.glob("*/app.json")):
        compose = path.with_name("compose.yaml")
        if compose.is_file():
            entries[path.parent.name] = (
                json.loads(path.read_text(encoding="utf-8")),
                compose.read_text(encoding="utf-8"), "内置模板",
            )
    for key, (meta, spec) in portable_sources(fn_sources).items():
        entries.setdefault(key, (meta, spec, "飞牛" if key.startswith("fn-") else "CasaOS"))
    with status_db() as conn:
        invalid_caches = {row[0] for row in conn.execute("SELECT path FROM store_environment WHERE state='invalid'")}
        for key, source, meta, spec in conn.execute("SELECT key,source,meta,spec FROM online_templates"):
            fields = json.loads(meta)
            if invalid_caches and store_routes.cache_path(key,meta,spec) in invalid_caches:
                fields["problem"] = "旧模板需复核权限或配置，请使用重新预检后的安装入口"
            if fields.get("stack"):
                try:
                    fields["dependencies"] = validate_services(yaml.safe_load(spec)["services"])
                except (ValueError,TypeError,KeyError,yaml.YAMLError) as error:
                    fields["problem"] = str(error) if isinstance(error,ValueError) else "缓存模板格式异常，请同步目录"
            entries[key] = (fields, spec, source)
    for item in store_compose.load_custom_store(data)["custom_apps"]:
        key = "custom-"+item["name"]
        try:
            doc = yaml.safe_load(item["spec"])
            meta, normalized = store_compose.online_store.normalize_stack("custom",item["name"],doc)
            meta.update(title=item["title"],description=item["description"] or meta.get("description",""),
                        categories=[item["category"]],icon="")
            entries[key] = (meta,yaml.safe_dump(normalized),"自定义")
        except (KeyError,TypeError,ValueError,AttributeError,yaml.YAMLError):
            continue
    return entries


def preview(spec):
    return [(name, service.get("image", ""), service.get("ports") or [], len(service.get("volumes") or []))
            for name, service in yaml.safe_load(spec)["services"].items()]


_store_sync_lock = threading.Lock()
STORE_SYNC_STATE_FILE = "store-sync-state.json"


def load_store_sync_state():
    base = {
        "enabled": True,
        "interval_hours": 24,
        "deep_scan": False,
        "refresh_expired": True,
        "planning": dict(store_plan.DEFAULTS),
        "last_run": 0,
        "last_status": "",
        "last_message": "",
        "sources": {},
    }
    p = data / STORE_SYNC_STATE_FILE
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base.update(raw)
        except (OSError, ValueError):
            pass
    base["enabled"] = bool(base.get("enabled", True))
    try:
        hrs = int(base.get("interval_hours") or 24)
    except (TypeError, ValueError):
        hrs = 24
    base["interval_hours"] = hrs if hrs in (6, 12, 24, 72) else 24
    return base


def save_store_sync_state(state):
    p = data / STORE_SYNC_STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(state, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, p)
    return state


def sync_all_store_catalogs(sources=("1panel", "casaos", "fnos", "curated"), actor="系统"):
    if not _store_sync_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "status": "跳过", "message": "商店目录正在同步中，请稍候"}
    ok_parts = []
    err_parts = []
    source_stats = {}
    try:
        for source in sources:
            if source in ("1panel", "casaos"):
                try:
                    listings = catalog_index(source)
                    metadata = catalog_metadata(source, listings)
                    with status_db() as conn:
                        conn.execute("DELETE FROM store_index WHERE source=?", (source,))
                        conn.execute("DELETE FROM store_compatibility WHERE source=?", (source,))
                        conn.executemany("INSERT INTO store_index VALUES(?,?,?)",
                                         ((source, name, json.dumps(sorted(paths))) for name, paths in listings.items()))
                        conn.executemany("INSERT OR REPLACE INTO store_metadata VALUES(?,?,?)",
                                         ((source, name, json.dumps(info)) for name, info in metadata.items()))
                    source_stats[source] = {"ok": True, "apps": len(listings), "meta": len(metadata)}
                    ok_parts.append(f"{source} {len(listings)}")
                except (OSError, ValueError, TypeError, KeyError) as error:
                    source_stats[source] = {"ok": False, "error": str(error)[:120]}
                    err_parts.append(f"{source} 失败")
            elif source == "fnos":
                try:
                    listings, metadata = fnos_catalog()
                    with status_db() as conn:
                        conn.execute("DELETE FROM store_index WHERE source='fnos'")
                        conn.execute("DELETE FROM store_compatibility WHERE source='fnos'")
                        conn.executemany("INSERT INTO store_index VALUES('fnos',?,?)",
                                         ((name, json.dumps(paths)) for name, paths in listings.items()))
                        conn.executemany("INSERT OR REPLACE INTO store_metadata VALUES('fnos',?,?)",
                                         ((name, json.dumps(meta)) for name, meta in metadata.items()))
                    source_stats["fnos"] = {"ok": True, "apps": len(listings), "meta": len(metadata)}
                    ok_parts.append(f"飞牛 {len(listings)}")
                except (OSError, ValueError, TypeError, KeyError) as error:
                    source_stats["fnos"] = {"ok": False, "error": str(error)[:120]}
                    err_parts.append("飞牛 失败")
            elif source == "curated":
                try:
                    total, meta_count, _repo = curated_store.sync_curated_catalog(data, status_db)
                    source_stats["curated"] = {"ok": True, "apps": total, "meta": meta_count}
                    ok_parts.append(f"精选源 {total}")
                except (OSError, ValueError, TypeError, KeyError) as error:
                    source_stats["curated"] = {"ok": False, "error": str(error)[:120]}
                    err_parts.append("精选源 失败")
        status_label = "成功" if ok_parts and not err_parts else ("部分成功" if ok_parts else "失败")
        msg = " · ".join(ok_parts + err_parts) or "无可同步源"
        if ok_parts:
            msg += " · " + store_precheck.after_sync(sys.modules[__name__],
                [src for src, stats in source_stats.items() if stats["ok"]])
        st = load_store_sync_state()
        st.update(last_run=int(time.time()), last_status=status_label, last_message=msg, sources=source_stats)
        save_store_sync_state(st)
        automation_ops.record_audit(data, actor, "system", "应用商店目录同步", "store", "ok" if ok_parts else "error", msg)
        return {"ok": bool(ok_parts), "status": status_label, "message": msg, "sources": source_stats}
    finally:
        _store_sync_lock.release()


def store_auto_sync_loop():
    time.sleep(45)
    while True:
        try:
            st = load_store_sync_state()
            if st.get("enabled", True):
                interval = max(6, int(st.get("interval_hours") or 24)) * 3600
                if time.time() - int(st.get("last_run") or 0) >= interval:
                    sync_all_store_catalogs(actor="自动同步")
                else:
                    store_precheck.upgrade_rules(sys.modules[__name__])
        except Exception as exc:
            app.logger.warning("商店目录自动同步失败 %s", type(exc).__name__)
        time.sleep(300)


@app.post("/store/sync-all")
def sync_all_store_route():
    actor = getattr(g, "current_user", None) or session.get("username") or "admin"
    res = sync_all_store_catalogs(actor=actor)
    tone = "success" if res.get("status") == "成功" else ("info" if res.get("status") == "部分成功" else "error")
    flash(f"商店目录同步{res.get('status', '')}：{res.get('message', '')}", tone)
    return redirect("/#store")


@app.get("/store/auto-sync")
def get_store_auto_sync():
    return jsonify(load_store_sync_state())


@app.post("/store/auto-sync")
def save_store_auto_sync():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    st = load_store_sync_state()
    st["enabled"] = request.form.get("enabled", "1") in ("1", "true", "on", "yes")
    try:
        hrs = int(request.form.get("interval_hours", str(st.get("interval_hours", 24))))
    except ValueError:
        hrs = 24
    if hrs not in (6, 12, 24, 72):
        return jsonify(message="同步周期仅支持 6 / 12 / 24 / 72 小时"), 400
    st["interval_hours"] = hrs
    if "refresh_expired" in request.form:
        st["refresh_expired"]=request.form["refresh_expired"]=="1"
    if "deep_scan" in request.form:
        st["deep_scan"]=request.form["deep_scan"]=="1"
    if "plan_root" in request.form:
        try:
            st["planning"]=store_plan.settings({k:request.form.get("plan_"+k,v) for k,v in store_plan.DEFAULTS.items()})
        except ValueError as exc:
            return jsonify(message=str(exc)),400
    save_store_sync_state(st)
    msg = f"已开启每 {hrs} 小时自动同步" if st["enabled"] else "已关闭后台自动同步"
    return jsonify(ok=True, message=msg, **st)


@app.post("/store/sync")
def sync_online_catalogs():
    synced = []
    for source in ("1panel", "casaos"):
        try:
            listings = catalog_index(source)
        except (OSError, ValueError) as error:
            flash(f"{source} 同步失败：{error}", "error")
            continue
        metadata = catalog_metadata(source, listings)
        with status_db() as conn:
            conn.execute("DELETE FROM store_index WHERE source=?", (source,))
            conn.execute("DELETE FROM store_compatibility WHERE source=?", (source,))
            conn.executemany("INSERT INTO store_index VALUES(?,?,?)",
                             ((source, name, json.dumps(sorted(paths))) for name, paths in listings.items()))
            conn.executemany("INSERT OR REPLACE INTO store_metadata VALUES(?,?,?)",
                             ((source, name, json.dumps(info)) for name,info in metadata.items()))
        synced.append(source)
        flash(f"{source} 已同步 {len(listings)} 个应用，本次读取 {len(metadata)} 份官方资料", "success")
    if synced:
        flash(store_precheck.after_sync(sys.modules[__name__], synced), "info")
    return redirect("/#store")


@app.post("/store/sync-fnos")
def sync_fnos_catalog():
    try:
        listings, metadata = fnos_catalog()
    except (OSError, ValueError, TypeError, KeyError) as error:
        flash(f"飞牛社区源同步失败：{error}", "error")
        return redirect("/#store")
    with status_db() as conn:
        conn.execute("DELETE FROM store_index WHERE source='fnos'")
        conn.execute("DELETE FROM store_compatibility WHERE source='fnos'")
        conn.executemany("INSERT INTO store_index VALUES('fnos',?,?)",
                         ((name,json.dumps(paths)) for name,paths in listings.items()))
        conn.executemany("INSERT OR REPLACE INTO store_metadata VALUES('fnos',?,?)",
                         ((name,json.dumps(meta)) for name,meta in metadata.items()))
    note = store_precheck.after_sync(sys.modules[__name__], ["fnos"])
    flash(f"已同步 {len(listings)} 个飞牛社区 Docker 应用 · {note}", "success")
    return redirect("/#store")


def _live_port_owners():
    from contextlib import closing
    owners = {}
    try:
        with closing(docker.from_env(timeout=10)) as client, status_db() as conn:
            try:
                owners = host_ports.reserved_details(client, conn)
            except RuntimeError:
                # Listener socket offline: still inspect Docker containers + managed table
                for proj, port in conn.execute("SELECT project, port FROM managed"):
                    if isinstance(port, int) and 1 <= port <= 65535:
                        owners.setdefault(port, f"项目 {proj}")
                for c in client.containers.list(all=True):
                    cname = getattr(c, "name", "") or (c.attrs.get("Name") or "").lstrip("/") or "容器"
                    for pmap in ((c.attrs.get("HostConfig") or {}).get("PortBindings"),
                                 (c.attrs.get("NetworkSettings") or {}).get("Ports")):
                        for vals in (pmap or {}).values():
                            for v in vals or []:
                                hp = str((v or {}).get("HostPort", ""))
                                if hp.isdigit():
                                    owners[int(hp)] = f"容器 {cname}"
    except (docker.errors.DockerException, OSError):
        with status_db() as conn:
            for proj, port in conn.execute("SELECT project, port FROM managed"):
                if isinstance(port, int) and 1 <= port <= 65535:
                    owners.setdefault(port, f"项目 {proj}")
    return owners


@app.get("/api/ports/status")
def api_ports_status():
    owners = _live_port_owners()
    return jsonify(
        ok=True,
        used={str(k): v for k, v in owners.items()},
        nas_reserved={str(k): v for k, v in host_ports.NAS_RESERVED_PORTS.items()},
        browser_unsafe=sorted(host_ports.BROWSER_UNSAFE_PORTS),
        safe_range=list(host_ports.SAFE_RANDOM_RANGE),
    ), 200, {"Cache-Control": "no-store"}


@app.post("/api/ports/random")
def api_ports_random():
    body = request.get_json(silent=True) if request.is_json else None
    raw_count = (body or {}).get("count") if isinstance(body, dict) else request.form.get("count", "1")
    raw_excl = (body or {}).get("exclude") if isinstance(body, dict) else request.form.get("exclude", "")
    try:
        count = max(1, min(20, int(raw_count or 1)))
    except (TypeError, ValueError):
        count = 1
    exclude = set()
    items = raw_excl if isinstance(raw_excl, list) else str(raw_excl or "").split(",")
    for tok in items:
        s = str(tok).strip()
        if s.isdigit() and 1 <= int(s) <= 65535:
            exclude.add(int(s))
    owners = _live_port_owners()
    try:
        picked = host_ports.pick_random_ports(set(owners), count=count, exclude=exclude)
    except ValueError as exc:
        return jsonify(ok=False, message=str(exc)), 409
    return jsonify(
        ok=True,
        ports=picked,
        used_count=len(owners),
        safe_range=list(host_ports.SAFE_RANDOM_RANGE),
    ), 200, {"Cache-Control": "no-store"}


@app.post("/store/host-folders")
def host_folders():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    from host_folders import browse
    from contextlib import closing
    try:
        with closing(docker.from_env(timeout=15)) as engine:
            return jsonify(browse(engine, request.form.get("root", ""), request.form.get("path", "")))
    except ValueError:
        return jsonify(message="请选择列表中的有效目录。"), 400
    except Exception as exc:
        app.logger.warning("读取宿主机目录失败 path=%s err=%s", request.form.get("path", ""), type(exc).__name__)
        return jsonify(message="目录不存在或无权读取子目录（若是 FUSE/网盘挂载，可直接选定此路径）。"), 422


@app.post("/store/host-folders/search")
def host_folders_search():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    from host_folders import search
    from contextlib import closing
    try:
        with closing(docker.from_env(timeout=20)) as engine:
            return jsonify(search(
                engine,
                request.form.get("root", ""),
                request.form.get("path", ""),
                request.form.get("q", ""),
            ))
    except ValueError as exc:
        return jsonify(message=str(exc) or "目录查找参数无效。"), 400
    except Exception as exc:
        app.logger.warning("查找宿主机目录失败 path=%s err=%s", request.form.get("path", ""), type(exc).__name__)
        return jsonify(message="目录查找失败，请检查宿主机挂载权限后重试。"), 422


@app.post("/store/host-folders/mkdir")
def host_folders_mkdir():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    from host_folders import mkdir, FolderConflictError
    from contextlib import closing
    actor = getattr(g, "current_user", None) or session.get("username") or "admin"
    root = request.form.get("root", "")
    path = request.form.get("path", "")
    name = request.form.get("name", "")
    try:
        with closing(docker.from_env(timeout=15)) as engine:
            res = mkdir(engine, root, path, name)
        automation_ops.record_audit(data, actor, "host_folder", "mkdir", res.get("path", name), "ok")
        return jsonify(res)
    except ValueError as exc:
        return jsonify(message=str(exc) or "目录名或路径无效。"), 400
    except FolderConflictError as exc:
        return jsonify(message=str(exc)), 409
    except PermissionError as exc:
        return jsonify(message=str(exc)), 422
    except Exception:
        return jsonify(message="新建目录失败，请检查宿主机目录权限。"), 422


@app.post("/store/host-folders/rename")
def host_folders_rename():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    from host_folders import rename, FolderConflictError
    from contextlib import closing
    actor = getattr(g, "current_user", None) or session.get("username") or "admin"
    root = request.form.get("root", "")
    path = request.form.get("path", "")
    old_name = request.form.get("old_name", "")
    new_name = request.form.get("new_name", "")
    try:
        with closing(docker.from_env(timeout=15)) as engine:
            res = rename(engine, root, path, old_name, new_name)
        automation_ops.record_audit(data, actor, "host_folder", "rename", f"{old_name} -> {res.get('path', new_name)}", "ok")
        return jsonify(res)
    except ValueError as exc:
        return jsonify(message=str(exc) or "目录名或路径无效。"), 400
    except FolderConflictError as exc:
        return jsonify(message=str(exc)), 409
    except PermissionError as exc:
        return jsonify(message=str(exc)), 422
    except Exception:
        return jsonify(message="重命名目录失败，请检查宿主机目录权限。"), 422


@app.post("/store/host-folders/rmdir")
def host_folders_rmdir():
    if (getattr(g, "current_role", None) or session.get("role")) != "admin":
        abort(403)
    from host_folders import rmdir, FolderConflictError
    from contextlib import closing
    actor = getattr(g, "current_user", None) or session.get("username") or "admin"
    root = request.form.get("root", "")
    path = request.form.get("path", "")
    name = request.form.get("name", "")
    try:
        with closing(docker.from_env(timeout=15)) as engine:
            res = rmdir(engine, root, path, name)
        automation_ops.record_audit(data, actor, "host_folder", "rmdir", f"{path}/{name}", "ok")
        return jsonify(res)
    except ValueError as exc:
        return jsonify(message=str(exc) or "目录名或路径无效。"), 400
    except FolderConflictError as exc:
        return jsonify(message=str(exc)), 409
    except PermissionError as exc:
        return jsonify(message=str(exc)), 422
    except Exception:
        return jsonify(message="删除空目录失败，请检查宿主机目录权限。"), 422


@app.post("/store/raw-compose")
def store_raw_compose():
    source = request.form.get("source", "").strip()
    path = request.form.get("path", "").strip()
    version = request.form.get("version", "").strip() or None
    try:
        if source == "fnos" and not version:
            with status_db() as conn:
                candidates = conn.execute("""SELECT i.paths,m.meta FROM store_index i
                                            JOIN store_metadata m USING(source,name)
                                            WHERE i.source='fnos'""").fetchall()
                version = next((json.loads(meta).get("version") for paths, meta in candidates
                                if path in json.loads(paths)), None)
        options={"native":request.form.get("mode")=="native"}
        if request.form.get("mode")=="advanced" and store_preferences()["root"]!="/srv/docker":
            options["app_root"]=store_preferences()["root"]
        slug, cleaned_yaml, warnings = fetch_raw_compose(source, path, version,**options)
    except OSError:
        return jsonify(ok=False, message="暂时无法拉取上游 Compose 文件，请稍后重试。"), 502
    except (ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
        return jsonify(ok=False, message=str(exc) if isinstance(exc, ValueError) else "模板格式无法解析"), 400
    doc = yaml.safe_load(cleaned_yaml) or {}
    if request.form.get("mode")=="advanced" and isinstance(doc,dict) and isinstance(doc.get("services"),dict):
        from contextlib import closing
        try:
            with closing(docker.from_env(timeout=8)) as engine, status_db() as conn:
                info = engine.info()
                arch = store_compose._norm_arch(info["Architecture"]) if isinstance(info,dict) and info.get("Architecture") else None
                changes = store_environment.plan_ports(doc,host_ports.reserved(engine,conn))
                changes.extend(store_plan.advanced_defaults(doc,slug,store_preferences()))
                if arch:
                    known = store_arch.snapshot(conn,int(time.time()))[1]
                    changes.extend(store_plan.adapt(doc,known,arch,"nvidia" not in (info.get("Runtimes") or {})))
                if changes:
                    cleaned_yaml = yaml.safe_dump(doc,sort_keys=False,allow_unicode=True)
                    warnings.extend(changes)
        except (docker.errors.DockerException,OSError,ValueError,TypeError):
            warnings.append("暂时无法分配空闲端口，部署前将重新检查")
    import platform
    risks, blockers = deployment_review(doc)
    try:
        preflight = store_compose.run_preflight(doc, data_dir=str(data), host_arch=platform.machine())
    except (ValueError, TypeError, AttributeError, KeyError):
        preflight = dict(ready=False, checks=[])
        blockers.append("模板结构需要手动修正")
    return jsonify(ok=True, project=slug, yaml=cleaned_yaml, warnings=warnings+risks+blockers,
                   preflight=preflight, risks=risks, blockers=blockers)


@app.post("/workbench/compose-deploy")
def workbench_compose_deploy():
    raw_name = (request.form.get("project") or "").strip().lower()
    raw_name = re.sub(r"[^a-z0-9_-]+", "-", raw_name).strip("-_")
    if not raw_name or len(raw_name) > 56:
        return jsonify(ok=False, message="请填写有效的项目名称（1–56 位小写字母、数字、连字符）。"), 400
    project = raw_name if raw_name.startswith("center-") else ("center-" + raw_name)
    if brand.is_panel_project(raw_name) or brand.is_panel_project(project):
        return jsonify(ok=False, message=f"禁止使用 {brand.APP_NAME} 保留项目名。"), 409
    spec = (request.form.get("spec") or "").strip()
    if not spec or len(spec.encode("utf-8")) > 131072:
        return jsonify(ok=False, message="Compose YAML 不能为空且不得超过 128 KiB。"), 400
    try:
        doc = yaml.safe_load(spec)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        loc = f"第 {mark.line + 1} 行" if mark else ""
        return jsonify(ok=False, message=f"YAML 语法错误（{loc}）：请修正后重试。"), 400
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        return jsonify(ok=False, message="Compose 配置必须包含至少一个 services 服务定义。"), 400
    if "include" in doc:
        return jsonify(ok=False, message="在线 Compose 部署不支持 include 外部文件，请合并为单份 YAML。"), 400
    for sname, sdef in doc["services"].items():
        if not isinstance(sname,str) or not isinstance(sdef, dict):
            return jsonify(ok=False, message="服务名必须是字符串，服务配置必须是映射。"), 400
        if not isinstance(sdef.get("ports", []), list):
            return jsonify(ok=False, message=f"服务 {sname} 的 ports 应为列表。"), 400
        if "image" in sdef and not isinstance(sdef["image"],str):
            return jsonify(ok=False, message=f"服务 {sname} 的 image 应为镜像名称字符串。"), 400
        if "build" in sdef or "extends" in sdef:
            return jsonify(ok=False, message=f"服务 {sname} 使用了 build/extends 本地上下文，请改用预构建 image 镜像。"), 400
        if not sdef.get("image"):
            return jsonify(ok=False, message=f"服务 {sname} 缺少 image 镜像定义。"), 400

    risks, blockers = deployment_review(doc)
    if blockers:
        return jsonify(ok=False, message="；".join(blockers)), 400
    if risks:
        if (getattr(g,"current_role",None) or session.get("role")) != "admin":
            abort(403)
        signer = URLSafeTimedSerializer(app.secret_key, salt="compose-risk-v1")
        intent = [project, sha256(spec.encode()).hexdigest(), session["csrf"]]
        try:
            confirmed = signer.loads(request.form.get("approval",""), max_age=300) == intent
        except BadData:
            confirmed = False
        if not confirmed or (request.form.get("confirm_project") or "").strip() != project:
            return jsonify(ok=False, message="请核对以下权限并输入完整项目名后确认部署。",
                           risks=risks, project=project, approval=signer.dumps(intent)), 409

    # Extract first published host port if any (0 for host-network or zero-port worker stacks)
    first_port = 0
    for sdef in doc["services"].values():
        for p in (sdef.get("ports") or []):
            if isinstance(p, dict) and str(p.get("published", "")).isdigit():
                first_port = int(p["published"])
                break
            if isinstance(p, str):
                parts = p.split("/")[0].split(":")
                if len(parts) >= 2 and parts[-2].strip().isdigit():
                    first_port = int(parts[-2].strip())
                    break
        if first_port:
            break

    formatted_spec = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    with operations:
        with status_db() as conn:
            if conn.execute("SELECT 1 FROM managed WHERE project=?", (project,)).fetchone():
                return jsonify(ok=False, message=f"项目「{project}」已存在，请更换项目名或前往项目详情编辑。"), 409
        client = None
        try:
            client = docker.from_env(timeout=15)
            if request.form.get("store_mode")=="advanced":
                try:
                    with status_db() as conn:
                        busy = host_ports.reserved(client,conn)
                        arch=store_compose._norm_arch(client.info()["Architecture"])
                        for svc in doc["services"].values():
                            if svc.get("image") and not svc.get("build"):
                                with status_db() as cache:
                                    check=store_arch.on_demand(cache,client,svc["image"],arch)
                                if check["status"]=="error":
                                    return jsonify(ok=False,message=check["detail"]),409
                    store_environment.verify_advanced(client,doc,busy,store_preferences()["root"])
                except (ValueError,OSError) as error:
                    return jsonify(ok=False,message="高级安装环境检查失败："+str(error)[:180]),409
            if client.containers.list(all=True, filters={"label": "com.docker.compose.project=" + project}):
                return jsonify(ok=False, message=f"已存在同名 Docker 项目「{project}」的容器，请更换项目名。"), 409
        except docker.errors.DockerException as exc:
            app.logger.warning("Compose 项目检查失败 %s %s",project,type(exc).__name__)
            return jsonify(ok=False,message="无法连接 Docker 引擎，请检查连接后重试。"),503
        finally:
            if client:
                client.close()
        try:
            deploy(project, first_port or None, formatted_spec, pull=True, remove_orphans=True)
        except Exception as exc:
            app.logger.warning("Compose 部署失败 %s %s",project,type(exc).__name__)
            err = str(exc).strip() or "Compose 部署失败"
            return jsonify(ok=False, message=f"Compose 部署失败：{err[:360]}"), 400
        with status_db() as conn:
            conn.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)", (project, first_port, formatted_spec))
        try:
            automation_ops.record_audit(
                data, session.get("username", "admin"), "compose", "deploy", project, "ok",
                f"services={','.join(doc['services'].keys())}; port={first_port}",
            )
        except Exception:
            pass
    return jsonify(
        ok=True,
        project=project,
        url=url_for("project_detail", project=project) + "?from=store",
        message=f"Compose 项目「{project}」已部署成功！",
    )


@app.post("/store/import")
def import_online_template():
    source = request.form.get("source", "")
    path = request.form.get("path", "")
    try:
        if source == "fnos":
            with status_db() as conn:
                candidates = conn.execute("""SELECT i.paths,m.meta FROM store_index i
                                            JOIN store_metadata m USING(source,name)
                                            WHERE i.source='fnos'""").fetchall()
                version = next((json.loads(meta).get("version") for paths,meta in candidates
                                if path in json.loads(paths)), None)
            meta, service = fetch_template(source, path, version)
        else:
            meta, service = fetch_template(source, path)
    except OSError:
        flash("暂时无法读取上游模板，请稍后重试。", "error")
        return redirect("/#store")
    except (ValueError, TypeError, AttributeError, yaml.YAMLError) as error:
        reason = str(error) if isinstance(error, ValueError) else "模板格式无法解析"
        if source in {"1panel", "casaos", "fnos", "curated"}:
            with status_db() as conn:
                conn.execute("INSERT OR REPLACE INTO store_modes VALUES(?,?,?)",
                             (source, path, getattr(error, "install_mode", "blocked")))
                conn.execute("INSERT OR REPLACE INTO store_compatibility VALUES(?,?,?,?)",
                             (source, path, reason, int(time.time())))
        route = getattr(error, "install_mode", "blocked")
        if route in ("advanced","native"):
            flash("请在应用商店核对配置，尚未部署。","info")
            return redirect("/?store_mode=" + route + "#store")
        else:
            flash(f"模板检查未通过：{reason}。尚未部署容器。", "error")
        return redirect("/#store")
    key = source + "-" + meta["name"].lower().replace("_", "-")
    with status_db() as conn:
        conn.execute("DELETE FROM store_compatibility WHERE source=? AND path=?", (source,path))
        conn.execute("INSERT OR REPLACE INTO online_templates VALUES(?,?,?,?)",
                     (key, {"1panel":"1Panel","casaos":"CasaOS 在线","fnos":"飞牛社区","curated":"精选源"}.get(source, source),
                      json.dumps(meta), yaml.safe_dump(service)))
    return redirect(url_for("home", configure=key, _anchor="store"))


@app.post("/install/<key>")
def install(key):
    entry = store_entries().get(key)
    if entry is None:
        abort(404)
    meta, spec, _ = entry
    if meta.get("problem"):
        abort(400,meta["problem"])

    with operations, status_db() as conn:
        project = "center-" + key
        if (key.startswith("custom-") or request.headers.get("X-Store-Preview")=="required") and not request.form.get("preview_only") and not request.form.get("preview_id"):
            abort(409,"自定义模板必须先执行安装预检")
        existing = conn.execute("SELECT 1 FROM managed WHERE project=?", (project,)).fetchone()
        if existing:
            abort(409,"此项目已安装，请从导航页打开或在工作台管理。")
        client = docker.from_env()
        try:
            if client.containers.list(all=True, filters={"label":"com.docker.compose.project="+project}):
                abort(409,"检测到同名项目的容器，请先在工作台检查上次部署状态。")
            try:
                used = host_ports.reserved(client,conn)
            except RuntimeError as error:
                abort(409,str(error))
        finally:
            client.close()
        count = len(meta.get("endpoints",[])) or 1
        req_bind = request.form.get("bind_mode", "")
        bind = req_bind if req_bind in ("127.0.0.1", "0.0.0.0") else (os.getenv("APP_BIND_IP") or "127.0.0.1")
        for attempt in range(4):
            try:
                fields = host_ports.assign(request.form,count,used)
                store_smart.generate(meta,fields,app.secret_key,project)
                port = int(fields["port"])
                resolved = spec
                if meta.get("stack"):
                    resolved = configured_stack(meta,yaml.safe_load(spec),fields,port,bind,app_key=key)
                elif meta.get("target"):
                    resolved = configured_spec(meta,yaml.safe_load(spec),fields,port,bind,app_key=key)
                elif "${APP_BIND_IP:-127.0.0.1}" in resolved and req_bind in ("127.0.0.1", "0.0.0.0"):
                    resolved = resolved.replace("${APP_BIND_IP:-127.0.0.1}", req_bind)
            except ValueError as error:
                abort(400,str(error))
            try:
                adaptations=[]
                seeds={}
                if (request.form.get("preview_only") or request.form.get("preview_id")) and not key.startswith("custom-"):
                    import platform
                    draft=yaml.safe_load(resolved)
                    if isinstance(draft,dict) and isinstance(draft.get("services"),dict):
                        adaptations=store_plan.adapt(draft,store_arch.snapshot(conn,int(time.time()))[1],
                            store_compose._norm_arch(platform.machine()),
                            allow_mirror=request.form.get("allow_arm_mirror")=="1")
                        if any(isinstance(v,dict) and v.get("_image_default")
                               for svc in draft["services"].values() for v in svc.get("volumes") or []):
                            from contextlib import closing
                            try:
                                with closing(docker.from_env(timeout=15)) as engine:
                                    adaptations.extend(store_smart.fill_configs(draft,engine,seeds))
                            except ValueError as exc:
                                abort(400,str(exc))
                        if adaptations:
                            resolved=yaml.safe_dump(draft,sort_keys=False,allow_unicode=True)
                if not (request.form.get("preview_only") or request.form.get("preview_id")) and any(
                        value=="@image" for value in fields.values()):
                    abort(400,"读取镜像配置必须先预检")
                risks, blockers = deployment_review(yaml.safe_load(resolved))
                if risks or blockers:
                    abort(409,"请在 Compose 中核对配置："+"；".join(blockers or risks))
                allocated = [fields["port" if not i else "port_"+str(i)] for i in range(count)]
                signature = hmac.new(session["csrf"].encode(),json.dumps([key,allocated,resolved]).encode(),"sha256").hexdigest()
                if request.form.get("preview_id") and request.form["preview_id"] != signature:
                    abort(409,"模板或安装配置已变化，请重新预检")
                if request.form.get("preview_only") or request.form.get("preview_id"):
                    import platform
                    arch = store_compose._norm_arch(platform.machine())
                    doc = yaml.safe_load(resolved)
                    report = store_compose.run_preflight(doc, host_ports=allocated, mount_paths=[],
                                                         data_dir=data, host_arch=arch)
                    from contextlib import closing
                    for note in adaptations:
                        report["checks"].append(dict(item="安装适配",status="warn",detail=note))
                    with closing(docker.from_env(timeout=15)) as engine:
                        for service in doc["services"].values():
                            with status_db() as cache:
                                check = store_arch.on_demand(cache,engine,service["image"],arch)
                            report["checks"].append(check)
                            if check["status"] == "error":
                                report["ready"] = False
                            for mount in service.get("volumes",[]):
                                if isinstance(mount,dict) and mount.get("type")=="bind":
                                    try:
                                        check=store_compose.inspect_bind(engine,mount["source"],mount.get("read_only",False),mount.get("target"))
                                        report["checks"].append(check)
                                        if check["status"]=="error":
                                            report["ready"]=False
                                    except (docker.errors.DockerException, OSError, ValueError) as error:
                                        report["checks"].append(dict(item=mount["source"],status="error",
                                            detail=str(error) if isinstance(error,ValueError) else "无法检查宿主机目录"))
                                        report["ready"]=False
                    if report["ready"]:
                        try:
                            with tempfile.TemporaryDirectory() as directory:
                                file=Path(directory)/"compose.yaml"
                                file.write_text(resolved,encoding="utf-8")
                                cli(["compose","-p",project,"-f",str(file),"config","--quiet","--no-env-resolution"],port=port,timeout=15)
                            report["checks"].append(dict(item="Compose",status="ok",detail="最终配置模拟校验通过"))
                        except (RuntimeError,OSError,subprocess.SubprocessError):
                            report["ready"]=False
                            report["checks"].append(dict(item="Compose",status="error",detail="最终配置校验失败，请核对 Compose 版本、配置和依赖"))
                    if request.form.get("preview_only"):
                        return jsonify(**report,ports=allocated,preview_id=signature)
                    if not report["ready"]:
                        detail = next((c["detail"] for c in report["checks"] if c["status"] == "error"), "")
                        abort(409,"部署条件已变化，请重新预检。"+detail)
                if seeds:
                    try:
                        with closing(docker.from_env(timeout=15)) as engine:
                            store_smart.initialize(engine,doc,seeds,project)
                        resolved=yaml.safe_dump(doc,sort_keys=False,allow_unicode=True)
                    except (ValueError,OSError,docker.errors.DockerException):
                        abort(409,"无法初始化独立配置卷，请使用已有文件路径")
                deploy(project, port, resolved, pull=False)
                break
            except subprocess.TimeoutExpired:
                abort(409,"部署等待超时，请先在工作台核对容器状态和日志，避免重复安装。")
            except (RuntimeError, OSError) as error:
                if not request.form.get("preview_id") and request.form.get("auto_ports")=="1" and attempt<3 and any(
                        word in str(error).lower() for word in ("port is already allocated","address already in use","failed to bind host port")):
                    continue
                abort(409,install_failure(error))
        conn.execute("INSERT INTO managed VALUES(?,?,?)",(project,port,resolved))
    assigned = "、".join(fields["port" if not i else "port_"+str(i)] for i in range(count))
    flash("应用安装完成，宿主机端口为 "+assigned, "success")
    return redirect("/#store")
import threading
import time
from urllib.request import Request, urlopen
from sources import portable_sources
from updates import recover_verified_image, check, check_error, classify_error, cli, remote_config_digest, version_tags
import update_policy
import smart_updates as smart
import update_recovery as healing
import store_compose
import store_precheck
import store_routes
import store_arch
import store_plan
def store_preferences():
    if not hasattr(g, "store_planning"):
        g.store_planning={**store_plan.DEFAULTS,**load_store_sync_state().get("planning",{})}
    return g.store_planning


def store_env_default(key,value):
    if value or key not in ("PUID","PGID","TZ","TIMEZONE"):
        return value
    return store_preferences()["timezone" if key in ("TZ","TIMEZONE") else key.lower()]


import secrets as store_secrets
import store_smart
app.jinja_env.globals.update(store_copy_directory=store_plan.copy_directory,store_config_target=store_smart.config_target,store_nonce=lambda:store_secrets.token_hex(16),store_preferences=store_preferences,store_directory=store_plan.directory,store_mount_kind=store_plan.mount_kind,
                             store_env_default=store_env_default)
import store_environment
import store_repair
import curated_store, ai_assistant
from project_updates import image_spec, pin_snapshot, service_containers
from project_backups import MountError, apply_snapshot, backup_targets, export_bundle, quiesce, stage_bundle, validated_snapshot, verify_database, write_snapshot

operations = threading.Lock()
terminal_lock = threading.RLock()
terminals = {}
worker_started = False
worker_lock = threading.Lock()


def status_db():
    conn = db()
    conn.executescript(store_arch.DDL+"""
    CREATE TABLE IF NOT EXISTS managed(project TEXT PRIMARY KEY, port INTEGER, spec TEXT);
    CREATE TABLE IF NOT EXISTS favorites(project TEXT PRIMARY KEY, category TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS compose_releases(project TEXT PRIMARY KEY, source TEXT NOT NULL, pinned TEXT NOT NULL, backup_key TEXT NOT NULL, phase TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS draft_bases(project TEXT PRIMARY KEY, digest TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS compose_drafts(project TEXT PRIMARY KEY, spec TEXT NOT NULL, revision INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS store_environment(
        source TEXT,path TEXT,checked INTEGER,state TEXT,detail TEXT,PRIMARY KEY(source,path));
    CREATE TABLE IF NOT EXISTS store_rule_runs(revision TEXT PRIMARY KEY, finished INTEGER);
    CREATE TABLE IF NOT EXISTS repair_events(id INTEGER PRIMARY KEY, ts INTEGER, source TEXT, name TEXT, action TEXT);
    CREATE TABLE IF NOT EXISTS store_modes(source TEXT,path TEXT,mode TEXT,PRIMARY KEY(source,path));
    CREATE TABLE IF NOT EXISTS store_batches(
        id INTEGER PRIMARY KEY AUTOINCREMENT, started INTEGER, automatic INTEGER, total INTEGER,
        finished INTEGER DEFAULT 0, error TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS store_results(
        batch INTEGER, identity TEXT, name TEXT, source TEXT, status TEXT, category TEXT, reason TEXT,
        PRIMARY KEY(batch, identity));
    CREATE TABLE IF NOT EXISTS store_compatibility(source TEXT,path TEXT,reason TEXT,checked_at INTEGER,PRIMARY KEY(source,path));
    CREATE TABLE IF NOT EXISTS store_index(source TEXT, name TEXT, paths TEXT, PRIMARY KEY(source,name));
    CREATE TABLE IF NOT EXISTS store_metadata(source TEXT, name TEXT, meta TEXT, PRIMARY KEY(source,name));
    CREATE TABLE IF NOT EXISTS online_templates(key TEXT PRIMARY KEY, source TEXT, meta TEXT, spec TEXT);
    CREATE TABLE IF NOT EXISTS backup_settings(project TEXT PRIMARY KEY, db_container TEXT, db_name TEXT, auto INTEGER, state TEXT);
    CREATE TABLE IF NOT EXISTS backup_plans(project TEXT PRIMARY KEY, hours INTEGER NOT NULL, keep_count INTEGER NOT NULL, alert INTEGER NOT NULL, next_run INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS restore_used(nonce TEXT PRIMARY KEY,used INTEGER);
    CREATE TABLE IF NOT EXISTS backups(project TEXT, key TEXT, created INTEGER, kind TEXT, PRIMARY KEY(project,key));
    CREATE TABLE IF NOT EXISTS registry_settings(host TEXT PRIMARY KEY, token_host TEXT NOT NULL, has_login INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS stack_image_selection(project TEXT PRIMARY KEY, services TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS project_image_checks(project TEXT NOT NULL, service TEXT NOT NULL, reference TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL, checked_at INTEGER NOT NULL, PRIMARY KEY(project,service));
    CREATE TABLE IF NOT EXISTS stack_updates(project TEXT PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'manual', state TEXT NOT NULL DEFAULT '未检查', rollback_spec TEXT, rollback_source TEXT, notified TEXT, notification TEXT);
    CREATE TABLE IF NOT EXISTS policies(name TEXT PRIMARY KEY, mode TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS checks(name TEXT PRIMARY KEY, state TEXT, detail TEXT, successful INTEGER, notified TEXT);
    """)
    takeover.schema(conn)
    compose_governance.ensure_schema(conn)
    return conn


def managed_project(conn, container):
    project = container.labels.get("com.docker.compose.project", "")
    return conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()


def deploy(project, port, spec, pull, offline=False, remove_orphans=False, selected=(), expected=None):
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "compose.yaml"
        file.write_text(spec, encoding="utf-8")
        args = ["compose", "-p", project, "-f", str(file)]
        cli(args + ["config", "--quiet"], port=port, timeout=30)
        if pull:
            hub.stage("拉取选中的镜像")
            services_doc = (yaml.safe_load(spec) or {}).get("services") or {}
            target_names = list(selected) if selected else list(services_doc.keys())
            target_imgs = []
            for sname in target_names:
                sdef = services_doc.get(sname)
                img = str((sdef or {}).get("image") or "").strip() if isinstance(sdef, dict) else ""
                if img and "$" not in img:
                    target_imgs.append(img)
            pull_services = selected
            if expected and smart.batch.get() and len(target_imgs) == len(target_names):
                from contextlib import closing
                with closing(docker.from_env()) as local_engine:
                    pull_services = [n for n in target_names
                                     if not smart.reusable(local_engine, services_doc[n]["image"], expected.get(n))]
                    target_imgs = [services_doc[n]["image"] for n in pull_services]
            accelerated_ok = bool(target_names) and (bool(target_imgs) or pull_services == []) and all(
                bool(net_accel.pull_candidates(img)) for img in target_imgs)
            if accelerated_ok:
                try:
                    for img in dict.fromkeys(target_imgs):
                        cli(["pull", img], port=port, timeout=300)
                except Exception:
                    accelerated_ok = False
            if not accelerated_ok:
                cli(args + ["pull", *pull_services], port=port, timeout=300)
        if expected:
            client = docker.from_env()
            try:
                services = yaml.safe_load(spec)["services"]
                for service, digest in expected.items():
                    reference = services[service]["image"]
                    image = client.images.get(reference)
                    current, resolved = check(SimpleNamespace(image=image), reference)
                    if resolved != digest:
                        raise RuntimeError("目标摘要变化，请重新预览")
                    if current != "已是当前版本":
                        image = recover_verified_image(client, reference, digest, check)
                        if not image:
                            raise RuntimeError("拉取的镜像与预览摘要不一致")
                    smart.remember(reference, digest, image)
            finally:
                client.close()
        up = args + ["up", "-d", "--wait", "--wait-timeout", "90"]
        if remove_orphans:
            up += ["--remove-orphans"]
        if offline or selected or expected:
            up += ["--pull", "never"]
        if selected:
            up += ["--no-deps", *selected]
        hub.stage("重建服务并等待就绪" if not offline else "恢复原镜像并等待就绪")
        cli(up, port=port, timeout=300)


def telegram_config():
    if os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        return [os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]]
    path = data / "telegram.json"
    return json.loads(path.read_text()) if path.exists() else None


def send_telegram(message):
    config = telegram_config()
    if not config:
        return False
    token, chat = config
    req = Request("https://api.telegram.org/bot"+token+"/sendMessage",
                  data=json.dumps({"chat_id":chat,"text":message}).encode(),
                  headers={"Content-Type":"application/json"})
    with urlopen(req,timeout=10) as response:
        if not json.load(response).get("ok"):
            raise RuntimeError("Telegram 投递失败")
    return True


@app.post("/update-center/telegram")
def telegram_settings():
    import re
    path = data / "telegram.json"
    if request.form.get("test"):
        try:
            sent = send_telegram(f"{brand.APP_NAME} · 更新中心通知测试")
        except Exception:
            abort(409,"发送失败，请检查机器人令牌、聊天 ID 和网络")
        if not sent:
            abort(409,"请先配置 Telegram")
        return jsonify(message="测试消息已发送")
    if os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"):
        abort(409,"通知由容器环境变量管理")
    if request.form.get("disable"):
        path.unlink(missing_ok=True)
        return jsonify(message="Telegram 已关闭")
    token,chat = request.form["token"].strip(),request.form["chat"].strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,100}",token) or not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]+",chat):
        abort(400,"请检查机器人令牌和聊天 ID")
    with tempfile.NamedTemporaryFile(dir=data,delete=False,mode="w") as tmp:
        json.dump([token,chat],tmp)
    os.replace(tmp.name,path)
    return jsonify(message="Telegram 已配置")


def notify(message):
    if getattr(hub.local,"report",None):
        return False
    event = ("backup" if "备份失败" in message else "failure" if "失败" in message else
             "rollback" if "回滚" in message else
             "complete" if ("更新完成" in message or "已完成自动更新" in message or "已完成更新" in message) else "available")
    results = delivery.send(sys.modules[__name__],event,message)
    if results and not any(results.values()):
        raise RuntimeError("通知投递失败")
    return any(results.values())


def inspect_one(conn, container, action, client=None):
    name = container.name
    managed = managed_project(conn, container)
    mode = conn.execute("SELECT mode FROM policies WHERE name=?", (name,)).fetchone()
    mode = mode[0] if mode else "manual"
    if managed and len(yaml.safe_load(managed[2])["services"]) != 1:
        managed = None
    if managed and action in {"upgrade", "scheduled"} and compose_recovery_pending(conn, managed[0]):
        if action == "upgrade":
            abort(409, "请先恢复未完成的 Compose 变更。")
        return "等待 Compose 回滚"
    if action == "upgrade" and (not managed or mode == "locked"):
        abort(409, "仅可升级已受管且未锁定的单服务项目")
    scan = discovery.scan_info(conn, container)
    if scan["skip"]:
        return scan["skip"]
    if client and discovery.backing_off(conn, container):
        return "等待重试"
    previous = conn.execute("SELECT successful,notified FROM checks WHERE name=?", (name,)).fetchone() or (0, "")
    successful, notified = previous
    detail = hold = ""
    try:
        state, digest = check(container, force_remote=True) if scan["mode"] == "remote" else check(container)
        successful = int(time.time())
        checked_ref = container.attrs["Config"].get("Image", "")
        smart.observe(conn, container, checked_ref, state, digest)
        if action == "scheduled":
            conn.commit()  # Release the evidence write lock before backup and image I/O.
        if action == "scheduled" and state == "有更新":
            hold = "缺少目标摘要" if not digest else smart.gate(update_policy.load_policy(data), container, data,
                              smart.evidence(conn, container, checked_ref))
            hold = hold or healing.blocked(data, name, checked_ref, digest)
            if hold:
                detail = hold
        if not hold and client and action == "scheduled" and state == "有更新" and not managed and digest and mode != "locked":
            adopted = conn.execute("SELECT project FROM adopted WHERE cid=? AND name=?", (container.id,name)).fetchone()
            policy = update_policy.load_policy(data)
            if adopted and policy.get("auto_adopted") and not takeover.blocked(container):
                project = adopted[0]
                row = takeover.entry(conn, project)
                ref = row[2]
                owner = container.labels.get("com.docker.compose.project", "")
                tag = update_policy._extract_tag_from_ref(ref) or "latest"
                if (ref == container.attrs["Config"]["Image"] and
                    update_policy.can_auto_update(policy,conn,name,project=owner or project,current_ref=ref,
                        target_tag=tag,now_dt=update_policy.panel_now(data))[0]):
                    state = "更新失败"
                    plan = dict(tags={"container":tag}, digests={"container":digest}, ids={"container":container.id},
                                base=sha256(takeover.source(row).encode()).hexdigest(), inspect=takeover.fingerprint(container))
                    result = takeover.update(sys.modules[__name__],conn,client,project,plan)
                    state = "更新完成" if result=="更新完成" else "更新失败"
                    detail = "" if state=="更新完成" else str(result)[:200]
                    hub.record_external(sys.modules[__name__],conn,project,action,state if not detail else state+" · "+detail,name)
        scheduled_allowed = False
        if not hold and state == "有更新" and managed and action == "scheduled" and not takeover.privileged(container):
            policy = update_policy.load_policy(data)
            managed_auto = (mode == "auto") or (
                mode != "locked" and policy.get("auto_update_enabled") and policy.get("auto_managed", True)
            )
            if managed_auto:
                c_ref = str((container.attrs.get("Config") or {}).get("Image") or "")
                c_tag = update_policy._extract_tag_from_ref(c_ref) or "latest"
                scheduled_allowed, _ = update_policy.can_auto_update(
                    policy, conn, name, project=managed[0], current_ref=c_ref,
                    target_tag=c_tag, update_kind="same", now_dt=update_policy.panel_now(data))
        if state == "有更新" and managed and (action == "upgrade" or scheduled_allowed):
            state = "更新失败"
            service, config = next(iter(yaml.safe_load(managed[2])["services"].items()))
            image = config["image"].split("/")[-1]
            tag = image.rsplit(":",1)[1] if ":" in image else "latest"
            plan = dict(tags={service:tag},digests={service:digest},ids={service:container.id},
                        base=sha256(managed[2].encode()).hexdigest())
            from contextlib import closing
            with closing(docker.from_env()) as engine:
                outcome = stack_action(conn,engine,managed[0],"upgrade",plan=plan)
            if outcome!="更新完成":
                raise RuntimeError(outcome)
            state = outcome
        event = state + digest
        vc_prev = discovery.cached_entry(conn, container.id)
        vc_notified = vc_prev[3] if vc_prev else ""
        if state == "有更新" and mode == "locked":
            pass
        elif state in ("有更新", "更新完成") and event != notified and not (state == "有更新" and vc_notified == event):
            img_ref = str((container.attrs.get("Config") or {}).get("Image") or name)
            if state == "有更新":
                msg = f"{img_ref} 有新版本，请查看是否需要更新（容器 {name} · LyDeck 镜像监测）"
            elif state == "更新完成":
                msg = f"容器 {name}（{img_ref}）已完成自动更新并正常运行"
            else:
                msg = f"容器 {name}（{img_ref}）：{state}"
            if notify(msg):
                notified = event
                if state == "有更新":
                    conn.execute("UPDATE version_cache SET notified=? WHERE cid=?", (event, container.id))
    except Exception as error:
        if not locals().get("state"):
            state = "检查失败"
            detail = check_error(error)
        else:
            detail = str(error)[:500] if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
        if state == "更新失败":
            try:
                notify(name + "：更新失败")
            except Exception:
                pass
    if managed and state in {"更新完成","更新失败"}:
        hub.record_external(sys.modules[__name__],conn,managed[0],action,
                            state if state=="更新完成" else state+" · "+hub.reason(detail),name)
    if state == "更新完成":
        discovery.cache(conn)
        conn.execute("DELETE FROM version_cache WHERE cid=?", (container.id,))
        discovery.wake.set()
    discovery.reflect(conn, container, state, detail)
    conn.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?)", (name,state,detail,successful,notified))
    conn.commit()
    return "跳过 · " + hold if hold else state


@app.post("/updates/<action>")
def update_action(action):
    if action not in {"policy", "check", "upgrade"}:
        abort(404)
    client = docker.from_env()
    try:
        with operations, status_db() as conn:
            c = client.containers.get(request.form["name"])
            if action == "policy":
                mode = request.form["mode"]
                if mode not in {"locked", "manual", "auto"} or mode == "auto" and not managed_project(conn,c):
                    abort(400)
                conn.execute("INSERT OR REPLACE INTO policies VALUES(?,?)",(c.name,mode))
                flash("镜像更新策略已保存。", "success")
            else:
                state = inspect_one(conn,c,action)
                flash(state, "error" if "失败" in state else "success")
    finally:
        client.close()
    return redirect("/")


def backup_configuration(conn, project):
    return conn.execute(
        "SELECT db_container,db_name,auto FROM backup_settings WHERE project=?", (project,)
    ).fetchone() or ("", "", False)


def backup_root(project):
    import re
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("项目名称无效")
    root = data / "backups" / project
    if root.is_symlink():
        raise ValueError("项目备份目录不能是符号链接")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    return root


def record_snapshot(conn, engine, project, root, mounts, db_container, database, kind):
    key = write_snapshot(engine, root, mounts, db_container, database, allow_empty=kind in {"镜像更新前", "Compose 应用前"})
    conn.execute("INSERT INTO backups VALUES(?,?,?,?)", (project, key, int(time.time()), kind))
    conn.commit()
    return key


def read_bound(raw, low, high):
    if not raw.isascii() or not raw.isdecimal() or not low <= int(raw) <= high:
        raise ValueError(f"请输入 {low} 到 {high} 之间的整数")
    return int(raw)


def bundle_secret():
    key = data / "backup-bundle.key"
    if not key.exists():
        with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(os.urandom(32))
    secret = key.read_bytes()
    if len(secret) != 32:
        raise ValueError("备份包签名密钥无效")
    return secret


def prune_backups(conn, project, root):
    import re
    import shutil
    plan = conn.execute("SELECT keep_count FROM backup_plans WHERE project=?", (project,)).fetchone()
    if not plan:
        return
    obsolete = conn.execute(
        "SELECT key FROM backups WHERE project=? ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET ?",
        (project, plan[0]),
    ).fetchall()
    protected = conn.execute("SELECT backup_key FROM compose_releases WHERE project=?", (project,)).fetchone()
    for (key,) in obsolete:
        if protected and key == protected[0]:
            continue
        folder = root / key
        if not re.fullmatch(r"[a-f0-9]{32}", key) or folder.is_symlink():
            continue
        try:
            if folder.exists():
                shutil.rmtree(folder)
        except OSError:
            app.logger.warning("备份保留清理失败：%s", project)
            continue
        conn.execute("DELETE FROM backups WHERE project=? AND key=?", (project,key))
    conn.commit()


def backup_failed(conn, project, kind):
    set_backup_state(conn, project, f"{kind}备份失败")
    plan = conn.execute("SELECT alert FROM backup_plans WHERE project=?", (project,)).fetchone()
    if plan and plan[0]:
        try:
            if not notify(f"项目 {project} {kind}备份失败，请检查挂载目录权限与磁盘剩余空间"):
                app.logger.warning("未配置备份通知渠道：%s", project)
        except Exception:
            app.logger.warning("备份失败通知投递失败：%s", project)


@app.get("/backups/download")
def download_backup():
    import tempfile
    import tarfile
    project, key = request.args.get("project", ""), request.args.get("snapshot", "")
    with operations, status_db() as conn:
        if not conn.execute("SELECT 1 FROM backups WHERE project=? AND key=?", (project,key)).fetchone():
            abort(404)
        stream = tempfile.TemporaryFile(dir=data)
        try:
            export_bundle(backup_root(project), key, project, bundle_secret(), stream)
            stream.seek(0)
        except (OSError, ValueError, tarfile.TarError):
            stream.close()
            abort(409, "无法读取备份包")
    response = send_file(stream, mimetype="application/x-tar", as_attachment=True,
                         download_name=f"{project}-{key}.tar")
    response.headers["Cache-Control"] = "no-store"
    return response


def run_due_backups(now):
    with status_db() as conn:
        due = [project for (project,) in conn.execute(
            "SELECT project FROM backup_plans WHERE hours>0 AND next_run<=?", (now,))]
    for project in due:
        with operations, status_db() as conn:
            plan = conn.execute("SELECT hours,next_run FROM backup_plans WHERE project=?", (project,)).fetchone()
            if not plan or not plan[0] or plan[1] > now:
                continue
            conn.execute("UPDATE backup_plans SET next_run=? WHERE project=?", (now + plan[0]*3600,project))
            conn.commit()
            managed = conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                continue
            try:
                engine = docker.from_env()
            except Exception:
                backup_failed(conn, project, "定时")
                continue
            try:
                make_backup(conn, engine, managed, "定时")
            except Exception:
                app.logger.warning("定时备份失败：%s", project)
            finally:
                engine.close()


def backup_schedule():
    while True:
        try:
            run_due_backups(int(time.time()))
        except Exception:
            app.logger.exception("检查备份计划失败")
        time.sleep(30)


def make_backup(conn, engine, managed, kind):
    project, _, spec = managed
    db_name, database, _ = backup_configuration(conn, project)
    try:
        containers, db_container, mounts = backup_targets(engine, project, spec, db_name, database)
        root = backup_root(project)
        with quiesce(containers, db_container):
            key = record_snapshot(conn, engine, project, root, mounts, db_container, database, kind)
    except Exception:
        backup_failed(conn, project, kind)
        raise
    set_backup_state(conn, project, "备份完成")
    prune_backups(conn, project, root)
    return key


def set_backup_state(conn, project, state):
    conn.execute("""INSERT INTO backup_settings VALUES(?,?,?,0,?)
                    ON CONFLICT(project) DO UPDATE SET state=excluded.state""", (project, "", "", state))
    conn.commit()


def backup_before_update(conn, managed, engine):
    if not backup_configuration(conn, managed[0])[2]:
        return
    if engine:
        make_backup(conn, engine, managed, "更新前")
        return
    client = docker.from_env()
    try:
        make_backup(conn, client, managed, "更新前")
    finally:
        client.close()


def restore_scope(conn, engine, managed, key):
    project, _, spec = managed
    if not conn.execute("SELECT 1 FROM backups WHERE project=? AND key=?", (project,key)).fetchone():
        raise ValueError("恢复点不存在或不属于当前项目")
    db_name, database, _ = backup_configuration(conn, project)
    containers, db_container, mounts = backup_targets(engine, project, spec, db_name, database)
    root = backup_root(project)
    selected = validated_snapshot(root, key, mounts, db_container, database)
    affected = sorted(c.name for c in containers.values() if c.status == "running" and
                      (db_container is None or c.id != db_container.id))
    identity = [project, key, spec, selected[1], sorted(c.id for c in containers.values()),
                db_container.id if db_container is not None else None, affected, session["csrf"]]
    digest = sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
    return SimpleNamespace(containers=containers, db=db_container, database=database, mounts=mounts,
                           selected=selected, root=root, affected=affected, digest=digest)


def restore_signer():
    return URLSafeTimedSerializer(app.secret_key, salt="restore-preview")


@app.post("/backups/preview")
def restore_preview():
    project, key = request.form["project"], request.form["snapshot"]
    scope, error = None, ""
    try:
        with status_db() as conn:
            managed = conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()
            if not managed:
                abort(404)
            engine = docker.from_env()
            try:
                scope = restore_scope(conn, engine, managed, key)
            finally:
                engine.close()
    except ValueError as exc:
        error = str(exc)
    except (OSError, docker.errors.DockerException, RuntimeError):
        error = "无法读取容器或备份，请核对连接和文件权限"
    return render_template("restore_preview.html", project=project, key=key, scope=scope, error=error,
                           token=restore_signer().dumps([scope.digest, os.urandom(16).hex()]) if scope and not error else "",
                           panel_revision=panel_revision), (409 if error else 200), {"Cache-Control":"no-store"}


def restore_backup(conn, engine, managed, key):
    project = managed[0]
    try:
        digest, nonce = restore_signer().loads(request.form.get("preview",""), max_age=900)
    except BadData:
        abort(409, "请先预检恢复点，预览有效期为 15 分钟")
    scope = restore_scope(conn, engine, managed, key)
    if digest != scope.digest:
        abort(409, "恢复范围已变化，请重新预检")
    conn.execute("DELETE FROM restore_used WHERE used < ?", (int(time.time())-1800,))
    if not conn.execute("INSERT OR IGNORE INTO restore_used VALUES(?,?)", (nonce,int(time.time()))).rowcount:
        abort(409, "本次预检已使用，请勿重复恢复")
    conn.commit()
    containers, db_container, mounts = scope.containers, scope.db, scope.mounts
    root, selected, database = scope.root, scope.selected, scope.database
    state = "恢复完成"
    with quiesce(containers, db_container):
        safety_key = record_snapshot(conn, engine, project, root, mounts, db_container, database, "恢复前")
        safety = validated_snapshot(root, safety_key, mounts, db_container, database)
        try:
            apply_snapshot(engine, *selected, db_container)
        except Exception:
            state = "恢复失败，已还原恢复前数据"
            try:
                apply_snapshot(engine, *safety, db_container)
            except Exception:
                state = "恢复失败，需使用恢复前备份"
    set_backup_state(conn, project, state)
    prune_backups(conn, project, root)
    return state


def feedback_tone(message):
    if any(fragment in message for fragment in ("失败","无效","不支持","没有","请先","锁定")):
        return "error"
    return "success"


@app.post("/backups/<action>")
def project_backup_action(action):
    if action not in {"policy", "plan", "create", "restore", "import"}:
        abort(404)
    if action == "restore" and request.form.get("confirm") != "yes":
        abort(400, "请确认使用快照覆盖项目数据")
    project = request.form["project"]
    with operations, status_db() as conn:
        managed = conn.execute("SELECT project,port,spec FROM managed WHERE project=?", (project,)).fetchone()
        if not managed:
            abort(404)
        engine = docker.from_env()
        try:
            if action == "policy":
                database = request.form.get("db_name", "").strip()
                container = request.form.get("db_container", "").strip()
                auto = request.form.get("auto") == "yes"
                if database or container:
                    verify_database(database)
                    container = engine.containers.get(container).name
                conn.execute("""INSERT INTO backup_settings VALUES(?,?,?,?,?)
                             ON CONFLICT(project) DO UPDATE SET db_container=excluded.db_container,
                             db_name=excluded.db_name,auto=excluded.auto""",
                             (project, container, database, auto, ""))
                message = "备份设置已保存"
            elif action == "plan":
                hours = read_bound(request.form.get("hours", "0"), 0, 8760)
                keep = read_bound(request.form.get("keep", "7"), 1, 200)
                conn.execute("INSERT OR REPLACE INTO backup_plans VALUES(?,?,?,?,?)",
                             (project, hours, keep, request.form.get("alert") == "yes",
                              int(time.time()) + hours*3600 if hours else 0))
                message = "备份计划已保存"
            elif action == "import":
                stream = request.files.get("bundle")
                if stream is None:
                    raise ValueError("请选择备份包")
                root = backup_root(project)
                key = stage_bundle(root, project, bundle_secret(), stream.stream, BACKUP_BUNDLE_LIMIT)
                conn.execute("INSERT INTO backups VALUES(?,?,?,?)", (project,key,int(time.time()),"导入"))
                conn.commit()
                prune_backups(conn, project, root)
                message = "备份包已导入，可从恢复点列表选择恢复"
            elif action == "create":
                make_backup(conn, engine, managed, "手动")
                message = "备份完成"
            else:
                message = restore_backup(conn, engine, managed, request.form.get("snapshot", ""))
        except HTTPException:
            raise
        except ValueError as error:
            if action == "restore":
                abort(409, str(error))
            message = str(error)
        except Exception:
            message = "备份或恢复操作失败"
            set_backup_state(conn, project, message)
        finally:
            engine.close()
    flash(message, feedback_tone(message))
    if request.form.get("return_to") == "project":
        return redirect(url_for("project_detail", project=request.form["project"], tab="backups"))
    return redirect("/#workbench")


def stack_notice(conn, project, message, event):
    delivered = ""
    try:
        if notify(project + "：" + message):
            delivered = "已发送"
            conn.execute("UPDATE stack_updates SET notified=? WHERE project=?", (event, project))
        else:
            delivered = "未配置通知渠道"
    except Exception:
        delivered = "通知投递失败"
    conn.execute("UPDATE stack_updates SET notification=? WHERE project=?", (delivered, project))
    conn.commit()


def compose_recovery_pending(conn, project):
    return conn.execute("SELECT 1 FROM compose_releases WHERE project=? AND phase!='applied'",
                        (project,)).fetchone() is not None


IMAGE_CHECK_SKIPS = {"本地镜像", "仅本地管理", "已暂停检测", "来源待确认", "等待重试"}


def inspect_project_images(conn, project, containers, services, targets_only=False, scheduled=False):
    # Resolve preferences before dispatching workers. SQLite belongs to the caller.
    scans = {name: discovery.scan_info(conn, c) for name, c in containers.items()}
    skips = {name: info["skip"] for name, info in scans.items()}
    if scheduled and not targets_only:
        for name, container in containers.items():
            if not skips[name] and discovery.backing_off(conn, container):
                skips[name] = "等待重试"

    def inspect(name):
        reference = services[name]["image"]
        try:
            if skips.get(name):
                return name, reference, skips[name], "", ""
            if targets_only:
                digest = remote_config_digest(reference, containers[name].image.attrs)
                return name, reference, "目标已验证", digest, ""
            kwargs = {"force_remote": True} if scans[name]["mode"] == "remote" else {}
            status, digest = check(containers[name], reference, **kwargs)
            return name, reference, status, digest, ""
        except Exception as error:
            return name, reference, "检查失败", "", check_error(error)

    with ThreadPoolExecutor(max_workers=update_policy.load_policy(data).get("scan_workers", 3)) as pool:
        samples = list(pool.map(inspect, sorted(containers)))
    stamp = int(time.time())
    conn.execute("DELETE FROM project_image_checks WHERE project=?", (project,))
    for name, reference, status, observed_digest, detail in samples:
        conn.execute("INSERT INTO project_image_checks VALUES(?,?,?,?,?,?)",
                     (project, name, reference, status, detail, stamp))
        if targets_only or skips.get(name):
            continue
        smart.observe(conn, containers[name], reference, status, observed_digest)
        discovery.reflect(conn, containers[name], status, detail)
        container_name = containers[name].name
        if isinstance(container_name, str):
            conn.execute("""
                INSERT INTO checks VALUES(?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET state=excluded.state,detail=excluded.detail,
                    successful=CASE WHEN excluded.successful>0 THEN excluded.successful ELSE checks.successful END
            """, (container_name, status, detail, stamp if status != "检查失败" else 0, ""))
    return [(name, status, digest) for name, _, status, digest, _ in samples]


def stack_action(conn, engine, project, action, fields=None, plan=None):
    result = perform_stack_action(conn, engine, project, action, fields, plan)
    if action in {"scheduled","upgrade","rollback"} and not getattr(hub.local,"report",None):
        title = "、".join(plan["tags"]) if plan else "项目镜像"
        hub.record_external(sys.modules[__name__], conn, project, action, result, title)
    return result


def perform_stack_action(conn, engine, project, action, fields=None, plan=None):
    if action in {"upgrade", "scheduled", "rollback"} and compose_recovery_pending(conn, project):
        return "请先恢复未完成的 Compose 变更"
    managed = conn.execute("SELECT port,spec FROM managed WHERE project=?", (project,)).fetchone()
    if not managed or (not plan and action != "rollback" and len(yaml.safe_load(managed[1])["services"]) < 2):
        return "项目不支持整组更新"
    port, source = managed
    if plan and plan["base"] != sha256(source.encode()).hexdigest():
        return "项目配置已变化，请先重新预览"
    selected = tuple(plan["tags"]) if plan else ()
    conn.execute("INSERT OR IGNORE INTO stack_updates(project) VALUES(?)", (project,))
    mode, state, saved, saved_source, notified = conn.execute(
        "SELECT mode,state,rollback_spec,rollback_source,notified FROM stack_updates WHERE project=?",
        (project,),
    ).fetchone()
    if action == "policy":
        mode = fields.get("mode")
        if mode in {"auto", "manual", "locked"}:
            conn.execute("UPDATE stack_updates SET mode=? WHERE project=?", (mode, project))
            return "项目更新策略已保存"
        return "更新策略无效"
    if mode == "locked" and action in {"upgrade","rollback"}:
        return "项目已锁定"
    if state in {"正在更新", "正在回滚", "恢复失败"} and action not in {"rollback", "policy"}:
        return "上次项目变更未确认完成，请先回滚"
    if action == "rollback":
        if not saved:
            return "没有可用的回滚点"
        saved_selection = conn.execute("SELECT services FROM stack_image_selection WHERE project=?", (project,)).fetchone()
        selected = tuple(json.loads(saved_selection[0])) if saved_selection else ()
    current = None
    containers = {}
    elevated_service = None
    checking_access = action in ("upgrade", "rollback", "scheduled")
    try:
        containers = service_containers(engine, project, source)
        if checking_access:
            specs = yaml.safe_load(source)["services"]
            restored = yaml.safe_load(saved)["services"] if action == "rollback" else specs
            for svc in selected or containers:
                c = containers[svc]
                if not (takeover.privileged(c) or specs[svc].get("privileged") or restored[svc].get("privileged")):
                    continue
                if (action == "scheduled" or selected != (svc,) or specs[svc].get("privileged") is not True
                        or restored[svc].get("privileged") is not True
                        or not takeover.approved(conn, c, project, svc, getattr(hub.local, "privilege", None), source)):
                    return "特权服务仅允许管理员单独授权并手动更新"
                if action == "rollback":
                    before, after = dict(specs[svc]), dict(restored[svc])
                    before.pop("image", None)
                    after.pop("image", None)
                    if before != after:
                        return "特权服务回滚配置不同，已取消操作"
                elevated_service = svc
            checking_access = False
        if plan or (action == "rollback" and getattr(hub.local, "report", None)):
            for name in selected:
                c = containers[name]
                if conn.execute("SELECT 1 FROM policies WHERE name=? AND mode='locked'", (str(c.name),)).fetchone():
                    return "服务已锁定"
                if plan and plan.get("ids",{}).get(name) and c.id != plan["ids"][name]:
                    return "容器已变化，请重新预览"
                if plan and isinstance(c.status,str) and c.status != "running":
                    return "服务未运行，已取消更新"
        if action != "rollback":
            tags = {name: fields.get("tag_" + name, "").strip() for name in containers} if fields and action == "upgrade" else {}
            changed_tags = plan["tags"] if plan else {name: tag for name, tag in tags.items() if tag}
            try:
                target = image_spec(source, changed_tags)
            except (KeyError, ValueError):
                return "镜像标签无效，请检查输入。"
            services = yaml.safe_load(target)["services"]
            checking = {name: containers[name] for name in selected} if selected else containers
            results = inspect_project_images(conn, project, checking, services, targets_only=bool(plan),
                                             scheduled=action in ("check", "scheduled") and fields is None)
            changes = [(name, digest) for name, status, digest in results if status == "有更新"]
            failures = sum(status == "检查失败" for _, status, _ in results)
            if failures:
                if plan:
                    return "；".join(f"{n} · {d}" for n,d in conn.execute("SELECT service,detail FROM project_image_checks WHERE project=? AND state='检查失败'", (project,)))
                state = f"{failures} 个服务检查失败，已找到 {len(changes)} 项更新"
                conn.execute("UPDATE stack_updates SET state=? WHERE project=?", (state, project))
                return state
            skipped = [n for n, status, _ in results if status in IMAGE_CHECK_SKIPS]
            if plan and skipped:
                return "镜像检测策略已变化，已取消更新，请核对检测设置"
            if plan and {name:digest for name, _, digest in results} != plan["digests"]:
                return "标签内容已变化，请先重新预览"
            if not plan and skipped and (action == "scheduled" or not changes or action == "upgrade"):
                state = ("有更新，" if changes else "") + f"已跳过 {len(skipped)} 个服务，未执行整组更新"
                conn.execute("UPDATE stack_updates SET state=? WHERE project=?", (state, project))
                return state
            if not changes and not changed_tags:
                if all(status == "固定摘要" for _, status, _ in results):
                    state = "项目使用固定摘要"
                else:
                    state = "已是当前版本"
                conn.execute("UPDATE stack_updates SET state=? WHERE project=?", (state, project))
                return "项目已是当前版本" if state == "已是当前版本" else state
            event = json.dumps(sorted(changes))
            policy = update_policy.load_policy(data) if action == "scheduled" else None
            managed_auto = (mode == "auto") or (
                action == "scheduled" and mode != "locked" and
                bool((policy or {}).get("auto_update_enabled")) and
                bool((policy or {}).get("auto_managed", True))
            )
            if action == "scheduled" and managed_auto:
                if any(takeover.privileged(container) for container in containers.values()):
                    conn.execute("UPDATE stack_updates SET state=? WHERE project=?", ("有更新", project))
                    return "特权容器跳过自动更新"
                allowed, why = True, ""
                changed_services = dict(changes)
                for svc, container in containers.items():
                    guard_policy = policy if svc in changed_services else dict(policy, observe_hours=0)
                    hold = smart.gate(guard_policy, container, data,
                                      smart.evidence(conn, container, services[svc]["image"]))
                    hold = hold or healing.blocked(data, container.name, services[svc]["image"], changed_services.get(svc))
                    if hold:
                        return "跳过 · " + hold
                    c_ref = str((getattr(container, "attrs", None) or {}).get("Config", {}).get("Image") or "")
                    c_tag = update_policy._extract_tag_from_ref(c_ref) if c_ref else ""
                    allowed, why = update_policy.can_auto_update(
                        policy, conn, container.name, project=project, current_ref=c_ref,
                        target_tag=c_tag, now_dt=update_policy.panel_now(data))
                    if not allowed: break
                if not allowed:
                    conn.execute("UPDATE stack_updates SET state=? WHERE project=?", ("有更新", project))
                    return why
            if action == "check" or (action == "scheduled" and not managed_auto):
                conn.execute("UPDATE stack_updates SET state=? WHERE project=?", ("有更新", project))
                if event != notified and mode != "locked":
                    stack_notice(conn, project, "检测到同标签更新", event)
                return "检测到项目更新"
            if action == "scheduled":
                if any(not digest for _, status, digest in results if status != "固定摘要"):
                    return "跳过 · 仓库未提供可核验的摘要"
                plan = {"digests": {n: d for n, status, d in results if d and status != "固定摘要"}}
        if action != "rollback":
            try:
                if plan or action=="scheduled":
                    hub.stage("备份数据卷与数据库")
                    make_backup(conn, engine, (project, port, source), "镜像更新前")
                else:
                    backup_before_update(conn, managed=(project, port, source), engine=engine)
            except Exception as backup_err:
                detail_msg = str(backup_err).strip()[:100] if isinstance(backup_err, (MountError, ValueError, RuntimeError)) else ""
                message = f"更新前备份失败，更新已取消（{detail_msg}）" if detail_msg else "更新前备份失败，更新已取消"
                conn.execute("UPDATE stack_updates SET state=? WHERE project=?", (message, project))
                stack_notice(conn, project, message, message)
                return message
        hub.stage("保留原镜像与 Compose 配置")
        current = pin_snapshot(source, containers)
    except Exception:
        if checking_access or action != "rollback" or getattr(hub.local,"report",None):
            conn.execute("UPDATE stack_updates SET state=? WHERE project=?", ("检查或创建回滚点失败", project))
            return "检查或创建回滚点失败，请核对仓库和容器状态"
    if elevated_service:
        verified = service_containers(engine, project, source)[elevated_service]
        if not takeover.approved(conn, verified, project, elevated_service, hub.local.privilege, source):
            return "特权服务权限、设备或挂载已变化，请重新授权"
    rolling_back = action == "rollback"
    watch = None
    affected = {} if rolling_back else {n: containers[n] for n in (selected or containers)}
    if not rolling_back:
        try:
            watch = healing.prepare(data, affected)
        except healing.Failure as error:
            return "原服务探测失败，取消更新 · " + str(error)
    if not rolling_back:
        conn.execute("UPDATE stack_updates SET rollback_spec=?,rollback_source=?,state=? WHERE project=?",
                     (current, source, "正在更新", project))
        conn.execute("INSERT OR REPLACE INTO stack_image_selection VALUES(?,?)", (project, json.dumps(selected)))
    else:
        conn.execute("UPDATE stack_updates SET state=? WHERE project=?", ("正在回滚", project))
    conn.commit()
    try:
        deploy(project, port, saved if rolling_back else target, pull=not rolling_back, offline=rolling_back,
               **({"selected":selected} if selected else {}),
               **({"expected":plan["digests"]} if plan else {}))
        if watch:
            hub.stage("更新后观察")
            healing.observe(service_containers(engine, project, source), watch)
        if elevated_service:
            fresh = service_containers(engine, project, source)[elevated_service]
            if takeover.guard_signature(fresh.attrs) != takeover.guard_signature(containers[elevated_service].attrs):
                raise RuntimeError("privileged config mismatch")
            conn.execute("DELETE FROM privileged_grants WHERE cid=?", (containers[elevated_service].id,))
    except Exception as error:
        try:
            if current is None:
                raise RuntimeError("没有可恢复的完整运行镜像")
            deploy(project, port, current, pull=False, offline=True,
                   **({"selected":selected} if selected else {}))
            if watch:
                hub.stage("验证恢复服务")
                healing.observe(service_containers(engine, project, source), watch, restored=True)
            failure = "回滚失败，已恢复原运行镜像" if rolling_back else "更新失败，已自动恢复原运行镜像"
            failure += " · " + hub.reason(error)
            conn.execute("UPDATE stack_updates SET state=? WHERE project=?", (failure, project))
        except Exception:
            failure = "恢复失败"
            conn.execute("UPDATE stack_updates SET state=?,rollback_spec=?,rollback_source=? WHERE project=?",
                         (failure, current or saved, source if current else saved_source, project))
        if not rolling_back:
            runtime_failure = isinstance(error, healing.Failure) or any(
                k in str(error).lower() for k in ("unhealthy", "healthcheck", "exited", "oomkilled"))
            issue = str(error) if isinstance(error, healing.Failure) else hub.reason(error)
            outcome = "恢复未通过，请人工检查" if failure == "恢复失败" else ("恢复验证通过" if watch else "原项目已启动")
            for n, old in affected.items():
                if runtime_failure and n not in dict(changes) and (action == 'scheduled' or n not in changed_tags):
                    continue
                digest = (plan or {}).get("digests", dict(changes)).get(n)
                healing.record(sys.modules[__name__], old.name, services[n]["image"], digest,
                               issue, outcome, runtime_failure and (n in dict(changes) or n in changed_tags))
        stack_notice(conn, project, failure, failure)
        return failure
    if watch:
        healing.record(sys.modules[__name__], project, "", "", "", "观察通过", False)
    completed = "回滚完成" if rolling_back else "更新完成"
    conn.execute("DELETE FROM project_image_checks WHERE project=?", (project,))
    for container in containers.values():
        if isinstance(container.name, str):
            conn.execute("UPDATE checks SET state=?,detail='' WHERE name=?", ("待复查", container.name))
    conn.execute("UPDATE managed SET spec=? WHERE project=?", (saved_source if rolling_back else target, project))
    conn.execute("UPDATE stack_updates SET state=?,rollback_spec=?,rollback_source=? WHERE project=?",
                 (completed, current, source, project))
    if rolling_back:
        conn.execute("UPDATE stack_updates SET mode='manual' WHERE project=?", (project,))
    conn.commit()
    stack_notice(conn, project, completed, completed)
    return completed


def docker_registry_config():
    configured = os.getenv("DOCKER_CONFIG")
    if configured:
        return Path(configured)
    registry_config.mkdir(mode=0o700, parents=True, exist_ok=True)
    original = Path.home() / ".docker" / "config.json"
    if original.is_file() and not (registry_config / "config.json").exists():
        shutil.copyfile(original, registry_config / "config.json")
        (registry_config / "config.json").chmod(0o600)
    os.environ["DOCKER_CONFIG"] = str(registry_config)
    return registry_config


@app.route("/registries", methods=["GET", "POST"])
@app.route("/settings/advanced", methods=["GET", "POST"])
def registry_settings():
    if request.method == "POST":
        try:
            host = parse_registry_host(request.form.get("host", ""))
            if host in dockerhub.HOSTS:
                host="docker.io"
            token_value = request.form.get("token_host", "") if host!="docker.io" else ""
            token_host = parse_registry_host(token_value) if token_value.strip() else ""
            username = request.form.get("username", "").strip()
            secret = request.form.get("secret", "")
            if bool(username) != bool(secret) or len(username) > 200 or len(secret) > 8192 or (
                any(char in username for char in ":\r\n") or any(char in secret for char in "\r\n")
            ):
                raise ValueError("请同时填写有效的用户名和密码或访问令牌。")

            with operations, status_db() as conn:
                registry_args=[] if host=="docker.io" else [host]
                if request.form.get("action") == "remove":
                    existing = conn.execute("SELECT has_login FROM registry_settings WHERE host=?", (host,)).fetchone()
                    if existing and existing[0]:
                        cli(["logout", *registry_args], timeout=15)
                    conn.execute("DELETE FROM registry_settings WHERE host=?", (host,))
                    flash("仓库配置已移除。", "success")
                else:
                    if host=="docker.io" and not username:
                        raise ValueError("请填写 Docker ID 和访问令牌。")
                    if username:
                        config = docker_registry_config()
                        cli(["login", "--username", username, "--password-stdin", *registry_args],
                            timeout=20, secret_input=secret+"\n")
                        config_file = config / "config.json"
                        if config == registry_config and config_file.exists():
                            config_file.chmod(0o600)
                    conn.execute("""
                        INSERT INTO registry_settings VALUES(?,?,?)
                        ON CONFLICT(host) DO UPDATE SET token_host=excluded.token_host,
                           has_login=MAX(registry_settings.has_login,excluded.has_login)
                    """, (host, token_host, int(bool(username))))
                    flash("仓库设置已保存。", "success")
                if host=="docker.io":
                    dockerhub.clear()
                discovery.invalidate(conn,host)
            discovery.wake.set()
        except ValueError as error:
            flash(str(error), "error")
        except Exception as error:
            flash("仓库登录或保存失败。" + check_error(error) + "。", "error")
        return redirect(url_for("registry_settings"))
    with status_db() as conn:
        registries = conn.execute("SELECT host,token_host,has_login FROM registry_settings ORDER BY host").fetchall()
    return render_template("registries.html", registries=registries, panel_revision=panel_revision), 200, {"Cache-Control":"no-store"}


@app.get("/projects/<project>/image-tags")
def project_image_tags(project):
    with status_db() as conn:
        managed = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
        registries = dict(conn.execute("SELECT host,token_host FROM registry_settings"))
    if not managed:
        abort(404)
    spec = managed[0]
    services = yaml.safe_load(spec)["services"]
    engine = docker.from_env()
    try:
        containers = service_containers(engine, project, spec)
        with status_db() as conn:
            skips = {n: discovery.skipped(conn, c) for n, c in containers.items()}
        def list_service(name):
            if skips[name]:
                return name, {"tags": [], "note": skips[name]}
            try:
                tags, note = version_tags(services[name]["image"], containers[name].image.attrs, registries)
                return name, {"tags":tags, "note":note}
            except ValueError as error:
                return name, {"tags":[], "note":str(error)}
            except Exception as error:
                return name, {"tags":[], "note":check_error(error)}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = dict(pool.map(list_service, containers))
        return jsonify(results)
    except ValueError as error:
        abort(409, str(error))
    finally:
        engine.close()


def preview_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="project-image-preview")


@app.post("/projects/<project>/image-preview")
def project_image_preview(project):
    with status_db() as conn:
        row = conn.execute("SELECT spec FROM managed WHERE project=?", (project,)).fetchone()
        adopted = takeover.entry(conn,project) if not row else None
        if adopted:
            row = (takeover.source(adopted),)
    if not row:
        abort(404)
    source = row[0]
    retry_base = request.form.get("retry_base")
    if retry_base and retry_base != sha256(source.encode()).hexdigest():
        abort(409, "项目配置已变化，请重新选择版本")
    services = yaml.safe_load(source)["services"]
    tags = {name: request.form.get("tag_"+name, "").strip() for name in services}
    tags = {name: tag for name, tag in tags.items() if tag}
    if not tags:
        abort(400, "请至少选择一个服务的目标镜像标签。")
    try:
        target = yaml.safe_load(image_spec(source, tags))["services"]
    except (KeyError, ValueError):
        abort(400, "镜像标签无效，请检查输入。")
    tags = {name: tag for name, tag in tags.items() if request.form.get("same_tag") == "1" or target[name]["image"] != services[name]["image"]}
    if not tags:
        abort(400, "所选标签和运行配置一致，请选择其他标签。")

    engine = docker.from_env()
    try:
        containers = {"container":engine.containers.get(adopted[0])} if adopted else service_containers(engine, project, source)
        admin = getattr(g, "current_role", session.get("role")) == "admin"
        with status_db() as conn:
            for name in tags:
                if name not in containers:
                    abort(409, "服务已变化，请刷新后重试")
                reason = discovery.skipped(conn, containers[name])
                if reason:
                    return jsonify(message=f"{name} · {reason}，请先核对镜像检测设置"), 409
        if request.form.get("fetch_volumes") == "1":
            if not admin or not adopted or list(tags) != ["container"]:
                abort(403)
            try:
                cli(["pull", target["container"]["image"]], timeout=300)
            except Exception as exc:
                abort(409, check_error(exc))

        def inspect(name):
            ref = target[name]["image"]
            try:
                digest = remote_config_digest(ref, containers[name].image.attrs)
            except Exception as error:
                return {"name":name, "current":services[name]["image"], "target":ref, "error":check_error(error)}
            item = {"name":name, "current":services[name]["image"], "target":ref, "digest":digest}
            if adopted:
                item["volumes"] = None
                item["can_fetch"] = admin
                try:
                    candidate = engine.images.get(ref)
                    descriptor = candidate.attrs.get("Descriptor") or {}
                    if digest in (candidate.id, descriptor.get("digest")) or any(
                            d.endswith("@"+digest) for d in candidate.attrs.get("RepoDigests") or []):
                        item["volumes"] = takeover.volume_changes(containers[name], candidate)
                        item["can_bind"] = admin and not takeover.privileged(containers[name])
                        if item["can_bind"]:
                            item["suggestions"] = takeover.suggested_paths(containers[name], item["volumes"]["pending"])
                except docker.errors.ImageNotFound:
                    pass
            return item
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(inspect, tags))
    except ValueError as error:
        abort(409, str(error))
    finally:
        engine.close()
    plan = None
    if all(item.get("digest") for item in results):
        if retry_base:
            tags = {n:tag for n,tag in tags.items()
                    if target[n]["image"] != services[n]["image"] or
                    containers[n].image.id != next(i["digest"] for i in results if i["name"] == n)}
            results = [item for item in results if item["name"] in tags]
            if not tags:
                return jsonify(services=[], plan=None, current=True)
        plan = preview_serializer().dumps({
            "project":project, "base":sha256(source.encode()).hexdigest(), "tags":tags,
            "inspect":takeover.fingerprint(containers["container"]) if adopted else None,
            "bind_targets": (results[0]["volumes"]["pending"] if adopted and results[0].get("can_bind") else []),
            "ids":{n:containers[n].id for n in tags if isinstance(containers[n].id,str)},
            "digests":{item["name"]:item["digest"] for item in results}, "csrf":session["csrf"],
        })
    return jsonify(services=results, plan=plan)


@app.post("/projects/<project>/image-apply")
def project_image_apply(project):
    try:
        plan = preview_serializer().loads(request.form.get("image_plan", ""), max_age=900)
    except BadData:
        abort(409, "更新预览已过期，请重新预览。")
    if plan["project"] != project or not hmac.compare_digest(plan["csrf"], session["csrf"]):
        abort(409, "更新预览已失效，请重新预览。")
    engine = docker.from_env()
    try:
        with operations, status_db() as conn:
            message = stack_action(conn, engine, project, "upgrade", plan=plan)
        flash(message, feedback_tone(message))
    finally:
        engine.close()
    return redirect(url_for("project_detail", project=project, tab="updates"))


@app.post("/projects/<action>")
def project_action(action):
    if action not in {"policy", "check", "upgrade", "rollback"}:
        abort(404)
    engine = docker.from_env()
    try:
        with operations, status_db() as conn:
            message = stack_action(conn, engine, request.form["project"], action, request.form)
        flash(message, feedback_tone(message))
    finally:
        engine.close()
    if request.form.get("return_to") == "project":
        return redirect(url_for("project_detail", project=request.form["project"], tab="rollback" if action == "rollback" else "updates"))
    return redirect("/#workbench")


schedule_status = {"last": "", "result": "等待首次检查"}
schedule_run_lock = threading.Lock()


def run_scheduled_cycle(action="scheduled", now=None):
    if not schedule_run_lock.acquire(blocking=False):
        return False
    client = None
    started = None
    batch_token = smart.batch.set({})
    failures = 0
    try:
        now = now or update_policy.panel_now(data)
        schedule_status.update(last=now.isoformat(timespec="minutes"), result="正在检查")
        failures = skipped = updated = 0
        started = int(time.time())
        client = docker.from_env()
        with status_db() as conn:
            projects = {project for project,spec in conn.execute("SELECT project,spec FROM managed")
                        if len(yaml.safe_load(spec)["services"]) > 1}
        for project in sorted(projects):
            try:
                with operations, status_db() as conn:
                    outcome = stack_action(conn, client, project, action)
                    updated += int(str(outcome) == "更新完成")
                    failures += int("失败" in str(outcome))
                    skipped += int("跳过" in str(outcome))
            except Exception as exc:
                failures += 1
                app.logger.warning("定时项目检查失败 %s %s",project,type(exc).__name__)
        for c in smart.ordered(discovery.scan_targets(client)):
            try:
                if c.labels.get("com.docker.compose.project") not in projects:
                    with operations, status_db() as conn:
                        outcome = inspect_one(conn,c,action,client)
                        updated += int(outcome == "更新完成")
                        failures += int("失败" in outcome)
                        skipped += int(outcome in IMAGE_CHECK_SKIPS or outcome == "固定摘要" or "跳过" in outcome)
            except Exception as exc:
                failures += 1
                app.logger.warning("定时容器检查失败 %s %s",c.id[:12],type(exc).__name__)
        if action == "scheduled":
            schedule_status["result"] = f"自动更新完成：更新 {updated} 项，失败 {failures} 项，跳过 {skipped} 项"
        else:
            schedule_status["result"] = f"检查完成，失败 {failures} 项，跳过 {skipped} 项"
    except Exception as exc:
        schedule_status["result"] = "定时检查未完成 · " + type(exc).__name__
        app.logger.warning("定时检查未完成 %s", type(exc).__name__)
        failures = 1
    finally:
        if client:
            client.close()
        if started is not None:
            try:
                runtime_logs.record_schedule(data, action, started, failures, schedule_status["result"])
            except Exception as exc:
                app.logger.warning("无法保存检查记录 %s", type(exc).__name__)
        smart.batch.reset(batch_token)
        schedule_run_lock.release()
    return True


def schedule():
    interval = max(30, int(os.getenv("CHECK_INTERVAL_SECONDS", "86400")))
    next_scan = time.monotonic()+interval
    next_identity = 0
    last_minute = None
    while True:
        time.sleep(5)
        try:
            policy = update_policy.load_policy(data)
            if time.monotonic() >= next_identity:
                next_identity = time.monotonic() + 1800
                adoption_health.reconcile(sys.modules[__name__])
            minute = int(time.time() // 60)
            now = update_policy.panel_now(data)
            scheduled = False
            if policy["auto_update_enabled"] and minute != last_minute:
                last_minute = minute
                try:
                    scheduled = update_policy.cron_due(policy["schedule_cron"], now)
                except ValueError:
                    schedule_status["result"] = "Cron 无效，请修改定时策略"
                    app.logger.warning("定时策略无效，保留常规检查")
            if not scheduled and time.monotonic() < next_scan:
                continue
            next_scan = time.monotonic()+interval
            run_scheduled_cycle("scheduled" if scheduled else "check", now=now)
        except Exception as exc:
            schedule_status["result"] = "定时检查未完成 · " + type(exc).__name__
            app.logger.warning("定时检查未完成 %s", type(exc).__name__)
        if schedule_status["result"].startswith("定时检查未完成"):
            time.sleep(55)


@app.before_request
def start_scheduler():
    global worker_started
    if app.config.get("TESTING"):
        return
    with worker_lock:
        if not worker_started:
            try:
                curated_store.seed_starter_catalog(data, status_db)
            except Exception as exc:
                app.logger.warning("初始化内置精选应用目录失败 %s", type(exc).__name__)
            threading.Thread(target=schedule, daemon=True).start()
            threading.Thread(target=backup_schedule, daemon=True).start()
            threading.Thread(target=automation_ops.scheduler_loop, args=(sys.modules[__name__],),
                             daemon=True, name="automation-scheduler").start()
            threading.Thread(target=store_arch.worker,args=(sys.modules[__name__],),daemon=True,name="store-architecture").start()
            threading.Thread(target=store_auto_sync_loop, daemon=True, name="store-auto-sync").start()
            threading.Thread(target=system_health.scheduler_loop, args=(sys.modules[__name__],),
                             daemon=True, name="system-health-scheduler").start()
            threading.Thread(target=business_health.loop, args=(sys.modules[__name__],), daemon=True, name='business-health').start()
            if app.config.get("discovery_worker"):
                threading.Thread(target=app.config["discovery_worker"],daemon=True).start()
            worker_started = True


console_views.register(
    app, status_db, data, panel_revision, operations,
    notify=lambda event, message: delivery.send(sys.modules[__name__], event, message),
)
image_deploy.register(app,status_db,operations)
delivery.register(sys.modules[__name__])
import wecom_bot
wecom_bot.register(sys.modules[__name__])
hub.register(sys.modules[__name__])
discovery.register(sys.modules[__name__])
store_compose.register(sys.modules[__name__])
ai_assistant.register(sys.modules[__name__])
curated_store.register(sys.modules[__name__])
automation_ops.register(sys.modules[__name__])
multi_host.register(sys.modules[__name__])
system_admin.register(sys.modules[__name__])
import recovery
recovery.register(sys.modules[__name__])
release_hardening.register(sys.modules[__name__])
self_update.register(sys.modules[__name__])
adoption_health.register(sys.modules[__name__])
runtime_logs.register(sys.modules[__name__])
system_health.register(sys.modules[__name__])
business_health.register(sys.modules[__name__])
import project_diagnose
project_diagnose.register(sys.modules[__name__])
compose_governance.register(sys.modules[__name__])
store_repair.register(sys.modules[__name__])

if "gunicorn" in sys.modules:
    start_scheduler()
    threading.Thread(target=delivery.monitor_loop, args=(sys.modules[__name__],),
                     daemon=True, name="monitor-notifications").start()
