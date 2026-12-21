"""Automatic passive LAN & WAN entry discovery for LyDeck navigation page.

Supports reverse-proxy config sniffing (Caddyfile incl. wildcard/@matcher/handle &
Caddy autosave.json, Nginx/OpenResty/1Panel/NPM incl. upstream blocks, FRP
frpc.toml/frpc.ini, Cloudflared ingress), Docker labels (Traefik, Caddy-Docker-Proxy,
Homepage, LyDeck), container env URLs, container bridge IPs, published TCP ports, and
host-network exposed ports — with zero host mounts required when reverse proxies run
in Docker (via read-only container.get_archive).
"""
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlsplit
import urllib.request

_PROXY_CONTAINER_HINTS = (
    "caddy", "nginx", "openresty", "npm", "proxy-manager", "swag",
    "frp", "traefik", "cloudflared", "lucky", "haproxy", "1panel",
)
_WEB_PORTS = {
    80, 81, 443, 3000, 3001, 3080, 4000, 5000, 5001, 5006, 5055, 5230, 5244, 5678,
    6080, 7000, 7575, 7878, 8000, 8001, 8006, 8008, 8080, 8081, 8082, 8086, 8088,
    8090, 8096, 8112, 8123, 8181, 8200, 8384, 8443, 8501, 8686, 8888, 8989, 9000,
    9001, 9090, 9091, 9117, 9443, 9696, 10000, 13378, 25774,
}
_TLS_PORTS = {443, 8443, 9443}
_NON_WEB_PORTS = {
    21, 22, 25, 53, 110, 143, 389, 465, 587, 636, 993, 995, 1433, 1521,
    3306, 5432, 5672, 6379, 9200, 9300, 10050, 10051, 11211, 21115, 21116,
    21117, 21118, 21119, 27017,
}
_URL_ENV_KEYS = (
    "LYDECK_WAN", "EXTERNAL_URL", "PUBLIC_URL", "APP_URL", "BASE_URL", "SITE_URL",
    "DOMAIN", "NTFY_BASE_URL", "WEB_URL", "ORIGIN", "VIRTUAL_HOST", "SERVER_URL",
    "APP_DOMAIN", "PUBLIC_DOMAIN", "SITE_DOMAIN", "HOME_URL", "ROOT_URL",
)
_URL_ENV_SUFFIXES = ("_PUBLIC_URL", "_EXTERNAL_URL", "_BASE_URL", "_APP_URL", "_SITE_URL", "_DOMAIN", "_ORIGIN")
_URL_ENV_DENY = (
    "PROXY", "GITHUB", "GIT_", "DATABASE", "DB_", "MYSQL", "POSTGRES", "MONGO",
    "REDIS", "SMTP", "MAIL", "WEBHOOK", "DOCKER", "REPO", "MIRROR", "IMAGE",
    "REGISTRY", "UPSTREAM", "API_KEY", "TOKEN", "SECRET", "LDAP", "OIDC", "S3_",
    "UPDATE_", "CHECK_", "DOWNLOAD", "TELEMETRY", "SENTRY", "MATOMO",
)
_PORT_ENV_KEYS = ("PORT", "WEB_PORT", "HTTP_PORT", "NGINX_PORT", "LISTEN_PORT", "APP_PORT", "SERVER_PORT")
_HOST_CONFIG_CANDIDATES = (
    ("caddy", "/etc/caddy/Caddyfile"),
    ("caddy", "/etc/caddy/conf.d"),
    ("caddy", "/etc/caddy/sites"),
    ("caddy", "/host/etc/caddy/Caddyfile"),
    ("caddy", "/host/etc/caddy/conf.d"),
    ("caddy_json", "/config/caddy/autosave.json"),
    ("nginx", "/etc/nginx/nginx.conf"),
    ("nginx", "/etc/nginx/conf.d"),
    ("nginx", "/etc/nginx/sites-enabled"),
    ("nginx", "/host/etc/nginx/conf.d"),
    ("nginx", "/host/etc/nginx/sites-enabled"),
    ("nginx", "/usr/local/openresty/nginx/conf/conf.d"),
    ("nginx", "/opt/1panel/apps/openresty/openresty/conf/conf.d"),
    ("frp", "/etc/frp/frpc.toml"),
    ("frp", "/etc/frp/frpc.ini"),
    ("cloudflared", "/etc/cloudflared/config.yml"),
    ("cloudflared", "/etc/cloudflared/config.yaml"),
)
_CADDY_ADMIN_URLS = (
    "http://127.0.0.1:2019/config/",
    "http://host.docker.internal:2019/config/",
)
_SKIP_MOUNT_PREFIXES = ("/var/log", "/tmp", "/proc", "/sys", "/run", "/dev", "/var/cache", "/usr/share", "/lib")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$", re.I)
_ROUTE_CACHE_LOCK = threading.Lock()
_ROUTE_CACHE = {"key": None, "ts": 0.0, "routes": [], "sources": []}
ROUTE_CACHE_TTL = 60.0
MAX_ARCHIVE_BYTES = 512 * 1024
DISCOVERY_SETTINGS_FILE = "nav-discovery.json"


def load_discovery_settings(data_dir):
    base = {"proxy_paths": []}
    if not data_dir:
        return base
    p = Path(data_dir) / DISCOVERY_SETTINGS_FILE
    if not p.is_file():
        return base
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            paths = []
            for item in raw.get("proxy_paths") or []:
                s = str(item or "").strip()
                if s.startswith("/") and ".." not in s and len(s) <= 240 and s not in paths:
                    paths.append(s)
            base["proxy_paths"] = paths[:20]
    except (OSError, ValueError, TypeError):
        pass
    return base


def save_discovery_settings(data_dir, proxy_paths):
    if isinstance(proxy_paths, str):
        items = [x.strip() for x in re.split(r"[\r\n,;]+", proxy_paths) if x.strip()]
    elif isinstance(proxy_paths, list):
        items = [str(x).strip() for x in proxy_paths if str(x).strip()]
    else:
        items = []
    cleaned = []
    for s in items[:20]:
        if not s.startswith("/") or ".." in s or len(s) > 240:
            raise ValueError(f"无效的配置路径：{s}（需为绝对路径且不含 ..）")
        if s not in cleaned:
            cleaned.append(s)
    payload = {"proxy_paths": cleaned}
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=d, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
        tmp_name = tmp.name
    os.replace(tmp_name, d / DISCOVERY_SETTINGS_FILE)
    invalidate_cache()
    return payload


def invalidate_cache():
    with _ROUTE_CACHE_LOCK:
        _ROUTE_CACHE["ts"] = 0.0
        _ROUTE_CACHE["key"] = None


def _is_valid_public_domain(host):
    h = str(host or "").strip().lower().strip("[]").rstrip(".")
    if not h or h in ("localhost", "example.com", "example.org", "domain.tld") or h.endswith((".example.com", ".local", ".localhost", ".invalid")):
        return False
    if "*" in h or "~" in h or "$" in h or "{" in h:
        return False
    return bool(_DOMAIN_RE.match(h))


def _normalize_external_url(raw):
    text = str(raw or "").strip().strip("'\"")
    if not text:
        return ""
    if "://" not in text:
        host_part = text.split("/", 1)[0].split(":", 1)[0]
        if not _is_valid_public_domain(host_part):
            return ""
        text = "https://" + text
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        return ""
    if not _is_valid_public_domain(parsed.hostname):
        return ""
    host_only = parsed.hostname.lower()
    port = parsed.port
    if (parsed.scheme == "https" and port in (None, 443)) or (parsed.scheme == "http" and port in (None, 80)):
        netloc = host_only
    else:
        netloc = f"{host_only}:{port}"
    base = f"{parsed.scheme}://{netloc}"
    path = parsed.path.rstrip("/")
    return f"{base}{path}" if path and path != "/" else base


def _parse_upstream_target(raw):
    s = str(raw or "").strip().rstrip(";").strip("'\"")
    if not s or s.startswith("$"):
        return "", 0
    if "://" not in s:
        if s.startswith(":"):
            s = "http://127.0.0.1" + s
        else:
            s = "http://" + s
    u = urlsplit(s)
    host = (u.hostname or "").lower()
    port = u.port or (443 if u.scheme == "https" else 80 if host else 0)
    return host, int(port or 0)


def _extract_caddy_reverse_proxies(block_body):
    """Extract all distinct reverse_proxy (host, port) targets from a Caddy block body."""
    targets = []
    seen = set()
    for m in re.finditer(r"\breverse_proxy\s+([^\n{;]+)", block_body):
        tokens = m.group(1).strip().split()
        for tok in tokens:
            if tok.startswith(("@", "/")) or tok in ("to", "header_up", "header_down", "transport", "lb_policy"):
                continue
            up_host, up_port = _parse_upstream_target(tok)
            if (up_host or up_port) and (up_host, up_port) not in seen:
                seen.add((up_host, up_port))
                targets.append((up_host, up_port))
    return targets


def parse_caddyfile(text):
    """Parse Caddyfile blocks (standard sites + wildcard *.domain with @matcher host + handle blocks)."""
    routes = []
    cleaned = []
    for line in str(text or "").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            cleaned.append(stripped)
    content = "\n".join(cleaned)

    i = 0
    n = len(content)
    while i < n:
        brace = content.find("{", i)
        if brace < 0:
            break
        header = content[i:brace].strip()
        if "\n" in header:
            header = header.splitlines()[-1].strip()
        depth = 1
        j = brace + 1
        while j < n and depth > 0:
            if content[j] == "{":
                depth += 1
            elif content[j] == "}":
                depth -= 1
            j += 1
        body = content[brace + 1 : j - 1] if depth == 0 else ""
        i = j

        if not header or header.startswith("("):
            continue
        sites = [s.strip().rstrip(",") for s in re.split(r"[\s,]+", header) if s.strip()]
        valid_urls = [u for s in sites if (u := _normalize_external_url(s))]

        # Wildcard / multi-host block with @matcher host <domain> + handle @matcher { reverse_proxy ... }
        matchers = {}
        for mm in re.finditer(r"(@[A-Za-z0-9_.-]+)\s+host\s+([^\n{;]+)", body):
            mname = mm.group(1)
            hosts = [u for tok in mm.group(2).split() if (u := _normalize_external_url(tok))]
            if hosts:
                matchers[mname] = hosts[0]

        if matchers:
            b_idx = 0
            bn = len(body)
            while b_idx < bn:
                hm = re.search(r"\b(?:handle|handle_path|route)\s+(@[A-Za-z0-9_.-]+)\s*\{", body[b_idx:])
                if not hm:
                    break
                mname = hm.group(1)
                start = b_idx + hm.end()
                d = 1
                k = start
                while k < bn and d > 0:
                    if body[k] == "{":
                        d += 1
                    elif body[k] == "}":
                        d -= 1
                    k += 1
                sub_body = body[start : k - 1] if d == 0 else ""
                b_idx = k
                if mname in matchers:
                    for up_host, up_port in _extract_caddy_reverse_proxies(sub_body):
                        routes.append({
                            "url": matchers[mname],
                            "upstream_host": up_host,
                            "upstream_port": up_port,
                            "source": "caddy",
                        })
            if not valid_urls:
                continue

        if not valid_urls:
            continue

        for up_host, up_port in _extract_caddy_reverse_proxies(body):
            routes.append({
                "url": valid_urls[0],
                "upstream_host": up_host,
                "upstream_port": up_port,
                "source": "caddy",
            })
    return routes


def parse_caddy_json(text):
    """Parse Caddy v2 autosave.json / live JSON config into route dicts."""
    routes = []
    try:
        doc = json.loads(str(text or ""))
    except (ValueError, TypeError):
        return routes
    if not isinstance(doc, dict):
        return routes
    servers = ((doc.get("apps") or {}).get("http") or {}).get("servers") or {}
    if not isinstance(servers, dict):
        return routes

    def walk_routes(route_list, inherited_hosts=None):
        if not isinstance(route_list, list):
            return
        for rt in route_list:
            if not isinstance(rt, dict):
                continue
            local_hosts = []
            for m in rt.get("match") or []:
                if isinstance(m, dict) and isinstance(m.get("host"), list):
                    for h in m["host"]:
                        u = _normalize_external_url(h)
                        if u and u not in local_hosts:
                            local_hosts.append(u)
            hosts = local_hosts if local_hosts else list(inherited_hosts or [])
            for hdl in rt.get("handle") or []:
                if not isinstance(hdl, dict):
                    continue
                if hdl.get("handler") == "subroute":
                    walk_routes(hdl.get("routes"), hosts)
                elif hdl.get("handler") == "reverse_proxy" and hosts:
                    for up in hdl.get("upstreams") or []:
                        dial = str((up or {}).get("dial") or "") if isinstance(up, dict) else ""
                        up_host, up_port = _parse_upstream_target(dial)
                        if up_host or up_port:
                            routes.append({
                                "url": hosts[0],
                                "upstream_host": up_host,
                                "upstream_port": up_port,
                                "source": "caddy",
                            })

    for srv in servers.values():
        if isinstance(srv, dict):
            walk_routes(srv.get("routes"))
    return routes


def _extract_nginx_upstreams(text):
    """Parse `upstream name { server host:port; }` blocks."""
    upstreams = {}
    cleaned = "\n".join(line.split("#", 1)[0] for line in str(text or "").splitlines())
    idx = 0
    n = len(cleaned)
    while idx < n:
        m = re.search(r"\bupstream\s+([A-Za-z0-9_.-]+)\s*\{", cleaned[idx:])
        if not m:
            break
        name = m.group(1).lower()
        start = idx + m.end()
        depth = 1
        j = start
        while j < n and depth > 0:
            if cleaned[j] == "{":
                depth += 1
            elif cleaned[j] == "}":
                depth -= 1
            j += 1
        block = cleaned[start : j - 1] if depth == 0 else ""
        idx = j
        sm = re.search(r"\bserver\s+([^\s;]+)", block)
        if sm:
            uh, up = _parse_upstream_target(sm.group(1))
            if uh or up:
                upstreams[name] = (uh, up)
    return upstreams


def parse_nginx_conf(text, upstreams=None):
    """Parse Nginx / OpenResty / 1Panel / NPM server blocks into route dicts."""
    routes = []
    cleaned = "\n".join(line.split("#", 1)[0] for line in str(text or "").splitlines())
    local_upstreams = dict(upstreams or {})
    local_upstreams.update(_extract_nginx_upstreams(cleaned))

    idx = 0
    n = len(cleaned)
    while idx < n:
        m = re.search(r"\bserver\s*\{", cleaned[idx:])
        if not m:
            break
        start = idx + m.end()
        depth = 1
        j = start
        while j < n and depth > 0:
            if cleaned[j] == "{":
                depth += 1
            elif cleaned[j] == "}":
                depth -= 1
            j += 1
        block = cleaned[start : j - 1] if depth == 0 else ""
        idx = j

        sn_matches = re.findall(r"\bserver_name\s+([^;]+);", block)
        domains = []
        for raw_sn in sn_matches:
            for d in raw_sn.split():
                if _is_valid_public_domain(d):
                    domains.append(d.lower())
        if not domains:
            continue

        is_ssl = bool(re.search(r"\blisten\s+[^;]*(?:443|\bssl\b)|\bssl_certificate\b", block, re.I))
        scheme = "https" if is_ssl else "http"
        url = f"{scheme}://{domains[0]}"

        # Support Nginx Proxy Manager variables: set $server "..."; set $port 3000;
        npm_srv = re.search(r'set\s+\$server\s+["\']?([^"\';\s]+)["\']?\s*;', block)
        npm_port = re.search(r'set\s+\$port\s+["\']?(\d{1,5})["\']?\s*;', block)
        if npm_srv or npm_port:
            up_host = (npm_srv.group(1) if npm_srv else "127.0.0.1").lower()
            up_port = int(npm_port.group(1)) if npm_port else 80
            routes.append({"url": url, "upstream_host": up_host, "upstream_port": up_port, "source": "nginx"})
            continue

        for pm in re.finditer(r"\bproxy_pass\s+([^;]+);", block):
            raw_target = pm.group(1).strip()
            up_host, up_port = _parse_upstream_target(raw_target)
            if up_host in local_upstreams:
                up_host, up_port = local_upstreams[up_host]
            if up_host or up_port:
                routes.append({"url": url, "upstream_host": up_host, "upstream_port": up_port, "source": "nginx"})
    return routes


def parse_frp_conf(text):
    """Parse frpc.toml / frpc.ini HTTP/HTTPS proxy mappings into route dicts."""
    routes = []
    raw = str(text or "")
    if "[[proxies]]" in raw:
        for chunk in raw.split("[[proxies]]")[1:]:
            lp = re.search(r"localPort\s*=\s*(\d+)", chunk)
            if not lp:
                continue
            port = int(lp.group(1))
            lip = re.search(r'localIP\s*=\s*["\']([^"\']+)["\']', chunk)
            up_host = (lip.group(1) if lip else "127.0.0.1").lower()
            cd = re.search(r"customDomains\s*=\s*\[([^\]]+)\]", chunk)
            if cd:
                for dom in re.findall(r'["\']([^"\']+)["\']', cd.group(1)):
                    u = _normalize_external_url(dom)
                    if u:
                        routes.append({"url": u, "upstream_host": up_host, "upstream_port": port, "source": "frp"})
                        break
    else:
        sections = re.split(r"(?m)^\[([^\]]+)\]\s*$", raw)
        for k in range(1, len(sections), 2):
            body = sections[k + 1] if k + 1 < len(sections) else ""
            lp = re.search(r"(?m)^\s*local_port\s*=\s*(\d+)", body)
            cd = re.search(r"(?m)^\s*custom_domains\s*=\s*([^\r\n#]+)", body)
            if lp and cd:
                lip = re.search(r"(?m)^\s*local_ip\s*=\s*([^\r\n#]+)", body)
                up_host = (lip.group(1).strip() if lip else "127.0.0.1").lower()
                for dom in cd.group(1).split(","):
                    u = _normalize_external_url(dom)
                    if u:
                        routes.append({"url": u, "upstream_host": up_host, "upstream_port": int(lp.group(1)), "source": "frp"})
                        break
    return routes


def parse_cloudflared_conf(text):
    """Parse cloudflared config.yml ingress hostname -> service mappings."""
    routes = []
    cur_host = ""
    for line in str(text or "").splitlines():
        s = line.split("#", 1)[0].strip()
        if not s:
            continue
        hm = re.match(r"^-?\s*hostname\s*:\s*['\"]?([^'\"\s]+)['\"]?$", s)
        if hm:
            cur_host = hm.group(1)
            continue
        sm = re.match(r"^-?\s*service\s*:\s*['\"]?([^'\"\s]+)['\"]?$", s)
        if sm and cur_host:
            u = _normalize_external_url(cur_host)
            up_host, up_port = _parse_upstream_target(sm.group(1))
            if u and (up_host or up_port):
                routes.append({"url": u, "upstream_host": up_host, "upstream_port": up_port, "source": "cloudflared"})
            cur_host = ""
    return routes


def _auto_detect_kind(filename, text):
    fn = str(filename or "").lower()
    if fn.endswith(".json") or text.lstrip().startswith("{"):
        if '"reverse_proxy"' in text or '"servers"' in text:
            return "caddy_json"
    if "caddy" in fn or "reverse_proxy" in text:
        return "caddy"
    if "server_name" in text or "proxy_pass" in text or "nginx" in fn:
        return "nginx"
    if "[[proxies]]" in text or "custom_domains" in text or "frpc" in fn:
        return "frp"
    if "ingress:" in text and "hostname:" in text:
        return "cloudflared"
    return ""


def _parse_by_kind(kind, text, filename="", nginx_upstreams=None):
    k = kind or _auto_detect_kind(filename, text)
    if k == "caddy_json":
        return parse_caddy_json(text)
    if k == "caddy":
        return parse_caddyfile(text)
    if k == "nginx":
        return parse_nginx_conf(text, upstreams=nginx_upstreams)
    if k == "frp":
        return parse_frp_conf(text)
    if k == "cloudflared":
        return parse_cloudflared_conf(text)
    return []


def _read_path_configs(kind, path_str):
    out = []
    p = Path(path_str)
    if not p.exists():
        return out
    files = [p] if p.is_file() else [f for f in sorted(p.rglob("*")) if f.is_file()][:40]
    texts = []
    upstreams = {}
    for fp in files:
        try:
            if fp.stat().st_size > 256 * 1024:
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            texts.append((fp.name, txt))
            if (kind in ("", "nginx")) and "upstream " in txt:
                upstreams.update(_extract_nginx_upstreams(txt))
        except OSError:
            continue
    for fname, txt in texts:
        out.extend(_parse_by_kind(kind, txt, filename=fname, nginx_upstreams=upstreams))
    return out


def _read_container_configs(container, kind, paths):
    out = []
    get_archive = getattr(container, "get_archive", None)
    if not callable(get_archive):
        return out
    texts = []
    upstreams = {}
    seen_paths = set()
    for target_path in paths:
        if not target_path or target_path in seen_paths:
            continue
        seen_paths.add(target_path)
        try:
            stream, _stat = get_archive(target_path)
            buf = io.BytesIO()
            total = 0
            for chunk in stream:
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    break
                buf.write(chunk)
            if total > MAX_ARCHIVE_BYTES or total == 0:
                continue
            buf.seek(0)
            with tarfile.open(fileobj=buf, mode="r:*") as tf:
                for member in tf.getmembers()[:40]:
                    if not member.isfile() or member.size > 256 * 1024:
                        continue
                    fh = tf.extractfile(member)
                    if fh is None:
                        continue
                    txt = fh.read().decode("utf-8", errors="ignore")
                    texts.append((Path(member.name).name, txt))
                    if kind in ("", "nginx") and "upstream " in txt:
                        upstreams.update(_extract_nginx_upstreams(txt))
        except Exception:
            continue
    for fname, txt in texts:
        out.extend(_parse_by_kind(kind, txt, filename=fname, nginx_upstreams=upstreams))
    return out


def _fetch_caddy_admin_api_routes():
    """Query host/local Caddy v2 Admin API (127.0.0.1:2019/config/) if reachable (zero mounts needed)."""
    if os.getenv("DM_DISABLE_CADDY_ADMIN_API") == "1":
        return [], ""
    urls = list(_CADDY_ADMIN_URLS)
    custom = (os.getenv("CADDY_ADMIN_URL") or "").strip()
    if custom.startswith(("http://", "https://")):
        urls.insert(0, custom.rstrip("/") + ("/config/" if not custom.rstrip("/").endswith("/config") else "/"))
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "LyDeck-NavDiscovery/1.0"})
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status != 200:
                    continue
                body = resp.read(MAX_ARCHIVE_BYTES).decode("utf-8", errors="ignore")
                found = parse_caddy_json(body)
                if found:
                    return found, f"caddy-api:{urlsplit(url).netloc} ({len(found)})"
        except Exception:
            continue
    return [], ""


def collect_proxy_routes(containers, force=False, data_dir=None, extra_paths=None):
    """Collect reverse-proxy WAN routes from host paths, custom paths, and running proxy containers (60s cached)."""
    proxy_containers = []
    for c in (containers or []):
        if getattr(c, "status", "") != "running":
            continue
        cname = str(getattr(c, "name", "") or "").lower()
        img = str(((getattr(c, "attrs", None) or {}).get("Config") or {}).get("Image") or "").lower()
        hay = f"{cname} {img}"
        if any(h in hay for h in _PROXY_CONTAINER_HINTS):
            proxy_containers.append((c, hay))

    custom_paths = list(extra_paths or [])
    env_paths = (os.getenv("DM_PROXY_PATHS") or "").strip()
    if env_paths:
        for p in re.split(r"[,;:\n]+", env_paths):
            ps = p.strip()
            if ps.startswith("/") and ps not in custom_paths:
                custom_paths.append(ps)
    if data_dir:
        for ps in load_discovery_settings(data_dir).get("proxy_paths", []):
            if ps not in custom_paths:
                custom_paths.append(ps)

    cache_key = (
        tuple(sorted(str(getattr(c, "id", ""))[:12] for c, _ in proxy_containers)),
        tuple(custom_paths),
    )
    now = time.monotonic()
    with _ROUTE_CACHE_LOCK:
        if not force and _ROUTE_CACHE["key"] == cache_key and (now - _ROUTE_CACHE["ts"]) < ROUTE_CACHE_TTL:
            return list(_ROUTE_CACHE["routes"])

    routes = []
    sources = []
    api_routes, api_src = _fetch_caddy_admin_api_routes()
    if api_routes:
        routes.extend(api_routes)
        sources.append(api_src)
    for kind, path_str in _HOST_CONFIG_CANDIDATES:
        found = _read_path_configs(kind, path_str)
        if found:
            routes.extend(found)
            sources.append(f"host:{path_str} ({len(found)})")
    for path_str in custom_paths:
        found = _read_path_configs("", path_str)
        if found:
            routes.extend(found)
            sources.append(f"custom:{path_str} ({len(found)})")

    for c, hay in proxy_containers:
        mounts = (getattr(c, "attrs", None) or {}).get("Mounts") or []
        mount_dsts = [
            str(m.get("Destination") or "")
            for m in mounts
            if isinstance(m, dict)
            and str(m.get("Destination") or "").startswith("/")
            and not any(str(m.get("Destination") or "").startswith(sk) for sk in _SKIP_MOUNT_PREFIXES)
        ]
        found = []
        if "caddy" in hay:
            paths = ["/etc/caddy/Caddyfile", "/etc/caddy/conf.d", "/etc/caddy/sites", "/config/caddy/autosave.json"]
            for d in mount_dsts:
                if d not in paths:
                    paths.append(d)
            found = _read_container_configs(c, "", paths)
        elif any(k in hay for k in ("nginx", "openresty", "npm", "proxy-manager", "swag", "1panel")):
            paths = [
                "/etc/nginx/nginx.conf",
                "/etc/nginx/conf.d",
                "/etc/nginx/sites-enabled",
                "/data/nginx/proxy_host",
                "/usr/local/openresty/nginx/conf/conf.d",
                "/usr/local/openresty/nginx/conf/nginx.conf",
            ]
            for d in mount_dsts:
                if any(k in d.lower() for k in ("conf", "site", "proxy", "vhost", "nginx", "openresty")) and d not in paths:
                    paths.append(d)
            found = _read_container_configs(c, "nginx", paths)
        elif "frp" in hay:
            paths = ["/etc/frp/frpc.toml", "/etc/frp/frpc.ini", "/frp/frpc.toml", "/frp/frpc.ini"]
            for d in mount_dsts:
                if d.endswith((".toml", ".ini")) or "frp" in d.lower():
                    if d not in paths:
                        paths.append(d)
            found = _read_container_configs(c, "frp", paths)
        elif "cloudflared" in hay:
            paths = ["/etc/cloudflared/config.yml", "/etc/cloudflared/config.yaml"]
            for d in mount_dsts:
                if d.endswith((".yml", ".yaml")) or "cloudflared" in d.lower():
                    if d not in paths:
                        paths.append(d)
            found = _read_container_configs(c, "cloudflared", paths)
        if found:
            routes.extend(found)
            sources.append(f"container:{getattr(c, 'name', '')} ({len(found)})")

    dedup = []
    seen = set()
    for r in routes:
        sig = (r["url"], r["upstream_host"], r["upstream_port"])
        if sig not in seen:
            seen.add(sig)
            dedup.append(r)

    with _ROUTE_CACHE_LOCK:
        _ROUTE_CACHE["key"] = cache_key
        _ROUTE_CACHE["ts"] = now
        _ROUTE_CACHE["routes"] = dedup
        _ROUTE_CACHE["sources"] = sources
    return list(dedup)


def last_discovery_summary():
    with _ROUTE_CACHE_LOCK:
        return {
            "route_count": len(_ROUTE_CACHE["routes"]),
            "sources": list(_ROUTE_CACHE["sources"]),
            "routes": list(_ROUTE_CACHE["routes"][:40]),
        }


def _container_env_map(attrs):
    out = {}
    for entry in ((attrs or {}).get("Config") or {}).get("Env") or []:
        if "=" in str(entry):
            k, v = str(entry).split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _container_exposed_ports(attrs):
    ports = []
    exposed = ((attrs or {}).get("Config") or {}).get("ExposedPorts") or {}
    for key in exposed:
        num = str(key).split("/", 1)[0]
        if num.isdigit():
            p = int(num)
            if p not in _NON_WEB_PORTS and p not in ports:
                ports.append(p)
    env = _container_env_map(attrs)
    for k in _PORT_ENV_KEYS:
        val = env.get(k, "")
        if val.isdigit():
            p = int(val)
            if 1 <= p <= 65535 and p not in _NON_WEB_PORTS and p not in ports:
                ports.append(p)
    return ports


def _container_network_ips(attrs):
    ips = set()
    nets = ((attrs or {}).get("NetworkSettings") or {}).get("Networks") or {}
    if isinstance(nets, dict):
        for ep in nets.values():
            if isinstance(ep, dict):
                ip = str(ep.get("IPAddress") or "").strip()
                if ip:
                    ips.add(ip)
    return ips


def _norm_token(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def guess_container_wan_url(container, proxy_routes=None, published_ports=None):
    """Automatically infer a container's public/WAN URL from labels, env vars, or proxy configs."""
    attrs = getattr(container, "attrs", None) or {}
    labels = getattr(container, "labels", None) or (attrs.get("Config") or {}).get("Labels") or {}

    # 1. Explicit labels: LyDeck / Homepage / Traefik / Caddy-Docker-Proxy
    for key in ("lydeck.wan", "lydeck.url", "homepage.href"):
        if labels.get(key):
            u = _normalize_external_url(labels[key])
            if u:
                return u

    for k, v in labels.items():
        kl = str(k).lower()
        val = str(v or "")
        if kl.startswith("traefik.http.routers.") and kl.endswith(".rule"):
            m = re.search(r"Host\s*\(\s*[`'\"]?([a-z0-9._-]+)[`'\"]?\s*\)", val, re.I)
            if m and _is_valid_public_domain(m.group(1)):
                return f"https://{m.group(1).lower()}"
        if kl in ("caddy", "caddy_0", "caddy_1") or (kl.startswith("caddy") and "." not in kl):
            for tok in re.split(r"[\s,]+", val):
                u = _normalize_external_url(tok)
                if u:
                    return u

    # 2. Container environment variables (exact keys first, then safe *_URL / *_DOMAIN suffix scan)
    env = _container_env_map(attrs)
    for key in _URL_ENV_KEYS:
        raw_val = env.get(key, "")
        if not raw_val:
            continue
        for part in raw_val.split(","):
            u = _normalize_external_url(part)
            if u:
                return u
    for k, raw_val in env.items():
        ku = k.upper()
        if not raw_val or any(deny in ku for deny in _URL_ENV_DENY):
            continue
        if ku.endswith(_URL_ENV_SUFFIXES):
            for part in raw_val.split(","):
                u = _normalize_external_url(part)
                if u:
                    return u

    # 3. Match against Caddy / Nginx / NPM / FRP / Cloudflared reverse-proxy routes
    if not proxy_routes:
        return ""
    cname = str(getattr(container, "name", "") or "").lstrip("/").lower()
    proj = str(labels.get("com.docker.compose.project") or "").lower()
    svc = str(labels.get("com.docker.compose.service") or "").lower()
    aliases = {
        x for x in (cname, svc, proj, proj.removeprefix("center-"), cname.removeprefix("center-"))
        if x and len(x) >= 2
    }
    norm_aliases = {_norm_token(a) for a in aliases if len(_norm_token(a)) >= 3}

    host_ports = set()
    container_ports = set()
    for item in (published_ports or []):
        if len(item) >= 3:
            host_ports.add(int(item[1]))
            container_ports.add(int(item[2]))
    exposed = set(_container_exposed_ports(attrs))
    container_ports |= exposed
    net_mode = str((attrs.get("HostConfig") or {}).get("NetworkMode") or "").lower()
    if net_mode == "host":
        host_ports |= exposed
    container_ips = _container_network_ips(attrs)

    # 3a. Highest confidence: upstream_host matches container/service name
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        if uh and uh in aliases:
            return r["url"]

    # 3b. Container bridge IP + container port match
    if container_ips:
        for r in proxy_routes:
            uh = r.get("upstream_host") or ""
            up = int(r.get("upstream_port") or 0)
            if uh in container_ips and (not up or up in container_ports):
                return r["url"]

    # 3c. Loopback/host/LAN IP + published host port (or host-mode exposed port) match
    local_hosts = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "host.docker.internal", ""}
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        up = int(r.get("upstream_port") or 0)
        if up and up in host_ports and (uh in local_hosts or re.fullmatch(r"(?:10|172|192)\.\d+\.\d+\.\d+", uh)):
            return r["url"]

    # 3d. Partial alias + port match
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        up = int(r.get("upstream_port") or 0)
        if up and (up in host_ports or up in container_ports) and uh and any(a in uh or uh in a for a in aliases):
            return r["url"]

    # 3e. Subdomain exact match against normalized container/service/project name (e.g. komari.example.com -> komari)
    for r in proxy_routes:
        host = (urlsplit(r.get("url") or "").hostname or "").lower()
        sub = host.split(".", 1)[0] if "." in host else ""
        if sub and _norm_token(sub) in norm_aliases:
            return r["url"]

    return ""


def guess_host_network_lan_url(container, link_host):
    """For network_mode=host containers (empty NetworkSettings.Ports), infer LAN URL from ExposedPorts/env."""
    attrs = getattr(container, "attrs", None) or {}
    net_mode = str((attrs.get("HostConfig") or {}).get("NetworkMode") or "").lower()
    if net_mode != "host":
        return ""
    ports = _container_exposed_ports(attrs)
    if not ports:
        return ""
    web = [p for p in ports if p in _WEB_PORTS]
    chosen = web[0] if web else (ports[0] if len(ports) == 1 else 0)
    if not chosen:
        return ""
    scheme = "https" if chosen in _TLS_PORTS else "http"
    return f"{scheme}://{link_host}:{chosen}"
