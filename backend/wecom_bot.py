"""Native Enterprise WeChat (WeCom) interactive bot for LyDeck.

Exposes GET/POST `/api/wecom/callback` for WeCom self-built App bidirectional
interaction, enriches outbound `available` (image update) and `container`
(container alert) notifications with short item numbers (`#1`, `#2`, ...), and
dispatches safe container/project management commands:
  - 状态 / 列表 / 帮助 / 检查
  - 更新 <编号|名称> / 略 <编号|名称> / 锁 <编号|名称> / 回滚 <编号|项目名>
  - 重启 <编号|容器名> / 日志 <编号|容器名> [行数]
  - 确认 / 取消 (two-step confirmation for rollback & multi-service stack upgrades)
"""

from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from flask import Response, request

import automation_ops
import brand
import delivery
import monitor
import takeover
import update_policy
import wecom_crypto

PENDING_FILE = "wecom-pending.json"
CONFIRM_TTL_SECONDS = 120
MSG_DEDUP_LIMIT = 256
WECOM_TEXT_MAX_BYTES = 1900

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_STATE_LOCK = threading.RLock()
_SEEN_MSG_IDS: OrderedDict[str, float] = OrderedDict()
_PENDING_CONFIRM: Dict[str, Dict[str, Any]] = {}


def _pending_path(m) -> Path:
    return Path(m.data) / PENDING_FILE


def _load_pending_store(m) -> Dict[str, Any]:
    path = _pending_path(m)
    if not path.exists():
        return {"next_seq": 1, "items": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            return {
                "next_seq": max(1, int(raw.get("next_seq") or 1)),
                "items": dict(raw["items"]),
            }
    except Exception:
        pass
    return {"next_seq": 1, "items": {}}


def _save_pending_store(m, store: Dict[str, Any]) -> None:
    items = store.get("items") or {}
    if not items:
        store = {"next_seq": 1, "items": {}}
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
) -> int:
    """Register or reuse a numbered pending item for WeCom quick replies."""
    norm_target = target.strip().lstrip("/")
    with _STATE_LOCK:
        store = _load_pending_store(m)
        items = store["items"]
        for seq_str, entry in items.items():
            if entry.get("kind") == kind and entry.get("target") == norm_target:
                entry.update(
                    {
                        "project": project or entry.get("project", ""),
                        "image_ref": image_ref or entry.get("image_ref", ""),
                        "tag": tag or entry.get("tag", ""),
                        "summary": summary or entry.get("summary", ""),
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
            "updated_at": int(time.time()),
        }
        store["next_seq"] = seq + 1
        _save_pending_store(m, store)
        return seq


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
        # Format 1: "<img_ref> 有新版本，请查看是否需要更新（容器 <name> · LyDeck 镜像监测）"
        m1 = re.search(r"^(\S+)\s+有新版本.*?容器\s+([^\s·）)]+)", msg)
        if m1:
            img_ref, cname = m1.group(1), m1.group(2)
            tag = update_policy._extract_tag_from_ref(img_ref) or "latest"
            return cname, img_ref, tag
        # Format 2: project stack update message containing project name
        m2 = re.search(r"项目\s+([^\s：:（(]+)", msg)
        if m2:
            return m2.group(1), "", ""
        m3 = re.search(r"容器\s+([^\s·）)：:]+)", msg)
        if m3:
            return m3.group(1), "", ""
    elif event == "container":
        # Format: "<alias>（<cname>） <reason>" or "<cname> <reason>"
        m_paren = re.search(r"[（(]([^（）()\s]+)[）)]", msg)
        if m_paren:
            return m_paren.group(1).lstrip("/"), "", ""
        first = msg.split()[0] if msg.split() else ""
        if first:
            return first.lstrip("/"), "", ""
    return "", "", ""


def enrich_wecom_notification(m, cfg: dict, event: str, raw_message: str, formatted_text: str) -> str:
    """Append interactive item number and reply instructions to WeCom app alerts."""
    if not (cfg or {}).get("interactive_enabled"):
        return formatted_text
    if event not in ("available", "container"):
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
            f"\n━━━━━━━━━━━━━━━━\n"
            f"📌 交互编号：#{seq}（{target}）\n"
            f"💬 直接回复操作：\n"
            f"• 更新 {seq} — 一键更新 | 略 {seq} — 忽略此版本\n"
            f"• 锁 {seq} — 锁定不更新 | 回滚 {seq} — 回滚版本\n"
            f"• 列表 — 查看全部待处理 | 帮助 — 更多指令"
        )
    else:
        hint = (
            f"\n━━━━━━━━━━━━━━━━\n"
            f"📌 交互编号：#{seq}（{target}）\n"
            f"💬 直接回复操作：\n"
            f"• 重启 {seq} — 一键重启容器\n"
            f"• 日志 {seq} — 查看最近日志\n"
            f"• 状态 — 查看主机与容器总览"
        )
    return f"{formatted_text.rstrip()}{hint}"


def _truncate_utf8(text: str, max_bytes: int = WECOM_TEXT_MAX_BYTES) -> str:
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or "")
    suffix = "\n…(内容过长已截断)".encode("utf-8")
    cut = raw[: max(64, max_bytes - len(suffix))].decode("utf-8", errors="ignore")
    return cut + suffix.decode("utf-8")


def _send_reply(m, cfg: dict, userid: str, text: str) -> None:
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
    # Fallback to configured touser if it specifies explicit members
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


def _cmd_help() -> str:
    return (
        f"📖 {brand.APP_NAME} 企业微信交互指令\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"• 状态 — 查看宿主机 CPU/内存/磁盘与容器总览\n"
        f"• 列表 — 查看待更新镜像与异常容器编号\n"
        f"• 更新 <编号|名称> — 一键更新受管容器/项目\n"
        f"• 略 <编号|名称> — 忽略当前目标版本\n"
        f"• 锁 <编号|名称> — 锁定容器/项目不再自动更新\n"
        f"• 回滚 <编号|项目名> — 回滚项目至上一版本\n"
        f"• 重启 <编号|容器名> — 重启容器\n"
        f"• 日志 <编号|容器名> [行数] — 查看容器最近日志\n"
        f"• 检查 — 立即扫描镜像更新\n"
        f"• 确认 / 取消 — 响应二次确认提示\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"💡 所有指令均支持直接中文发送，也兼容 /ld 前缀（如 /ld 状态）。"
    )


def _cmd_status(m) -> str:
    lines = [f"📊 {brand.APP_NAME} 运行总览", "━━━━━━━━━━━━━━━━"]
    try:
        snap = m.app.extensions["monitor"].snapshot("live")
        if snap and snap.get("percent"):
            cpu, mem, disk = snap["percent"][:3]
            fmt = lambda v: f"{v:.1f}%" if isinstance(v, (int, float)) else "N/A"
            lines.append(f"🖥️ CPU：{fmt(cpu)} | 内存：{fmt(mem)} | 磁盘：{fmt(disk)}")
    except Exception:
        lines.append("🖥️ 宿主机指标暂不可用")

    try:
        with closing(m.docker.from_env(timeout=6)) as client:
            raw = client.api.containers(all=True)
            running = sum(1 for c in raw if c.get("State") == "running")
            stopped = len(raw) - running
            alerts = monitor.fleet(raw)["alerts"]
            lines.append(f"🐳 容器：共 {len(raw)} 个（运行 {running} / 停止 {stopped} / 异常 {len(alerts)}）")
            if alerts:
                lines.append("🚨 异常容器：" + "、".join(a["name"].lstrip("/") for a in alerts[:6]))
    except Exception as exc:
        lines.append(f"🐳 容器列表读取失败：{type(exc).__name__}")

    pending = _sync_live_pending_items(m)
    upd_cnt = sum(1 for x in pending if x.get("kind") == "update")
    lines.append(f"📦 待处理更新：{upd_cnt} 项（回复「列表」查看编号）")
    return "\n".join(lines)


def _cmd_list(m) -> str:
    items = _sync_live_pending_items(m)
    if not items:
        return (
            f"📋 {brand.APP_NAME} 待处理列表为空\n"
            f"当前没有待更新镜像或异常容器。\n"
            f"回复「检查」可立即扫描镜像更新，回复「状态」查看总览。"
        )
    lines = [f"📋 {brand.APP_NAME} 待处理列表（共 {len(items)} 项）", "━━━━━━━━━━━━━━━━"]
    for item in items[:15]:
        seq = item["seq"]
        icon = "🐳" if item.get("kind") == "update" else "🚨"
        kind_tag = "更新" if item.get("kind") == "update" else "异常"
        target = item.get("target") or "未知"
        extra = item.get("image_ref") or item.get("summary") or ""
        if len(extra) > 48:
            extra = extra[:45] + "..."
        lines.append(f"#{seq} {icon} [{kind_tag}] {target}" + (f" · {extra}" if extra else ""))
    lines.extend(
        [
            "━━━━━━━━━━━━━━━━",
            "💬 回复：更新 编号 | 略 编号 | 锁 编号 | 回滚 编号 | 重启 编号 | 日志 编号",
        ]
    )
    return "\n".join(lines)


def _cmd_restart(m, userid: str, raw_ref: str) -> str:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或容器：{raw_ref}\n回复「列表」查看可用编号。"
    with m.operations:
        with closing(m.docker.from_env(timeout=15)) as client:
            try:
                container = client.containers.get(target)
            except m.docker.errors.NotFound:
                return f"❌ 未找到容器：{target}"
            if container.short_id == socket.gethostname():
                return f"🛡️ 安全限制：不允许通过聊天重启 {brand.APP_NAME} 面板自身。"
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
                return f"✅ 已重启容器：{cname}\n当前状态：{container.status}"
            except Exception as exc:
                return f"❌ 重启容器 {cname} 失败：{exc}"


def _cmd_logs(m, raw_ref: str, tail: int = 40) -> str:
    _, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或容器：{raw_ref}"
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
        return f"📄 容器 {container.name} 最近 {tail} 行日志为空。"
    # Keep the latest lines within WeCom text limit
    header = f"📄 容器 {container.name} 最近日志（最多 {tail} 行）：\n━━━━━━━━━━━━━━━━\n"
    max_body = WECOM_TEXT_MAX_BYTES - len(header.encode("utf-8")) - 40
    body_bytes = text.encode("utf-8")
    if len(body_bytes) > max_body:
        text = "…(仅显示末尾)\n" + body_bytes[-max_body:].decode("utf-8", errors="ignore")
    return header + text


def _cmd_ignore(m, userid: str, raw_ref: str) -> str:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或目标：{raw_ref}\n回复「列表」查看可用编号。"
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
    return f"⏭️ 已忽略版本：{target} ({tag})\n当前版本将不再重复提醒，后续有新版本时仍会监测。"


def _cmd_lock(m, userid: str, raw_ref: str) -> str:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或目标：{raw_ref}\n回复「列表」查看可用编号。"
    ref_img = (entry or {}).get("image_ref") or ""
    with m.operations, m.status_db() as conn:
        managed_row = conn.execute("SELECT project, spec FROM managed WHERE project=?", (target,)).fetchone()
        if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
            with closing(m.docker.from_env(timeout=10)) as engine:
                msg = m.stack_action(conn, engine, target, "policy", {"mode": "locked"})
            conn.commit()
            _remove_pending_item(m, seq=entry["seq"] if entry else None, target=target, kind="update")
            return f"🔒 已锁定多服务项目：{target}\n结果：{msg}"

        update_policy.set_container_lock(m.data, conn, target, True, ref=ref_img, reason="企业微信锁定")
        conn.commit()
    _remove_pending_item(m, seq=entry["seq"] if entry else None, target=target, kind="update")
    try:
        automation_ops.record_audit(
            m.data, f"wecom:{userid}", "update", "lock", target, "ok", "via wecom_bot"
        )
    except Exception:
        pass
    return f"🔒 已锁定容器：{target}\n已设为锁定策略，不再自动更新或提醒。"


def _execute_upgrade(m, userid: str, target: str, seq: Optional[int] = None) -> str:
    with m.operations, m.status_db() as conn:
        with closing(m.docker.from_env(timeout=30)) as client:
            # 1. Check multi-service managed stack first
            managed_row = conn.execute("SELECT project, spec FROM managed WHERE project=?", (target,)).fetchone()
            if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
                result = m.stack_action(conn, client, target, "upgrade", {})
                conn.commit()
                if "完成" in str(result):
                    _remove_pending_item(m, seq=seq, target=target, kind="update")
                    return f"✅ 项目 {target} 更新完成！"
                return f"⚠️ 项目 {target} 更新结果：{result}"

            # 2. Single container lookup
            try:
                container = client.containers.get(target)
            except m.docker.errors.NotFound:
                # Fallback: maybe target is a single-service project name
                if managed_row:
                    c_list = [
                        c
                        for c in client.containers.list(all=True)
                        if c.labels.get("com.docker.compose.project") == target
                    ]
                    if len(c_list) == 1:
                        container = c_list[0]
                    else:
                        return f"❌ 未找到项目 {target} 对应的运行容器。"
                else:
                    return f"❌ 未找到容器或受管项目：{target}"

            if container.short_id == socket.gethostname():
                return f"🛡️ 安全限制：请通过 Web 面板升级 {brand.APP_NAME} 面板自身。"
            if takeover.privileged(container):
                return f"🛡️ 安全限制：{container.name} 为特权容器，仅允许管理员在 Web 面板单独授权后更新。"

            try:
                state = m.inspect_one(conn, container, "upgrade", client=client)
                conn.commit()
            except Exception as exc:
                desc = getattr(exc, "description", None) or str(exc)
                return f"❌ 更新 {container.name} 失败：{desc}"

            if state == "更新完成":
                _remove_pending_item(m, seq=seq, target=container.name, kind="update")
                try:
                    automation_ops.record_audit(
                        m.data, f"wecom:{userid}", "update", "upgrade", container.name, "ok", "via wecom_bot"
                    )
                except Exception:
                    pass
                return f"✅ 容器 {container.name} 更新完成并已恢复运行！"
            return f"ℹ️ 容器 {container.name} 更新结果：{state}"


def _cmd_upgrade(m, userid: str, raw_ref: str, confirmed: bool = False) -> str:
    entry, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或目标：{raw_ref}\n回复「列表」查看可用编号。"
    seq = entry["seq"] if entry else None

    # Require confirmation for multi-service stacks unless already confirmed
    if not confirmed:
        try:
            with m.status_db() as conn:
                managed_row = conn.execute(
                    "SELECT project, spec FROM managed WHERE project=?", (target,)
                ).fetchone()
                if managed_row and len(yaml.safe_load(managed_row[1])["services"]) > 1:
                    _set_confirm(userid, "upgrade", target, {"seq": seq})
                    return (
                        f"⚠️ 即将更新多服务 Compose 项目：{target}\n"
                        f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」继续执行，或回复「取消」放弃。"
                    )
        except Exception:
            pass
    return _execute_upgrade(m, userid, target, seq=seq)


def _execute_rollback(m, userid: str, target: str) -> str:
    with m.operations, m.status_db() as conn:
        project = target
        if not conn.execute("SELECT 1 FROM stack_updates WHERE project=? AND rollback_spec IS NOT NULL", (project,)).fetchone():
            # Try resolving container -> managed project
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
    try:
        automation_ops.record_audit(
            m.data, f"wecom:{userid}", "update", "rollback", project, "ok" if "完成" in str(result) else "warn", str(result)[:120]
        )
    except Exception:
        pass
    icon = "✅" if "完成" in str(result) or "回滚" in str(result) else "⚠️"
    return f"{icon} 项目 {project} 回滚结果：{result}"


def _cmd_rollback(m, userid: str, raw_ref: str, confirmed: bool = False) -> str:
    _, target = _resolve_target(m, raw_ref)
    if not target:
        return f"❓ 未找到编号或项目：{raw_ref}"
    if not confirmed:
        _set_confirm(userid, "rollback", target)
        return (
            f"⚠️ 确认要回滚项目/容器「{target}」到上一版本吗？\n"
            f"请在 {CONFIRM_TTL_SECONDS} 秒内回复「确认」执行，或回复「取消」放弃。"
        )
    return _execute_rollback(m, userid, target)


def _cmd_scan(m) -> str:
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
        return (
            f"✅ 镜像更新检查完成，发现 {len(found_updates)} 项更新：\n"
            + "\n".join(f"• {x}" for x in found_updates[:15])
            + "\n\n回复「列表」查看编号并一键更新。"
        )
    return f"✅ 镜像更新检查完成，暂未发现新版本。" + (f"（{failures} 项检查失败）" if failures else "")


def handle_text_command(m, userid: str, raw_text: str) -> str:
    """Parse and execute a WeCom interactive text command for LyDeck."""
    text = str(raw_text or "").strip()
    if not text:
        return _cmd_help()

    # Strip optional /ld or /lydeck prefix
    text = re.sub(r"^/(?:ld|lydeck)\b\s*", "", text, flags=re.IGNORECASE).strip()
    if not text:
        return _cmd_list(m)

    lowered = text.lower()

    if lowered in {"取消", "cancel", "退出", "q"}:
        if _pop_confirm(userid):
            return "已取消待确认操作。"
        return "当前没有待确认的操作。"

    if lowered in {"确认", "确定", "confirm", "yes", "y"}:
        pending = _pop_confirm(userid)
        if not pending:
            return "当前没有待确认的操作或确认已超时（120秒）。"
        act = pending["action"]
        tgt = pending["target"]
        if act == "upgrade":
            return _execute_upgrade(m, userid, tgt, seq=(pending.get("meta") or {}).get("seq"))
        if act == "rollback":
            return _execute_rollback(m, userid, tgt)
        return "未知的待确认操作。"

    if lowered in {"帮助", "help", "?", "？", "/help"}:
        return _cmd_help()
    if lowered in {"状态", "status", "总览", "概览"}:
        return _cmd_status(m)
    if lowered in {"列表", "list", "ls", "待处理"}:
        return _cmd_list(m)
    if lowered in {"检查", "扫描", "check", "scan"}:
        return _cmd_scan(m)

    # Bare number -> quick action based on item kind (update -> upgrade, alert -> restart)
    m_num = re.fullmatch(r"#?(\d+)", text)
    if m_num:
        entry, _ = _resolve_target(m, m_num.group(1))
        if not entry:
            return f"❓ 未找到编号 #{m_num.group(1)}，回复「列表」查看当前编号。"
        if entry.get("kind") == "alert":
            return _cmd_restart(m, userid, m_num.group(1))
        return _cmd_upgrade(m, userid, m_num.group(1))

    # Action + target (+ optional extra arg)
    parts = text.split()
    verb = parts[0].lower()
    arg1 = parts[1] if len(parts) >= 2 else ""
    arg2 = parts[2] if len(parts) >= 3 else ""

    # Support compact Chinese without space like "更新1", "重启2", "略1", "锁1", "回滚1", "日志2"
    if not arg1:
        m_compact = re.fullmatch(
            r"(更新|升级|upgrade|update|略|忽略|跳过|skip|ignore|锁|锁定|lock|回滚|rollback|重启|restart|日志|logs?)\s*#?(\d+)",
            text,
            re.IGNORECASE,
        )
        if m_compact:
            verb = m_compact.group(1).lower()
            arg1 = m_compact.group(2)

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

    return f"❓ 未识别的指令：{text}\n\n{_cmd_help()}"


def register(m) -> None:
    """Register `/api/wecom/callback` on LyDeck's Flask app."""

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

        # POST: decrypt and handle asynchronously so WeCom never times out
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
            _send_reply(m, cfg, userid, "🚫 你不在允许交互的管理员白名单中，请联系面板管理员配置。")
            return Response("success", status=200, mimetype="text/plain")

        def _worker():
            try:
                reply = handle_text_command(m, userid, content)
            except Exception as exc:
                logging.exception("WeCom interactive command error")
                reply = f"❌ 执行指令失败：{type(exc).__name__}: {exc}"
            if reply:
                _send_reply(m, cfg, userid, reply)

        threading.Thread(target=_worker, daemon=True, name="wecom-bot-worker").start()
        return Response("success", status=200, mimetype="text/plain")
