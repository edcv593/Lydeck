"""Custom website bookmarks & startpage groups for LyDeck Navigation Page."""

from ipaddress import ip_address
import time
from urllib.parse import urlsplit

DEFAULT_GROUPS = ["常用导航", "网络设备", "云与运维", "影音娱乐", "AI 与开发"]

QUICK_PRESETS = [
    {"title": "路由器 / OpenWrt", "url": "http://192.168.1.1", "lan_url": "http://192.168.1.1", "group_name": "网络设备", "icon": "📡", "description": "局域网路由与网关管理"},
    {"title": "NAS 管理后台", "url": "http://192.168.1.10:5000", "lan_url": "http://192.168.1.10:5000", "group_name": "网络设备", "icon": "💾", "description": "存储与文件共享中心"},
    {"title": "Proxmox VE", "url": "https://192.168.1.20:8006", "lan_url": "https://192.168.1.20:8006", "group_name": "云与运维", "icon": "🖥️", "description": "虚拟化宿主机管理"},
    {"title": "Cloudflare", "url": "https://dash.cloudflare.com", "lan_url": "", "group_name": "云与运维", "icon": "☁️", "description": "DNS、CDN 与隧道控制台"},
    {"title": "GitHub", "url": "https://github.com", "lan_url": "", "group_name": "AI 与开发", "icon": "🐙", "description": "代码托管与开源项目"},
    {"title": "ChatGPT", "url": "https://chatgpt.com", "lan_url": "", "group_name": "AI 与开发", "icon": "🤖", "description": "AI 对话与效率助手"},
]


def ensure_schema(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS nav_bookmarks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            lan_url TEXT NOT NULL DEFAULT '',
            group_name TEXT NOT NULL DEFAULT '常用导航',
            icon TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            favorite INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL DEFAULT 0
        )"""
    )


def _is_private_host(host):
    clean = (host or "").strip().strip("[]").lower()
    if not clean:
        return False
    if clean in ("localhost",) or clean.endswith((".local", ".lan", ".internal")):
        return True
    try:
        ip = ip_address(clean)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def normalize_bookmark_url(raw, allow_empty=False):
    text = str(raw or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("请填写有效的访问地址")
    lower = text.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:", "file:")):
        raise ValueError("不支持不安全的链接协议，仅支持 http:// 或 https://")
    if "://" not in text:
        host_part = text.split("/", 1)[0].split(":", 1)[0]
        scheme = "http://" if _is_private_host(host_part) else "https://"
        text = scheme + text
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("网址格式无效，请输入 http:// 或 https:// 开头的地址")
    if len(text) > 512:
        raise ValueError("网址长度不能超过 512 字符")
    return text


def normalize_icon(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        raise ValueError("图标地址仅支持 Emoji 或 http(s) 图片链接")
    if lower.startswith(("http://", "https://", "/static/")):
        return text[:300]
    # Short emoji / text glyph
    return text[:12]


def is_icon_url(icon):
    val = str(icon or "").strip().lower()
    return val.startswith(("http://", "https://", "/static/"))


def favicon_url(url):
    try:
        p = urlsplit(url)
        if p.scheme in ("http", "https") and p.netloc:
            return f"{p.scheme}://{p.netloc}/favicon.ico"
    except Exception:
        pass
    return ""


def _row_to_dict(row):
    bid, title, url, lan_url, group_name, icon, description, favorite, sort_order, created_at = row
    parsed = urlsplit(url or lan_url)
    host = parsed.netloc or (url or lan_url)
    return {
        "id": int(bid),
        "title": title,
        "url": url,
        "lan_url": lan_url or "",
        "group_name": group_name or "常用导航",
        "icon": icon or "",
        "icon_is_url": is_icon_url(icon),
        "favicon": favicon_url(url or lan_url),
        "host": host,
        "description": description or "",
        "favorite": bool(favorite),
        "sort_order": int(sort_order or 0),
        "created_at": int(created_at or 0),
    }


def list_bookmarks(conn):
    ensure_schema(conn)
    rows = conn.execute(
        """SELECT id, title, url, lan_url, group_name, icon, description, favorite, sort_order, created_at
           FROM nav_bookmarks
           ORDER BY sort_order ASC, id ASC"""
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_groups(bookmarks):
    seen = []
    for bm in bookmarks:
        g = (bm.get("group_name") or "常用导航").strip()
        if g and g not in seen:
            seen.append(g)
    return seen


def upsert_bookmark(conn, payload):
    ensure_schema(conn)
    title = str(payload.get("title") or "").strip()[:48]
    if not title:
        raise ValueError("请填写网址名称")
    url = normalize_bookmark_url(payload.get("url"), allow_empty=False)
    lan_url = normalize_bookmark_url(payload.get("lan_url"), allow_empty=True)
    group_name = str(payload.get("group_name") or "").strip()[:24] or "常用导航"
    icon = normalize_icon(payload.get("icon"))
    description = str(payload.get("description") or "").strip()[:100]
    fav_raw = payload.get("favorite", False)
    favorite = 1 if str(fav_raw).strip().lower() in ("1", "true", "yes", "on") else 0
    bid_raw = str(payload.get("id") or "").strip()

    if bid_raw:
        try:
            bid = int(bid_raw)
        except ValueError as exc:
            raise ValueError("书签编号无效") from exc
        cur = conn.execute(
            """UPDATE nav_bookmarks
               SET title=?, url=?, lan_url=?, group_name=?, icon=?, description=?, favorite=?
               WHERE id=?""",
            (title, url, lan_url, group_name, icon, description, favorite, bid),
        )
        if cur.rowcount == 0:
            raise ValueError("未找到指定书签")
    else:
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM nav_bookmarks").fetchone()[0]
        cur = conn.execute(
            """INSERT INTO nav_bookmarks
               (title, url, lan_url, group_name, icon, description, favorite, sort_order, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, url, lan_url, group_name, icon, description, favorite, int(max_order) + 10, int(time.time())),
        )
        bid = cur.lastrowid

    row = conn.execute(
        """SELECT id, title, url, lan_url, group_name, icon, description, favorite, sort_order, created_at
           FROM nav_bookmarks WHERE id=?""",
        (bid,),
    ).fetchone()
    return _row_to_dict(row)


def delete_bookmark(conn, bid):
    ensure_schema(conn)
    cur = conn.execute("DELETE FROM nav_bookmarks WHERE id=?", (int(bid),))
    if cur.rowcount == 0:
        raise ValueError("未找到指定书签")
    return True


def toggle_favorite(conn, bid):
    ensure_schema(conn)
    row = conn.execute("SELECT favorite FROM nav_bookmarks WHERE id=?", (int(bid),)).fetchone()
    if not row:
        raise ValueError("未找到指定书签")
    nxt = 0 if row[0] else 1
    conn.execute("UPDATE nav_bookmarks SET favorite=? WHERE id=?", (nxt, int(bid)))
    return bool(nxt)


def reorder_bookmarks(conn, ids):
    ensure_schema(conn)
    clean_ids = []
    for item in ids or []:
        try:
            clean_ids.append(int(item))
        except (TypeError, ValueError):
            continue
    for idx, bid in enumerate(clean_ids, start=1):
        conn.execute("UPDATE nav_bookmarks SET sort_order=? WHERE id=?", (idx * 10, bid))
    return len(clean_ids)


def import_bookmarks(conn, items):
    ensure_schema(conn)
    if not isinstance(items, list):
        raise ValueError("导入数据必须为 JSON 数组")
    if len(items) > 200:
        raise ValueError("单次最多导入 200 条书签")
    existing = {(r[0].lower(), r[1].lower()) for r in conn.execute("SELECT title, url FROM nav_bookmarks").fetchall()}
    added = 0
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        try:
            title = str(item.get("title") or "").strip()[:48]
            url = normalize_bookmark_url(item.get("url"), allow_empty=False)
        except ValueError:
            skipped += 1
            continue
        if not title or (title.lower(), url.lower()) in existing:
            skipped += 1
            continue
        upsert_bookmark(conn, {
            "title": title,
            "url": url,
            "lan_url": item.get("lan_url") or "",
            "group_name": item.get("group_name") or "常用导航",
            "icon": item.get("icon") or "",
            "description": item.get("description") or "",
            "favorite": bool(item.get("favorite")),
        })
        existing.add((title.lower(), url.lower()))
        added += 1
    return added, skipped
