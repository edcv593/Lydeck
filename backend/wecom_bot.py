"""Native Enterprise WeChat (WeCom) interactive bot for LyDeck.

Exposes GET/POST `/api/wecom/callback` for WeCom self-built App bidirectional
interaction, syncs native WeCom bottom custom menus (works in both personal
WeChat and WeCom App), sends clean structured `textcard` cards (zero wrapping
ASCII divider bars), enriches outbound `available` and `container` alerts with
short item numbers (`#1`, `#2`, ...), and supports both Compose projects and
adopted standalone containers (`takeover.update`).
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import html
import json
import logging
import re
import socket
import threading
import time
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import requests
import yaml
from flask import Response, request

import automation_ops
import brand
import delivery
import discovery
import monitor
import multi_host
import takeover
import update_policy
import wecom_crypto

PENDING_FILE = "wecom-pending.json"
CONFIRM_TTL_SECONDS = 120
MSG_DEDUP_LIMIT = 256
WECOM_TEXT_MAX_BYTES = 1900
WECOM_CARD_DESC_MAX_BYTES = 500

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STATE_LOCK = threading.RLock()
_SEEN_MSG_IDS: OrderedDict[str, float] = OrderedDict()
_PENDING_CONFIRM: Dict[str, Dict[str, Any]] = {}


@dataclass
class CardReply:
    """Structured reply rendered as a native WeCom `textcard` (or clean fallback text)."""

    title: str
    gray: str = ""
    lines: Tuple[str, ...] = ()
    highlight: str = ""
    path: str = "/"
    btntxt: str = "打开面板"

    def to_plain_text(self) -> str:
        parts: List[str] = [self.title]
        if self.gray:
            parts.append(self.gray)
        if self.lines:
            parts.append("\n".join(self.lines))
        if self.highlight:
            parts.append(self.highlight)
        return "\n\n".join(p for p in parts if p)

    def to_card_description(self) -> Optional[str]:
        chunks: List[str] = []
        if self.gray:
            chunks.append(f'<div class="gray">{html.escape(self.gray)}</div>')
        if self.lines:
            inner = "<br>".join(html.escape(ln) for ln in self.lines)
            chunks.append(f'<div class="normal">{inner}</div>')
        if self.highlight:
            chunks.append(f'<div class="highlight">{html.escape(self.highlight)}</div>')
        desc = "".join(chunks) or f'<div class="normal">{html.escape(self.title)}</div>'
        if len(desc.encode("utf-8")) > WECOM_CARD_DESC_MAX_BYTES:
            return None
        return desc


ReplyPayload = Union[str, CardReply]


def _short_image_ref(image_ref: str) -> str:
    ref = str(image_ref or "").strip()
    if not ref:
        return ""
    if "/" in ref:
        ref = ref.rsplit("/", 1)[-1]
    if len(ref) > 36:
        ref = ref[:33] + "..."
    return ref


def _pending_path(m) -> Path:
    return Path(m.data) / PENDING_FILE


def _load_pending_store(m) -> Dict[str, Any]:
    path = _pending_path(m)
    if not path.exists():
        return {"next_seq": 1, "items": {}, "active_nodes": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            active = raw.get("active_nodes")
            return {
                "next_seq": max(1, int(raw.get("next_seq") or 1)),
                "items": dict(raw["items"]),
                "active_nodes": dict(active) if isinstance(active, dict) else {},
            }
    except Exception:
        pass
    return {"next_seq": 1, "items": {}, "active_nodes": {}}


def _save_pending_store(m, store: Dict[str, Any]) -> None:
    items = store.get("items") or {}
    active = store.get("active_nodes") if isinstance(store.get("active_nodes"), dict) else {}
    if not items:
        store = {"next_seq": 1, "items": {}, "active_nodes": active}
    else:
        store = {"next_seq": max(1, int(store.get("next_seq") or 1)), "items": items, "active_nodes": active}
    path = _pending_path(m)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _register_pending_item(
    m,
    *,
    kind: str,
    target: str,
    project: str = "",
    image_ref: str = "",
    tag: str = "",
    summary: str = "",
    node_id: str = "",
    node_name: str = "",
    cid: str = "",
) -> int:
    """Register or reuse a numbered pending item for WeCom quick replies."""
    norm_target = target.strip().lstrip("/")
    norm_node = str(node_id or "").strip()
    with _STATE_LOCK:
        store = _load_pending_store(m)
        items = store["items"]
        for seq_str, entry in items.items():
            if (
                entry.get("kind") == kind
                and entry.get("target") == norm_target
                and str(entry.get("node_id") or "") == norm_node
            ):
                entry.update(
                    {
                        "project": project or entry.get("project", ""),
                        "image_ref": image_ref or entry.get("image_ref", ""),
                        "tag": tag or entry.get("tag", ""),
                        "summary": summary or entry.get("summary", ""),
                        "node_id": norm_node,
                        "node_name": node_name or entry.get("node_name", ""),
                        "cid": cid or entry.get("cid", ""),
                        "updated_at": int(time.time()),
                    }
                )
                _save_pending_store(m, store)
                return int(seq_str)
        seq = max(1, int(store.get("next_seq") or 1))
        while str(seq) in items:
            seq += 1
        items[str(seq)] = {
            "seq": seq,
            "kind": kind,
            "target": norm_target,
            "project": project,
            "image_ref": image_ref,
            "tag": tag,
            "summary": summary[:160],
            "node_id": norm_node,
            "node_name": node_name,
            "cid": cid,
            "updated_at": int(time.time()),
        }
        store["next_seq"] = seq + 1
        _save_pending_store(m, store)
        return seq


def _get_active_node_id(m, userid: str) -> str:
    with _STATE_LOCK:
        store = _load_pending_store(m)
        saved = str((store.get("active_nodes") or {}).get(userid) or multi_host.LOCAL_NODE_ID)
    if saved == multi_host.LOCAL_NODE_ID:
        return saved
    nodes = multi_host.list_nodes(m.data)
    if any(n.get("id") == saved for n in nodes):
        return saved
    return multi_host.LOCAL_NODE_ID


def _set_active_node_id(m, userid: str, node_id: str) -> None:
    clean = str(node_id or multi_host.LOCAL_NODE_ID).strip() or multi_host.LOCAL_NODE_ID
    with _STATE_LOCK:
        store = _load_pending_store(m)
        active = dict(store.get("active_nodes") or {})
        if clean == multi_host.LOCAL_NODE_ID:
            active.pop(userid, None)
        else:
            active[userid] = clean
        store["active_nodes"] = active
        _save_pending_store(m, store)


def _node_by_id(m, node_id: str) -> Optional[Dict[str, Any]]:
    nid = str(node_id or multi_host.LOCAL_NODE_ID).strip() or multi_host.LOCAL_NODE_ID
    for n in multi_host.list_nodes(m.data):
        if n.get("id") == nid:
            return n
    return None


def _resolve_node(m, raw_query: str) -> Tuple[Optional[Dict[str, Any]], Optional[CardReply]]:
    """Resolve a node by alias, 1-based index, exact id/name/tag, or unique substring."""
    q = str(raw_query or "").strip()
    nodes = multi_host.list_nodes(m.data)
    if not q or q.lower() in {"local", "self", "本机", "本地", "主站", "主节点"}:
        return nodes[0], None

    m_idx = re.fullmatch(r"(?:n|#)?(\d+)", q, re.IGNORECASE)
    if m_idx:
        idx = int(m_idx.group(1))
        if 1 <= idx <= len(nodes):
            return nodes[idx - 1], None
        avail = tuple(f"节点{i} · {n['name']}" for i, n in enumerate(nodes[:8], 1))
        return None, CardReply(
            title=f"❓ 节点编号超出范围：{q}",
            gray=f"当前共 {len(nodes)} 个节点",
            lines=avail,
            highlight="请用「@节点名 状态」或「切 节点名」",
            path="/nodes",
            btntxt="多主机管理",
        )

    ql = q.lower()
    for n in nodes:
        if str(n.get("id") or "").lower() == ql or str(n.get("name") or "").lower() == ql:
            return n, None

    tag_hits = [n for n in nodes if any(str(t).lower() == ql for t in (n.get("tags") or []))]
    if len(tag_hits) == 1:
        return tag_hits[0], None

    sub_hits = [
        n for n in nodes
        if ql in str(n.get("name") or "").lower() or ql in str(n.get("id") or "").lower()
    ]
    if len(sub_hits) == 1:
        return sub_hits[0], None
    if len(sub_hits) > 1:
        lines = tuple(f"• {n['name']}（{n['id']}）" for n in sub_hits[:6])
        return None, CardReply(
            title=f"❓ 匹配到多个节点：{q}",
            gray="请使用更精确的名称或节点编号",
            lines=lines,
            highlight="回复「节点」查看列表，或用「@节点全名 指令」",
            path="/nodes",
            btntxt="多主机管理",
        )

    avail = tuple(f"节点{i} · {n['name']}" for i, n in enumerate(nodes[:8], 1))
    return None, CardReply(
        title=f"❓ 未找到节点：{q}",
        gray="当前已纳管节点如下（请用「@节点名 指令」或「切 节点名」）",
        lines=avail,
        highlight="提示：直接发纯数字会触发待处理列表编号，切换节点请用「切 极空间」",
        path="/nodes",
        btntxt="多主机管理",
    )


def _split_attached_node_prefix(m, raw_token: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Support no-space Chinese commands like `@极空间容器` or `@极空间镜像更新`."""
    token = str(raw_token or "").strip()
    if not token:
        return None, ""
    nodes = multi_host.list_nodes(m.data)
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for n in nodes:
        nm = str(n.get("name") or "").strip()
        if nm:
            candidates.append((nm, n))
            first_word = nm.split()[0]
            if len(first_word) >= 2 and first_word != nm:
                candidates.append((first_word, n))
            if nm.endswith("节点") and len(nm) >= 4:
                candidates.append((nm[:-2], n))
        if n.get("is_local"):
            for alias in ("本机", "本地", "主站", "local"):
                candidates.append((alias, n))
        for tag in (n.get("tags") or []):
            t = str(tag or "").strip()
            if len(t) >= 2:
                candidates.append((t, n))
    # Longest prefix first so specific node names win
    candidates.sort(key=lambda x: len(x[0]), reverse=True)
    tl = token.lower()
    for prefix, node in candidates:
        pl = prefix.lower()
        if tl.startswith(pl) and len(token) > len(prefix):
            rest = token[len(prefix):].strip()
            if rest:
                return node, rest
    return None, ""


def _remove_pending_item(m, *, seq: Optional[int] = None, target: str = "", kind: str = "") -> None:
    norm_target = target.strip().lstrip("/")
    with _STATE_LOCK:
        store = _load_pending_store(m)
        items = store["items"]
        changed = False
        if seq is not None and str(seq) in items:
            items.pop(str(seq), None)
            changed = True
        if norm_target:
            for k in [
                s
                for s, entry in items.items()
                if entry.get("target") == norm_target and (not kind or entry.get("kind") == kind)
            ]:
                items.pop(k, None)
                changed = True
        if changed:
            _save_pending_store(m, store)


def _extract_target_from_message(event: str, raw_message: str) -> Tuple[str, str, str]:
    """Extract (target_name, image_ref, tag) from LyDeck's outbound notification text."""
    msg = str(raw_message or "").strip()
    if event == "available":
        m1 = re.search(r"^(\S+)\s+有新版本.*?容器\s+([^\s·）)]+)", msg)
        if m1:
            img_ref, cname = m1.group(1), m1.group(2)
            tag = update_policy._extract_tag_from_ref(img_ref) or "latest"
            return cname, img_ref, tag
        m2 = re.search(r"项目\s+([^\s：:（(]+)", msg)
        if m2:
            return m2.group(1), "", ""
        m3 = re.search(r"容器\s+([^\s·（）()：:]+)", msg)
        if m3:
            return m3.group(1), "", ""
    elif event == "container":
        m_paren = re.search(r"[（(]([^（）()\s]+)[）)]", msg)
        if m_paren:
            return m_paren.group(1).lstrip("/"), "", ""
        first = msg.split()[0] if msg.split() else ""
        if first:
            return first.lstrip("/"), "", ""
    return "", "", ""


def enrich_wecom_notification(m, cfg: dict, event: str, raw_message: str, formatted_text: str) -> str:
    """Append clean interactive number & compact action hint to WeCom app alerts."""
    if not (cfg or {}).get("interactive_enabled"):
        return formatted_text
    if event not in ("available", "container"):
        return formatted_text
    if event == "available" and any(k in str(raw_message or "") for k in ("已完成自动更新", "更新完成", "已完成更新")):
        return formatted_text
    target, image_ref, tag = _extract_target_from_message(event, raw_message)
    if not target:
        return formatted_text
    seq = _register_pending_item(
        m,
        kind="update" if event == "available" else "alert",
        target=target,
        image_ref=image_ref,
        tag=tag,
        summary=raw_message,
    )
    if event == "available":
        hint = (
            f"\n\n📌 编号 #{seq}（{target}）\n"
            f"回复：更新 {seq}（或直接回 {seq}）· 略 {seq} · 锁 {seq} · 回滚 {seq}"
        )
    else:
        hint = (
            f"\n\n📌 编号 #{seq}（{target}）\n"
            f"回复：重启{seq} · 日志{seq} · 状态"
        )
    return f"{formatted_text.rstrip()}{hint}"


def _truncate_utf8(text: str, max_bytes: int = WECOM_TEXT_MAX_BYTES) -> str:
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or "")
    suffix = "\n…(内容过长已截断)".encode("utf-8")
    cut = raw[: max(64, max_bytes - len(suffix))].decode("utf-8", errors="ignore")
    return cut + suffix.decode("utf-8")


def build_wecom_menu_payload() -> Dict[str, Any]:
    """Bottom custom menu for WeCom self-built app (works in both WeChat & WeCom)."""
    return {
        "button": [
            {
                "name": "节点状态",
                "sub_button": [
                    {"type": "click", "name": "当前节点状态", "key": "状态"},
                    {"type": "click", "name": "多节点总览", "key": "节点"},
                    {"type": "click", "name": "切回本机节点", "key": "切换 本机"},
                ],
            },
            {
                "name": "更新管理",
                "sub_button": [
                    {"type": "click", "name": "待处理列表", "key": "列表"},
                    {"type": "click", "name": "立即检查更新", "key": "检查"},
                ],
            },
            {"type": "click", "name": "快捷帮助", "key": "帮助"},
        ]
    }


def sync_wecom_menu(cfg: dict) -> Tuple[bool, str]:
    """Push the interactive bottom menu to WeCom for this self-built app."""
    try:
        access_token, proxy, agentid = delivery._get_wecom_access_token(cfg)
    except Exception as exc:
        return False, str(exc)
    try:
        resp = requests.post(
            f"{proxy}/cgi-bin/menu/create",
            params={"access_token": access_token, "agentid": agentid},
            json=build_wecom_menu_payload(),
            timeout=10,
            allow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode", 0) != 0:
            return False, delivery._wecom_err_msg(data.get("errcode"), data.get("errmsg"))
        return True, "底部菜单已同步到企业微信（重新进入对话窗口即可生效）"
    except Exception as exc:
        return False, f"同步底部菜单失败：{exc}"


def _send_reply(m, cfg: dict, userid: str, payload: ReplyPayload) -> None:
    if isinstance(payload, CardReply):
        desc = payload.to_card_description()
        if desc is not None:
            try:
                access_token, proxy, agentid = delivery._get_wecom_access_token(cfg)
                panel_url = str(cfg.get("panel_url") or "").strip().rstrip("/")
                card_url = f"{panel_url}{payload.path}" if panel_url else "https://work.weixin.qq.com"
                btntxt = payload.btntxt if panel_url else "详情"
                body = {
                    "touser": userid,
                    "msgtype": "textcard",
                    "agentid": agentid,
                    "textcard": {
                        "title": payload.title.encode("utf-8")[:128].decode("utf-8", errors="ignore"),
                        "description": desc,
                        "url": card_url,
                        "btntxt": btntxt,
                    },
                }
                sr = requests.post(
                    f"{proxy}/cgi-bin/message/send",
                    params={"access_token": access_token},
                    json=body,
                    timeout=10,
                    allow_redirects=False,
                )
                sr.raise_for_status()
                sdata = sr.json()
                if sdata.get("errcode", 0) == 0:
                    return
                logging.warning("WeCom textcard reply rejected (%s), falling back to text", sdata)
            except Exception as exc:
                logging.warning("WeCom textcard reply failed for %s: %s", userid, exc)
        text = payload.to_plain_text()
    else:
        text = str(payload or "")

    reply_cfg = dict(cfg or {})
    reply_cfg["touser"] = userid
    reply_cfg["msgtype"] = "text"
    try:
        delivery._send_wecom_app(reply_cfg, _truncate_utf8(text))
    except Exception as exc:
        logging.warning("WeCom interactive reply failed for %s: %s", userid, exc)


def _is_user_allowed(cfg: dict, userid: str) -> bool:
    uid = str(userid or "").strip()
    if not uid:
        return False
    raw_allowed = str(cfg.get("allowed_users") or "").strip()
    if raw_allowed:
        allowed = {x.strip() for x in re.split(r"[|,\s;，]+", raw_allowed) if x.strip()}
        return "*" in allowed or "@all" in allowed or uid in allowed
    touser = str(cfg.get("touser") or "@all").strip()
    if touser and touser != "@all":
        allowed = {x.strip() for x in re.split(r"[|,\s;，]+", touser) if x.strip()}
        return uid in allowed
    return True


def _mark_msg_seen(msg_id: str) -> bool:
    """Return True if msg_id was already processed (WeCom duplicate retry)."""
    if not msg_id:
        return False
    with _STATE_LOCK:
        if msg_id in _SEEN_MSG_IDS:
            return True
        _SEEN_MSG_IDS[msg_id] = time.time()
        while len(_SEEN_MSG_IDS) > MSG_DEDUP_LIMIT:
            _SEEN_MSG_IDS.popitem(last=False)
        return False


def _set_confirm(userid: str, action: str, target: str, meta: Optional[dict] = None) -> None:
    with _STATE_LOCK:
        _PENDING_CONFIRM[userid] = {
            "action": action,
            "target": target,
            "meta": dict(meta or {}),
            "expires_at": time.time() + CONFIRM_TTL_SECONDS,
        }


def _pop_confirm(userid: str) -> Optional[Dict[str, Any]]:
    with _STATE_LOCK:
        item = _PENDING_CONFIRM.pop(userid, None)
        if not item:
            return None
        if item.get("expires_at", 0) < time.time():
            return None
        return item


def _sync_live_pending_items(m) -> List[Dict[str, Any]]:
    """Merge live DB updates & unhealthy containers into the numbered pending list."""
    live_updates: Dict[str, Dict[str, str]] = {}
    live_alerts: Dict[str, Dict[str, str]] = {}

    try:
        with m.status_db() as conn:
            for name, state, detail in conn.execute("SELECT name, state, detail FROM checks"):
                if state == "有更新":
                    live_updates[name] = {"target": name, "summary": detail or "有新版本"}
            for proj, state in conn.execute("SELECT project, state FROM stack_updates"):
                if state and ("更新" in state or "项更新" in state) and "完成" not in state:
                    live_updates.setdefault(proj, {"target": proj, "project": proj, "summary": state})
    except Exception:
        pass

    try:
        with closing(m.docker.from_env(timeout=6)) as client:
            raw_containers = client.api.containers(all=True)
            for item in monitor.fleet(raw_containers)["alerts"]:
                cname = item["name"].lstrip("/")
                live_alerts[cname] = {"target": cname, "summary": item.get("reason") or "状态异常"}
    except Exception:
        pass

    for cname, info in live_updates.items():
        _register_pending_item(
            m,
            kind="update",
            target=cname,
            project=info.get("project", ""),
            summary=info.get("summary", "有新版本"),
        )
    for cname, info in live_alerts.items():
        _register_pending_item(
            m,
            kind="alert",
            target=cname,
            summary=info.get("summary", "状态异常"),
        )

    with _STATE_LOCK:
        store = _load_pending_store(m)
        items = sorted(store["items"].values(), key=lambda x: int(x.get("seq") or 0))
    return items


def _resolve_target(m, raw_ref: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Resolve `#1` / `1` or a literal container/project name."""
    ref = str(raw_ref or "").strip()
    if not ref:
        return None, ""
    m_num = re.fullmatch(r"#?(\d+)", ref)
    if m_num:
        seq = int(m_num.group(1))
        with _STATE_LOCK:
            store = _load_pending_store(m)
            entry = store["items"].get(str(seq))
        if entry:
            return dict(entry), str(entry.get("target") or "")
        return None, ""
    return None, ref.lstrip("/")


def _cmd_help(active_node: Optional[Dict[str, Any]] = None) -> CardReply:
    gray = "点击底部菜单，或直接回复以下简短指令"
    if active_node and not active_node.get("is_local"):
        gray = f"当前默认节点：{active_node['name']}（回复「切 本机」切回）"
    return CardReply(
        title=f"📖 {brand.APP_NAME} 快捷指令",
        gray=gray,
        lines=(
            "节点 · 多节点集群状态与编号",
            "切 2 / @节点名 指令 · 跨节点路由",
            "状态 / 列表 / 容器 / 检查",
            "更新 / 略 / 锁 / 回滚 / 重启 / 停止 / 启动 / 日志",
            "示例：@大阪 状态 · @极空间 容器 · 菜单",
        ),
        highlight="小提示：直接回复编号（如 1）可一键执行默认操作",
        path="/nodes",
        btntxt="多主机管理",
    )


def _cmd_nodes(m, userid: str) -> CardReply:
    nodes = multi_host.list_nodes(m.data)
    active_id = _get_active_node_id(m, userid)
    remote_ids = [n["id"] for n in nodes if not n.get("is_local") and n.get("enabled") and n.get("endpoint")]
    if remote_ids:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(remote_ids))) as pool:
            futs = [pool.submit(multi_host.probe_node, m.data, nid) for nid in remote_ids]
            for fut in futs:
                try:
                    fut.result(timeout=7)
                except Exception:
                    pass
        nodes = multi_host.list_nodes(m.data)

    # Refresh local node summary best-effort
    local_running, local_total = 0, 0
    local_cpu = None
    try:
        with closing(m.docker.from_env(timeout=5)) as client:
            raw = client.api.containers(all=True)
            local_total = len(raw)
            local_running = sum(1 for c in raw if c.get("State") == "running")
    except Exception:
        pass
    try:
        snap = m.app.extensions["monitor"].snapshot("live")
        if snap and snap.get("percent"):
            local_cpu = snap["percent"][0]
    except Exception:
        pass

    lines: List[str] = []
    online_cnt = 0
    for idx, n in enumerate(nodes, 1):
        is_local = bool(n.get("is_local"))
        status = "online" if is_local else str(n.get("status") or "unknown")
        if status == "online":
            online_cnt += 1
        dot = "🟢" if status == "online" else ("🟡" if status == "pending" else "🔴")
        cur_mark = " ★" if n.get("id") == active_id else ""
        if is_local:
            cpu_txt = f" · CPU {local_cpu:.0f}%" if isinstance(local_cpu, (int, float)) else ""
            c_txt = f" · {local_running}/{local_total} 容器" if local_total else ""
            lines.append(f"[{idx}] {dot} {n['name']}{cur_mark}{c_txt}{cpu_txt}")
        else:
            sm = n.get("summary") or {}
            if status == "online" and sm:
                ct = int(sm.get("containers_total", 0) or 0)
                cr = int(sm.get("containers_running", 0) or 0)
                cpu = sm.get("cpu_percent")
                cpu_txt = f" · CPU {float(cpu):.0f}%" if isinstance(cpu, (int, float)) else ""
                lines.append(f"[{idx}] {dot} {n['name']}{cur_mark} · {cr}/{ct} 容器{cpu_txt}")
            else:
                st_label = {"pending": "待注册", "auth_error": "凭据失效", "timeout": "超时"}.get(status, "离线")
                lines.append(f"[{idx}] {dot} {n['name']}{cur_mark} · {st_label}")

    return CardReply(
        title=f"🌐 多节点集群总览（{online_cnt}/{len(nodes)} 在线）",
        gray="★ 表示当前默认操作节点",
        lines=tuple(lines[:10]),
        highlight="回复「@节点名 状态/容器/更新」或「切 2」切换默认节点",
        path="/nodes",
        btntxt="打开多主机",
    )


def _cmd_switch_node(m, userid: str, raw_node: str) -> CardReply:
    node, err = _resolve_node(m, raw_node)
    if err or not node:
        return err or CardReply(title="❓ 未找到节点", path="/nodes")
    _set_active_node_id(m, userid, node["id"])
    if node.get("is_local"):
        return CardReply(
            title=f"✅ 已切回：{node['name']}",
            gray="后续直接回复的指令将在本机执行",
            lines=("仍可随时使用「@节点名 指令」单次操作远程节点。",),
            highlight="回复「状态」查看本机 · 回复「节点」查看集群",
            path="/docker/dashboard",
            btntxt="打开仪表盘",
        )
    return CardReply(
        title=f"✅ 已切换默认节点：{node['name']}",
        gray="后续指令将自动路由到该远程节点",
        lines=(
            "可直接回复：状态 · 容器 · 检查 · 更新 · 重启 / 日志",
            "随时回复「切 本机」切回主站，或用「@本机 状态」临时查看。",
        ),
        highlight="回复「容器」立即查看该节点容器编号",
        path="/nodes",
        btntxt="多主机管理",
    )


def _cmd_remote_status(m, node: Dict[str, Any]) -> CardReply:
    name = node["name"]
    ok, info = multi_host.probe_node(m.data, node["id"])
    if not ok:
        return CardReply(
            title=f"🔴 【{name}】离线或异常",
            gray=str(info.get("status") or "offline"),
            lines=(str(info.get("message") or "无法连接远程 Agent"),),
            highlight="请在「多主机节点」检查 Agent 状态与连通性",
            path="/nodes",
            btntxt="检查节点",
        )
    sm = info.get("summary") or {}
    cpu = float(sm.get("cpu_percent", 0) or 0)
    mem = float(sm.get("memory_percent", 0) or 0)
    cr = int(sm.get("containers_running", 0) or 0)
    ct = int(sm.get("containers_total", 0) or 0)
    arch = sm.get("arch") or "unknown"
    ver = sm.get("agent_version") or "1.0"
    refreshed = _node_by_id(m, node["id"]) or node
    upd_ok = "支持远程更新" if refreshed.get("remote_update_supported", True) else "仅基础监控/控制"
    return CardReply(
        title=f"📊 【{name}】运行状态",
        gray=f"在线 · Agent v{ver} ({arch})",
        lines=(
            f"CPU {cpu:.1f}%  ·  内存 {mem:.1f}%",
            f"容器：{cr} 运行 / {max(0, ct - cr)} 停止（共 {ct}）",
            f"能力：{upd_ok}",
        ),
        highlight=f"回复「@{name} 容器」查看列表 · 「@{name} 更新 容器名」执行更新",
        path="/nodes",
        btntxt="打开多主机",
    )


def _cmd_remote_list(m, node: Dict[str, Any]) -> CardReply:
    name = node["name"]
    try:
        res = multi_host.fetch_node_containers(None, m.data, node["id"])
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{name}】读取容器失败",
            gray="远程 Agent 请求异常",
            lines=(str(exc)[:220],),
            path="/nodes",
            btntxt="检查节点",
        )
    containers = list(res.get("containers") or [])
    if not containers:
        return CardReply(
            title=f"📦 【{name}】容器列表",
            gray="当前无容器",
            lines=("该远程节点暂无 Docker 容器。",),
            path="/nodes",
        )
    # Show stopped/unhealthy first so anomalies stand out, then running
    containers.sort(key=lambda c: (0 if c.get("state") != "running" else 1, str(c.get("display_name") or c.get("name") or "").lower()))
    lines: List[str] = []
    for c in containers[:10]:
        cname = str(c.get("name") or c.get("id") or "")
        disp = str(c.get("display_name") or cname)
        cid = str(c.get("id") or cname)
        img = _short_image_ref(c.get("image") or "")
        running = c.get("state") == "running"
        seq = _register_pending_item(
            m,
            kind="remote_container",
            target=cname,
            image_ref=str(c.get("image") or ""),
            summary=f"{name}:{c.get('state', '')}",
            node_id=node["id"],
            node_name=name,
            cid=cid,
        )
        icon = "🟢" if running else "🔴"
        suffix = f"（{img}）" if img else ""
        lines.append(f"[{seq}] {icon} {disp}{suffix}")
    if len(containers) > 10:
        lines.append(f"…其余 {len(containers) - 10} 个容器请在面板查看")
    running_n = sum(1 for c in containers if c.get("state") == "running")
    return CardReply(
        title=f"📦 【{name}】容器列表（{running_n}/{len(containers)} 运行）",
        gray="已分配跨节点快捷编号，可直接操作",
        lines=tuple(lines),
        highlight="回复：重启 编号 · 停止 编号 · 日志 编号 · 更新 编号",
        path="/nodes",
        btntxt="多主机管理",
    )


def _resolve_remote_container(m, node: Dict[str, Any], raw_ref: str) -> Tuple[Optional[str], str, Optional[CardReply]]:
    ref = str(raw_ref or "").strip()
    if not ref:
        return None, "", CardReply(
            title=f"❓ 【{node['name']}】请指定容器",
            gray="支持编号或容器名称",
            lines=(f"示例：@{node['name']} 重启 nginx，或先回复「@{node['name']} 容器」查看编号。",),
            path="/nodes",
        )
    entry, target = _resolve_target(m, ref)
    if entry and entry.get("node_id") == node["id"] and (entry.get("cid") or target):
        return str(entry.get("cid") or target), str(target or entry.get("cid")), None
    try:
        res = multi_host.fetch_node_containers(None, m.data, node["id"])
    except Exception as exc:
        return None, "", CardReply(
            title=f"❌ 【{node['name']}】连接失败",
            gray="无法读取远程容器列表",
            lines=(str(exc)[:220],),
            path="/nodes",
        )
    containers = res.get("containers") or []
    rl = ref.lstrip("/").lower()
    for c in containers:
        if rl in {str(c.get("name") or "").lower(), str(c.get("display_name") or "").lower(), str(c.get("id") or "").lower()}:
            return str(c.get("id") or c.get("name")), str(c.get("name") or c.get("id")), None
    hits = [
        c for c in containers
        if rl in str(c.get("name") or "").lower()
        or rl in str(c.get("display_name") or "").lower()
        or str(c.get("id") or "").lower().startswith(rl)
    ]
    if len(hits) == 1:
        c = hits[0]
        return str(c.get("id") or c.get("name")), str(c.get("name") or c.get("id")), None
    if len(hits) > 1:
        lines = tuple(f"• {c.get('name')}（{c.get('state')}）" for c in hits[:6])
        return None, "", CardReply(
            title=f"❓ 【{node['name']}】匹配到多个容器：{ref}",
            gray="请输入更完整的容器名或编号",
            lines=lines,
            path="/nodes",
        )
    return None, "", CardReply(
        title=f"❌ 【{node['name']}】未找到容器：{ref}",
        gray="请先查看该节点容器列表",
        lines=(f"回复「@{node['name']} 容器」核对名称或编号。",),
        path="/nodes",
    )


def _execute_remote_control(m, userid: str, node: Dict[str, Any], cid: str, cname: str, action: str) -> CardReply:
    act_cn = {"start": "启动", "stop": "停止", "restart": "重启"}.get(action, action)
    try:
        _ok, msg = multi_host.control_node_container(None, m.data, node["id"], cid, action)
        try:
            automation_ops.record_audit(
                m.data, f"wecom:{userid}", "remote_node", action, f"{node['name']}/{cname}", "ok", "via wecom_bot"
            )
        except Exception:
            pass
        return CardReply(
            title=f"✅ 【{node['name']}】已{act_cn}：{cname}",
            gray="远程节点操作已记录审计日志",
            lines=(str(msg)[:200],),
            highlight=f"回复「@{node['name']} 日志 {cname}」查看最新日志",
            path="/nodes",
            btntxt="多主机管理",
        )
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{node['name']}】{act_cn}失败：{cname}",
            gray="远程操作返回异常",
            lines=(str(exc)[:220],),
            path="/nodes",
        )


def _cmd_remote_control(m, userid: str, node: Dict[str, Any], raw_ref: str, action: str, confirmed: bool = False) -> CardReply:
    cid, cname, err = _resolve_remote_container(m, node, raw_ref)
    if err or not cid:
        return err or CardReply(title="❓ 未找到容器", path="/nodes")
    if action == "stop" and not confirmed:
        _set_confirm(userid, "remote_stop", cname, {"node_id": node["id"], "node_name": node["name"], "cid": cid})
        return CardReply(
            title=f"⚠️ 确认停止 【{node['name']}】{cname}",
            gray="远程容器停止 · 二次确认",
            lines=(f"即将停止远程节点「{node['name']}」上的容器 {cname}。",),
            highlight=f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」执行，或「取消」放弃",
            path="/nodes",
        )
    return _execute_remote_control(m, userid, node, cid, cname, action)


def _cmd_remote_logs(m, node: Dict[str, Any], raw_ref: str, tail: int = 40) -> ReplyPayload:
    cid, cname, err = _resolve_remote_container(m, node, raw_ref)
    if err or not cid:
        return err or f"❌ 未找到容器：{raw_ref}"
    tail = max(5, min(120, int(tail or 40)))
    try:
        res = multi_host.fetch_node_container_logs(None, m.data, node["id"], cid, tail=tail)
    except Exception as exc:
        return f"❌ 读取 【{node['name']}】{cname} 日志失败：{exc}"
    text = _ANSI_RE.sub("", str(res.get("lines") or "")).strip()
    if not text:
        return f"📄 【{node['name']}】{cname} 最近 {tail} 行日志为空。"
    header = f"📄 【{node['name']}】{cname}（最近 {tail} 行）\n\n"
    max_body = WECOM_TEXT_MAX_BYTES - len(header.encode("utf-8")) - 40
    body_bytes = text.encode("utf-8")
    if len(body_bytes) > max_body:
        text = "…(仅显示末尾)\n" + body_bytes[-max_body:].decode("utf-8", errors="ignore")
    return header + text


def _cmd_remote_check(m, node: Dict[str, Any], raw_ref: str = "") -> CardReply:
    name = node["name"]
    if not str(raw_ref or "").strip():
        try:
            res = multi_host.fetch_node_containers(None, m.data, node["id"])
            containers = list(res.get("containers") or [])
        except Exception as exc:
            return CardReply(
                title=f"❌ 【{name}】读取容器失败",
                gray="远程 Agent 异常",
                lines=(str(exc)[:220],),
                path="/nodes",
            )
        containers.sort(key=lambda c: (0 if c.get("state") == "running" else 1, str(c.get("name") or "").lower()))
        lines: List[str] = [f"远程节点检查/更新需指定容器名或编号（共 {len(containers)} 个容器）："]
        for c in containers[:8]:
            cname = str(c.get("name") or c.get("id") or "")
            cid = str(c.get("id") or cname)
            img = _short_image_ref(c.get("image") or "")
            seq = _register_pending_item(
                m,
                kind="remote_container",
                target=cname,
                image_ref=str(c.get("image") or ""),
                summary=f"{name}:{c.get('state', '')}",
                node_id=node["id"],
                node_name=name,
                cid=cid,
            )
            lines.append(f"[{seq}] {cname}" + (f"（{img}）" if img else ""))
        return CardReply(
            title=f"🔍 【{name}】请选择要检查/更新的容器",
            gray="支持按容器名（可模糊匹配）或编号指定",
            lines=tuple(lines),
            highlight=f"例如：@{name} 检查 komari · @{name} 更新 komari",
            path="/nodes",
            btntxt="多主机管理",
        )

    _cid, cname, err = _resolve_remote_container(m, node, raw_ref)
    if err or not cname:
        return err or CardReply(title=f"❓ 【{name}】未找到容器：{raw_ref}", path="/nodes")
    try:
        preview = multi_host.preview_remote_update(m.data, node["id"], targets=[cname])
    except multi_host.UnsupportedRemoteUpdate as exc:
        return CardReply(
            title=f"ℹ️ 【{name}】暂不支持远程更新检查",
            gray="需要升级远程 Agent",
            lines=(str(exc)[:220],),
            highlight=f"仍可使用「@{name} 容器 / 重启 / 日志」管理容器",
            path="/nodes",
            btntxt="多主机管理",
        )
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{name}】检查更新失败：{cname}",
            gray="远程 Agent 异常",
            lines=(str(exc)[:220],),
            path="/nodes",
        )
    items = list(preview.get("items") or [])
    if not items:
        return CardReply(
            title=f"❓ 【{name}】未匹配到容器：{cname}",
            gray="远程更新预览完成",
            lines=(str(preview.get("message") or "请核对容器名后重试。"),),
            path="/nodes",
        )
    it = items[0]
    tgt = str(it.get("name") or cname)
    img = _short_image_ref(it.get("target_image") or it.get("current_image") or it.get("image") or "")
    has_upd = bool(it.get("has_update"))
    cur_d = str(it.get("current_digest") or "")[:19]
    new_d = str(it.get("target_digest") or "")[:19]
    seq = _register_pending_item(
        m,
        kind="remote_update",
        target=tgt,
        image_ref=str(it.get("target_image") or it.get("current_image") or ""),
        summary="发现新版本" if has_upd else "已是最新",
        node_id=node["id"],
        node_name=name,
        cid=tgt,
    )
    if has_upd:
        return CardReply(
            title=f"🆕 【{name}】发现新版本：{tgt}",
            gray=f"镜像：{img or tgt} · 编号 #{seq}",
            lines=(f"摘要变化：{cur_d or '旧'} → {new_d or '新'}", "更新时将保留旧镜像，失败自动回滚。"),
            highlight=f"回复「更新 {seq}」或「@{name} 更新 {tgt}」立即升级",
            path="/nodes",
            btntxt="多主机管理",
        )
    return CardReply(
        title=f"✅ 【{name}】已是最新：{tgt}",
        gray=f"镜像：{img or tgt}",
        lines=(f"当前摘要：{cur_d or '已核对'}", "拉取校验无新镜像变更。"),
        highlight=f"如需强制重建可回复「@{name} 更新 {tgt}」",
        path="/nodes",
        btntxt="多主机管理",
    )


def _execute_remote_update(
    m,
    userid: str,
    node: Dict[str, Any],
    targets: Optional[List[str]] = None,
    plan_token: str = "",
) -> CardReply:
    name = node["name"]
    label = "、".join(targets) if targets else "全部可更新服务"
    try:
        _ok, msg, st = multi_host.trigger_remote_update(
            m.data, node["id"], targets=targets or None, plan_token=plan_token
        )
        try:
            automation_ops.record_audit(
                m.data, f"wecom:{userid}", "remote_node", "update", f"{name}/{label}", "ok", f"{st}: {msg[:100]}"
            )
        except Exception:
            pass
        return CardReply(
            title=f"✅ 【{name}】远程更新已执行",
            gray=f"目标：{label} · 状态：{st}",
            lines=(str(msg)[:220],),
            highlight=f"回复「@{name} 状态」查看节点最新状态",
            path="/nodes",
            btntxt="多主机管理",
        )
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{name}】远程更新失败",
            gray=f"目标：{label}",
            lines=(str(exc)[:220],),
            path="/nodes",
        )


def _cmd_remote_update(
    m,
    userid: str,
    node: Dict[str, Any],
    raw_ref: str = "",
    confirmed: bool = False,
) -> CardReply:
    if not str(raw_ref or "").strip():
        return _cmd_remote_check(m, node, "")
    _cid, cname, err = _resolve_remote_container(m, node, raw_ref)
    if err or not cname:
        return err or CardReply(title=f"❓ 【{node['name']}】未找到容器：{raw_ref}", path="/nodes")
    targets = [cname]
    if confirmed:
        return _execute_remote_update(m, userid, node, targets=targets)

    try:
        preview = multi_host.preview_remote_update(m.data, node["id"], targets=targets)
    except multi_host.UnsupportedRemoteUpdate as exc:
        return CardReply(
            title=f"ℹ️ 【{node['name']}】暂不支持远程更新",
            gray="请先升级该节点 Agent",
            lines=(str(exc)[:220],),
            path="/nodes",
        )
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{node['name']}】预览远程更新失败",
            gray="请检查节点连通性",
            lines=(str(exc)[:220],),
            path="/nodes",
        )
    items = list(preview.get("items") or [])
    first = items[0] if items else {}
    diff_line = (
        f"🆕 发现新镜像（{str(first.get('current_digest') or '')[:19]} → {str(first.get('target_digest') or '')[:19]}）"
        if first.get("has_update")
        else (str(preview.get("message") or "镜像已核对，确认后将使用最新镜像重建并保留回滚点。"))
    )
    label = "、".join(targets)
    _set_confirm(
        userid,
        "remote_update",
        label,
        {
            "node_id": node["id"],
            "node_name": node["name"],
            "targets": targets,
            "plan_token": preview.get("plan_token") or "",
        },
    )
    return CardReply(
        title=f"⚠️ 确认更新 【{node['name']}】{label}",
        gray="远程节点更新 · 二次确认",
        lines=(
            f"目标：{label}",
            diff_line,
        ),
        highlight=f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」执行，或「取消」放弃",
        path="/nodes",
        btntxt="多主机管理",
    )


def _cmd_remote_pull(m, userid: str, node: Dict[str, Any], image_ref: str) -> CardReply:
    img = str(image_ref or "").strip()
    if not img:
        return CardReply(
            title=f"❓ 【{node['name']}】请指定镜像名",
            gray="用法示例",
            lines=(f"@{node['name']} 拉取 nginx:latest",),
            path="/nodes",
        )
    try:
        _ok, msg = multi_host.pull_node_image(None, m.data, node["id"], img)
        try:
            automation_ops.record_audit(
                m.data, f"wecom:{userid}", "remote_node", "pull", f"{node['name']}/{img}", "ok", "via wecom_bot"
            )
        except Exception:
            pass
        return CardReply(
            title=f"✅ 【{node['name']}】镜像拉取完成",
            gray=img,
            lines=(str(msg)[:220],),
            path="/nodes",
        )
    except Exception as exc:
        return CardReply(
            title=f"❌ 【{node['name']}】拉取镜像失败",
            gray=img,
            lines=(str(exc)[:220],),
            path="/nodes",
        )


def _cmd_status(m) -> CardReply:
    now_str = time.strftime("%m-%d %H:%M", time.gmtime(time.time() + 28800))
    lines: List[str] = []
    try:
        snap = m.app.extensions["monitor"].snapshot("live")
        if snap and snap.get("percent"):
            cpu, mem, disk = snap["percent"][:3]
            fmt = lambda v: f"{v:.1f}%" if isinstance(v, (int, float)) else "—"
            lines.append(f"CPU {fmt(cpu)}  ·  内存 {fmt(mem)}  ·  磁盘 {fmt(disk)}")
    except Exception:
        lines.append("宿主机监控暂不可用")

    alert_names: List[str] = []
    try:
        with closing(m.docker.from_env(timeout=6)) as client:
            raw = client.api.containers(all=True)
            running = sum(1 for c in raw if c.get("State") == "running")
            stopped = len(raw) - running
            alerts = monitor.fleet(raw)["alerts"]
            lines.append(f"容器：{running} 运行 / {stopped} 停止 / {len(alerts)} 异常")
            alert_names = [a["name"].lstrip("/") for a in alerts[:5]]
    except Exception as exc:
        lines.append(f"容器状态读取失败：{type(exc).__name__}")

    pending = _sync_live_pending_items(m)
    upd_cnt = sum(1 for x in pending if x.get("kind") == "update")
    lines.append(f"待处理更新：{upd_cnt} 项")
    if alert_names:
        lines.append("异常容器：" + "、".join(alert_names))

    remote_nodes = [n for n in multi_host.list_nodes(m.data) if not n.get("is_local")]
    if remote_nodes:
        on = sum(1 for n in remote_nodes if n.get("status") == "online")
        lines.append(f"远程节点：{on}/{len(remote_nodes)} 在线（回复「节点」或 @节点名 操控）")

    highlight = "回复「列表」查看编号并操作" if (upd_cnt or alert_names) else "所有容器运行正常"
    return CardReply(
        title=f"📊 {brand.APP_NAME} 运行总览",
        gray=f"本机实时状态 · {now_str}",
        lines=tuple(lines),
        highlight=highlight,
        path="/docker/dashboard",
        btntxt="打开仪表盘",
    )


def _cmd_list(m) -> CardReply:
    items = _sync_live_pending_items(m)
    if not items:
        return CardReply(
            title=f"📋 {brand.APP_NAME} 待处理列表",
            gray="当前无待更新镜像或异常容器",
            lines=("全部受管项目均为最新状态。",),
            highlight="回复「检查」立即扫描更新 · 回复「状态」看总览",
            path="/update-center",
            btntxt="打开更新中心",
        )

    lines: List[str] = []
    for item in items[:10]:
        seq = item["seq"]
        icon = "🐳" if item.get("kind") == "update" else "🚨"
        target = item.get("target") or "未知"
        short_img = _short_image_ref(item.get("image_ref") or "")
        if short_img:
            lines.append(f"[{seq}] {icon} {target}（{short_img}）")
        else:
            lines.append(f"[{seq}] {icon} {target}")
    if len(items) > 10:
        lines.append(f"…其余 {len(items) - 10} 项请在面板查看")

    return CardReply(
        title=f"📋 待处理项目（{len(items)} 项）",
        gray="直接回复编号一键操作，或配合动作词使用",
        lines=tuple(lines),
        highlight="回复：1 更新 · 略1 忽略 · 锁1 锁定 · 重启1 · 日志1",
        path="/update-center",
        btntxt="打开更新中心",
    )


def _cmd_restart(m, userid: str, raw_ref: str) -> CardReply:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return CardReply(
            title="❓ 未找到容器",
            gray=f"输入：{raw_ref}",
            lines=("请先点底部「待处理列表」核对编号，或直接输入容器名。",),
            path="/docker/containers",
            btntxt="查看容器",
        )
    with m.operations:
        with closing(m.docker.from_env(timeout=15)) as client:
            try:
                container = client.containers.get(target)
            except m.docker.errors.NotFound:
                return CardReply(
                    title="❌ 未找到容器",
                    gray=target,
                    lines=("请确认容器名称是否正确。",),
                    path="/docker/containers",
                )
            if container.short_id == socket.gethostname():
                return CardReply(
                    title="🛡️ 安全限制",
                    gray=container.name,
                    lines=(f"不允许通过聊天重启 {brand.APP_NAME} 面板自身。",),
                    path="/docker/containers",
                )
            cname = container.name
            try:
                container.restart(timeout=15)
                container.reload()
                _remove_pending_item(m, seq=entry["seq"] if entry else None, target=cname, kind="alert")
                try:
                    automation_ops.record_audit(
                        m.data, f"wecom:{userid}", "container", "restart", cname, "ok", "via wecom_bot"
                    )
                except Exception:
                    pass
                return CardReply(
                    title=f"✅ 已重启：{cname}",
                    gray="操作已记录到审计日志",
                    lines=(f"当前状态：{container.status}",),
                    highlight="回复「日志 " + cname + "」可查看启动日志",
                    path="/docker/containers",
                    btntxt="查看容器",
                )
            except Exception as exc:
                return CardReply(
                    title=f"❌ 重启失败：{cname}",
                    gray="Docker 返回异常",
                    lines=(str(exc)[:180],),
                    path="/docker/containers",
                )


def _cmd_logs(m, raw_ref: str, tail: int = 40) -> str:
    _, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或容器：{raw_ref}\n回复「列表」查看可用编号。"
    tail = max(5, min(120, int(tail or 40)))
    with closing(m.docker.from_env(timeout=10)) as client:
        try:
            container = client.containers.get(target)
            raw_bytes = container.logs(tail=tail, timestamps=False)
        except m.docker.errors.NotFound:
            return f"❌ 未找到容器：{target}"
        except Exception as exc:
            return f"❌ 读取 {target} 日志失败：{exc}"
    text = _ANSI_RE.sub("", raw_bytes.decode("utf-8", errors="replace")).strip()
    if not text:
        return f"📄 {container.name} 最近 {tail} 行日志为空。"
    header = f"📄 {container.name}（最近 {tail} 行）\n\n"
    max_body = WECOM_TEXT_MAX_BYTES - len(header.encode("utf-8")) - 40
    body_bytes = text.encode("utf-8")
    if len(body_bytes) > max_body:
        text = "…(仅显示末尾)\n" + body_bytes[-max_body:].decode("utf-8", errors="ignore")
    return header + text


def _cmd_ignore(m, userid: str, raw_ref: str) -> CardReply:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return CardReply(
            title="❓ 未找到目标",
            gray=f"输入：{raw_ref}",
            lines=("回复「列表」查看当前待处理编号。",),
            path="/update-center",
        )
    tag = (entry or {}).get("tag") or ""
    if not tag:
        try:
            with closing(m.docker.from_env(timeout=6)) as client:
                c = client.containers.get(target)
                img = str((c.attrs.get("Config") or {}).get("Image") or "")
                tag = update_policy._extract_tag_from_ref(img) or "latest"
        except Exception:
            tag = "latest"
    update_policy.toggle_ignored_version(m.data, target, tag, ignore=True)
    _remove_pending_item(m, seq=entry["seq"] if entry else None, target=target, kind="update")
    try:
        automation_ops.record_audit(
            m.data, f"wecom:{userid}", "update", "ignore_version", target, "ok", f"tag={tag}; via wecom_bot"
        )
    except Exception:
        pass
    return CardReply(
        title=f"⏭️ 已忽略版本：{target}",
        gray=f"已跳过标签：{tag}",
        lines=("当前版本不再重复提醒，后续发布新版本时仍会监测。",),
        path="/update-center",
        btntxt="打开更新中心",
    )


def _cmd_lock(m, userid: str, raw_ref: str) -> CardReply:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return CardReply(
            title="❓ 未找到目标",
            gray=f"输入：{raw_ref}",
            lines=("回复「列表」查看当前待处理编号。",),
            path="/update-center",
        )
    ref_img = (entry or {}).get("image_ref") or ""
    with m.operations, m.status_db() as conn:
        managed_row = conn.execute("SELECT project, spec FROM managed WHERE project=?", (target,)).fetchone()
        if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
            with closing(m.docker.from_env(timeout=10)) as engine:
                msg = m.stack_action(conn, engine, target, "policy", {"mode": "locked"})
            conn.commit()
            _remove_pending_item(m, seq=entry["seq"] if entry else None, target=target, kind="update")
            return CardReply(
                title=f"🔒 已锁定项目：{target}",
                gray="多服务 Compose 项目",
                lines=(str(msg),),
                path="/update-center",
            )

        update_policy.set_container_lock(m.data, conn, target, True, ref=ref_img, reason="企业微信锁定")
        conn.commit()
    _remove_pending_item(m, seq=entry["seq"] if entry else None, target=target, kind="update")
    try:
        automation_ops.record_audit(
            m.data, f"wecom:{userid}", "update", "lock", target, "ok", "via wecom_bot"
        )
    except Exception:
        pass
    return CardReply(
        title=f"🔒 已锁定容器：{target}",
        gray="更新策略已设为锁定",
        lines=("不再自动更新或重复推送提醒。",),
        path="/update-center",
        btntxt="打开更新中心",
    )


def _execute_upgrade(m, userid: str, target: str, seq: Optional[int] = None) -> CardReply:
    with m.operations, m.status_db() as conn:
        with closing(m.docker.from_env(timeout=30)) as client:
            # 1. Multi-service managed Compose stack
            managed_row = conn.execute("SELECT project, spec FROM managed WHERE project=?", (target,)).fetchone()
            if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
                result = m.stack_action(conn, client, target, "upgrade", {})
                conn.commit()
                if "完成" in str(result):
                    _remove_pending_item(m, seq=seq, target=target, kind="update")
                    return CardReply(
                        title=f"✅ 更新完成：{target}",
                        gray="多服务 Compose 项目",
                        lines=("服务已重建并恢复运行，已自动保留回滚点。",),
                        highlight=f"如遇异常可回复「回滚 {target}」",
                        path="/update-center",
                    )
                return CardReply(
                    title=f"⚠️ 更新结果：{target}",
                    gray="多服务 Compose 项目",
                    lines=(str(result)[:220],),
                    path="/update-center",
                )

            # 2. Single container lookup
            try:
                container = client.containers.get(target)
            except m.docker.errors.NotFound:
                if managed_row:
                    c_list = [
                        c
                        for c in client.containers.list(all=True)
                        if c.labels.get("com.docker.compose.project") == target
                    ]
                    if len(c_list) == 1:
                        container = c_list[0]
                    else:
                        return CardReply(
                            title=f"❌ 未找到容器：{target}",
                            gray="项目未运行或包含多个实例",
                            lines=("请前往面板查看该项目状态。",),
                            path="/update-center",
                        )
                else:
                    return CardReply(
                        title=f"❌ 未找到目标：{target}",
                        gray="容器中不存在该名称",
                        lines=("回复「列表」核对编号或容器名。",),
                        path="/update-center",
                    )

            if container.short_id == socket.gethostname():
                return CardReply(
                    title="🛡️ 安全限制",
                    gray=container.name,
                    lines=(f"请通过 Web 面板「系统更新」升级 {brand.APP_NAME} 自身。",),
                    path="/update-center",
                )
            if takeover.privileged(container):
                return CardReply(
                    title="🛡️ 特权容器需面板授权",
                    gray=container.name,
                    lines=("特权容器仅允许管理员在 Web 面板单独确认后更新。",),
                    path="/update-center",
                )

            mode_row = conn.execute("SELECT mode FROM policies WHERE name=?", (container.name,)).fetchone()
            if mode_row and mode_row[0] == "locked":
                return CardReply(
                    title=f"🔒 容器已锁定：{container.name}",
                    gray="当前更新策略为「锁定」",
                    lines=("如需更新请先在面板解除锁定。",),
                    path="/update-center",
                )

            # 3. Single-service managed Compose container
            managed = m.managed_project(conn, container)
            if managed and len(yaml.safe_load(managed[2])["services"]) == 1:
                try:
                    state = m.inspect_one(conn, container, "upgrade", client=client)
                    conn.commit()
                except Exception as exc:
                    desc = getattr(exc, "description", None) or str(exc)
                    return CardReply(
                        title=f"❌ 更新失败：{container.name}",
                        gray="受管单服务项目",
                        lines=(str(desc)[:220],),
                        path="/update-center",
                    )
                if state == "更新完成":
                    _remove_pending_item(m, seq=seq, target=container.name, kind="update")
                    try:
                        automation_ops.record_audit(
                            m.data, f"wecom:{userid}", "update", "upgrade", container.name, "ok", "via wecom_bot"
                        )
                    except Exception:
                        pass
                    return CardReply(
                        title=f"✅ 更新完成：{container.name}",
                        gray="受管单服务项目",
                        lines=("镜像已更新并恢复运行，已保留回滚点。",),
                        highlight=f"如遇异常可回复「回滚 {container.name}」",
                        path="/update-center",
                    )
                return CardReply(
                    title=f"ℹ️ 更新结果：{container.name}",
                    gray="受管单服务项目",
                    lines=(str(state),),
                    path="/update-center",
                )

            # 4. Adopted standalone container -> takeover.update()
            adopted = conn.execute(
                "SELECT project FROM adopted WHERE cid=? OR name=?",
                (container.id, container.name),
            ).fetchone()
            if adopted:
                project = adopted[0]
                row = takeover.entry(conn, project)
                if not row or row[0] != container.id or takeover.blocked(container):
                    return CardReply(
                        title=f"⚠️ 暂不支持直接更新：{container.name}",
                        gray="接管状态校验未通过",
                        lines=("容器配置或挂载受保护，请前往面板「镜像更新中心」预览后更新。",),
                        path="/update-center",
                    )
                ref = row[2]
                tag = update_policy._extract_tag_from_ref(ref) or "latest"
                scan = discovery.scan_info(conn, container)
                if scan["skip"]:
                    return CardReply(
                        title=f"已跳过更新：{container.name}", gray=scan["skip"],
                        lines=(scan["reason"],), path="/update-center",
                    )
                try:
                    state, digest = (m.check(container, force_remote=True)
                                     if scan["mode"] == "remote" else m.check(container))
                except Exception as exc:
                    return CardReply(
                        title=f"❌ 检查镜像失败：{container.name}",
                        gray="独立接管容器",
                        lines=(str(exc)[:200],),
                        path="/update-center",
                    )
                if state != "有更新" or not digest:
                    _remove_pending_item(m, seq=seq, target=container.name, kind="update")
                    return CardReply(
                        title=f"ℹ️ 无需更新：{container.name}",
                        gray="独立接管容器",
                        lines=(f"当前检查状态：{state}",),
                        path="/update-center",
                    )
                plan = dict(
                    tags={"container": tag},
                    digests={"container": digest},
                    ids={"container": container.id},
                    base=hashlib.sha256(takeover.source(row).encode()).hexdigest(),
                    inspect=takeover.fingerprint(container),
                )
                try:
                    result = takeover.update(m, conn, client, project, plan)
                except Exception as exc:
                    result = f"更新失败：{getattr(exc, 'description', None) or exc}"
                if result == "更新完成":
                    try:
                        conn.execute("DELETE FROM checks WHERE name=?", (container.name,))
                        conn.execute("DELETE FROM version_cache WHERE cid=?", (container.id,))
                        conn.commit()
                    except Exception:
                        pass
                    try:
                        discovery.wake.set()
                    except Exception:
                        pass
                    _remove_pending_item(m, seq=seq, target=container.name, kind="update")
                    try:
                        automation_ops.record_audit(
                            m.data, f"wecom:{userid}", "update", "upgrade", container.name, "ok", "via wecom_bot (adopted)"
                        )
                    except Exception:
                        pass
                    return CardReply(
                        title=f"✅ 更新完成：{container.name}",
                        gray=f"独立接管容器 · {_short_image_ref(ref)}",
                        lines=("容器已使用最新镜像重建并恢复运行。",),
                        highlight=f"如遇异常可回复「回滚 {container.name}」",
                        path="/update-center",
                    )
                return CardReply(
                    title=f"❌ 更新失败：{container.name}",
                    gray="独立接管容器",
                    lines=(str(result)[:220],),
                    path="/update-center",
                )

            # 5. Unadopted standalone container
            return CardReply(
                title=f"ℹ️ 容器尚未接管：{container.name}",
                gray="独立容器未接入更新托管",
                lines=("请先在面板「镜像更新中心」点一次「接管」此容器，之后即可在微信直接一键更新与回滚。",),
                highlight="点下方按钮直达更新中心接管",
                path="/update-center",
                btntxt="前往接管",
            )


def _cmd_upgrade(m, userid: str, raw_ref: str, confirmed: bool = False) -> CardReply:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return CardReply(
            title="❓ 未找到更新目标",
            gray=f"输入：{raw_ref}",
            lines=("回复「列表」查看待处理编号。",),
            path="/update-center",
        )
    seq = entry["seq"] if entry else None

    if not confirmed:
        try:
            with m.status_db() as conn:
                managed_row = conn.execute(
                    "SELECT project, spec FROM managed WHERE project=?", (target,)
                ).fetchone()
                if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
                    _set_confirm(userid, "upgrade", target, {"seq": seq})
                    return CardReply(
                        title=f"⚠️ 确认更新：{target}",
                        gray="多服务 Compose 项目 · 二次确认",
                        lines=(f"即将拉取新镜像并重建 {target} 的全部服务。",),
                        highlight=f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」执行，或「取消」放弃",
                        path="/update-center",
                    )
        except Exception:
            pass
    return _execute_upgrade(m, userid, target, seq=seq)


def _execute_rollback(m, userid: str, target: str) -> CardReply:
    with m.operations, m.status_db() as conn:
        # Check adopted standalone container rollback first
        adopted = conn.execute("SELECT project FROM adopted WHERE name=? OR project=?", (target, target)).fetchone()
        if adopted and takeover.entry(conn, adopted[0]):
            project = adopted[0]
            with closing(m.docker.from_env(timeout=30)) as engine:
                result = takeover.update(m, conn, engine, project, None)
            conn.commit()
        else:
            project = target
            if not conn.execute(
                "SELECT 1 FROM stack_updates WHERE project=? AND rollback_spec IS NOT NULL", (project,)
            ).fetchone():
                try:
                    with closing(m.docker.from_env(timeout=10)) as client:
                        c = client.containers.get(target)
                        managed = m.managed_project(conn, c)
                        if managed:
                            project = managed[0]
                except Exception:
                    pass
            with closing(m.docker.from_env(timeout=30)) as engine:
                result = m.stack_action(conn, engine, project, "rollback")
            conn.commit()
    ok = "完成" in str(result) or "回滚" in str(result)
    try:
        automation_ops.record_audit(
            m.data, f"wecom:{userid}", "update", "rollback", project, "ok" if ok else "warn", str(result)[:120]
        )
    except Exception:
        pass
    return CardReply(
        title=f"{'✅ 回滚完成' if ok else '⚠️ 回滚结果'}：{project}",
        gray="已写入审计日志",
        lines=(str(result)[:220],),
        path="/update-center",
    )


def _cmd_rollback(m, userid: str, raw_ref: str, confirmed: bool = False) -> CardReply:
    _, target = _resolve_target(m, raw_ref)
    if not target:
        return CardReply(
            title="❓ 未找到回滚目标",
            gray=f"输入：{raw_ref}",
            lines=("回复「列表」查看可用编号或直接输入项目/容器名。",),
            path="/update-center",
        )
    if not confirmed:
        _set_confirm(userid, "rollback", target)
        return CardReply(
            title=f"⚠️ 确认回滚：{target}",
            gray="版本回滚 · 二次确认",
            lines=(f"即将把 {target} 回滚到上一保留版本。",),
            highlight=f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」执行，或「取消」放弃",
            path="/update-center",
        )
    return _execute_rollback(m, userid, target)


def _cmd_scan(m) -> CardReply:
    found_updates: List[str] = []
    failures = 0
    with closing(m.docker.from_env(timeout=20)) as client:
        with m.status_db() as conn:
            projects = {
                project
                for project, spec in conn.execute("SELECT project, spec FROM managed")
                if len(yaml.safe_load(spec)["services"]) > 1
            }
        for project in sorted(projects):
            try:
                with m.operations, m.status_db() as conn:
                    outcome = m.stack_action(conn, client, project, "check")
                    conn.commit()
                    if "更新" in str(outcome) and "已是当前版本" not in str(outcome):
                        found_updates.append(f"{project}（{outcome}）")
            except Exception:
                failures += 1
        for c in client.containers.list(all=True):
            try:
                if c.labels.get("com.docker.compose.project") not in projects:
                    with m.operations, m.status_db() as conn:
                        st = m.inspect_one(conn, c, "check", client=client)
                        if st == "有更新":
                            found_updates.append(c.name)
            except Exception:
                failures += 1

    if found_updates:
        items = _sync_live_pending_items(m)
        seq_by_target = {it.get("target"): it.get("seq") for it in items}
        lines = []
        for name in found_updates[:10]:
            bare = name.split("（", 1)[0]
            seq = seq_by_target.get(bare)
            prefix = f"[{seq}] " if seq else "• "
            lines.append(f"{prefix}🐳 {name}")
        return CardReply(
            title=f"🔍 发现 {len(found_updates)} 项镜像更新",
            gray="扫描已完成" + (f" · {failures} 项失败" if failures else ""),
            lines=tuple(lines),
            highlight="直接回复编号（如 1）即可更新 · 或回复「列表」",
            path="/update-center",
            btntxt="打开更新中心",
        )
    return CardReply(
        title="✅ 全部镜像已是最新",
        gray="扫描已完成" + (f" · {failures} 项失败" if failures else ""),
        lines=("暂未发现需要更新的容器镜像。",),
        path="/update-center",
        btntxt="打开更新中心",
    )


def handle_text_command(m, userid: str, raw_text: str, cfg: Optional[dict] = None) -> ReplyPayload:
    """Parse and execute a WeCom interactive text command for LyDeck (local + multi-node)."""
    text = str(raw_text or "").strip()
    if not text:
        return _cmd_help(_node_by_id(m, _get_active_node_id(m, userid)))

    text = re.sub(r"^/(?:ld|lydeck)\b\s*", "", text, flags=re.IGNORECASE).strip()
    if not text:
        return _cmd_list(m)

    lowered = text.lower()

    if lowered in {"取消", "cancel", "退出", "q"}:
        if _pop_confirm(userid):
            return CardReply(title="已取消待确认操作", gray="未做任何变更", path="/update-center")
        return CardReply(title="当前没有待确认的操作", gray="回复「帮助」查看快捷指令", path="/update-center")

    if lowered in {"确认", "确定", "confirm", "yes", "y"}:
        pending = _pop_confirm(userid)
        if not pending:
            return CardReply(
                title="确认已超时或不存在",
                gray=f"二次确认有效期 {CONFIRM_TTL_SECONDS} 秒",
                lines=("如需执行请重新发起指令。",),
                path="/update-center",
            )
        act = pending["action"]
        tgt = pending["target"]
        meta = pending.get("meta") or {}
        if act == "upgrade":
            return _execute_upgrade(m, userid, tgt, seq=meta.get("seq"))
        if act == "rollback":
            return _execute_rollback(m, userid, tgt)
        if act == "remote_stop":
            node = _node_by_id(m, meta.get("node_id", ""))
            if not node or node.get("is_local"):
                return CardReply(title="❌ 目标远程节点已不存在", path="/nodes")
            return _execute_remote_control(m, userid, node, str(meta.get("cid") or tgt), tgt, "stop")
        if act == "remote_update":
            node = _node_by_id(m, meta.get("node_id", ""))
            if not node or node.get("is_local"):
                return CardReply(title="❌ 目标远程节点已不存在", path="/nodes")
            return _execute_remote_update(
                m,
                userid,
                node,
                targets=meta.get("targets") or None,
                plan_token=str(meta.get("plan_token") or ""),
            )
        return CardReply(title="未知的待确认操作", path="/update-center")

    if lowered in {"帮助", "help", "?", "？", "/help"}:
        return _cmd_help(_node_by_id(m, _get_active_node_id(m, userid)))
    if lowered in {"菜单", "同步菜单", "menu"}:
        use_cfg = cfg if isinstance(cfg, dict) else delivery.settings(m, "wecom")
        ok, msg = sync_wecom_menu(use_cfg)
        return CardReply(
            title="✅ 底部菜单已同步" if ok else "❌ 同步底部菜单失败",
            gray="企微自定义菜单",
            lines=(msg,),
            path="/notifications",
        )
    if lowered in {"节点", "nodes", "集群", "fleet", "主机"}:
        return _cmd_nodes(m, userid)
    if lowered in {"回本机", "切本机", "切回本机"}:
        return _cmd_switch_node(m, userid, "local")

    m_switch = re.match(r"^(?:切换|切|use|node)\s+(.+)$", text, re.IGNORECASE)
    if m_switch:
        return _cmd_switch_node(m, userid, m_switch.group(1).strip())

    # Optional one-shot node prefix: `@节点名 <command>`, `＠节点名 <command>`, or no-space `@极空间容器`
    explicit_node: Optional[Dict[str, Any]] = None
    m_at = re.match(r"^[@＠]([^\s]+)(?:\s+(.*))?$", text)
    if m_at:
        node_token = m_at.group(1).strip()
        rest = (m_at.group(2) or "").strip()
        explicit_node, err_reply = _resolve_node(m, node_token)
        if err_reply or not explicit_node:
            attached_node, attached_rest = _split_attached_node_prefix(m, node_token)
            if attached_node is not None and attached_rest:
                explicit_node = attached_node
                err_reply = None
                rest = f"{attached_rest} {rest}".strip() if rest else attached_rest
        if err_reply or not explicit_node:
            return err_reply or CardReply(title=f"❓ 未找到节点：{node_token}", path="/nodes")
        if not rest:
            return _cmd_status(m) if explicit_node.get("is_local") else _cmd_remote_status(m, explicit_node)
        text = rest
        lowered = text.lower()

    active_node = explicit_node or _node_by_id(m, _get_active_node_id(m, userid))
    is_remote = bool(active_node and not active_node.get("is_local"))

    if lowered in {"状态", "status", "总览", "概览"}:
        return _cmd_remote_status(m, active_node) if is_remote else _cmd_status(m)
    if lowered in {"列表", "list", "ls", "待处理", "容器", "ps"}:
        return _cmd_remote_list(m, active_node) if is_remote else _cmd_list(m)
    if lowered in {"检查", "扫描", "check", "scan", "镜像更新", "检查更新", "查更新", "更新检查"}:
        return _cmd_remote_check(m, active_node) if is_remote else _cmd_scan(m)

    m_num = re.fullmatch(r"#?(\d+)", text)
    if m_num:
        entry, _ = _resolve_target(m, m_num.group(1))
        if not entry:
            return CardReply(
                title=f"❓ 未找到编号 #{m_num.group(1)}",
                gray="编号可能已完成或已过期",
                highlight="回复「列表」查看当前可用编号",
                path="/update-center",
            )
        entry_nid = str(entry.get("node_id") or "")
        if entry_nid and entry_nid != multi_host.LOCAL_NODE_ID:
            rnode = _node_by_id(m, entry_nid)
            if not rnode:
                return CardReply(title=f"❌ 编号 #{m_num.group(1)} 所属节点已移除", path="/nodes")
            if entry.get("kind") == "remote_update":
                return _cmd_remote_update(m, userid, rnode, m_num.group(1))
            return CardReply(
                title=f"📦 【{rnode['name']}】#{m_num.group(1)} {entry.get('target')}",
                gray="远程容器快捷操作",
                lines=(f"镜像：{entry.get('image_ref') or '未知'}",),
                highlight=f"回复：重启 {m_num.group(1)} · 日志 {m_num.group(1)} · 停止 {m_num.group(1)} · 更新 {m_num.group(1)}",
                path="/nodes",
                btntxt="多主机管理",
            )
        if entry.get("kind") == "alert":
            return _cmd_restart(m, userid, m_num.group(1))
        return _cmd_upgrade(m, userid, m_num.group(1))

    parts = text.split()
    verb = parts[0].lower()
    arg1 = parts[1] if len(parts) >= 2 else ""
    arg2 = parts[2] if len(parts) >= 3 else ""

    _verb_pat = r"(更新|升级|upgrade|update|略|忽略|跳过|skip|ignore|锁|锁定|lock|回滚|rollback|重启|restart|启动|start|停止|stop|日志|logs?)"
    m_compact = re.fullmatch(_verb_pat + r"\s*#?(\d+)(?:\s+(\S+))?", text, re.IGNORECASE)
    m_reverse = re.fullmatch(r"#?(\d+)\s*" + _verb_pat + r"(?:\s+(\S+))?", text, re.IGNORECASE)
    if m_compact:
        verb = m_compact.group(1).lower()
        arg1 = m_compact.group(2)
        if m_compact.group(3):
            arg2 = m_compact.group(3)
    elif m_reverse:
        arg1 = m_reverse.group(1)
        verb = m_reverse.group(2).lower()
        if m_reverse.group(3):
            arg2 = m_reverse.group(3)

    # If user didn't pass `@node`, check whether `arg1` is a numbered pending item bound to a remote node
    routed_node = explicit_node
    if routed_node is None and arg1 and re.fullmatch(r"#?\d+", arg1):
        entry, _ = _resolve_target(m, arg1)
        entry_nid = str((entry or {}).get("node_id") or "")
        if entry_nid and entry_nid != multi_host.LOCAL_NODE_ID:
            routed_node = _node_by_id(m, entry_nid)
    if routed_node is None:
        routed_node = active_node
    route_remote = bool(routed_node and not routed_node.get("is_local"))

    if route_remote and routed_node is not None:
        if verb in {"检查", "扫描", "check", "scan", "镜像更新", "检查更新", "查更新", "更新检查"}:
            return _cmd_remote_check(m, routed_node, arg1)
        if verb in {"更新", "升级", "upgrade", "update"}:
            confirmed = arg2 in {"确认", "confirm", "y", "yes"} or arg1 in {"确认", "confirm", "y", "yes"}
            real_arg = "" if arg1 in {"确认", "confirm", "y", "yes"} else arg1
            return _cmd_remote_update(m, userid, routed_node, real_arg, confirmed=confirmed)
        if verb in {"重启", "restart"}:
            return _cmd_remote_control(m, userid, routed_node, arg1, "restart")
        if verb in {"启动", "start"}:
            return _cmd_remote_control(m, userid, routed_node, arg1, "start")
        if verb in {"停止", "stop"}:
            return _cmd_remote_control(
                m, userid, routed_node, arg1, "stop", confirmed=(arg2 in {"确认", "confirm", "y", "yes"})
            )
        if verb in {"日志", "log", "logs"}:
            tail = int(arg2) if arg2.isdigit() else 40
            return _cmd_remote_logs(m, routed_node, arg1, tail=tail)
        if verb in {"拉取", "pull"}:
            return _cmd_remote_pull(m, userid, routed_node, arg1)
        if verb in {"略", "忽略", "跳过", "skip", "ignore", "锁", "锁定", "lock", "回滚", "rollback"}:
            return CardReply(
                title=f"ℹ️ 【{routed_node['name']}】该指令仅支持本机节点",
                gray="远程 Agent 当前支持状态、容器、重启/启停、日志、拉取与更新",
                lines=("如需回滚或锁定更新策略，请前往对应节点面板操作。",),
                path="/nodes",
                btntxt="多主机管理",
            )
        return CardReply(
            title=f"❓ 【{routed_node['name']}】未识别指令：{text[:24]}",
            gray="远程节点常用指令",
            lines=("状态 · 容器 · 检查 · 更新", "重启 / 停止 / 启动 / 日志 / 拉取"),
            highlight="回复「切 本机」可切回主站",
            path="/nodes",
        )

    if verb in {"更新", "升级", "upgrade", "update"}:
        return _cmd_upgrade(m, userid, arg1, confirmed=(arg2 in {"确认", "confirm", "y", "yes"}))
    if verb in {"略", "忽略", "跳过", "skip", "ignore"}:
        return _cmd_ignore(m, userid, arg1)
    if verb in {"锁", "锁定", "lock"}:
        return _cmd_lock(m, userid, arg1)
    if verb in {"回滚", "rollback"}:
        return _cmd_rollback(m, userid, arg1, confirmed=(arg2 in {"确认", "confirm", "y", "yes"}))
    if verb in {"重启", "restart"}:
        return _cmd_restart(m, userid, arg1)
    if verb in {"日志", "log", "logs"}:
        tail = int(arg2) if arg2.isdigit() else 40
        return _cmd_logs(m, arg1, tail=tail)

    return CardReply(
        title=f"❓ 未识别指令：{text[:24]}",
        gray="点击底部菜单或回复下方常用词",
        lines=("节点 · 切 2 · @节点名 指令", "状态 · 列表 · 检查 · 帮助", "更新 1 · 略 1 · 锁 1 · 重启 1 · 日志 1"),
        path="/update-center",
    )


def register(m) -> None:
    """Register `/api/wecom/callback` and menu sync route on LyDeck's Flask app."""

    @m.app.post("/notifications/wecom/menu")
    def sync_wecom_bot_menu():
        cfg = delivery.settings(m, "wecom")
        if (cfg.get("mode") or "app") != "app":
            return Response(json.dumps({"ok": False, "message": "请先配置企业微信自建应用模式"}), status=400, mimetype="application/json")
        ok, msg = sync_wecom_menu(cfg)
        return Response(
            json.dumps({"ok": ok, "message": msg}, ensure_ascii=False),
            status=200 if ok else 409,
            mimetype="application/json",
        )

    @m.app.route("/api/wecom/callback", methods=["GET", "POST"], endpoint="wecom_callback")
    def wecom_callback():
        cfg = delivery.settings(m, "wecom")
        if (cfg.get("mode") or "app") != "app":
            return Response("WeCom app mode not configured", status=404)
        token = str(cfg.get("callback_token") or "").strip()
        aes_key = str(cfg.get("encoding_aes_key") or "").strip()
        corpid = str(cfg.get("corpid") or "").strip()
        if not (token and aes_key and corpid):
            return Response("WeCom callback not configured", status=403)

        msg_sig = request.args.get("msg_signature", "")
        timestamp = request.args.get("timestamp", "")
        nonce = request.args.get("nonce", "")

        if request.method == "GET":
            echostr = request.args.get("echostr", "")
            if not (msg_sig and timestamp and nonce and echostr):
                return Response(
                    "WeCom callback endpoint ready (waiting for WeCom GET verification params)",
                    status=400,
                    mimetype="text/plain",
                )
            try:
                plain = wecom_crypto.verify_url(
                    token=token,
                    encoding_aes_key=aes_key,
                    corpid=corpid,
                    msg_signature=msg_sig,
                    timestamp=timestamp,
                    nonce=nonce,
                    echostr=echostr,
                )
                return Response(plain, status=200, mimetype="text/plain")
            except Exception as exc:
                logging.warning("WeCom callback GET verify failed: %s", exc)
                return Response("verify failed", status=403)

        if not cfg.get("interactive_enabled"):
            return Response("success", status=200, mimetype="text/plain")

        try:
            msg = wecom_crypto.decrypt_message(
                token=token,
                encoding_aes_key=aes_key,
                corpid=corpid,
                msg_signature=msg_sig,
                timestamp=timestamp,
                nonce=nonce,
                xml_bytes=request.get_data() or b"",
            )
        except Exception as exc:
            logging.warning("WeCom callback POST decrypt failed: %s", exc)
            return Response("decrypt failed", status=403)

        msg_id = msg.get("MsgId") or ""
        if _mark_msg_seen(msg_id):
            return Response("success", status=200, mimetype="text/plain")

        userid = msg.get("FromUserName") or ""
        msg_type = (msg.get("MsgType") or "").lower()
        content = ""
        if msg_type == "text":
            content = msg.get("Content") or ""
        elif msg_type == "event" and (msg.get("Event") or "").lower() == "click":
            content = msg.get("EventKey") or ""
        else:
            return Response("success", status=200, mimetype="text/plain")

        if not _is_user_allowed(cfg, userid):
            logging.warning("WeCom interactive command rejected for unauthorized user: %s", userid)
            _send_reply(
                m,
                cfg,
                userid,
                CardReply(
                    title="🚫 无操作权限",
                    gray=f"成员：{userid}",
                    lines=("你不在允许交互的管理员白名单中，请联系面板管理员配置。",),
                    path="/notifications",
                ),
            )
            return Response("success", status=200, mimetype="text/plain")

        def _worker():
            try:
                reply = handle_text_command(m, userid, content, cfg=cfg)
            except Exception as exc:
                logging.exception("WeCom interactive command error")
                reply = CardReply(
                    title="❌ 执行指令失败",
                    gray=type(exc).__name__,
                    lines=(str(exc)[:220],),
                    path="/update-center",
                )
            if reply:
                _send_reply(m, cfg, userid, reply)

        threading.Thread(target=_worker, daemon=True, name="wecom-bot-worker").start()
        return Response("success", status=200, mimetype="text/plain")
