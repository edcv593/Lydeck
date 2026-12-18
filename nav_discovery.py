"""Automatic passive LAN & WAN entry discovery for LyDeck navigation page.

Supports reverse-proxy config sniffing (Caddyfile, Nginx/OpenResty/NPM, FRP),
Docker labels (Traefik, Caddy-Docker-Proxy, Homepage, LyDeck), container env URLs,
published TCP ports, and host-network exposed ports — with zero host mounts required
when reverse proxies run in Docker (via read-only container.get_archive).
"""
import io
import os
from pathlib import Path
import re
import tarfile
import threading
import time
from urllib.parse import urlsplit

_PROXY_CONTAINER_HINTS = ("caddy", "nginx", "openresty", "npm", "proxy-manager", "swag", "frp", "traefik", "cloudflared")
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
)
_PORT_ENV_KEYS = ("PORT", "WEB_PORT", "HTTP_PORT", "NGINX_PORT", "LISTEN_PORT", "APP_PORT")
_HOST_CONFIG_CANDIDATES = (
    ("caddy", "/etc/caddy/Caddyfile"),
    ("caddy", "/etc/caddy/conf.d"),
    ("caddy", "/etc/caddy/sites"),
    ("nginx", "/etc/nginx/nginx.conf"),
    ("nginx", "/etc/nginx/conf.d"),
    ("nginx", "/etc/nginx/sites-enabled"),
    ("frp", "/etc/frp/frpc.toml"),
    ("frp", "/etc/frp/frpc.ini"),
    ("cloudflared", "/etc/cloudflared/config.yml"),
    ("cloudflared", "/etc/cloudflared/config.yaml"),
)
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$", re.I)
_ROUTE_CACHE_LOCK = threading.Lock()
_ROUTE_CACHE = {"key": None, "ts": 0.0, "routes": []}
ROUTE_CACHE_TTL = 60.0
MAX_ARCHIVE_BYTES = 512 * 1024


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
        # Handle bare domain like "bw.mydomain.com" or "app.mydomain.com:8443"
        host_part = text.split("/", 1)[0].split(":", 1)[0]
        if not _is_valid_public_domain(host_part):
            return ""
        text = "https://" + text
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        return ""
    if not _is_valid_public_domain(parsed.hostname):
        return ""
    base = f"{parsed.scheme}://{parsed.netloc}"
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


def parse_caddyfile(text):
    """Parse Caddyfile blocks into route dicts: {url, upstream_host, upstream_port, source}."""
    routes = []
    cleaned = []
    for line in str(text or "").splitlines():
        # Strip inline # comments (not inside quotes)
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            cleaned.append(stripped)
    content = "\n".join(cleaned)

    # Walk top-level blocks: header { body }
    i = 0
    n = len(content)
    while i < n:
        brace = content.find("{", i)
        if brace < 0:
            break
        header = content[i:brace].strip()
        # Take only the last logical header line(s) after previous closing brace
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

        # Skip global options block (empty header) or snippets like (common)
        if not header or header.startswith("("):
            continue
        sites = [s.strip().rstrip(",") for s in re.split(r"[\s,]+", header) if s.strip()]
        valid_urls = []
        for s in sites:
            u = _normalize_external_url(s)
            if u:
                valid_urls.append(u)
        if not valid_urls:
            continue

        # Extract reverse_proxy targets inside block
        for m in re.finditer(r"\breverse_proxy\s+([^\n{;]+)", body):
            tokens = m.group(1).strip().split()
            for tok in tokens:
                if tok.startswith(("@", "/")) or tok in ("to", "header_up", "header_down", "transport"):
                    continue
                up_host, up_port = _parse_upstream_target(tok)
                if up_host or up_port:
                    routes.append({
                        "url": valid_urls[0],
                        "upstream_host": up_host,
                        "upstream_port": up_port,
                        "source": "caddy",
                    })
                    break
    return routes


def parse_nginx_conf(text):
    """Parse Nginx / OpenResty / NPM server blocks into route dicts."""
    routes = []
    cleaned = "\n".join(line.split("#", 1)[0] for line in str(text or "").splitlines())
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

        is_ssl = bool(re.search(r"\blisten\s+[^;]*(?:443|\bssl\b)", block, re.I))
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
            if up_host or up_port:
                routes.append({"url": url, "upstream_host": up_host, "upstream_port": up_port, "source": "nginx"})
                break
    return routes


def parse_frp_conf(text):
    """Parse frpc.toml / frpc.ini HTTP/HTTPS proxy mappings into route dicts."""
    routes = []
    raw = str(text or "")
    # 1. TOML [[proxies]] sections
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
    # 2. INI [section] blocks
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


def _parse_by_kind(kind, text):
    if kind == "caddy":
        return parse_caddyfile(text)
    if kind == "nginx":
        return parse_nginx_conf(text)
    if kind == "frp":
        return parse_frp_conf(text)
    if kind == "cloudflared":
        return parse_cloudflared_conf(text)
    return []


def _read_path_configs(kind, path_str):
    out = []
    p = Path(path_str)
    if not p.exists():
        return out
    files = [p] if p.is_file() else [f for f in sorted(p.rglob("*")) if f.is_file()][:30]
    for fp in files:
        try:
            if fp.stat().st_size > 256 * 1024:
                continue
            out.extend(_parse_by_kind(kind, fp.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    return out


def _read_container_configs(container, kind, paths):
    out = []
    get_archive = getattr(container, "get_archive", None)
    if not callable(get_archive):
        return out
    for target_path in paths:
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
                for member in tf.getmembers()[:30]:
                    if not member.isfile() or member.size > 256 * 1024:
                        continue
                    fh = tf.extractfile(member)
                    if fh is None:
                        continue
                    txt = fh.read().decode("utf-8", errors="ignore")
                    out.extend(_parse_by_kind(kind, txt))
        except Exception:
            continue
    return out


def collect_proxy_routes(containers, force=False):
    """Collect reverse-proxy WAN routes from host paths and running Caddy/Nginx/NPM/FRP containers (60s cached)."""
    proxy_containers = []
    for c in (containers or []):
        if getattr(c, "status", "") != "running":
            continue
        cname = str(getattr(c, "name", "") or "").lower()
        img = str(((getattr(c, "attrs", None) or {}).get("Config") or {}).get("Image") or "").lower()
        hay = f"{cname} {img}"
        if any(h in hay for h in _PROXY_CONTAINER_HINTS):
            proxy_containers.append((c, hay))

    cache_key = tuple(sorted(str(getattr(c, "id", ""))[:12] for c, _ in proxy_containers))
    now = time.monotonic()
    with _ROUTE_CACHE_LOCK:
        if not force and _ROUTE_CACHE["key"] == cache_key and (now - _ROUTE_CACHE["ts"]) < ROUTE_CACHE_TTL:
            return list(_ROUTE_CACHE["routes"])

    routes = []
    for kind, path_str in _HOST_CONFIG_CANDIDATES:
        routes.extend(_read_path_configs(kind, path_str))

    for c, hay in proxy_containers:
        mounts = (getattr(c, "attrs", None) or {}).get("Mounts") or []
        mount_dsts = [str(m.get("Destination") or "") for m in mounts if isinstance(m, dict)]
        if "caddy" in hay:
            paths = ["/etc/caddy/Caddyfile", "/etc/caddy/conf.d"]
            for d in mount_dsts:
                if "caddy" in d.lower() and d not in paths:
                    paths.append(d)
            routes.extend(_read_container_configs(c, "caddy", paths))
        elif any(k in hay for k in ("nginx", "openresty", "npm", "proxy-manager", "swag")):
            paths = [
                "/etc/nginx/conf.d",
                "/etc/nginx/sites-enabled",
                "/data/nginx/proxy_host",
                "/usr/local/openresty/nginx/conf/conf.d",
            ]
            for d in mount_dsts:
                if any(k in d.lower() for k in ("conf.d", "sites", "proxy_host", "vhost")) and d not in paths:
                    paths.append(d)
            routes.extend(_read_container_configs(c, "nginx", paths))
        elif "frp" in hay:
            paths = ["/etc/frp/frpc.toml", "/etc/frp/frpc.ini", "/frp/frpc.toml", "/frp/frpc.ini"]
            for d in mount_dsts:
                if d.endswith((".toml", ".ini")) and d not in paths:
                    paths.append(d)
            routes.extend(_read_container_configs(c, "frp", paths))
        elif "cloudflared" in hay:
            paths = ["/etc/cloudflared/config.yml", "/etc/cloudflared/config.yaml"]
            for d in mount_dsts:
                if d.endswith((".yml", ".yaml")) and d not in paths:
                    paths.append(d)
            routes.extend(_read_container_configs(c, "cloudflared", paths))

    # Deduplicate preserving order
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
    return list(dedup)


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

    # 2. Container environment variables (Vaultwarden DOMAIN, Ntfy NTFY_BASE_URL, VIRTUAL_HOST, etc.)
    env = _container_env_map(attrs)
    for key in _URL_ENV_KEYS:
        raw_val = env.get(key, "")
        if not raw_val:
            continue
        for part in raw_val.split(","):
            u = _normalize_external_url(part)
            if u:
                return u

    # 3. Match against Caddy / Nginx / NPM / FRP reverse-proxy routes
    if not proxy_routes:
        return ""
    cname = str(getattr(container, "name", "") or "").lstrip("/").lower()
    proj = str(labels.get("com.docker.compose.project") or "").lower()
    svc = str(labels.get("com.docker.compose.service") or "").lower()
    aliases = {x for x in (cname, svc, proj, proj.removeprefix("center-")) if x and len(x) >= 2}

    host_ports = set()
    container_ports = set()
    for item in (published_ports or []):
        if len(item) >= 3:
            host_ports.add(int(item[1]))
            container_ports.add(int(item[2]))
    net_mode = str((attrs.get("HostConfig") or {}).get("NetworkMode") or "").lower()
    exposed = set(_container_exposed_ports(attrs)) if net_mode == "host" else set()
    if net_mode == "host":
        host_ports |= exposed

    # 3a. Highest confidence: upstream_host matches container/service name
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        if uh and uh in aliases:
            return r["url"]

    # 3b. Next: loopback/host upstream_port matches container's published host port (or host-mode exposed port)
    local_hosts = {"127.0.0.1", "localhost", "0.0.0.0", "host.docker.internal", ""}
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        up = int(r.get("upstream_port") or 0)
        if up and up in host_ports and (uh in local_hosts or re.fullmatch(r"(?:10|172|192)\.\d+\.\d+\.\d+", uh)):
            return r["url"]

    # 3c. Fallback: upstream_host contains alias prefix (e.g. "app-moviepilot" vs "moviepilot") and port matches
    for r in proxy_routes:
        uh = r.get("upstream_host") or ""
        up = int(r.get("upstream_port") or 0)
        if up and (up in host_ports or up in container_ports) and uh and any(a in uh or uh in a for a in aliases):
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
