"""Pick host ports inside the deployment lock; Docker has the final bind decision."""
import json
import os
import socket
import secrets

# Browsers (Chrome/Edge/Firefox) block HTTP/HTTPS on these ports (ERR_UNSAFE_PORT).
BROWSER_UNSAFE_PORTS = frozenset({
    2049, 3659, 4045, 5060, 5061, 6000, 6566,
    6665, 6666, 6667, 6668, 6669, 6697, 10080,
})

# Commonly reserved / restricted system ports across ZSpace, Synology, fnOS, QNAP, UGOS & Linux NAS.
NAS_RESERVED_PORTS = {
    21: "FTP 系统服务",
    22: "SSH 远程登录",
    23: "Telnet 系统端口",
    25: "SMTP 邮件端口",
    53: "DNS 系统服务",
    80: "HTTP / NAS 反代入口",
    111: "RPC / NFS 端口映射",
    139: "SMB 文件共享",
    443: "HTTPS / NAS 反代入口",
    445: "SMB 文件共享",
    548: "AFP 文件共享",
    873: "rsync 同步服务",
    2049: "NFS 文件共享（且浏览器拦截）",
    5000: "群晖 DSM HTTP / 常用系统端口",
    5001: "群晖 DSM HTTPS",
    5005: "群晖 WebDAV HTTP",
    5006: "群晖 WebDAV HTTPS",
    5055: "极空间系统服务保留端口",
    5056: "极空间系统服务保留端口",
    5353: "mDNS 局域网发现",
    5666: "飞牛 fnOS Web 管理端口",
    5667: "飞牛 fnOS HTTPS 管理端口",
    6690: "群晖 Drive 同步端口",
    8000: "飞牛 / 常见 NAS 系统服务端口",
    8001: "飞牛 / 常见 NAS HTTPS 服务端口",
    8080: "威联通 QNAP / 常见代理默认端口",
    8081: "威联通 QNAP HTTPS 端口",
    8090: "LyDeck 面板默认端口",
    9443: "绿联 UGOS / Portainer HTTPS 端口",
    9999: "绿联 UGOS Web 管理端口",
    18443: "LyDeck 远程 Agent 默认端口",
    35432: "极空间远程访问受限/保留端口",
}

AUTO_AVOID_PORTS = frozenset(NAS_RESERVED_PORTS) | BROWSER_UNSAFE_PORTS
SAFE_RANDOM_RANGE = (10000, 30000)


def reserved_details(client, conn):
    """Return mapping of used host port -> human-readable owner label."""
    owners = {}
    for proj, port in conn.execute("SELECT project, port FROM managed"):
        if isinstance(port, int) and 1 <= port <= 65535:
            owners.setdefault(port, f"项目 {proj}")
    for c in client.containers.list(all=True):
        cname = getattr(c, "name", "") or (c.attrs.get("Name") or "").lstrip("/") or "容器"
        for ports_map in (
            (c.attrs.get("HostConfig") or {}).get("PortBindings"),
            (c.attrs.get("NetworkSettings") or {}).get("Ports"),
        ):
            for values in (ports_map or {}).values():
                for v in values or []:
                    hp = str((v or {}).get("HostPort", ""))
                    if hp.isdigit():
                        owners[int(hp)] = f"容器 {cname}"
    for r in listeners() or []:
        owners.setdefault(int(r["public"]), f"宿主机监听 ({r.get('proto', 'tcp')})")
    return owners


def reserved(client, conn):
    return set(reserved_details(client, conn))


def _loopback_in_use(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.08)
            return s.connect_ex(("127.0.0.1", int(port))) == 0
    except OSError:
        return False


def port_advisory(port, used_owners=None):
    """Return a structured warning/error advisory dict for a host port, or None if clean."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return {"level": "error", "reason": "端口必须为 1–65535 的整数"}
    if not (1 <= p <= 65535):
        return {"level": "error", "reason": "端口必须在 1–65535 之间"}
    if used_owners and p in used_owners:
        return {"level": "error", "reason": f"端口 {p} 已被 {used_owners[p]} 占用"}
    if p in BROWSER_UNSAFE_PORTS:
        return {"level": "warn", "reason": f"端口 {p} 属于浏览器安全黑名单（ERR_UNSAFE_PORT），网页将无法打开"}
    if p in NAS_RESERVED_PORTS:
        return {"level": "warn", "reason": f"端口 {p} 为 {NAS_RESERVED_PORTS[p]}，在对应 NAS 上易冲突或被拦截"}
    if p < 1024:
        return {"level": "warn", "reason": f"端口 {p} 小于 1024 属于系统特权端口，部分 NAS 或远程访问受限"}
    if p >= 32768:
        return {"level": "warn", "reason": f"端口 {p} 位于系统临时端口段（≥32768），极空间等 NAS 远程访问可能拦截或易冲突"}
    return None


def pick_random_ports(used, count=1, exclude=None, low=SAFE_RANDOM_RANGE[0], high=SAFE_RANDOM_RANGE[1], probe_loopback=True):
    """Pick `count` random NAS-safe, browser-safe, unused host ports."""
    blocked = set(used or ()) | set(exclude or ()) | AUTO_AVOID_PORTS
    candidates = [p for p in range(low, high) if p not in blocked]
    if len(candidates) < count:
        # Fallback to wider non-ephemeral range 1024..32767 if primary range is nearly exhausted
        candidates = [p for p in range(1024, 32768) if p not in blocked]
    if len(candidates) < count:
        raise ValueError("当前安全端口范围内没有足够的空闲端口")
    picked = []
    tried = set()
    while len(picked) < count and len(tried) < len(candidates):
        cand = secrets.choice(candidates)
        if cand in tried:
            continue
        tried.add(cand)
        if probe_loopback and _loopback_in_use(cand):
            continue
        picked.append(cand)
    if len(picked) < count:
        raise ValueError("未能找到足够的可用空闲端口，请手动指定")
    return picked


def assign(fields, count, used):
    automatic = fields.get("auto_ports") == "1"
    result = fields.copy()
    for i in range(max(1, count)):
        key = "port" if not i else "port_" + str(i)
        raw = fields.get(key, "")
        if automatic:
            available = sorted(set(range(20000, 32768)) - used - AUTO_AVOID_PORTS)
            if not available:
                available = sorted(set(range(10000, 32768)) - used - AUTO_AVOID_PORTS)
            if not available:
                raise ValueError("自动分配范围内没有可用端口")
            raw = str(secrets.choice(available))
        if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        if int(raw) in used:
            raise ValueError(f"端口 {raw} 已被使用，请更换端口或启用自动分配")
        result[key] = raw
        used.add(int(raw))
    return result

def listeners():
    path = os.getenv("DM_LISTENER_SOCKET")
    if not path:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(6)
            client.connect(path)
            with client.makefile("rb") as stream:
                rows = json.loads(stream.read(4194304))["listeners"]
        if not isinstance(rows,list) or any(r["proto"] not in ("tcp","udp") or
                not 1 <= r["public"] <= 65535 for r in rows):
            raise ValueError()
        return rows
    except (ValueError,KeyError,TypeError,OSError) as exc:
        raise RuntimeError("宿主机监听采集不可用，请检查 dm-listeners.socket 后重试") from exc
