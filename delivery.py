"""Notification settings are write-only in the UI, independent per transport."""
import json
import os
import tempfile
import logging
import sqlite3
from contextlib import closing
from urllib.error import HTTPError, URLError
import time
from urllib.parse import urlsplit

import requests
from flask import abort, jsonify, render_template, request

CHANNELS = {"telegram":"Telegram","wecom":"企业微信","feishu":"飞书","webhook":"Webhook"}
EXTRA_CHANNELS = {"bark":"Bark"}
ALL_CHANNELS = {**CHANNELS, **EXTRA_CHANNELS}
DEFAULT_TEMPLATE = "Docker Manger · {title}\n{message}\n{time} (UTC+8)"
POLICY_FILE = "notification-policy.json"
EVENTS = {"available":"发现新版","complete":"更新成功","failure":"操作失败","rollback":"回滚完成","backup":"备份失败"}


DEFAULT_EVENTS = tuple(EVENTS)
METRICS = {"cpu":"CPU", "memory":"内存", "disk":"数据分区"}
ALERTS = {key:label+" 高占用" for key,label in METRICS.items()}
ALERTS["container"] = "容器异常"
EVENTS.update(ALERTS)
EVENTS["recovered"] = "异常恢复"

BACKOFF_BASE = 60
BACKOFF_MAX = 3600


def backoff_delay(failures):
    if failures < 2:
        return 0
    return min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (failures - 2)))



def load_policy(m):
    base = {
        "template": DEFAULT_TEMPLATE,
        "quiet_enabled": False,
        "quiet_start": "23:00",
        "quiet_end": "07:00",
        "allow_critical_in_quiet": True,
        "merge_window_seconds": 0,
    }
    data_dir = getattr(m, "data", None)
    if not data_dir:
        return base
    path = data_dir / POLICY_FILE
    if not path.is_file():
        return base
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            tpl = str(raw.get("template") or "").strip()
            if tpl:
                base["template"] = tpl[:500]
            base["quiet_enabled"] = bool(raw.get("quiet_enabled", False))
            for k in ("quiet_start", "quiet_end"):
                val = str(raw.get(k) or "").strip()
                if len(val) == 5 and val[2] == ":" and val[:2].isdigit() and val[3:].isdigit():
                    base[k] = val
            base["allow_critical_in_quiet"] = bool(raw.get("allow_critical_in_quiet", True))
            base["merge_window_seconds"] = max(0, min(600, int(raw.get("merge_window_seconds", 0) or 0)))
    except (OSError, ValueError, TypeError):
        pass
    return base


def save_policy(m, payload):
    cur = load_policy(m)
    merged = dict(cur)
    if "template" in payload:
        tpl = str(payload.get("template") or "").strip()
        merged["template"] = tpl[:500] if tpl else DEFAULT_TEMPLATE
    if "quiet_enabled" in payload:
        merged["quiet_enabled"] = bool(payload["quiet_enabled"])
    for k in ("quiet_start", "quiet_end"):
        val = str(payload.get(k) or "").strip()
        if len(val) == 5 and val[2] == ":" and val[:2].isdigit() and val[3:].isdigit():
            merged[k] = val
    if "allow_critical_in_quiet" in payload:
        merged["allow_critical_in_quiet"] = bool(payload["allow_critical_in_quiet"])
    if "merge_window_seconds" in payload:
        merged["merge_window_seconds"] = max(0, min(600, int(payload["merge_window_seconds"] or 0)))
    path = m.data / POLICY_FILE
    with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(merged, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)
    return merged


def in_quiet_hours(policy, now_ts=None):
    if not (policy or {}).get("quiet_enabled"):
        return False
    ts = time.time() if now_ts is None else now_ts
    tm = time.gmtime(ts + 28800)
    cur = tm.tm_hour * 60 + tm.tm_min
    sh, sm = map(int, (policy.get("quiet_start") or "23:00").split(":"))
    eh, em = map(int, (policy.get("quiet_end") or "07:00").split(":"))
    s_m, e_m = sh * 60 + sm, eh * 60 + em
    return (s_m <= cur <= e_m) if s_m <= e_m else (cur >= s_m or cur <= e_m)


_merge_cache = {}

def settings(m, key):
    path = m.data / ("push-"+key+".json")
    return json.loads(path.read_text()) if path.exists() else {}


def endpoint(m,key,config):
    if key=="telegram":
        return bool(m.telegram_config())
    return (os.getenv("UPDATE_WEBHOOK") if key=="webhook" else None) or config.get("url")


def emit(m,key,target,text):
    if key=="telegram":
        return m.send_telegram(text[:3900])
    payload = {"text":text}
    if key=="wecom":
        payload={"msgtype":"text","text":{"content":text.encode()[:2000].decode(errors="ignore")}}
    if key=="feishu":
        payload={"msg_type":"text","content":{"text":text}}
    if key=="bark":
        lines=text.splitlines()
        payload={"title":lines[0] if lines else "Docker Manger","body":"\n".join(lines[1:]) or text,"group":"Docker Manger"}
    response=requests.post(target,json=payload,timeout=8,allow_redirects=False)
    if not 200<=response.status_code<300:
        raise requests.HTTPError(response=response)
    if key=="bark":
        result=response.json()
        if result.get("code") not in (200, 0, None):
            raise RuntimeError("delivery rejected")
    elif key!="webhook":
        result=response.json()
        if result.get("errcode",result.get("code",result.get("StatusCode")))!=0:
            raise RuntimeError("delivery rejected")
    return True


def failure_reason(exc):
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, HTTPError):
        code = exc.code
    if code == 429:
        return "通道限流，请稍后重试"
    if code in (401,403):
        return "认证被拒绝，请检查凭据和权限"
    if isinstance(code, int):
        return f"HTTP {code}，请检查通道地址及服务状态"
    if isinstance(exc, (requests.Timeout, TimeoutError)) or isinstance(getattr(exc,"reason",None),TimeoutError):
        return "连接超时，请检查网络"
    if isinstance(exc, (requests.ConnectionError, URLError)):
        return "连接失败，请检查网络与代理"
    return "通道未确认接收，请检查机器人配置"


def attempt_detail(m, key, dest, event, text):
    # Only persist controlled metadata. Provider responses may contain credentials.
    try:
        ok = bool(emit(m,key,dest,text))
        reason = "" if ok else "通道未确认接收"
    except Exception as exc:
        ok, reason = False, failure_reason(exc)
    try:
        with closing(sqlite3.connect(m.data / "delivery.sqlite", timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY, stamp INTEGER, channel TEXT, event TEXT, ok INTEGER, reason TEXT)""")
            db.execute("INSERT INTO attempts(stamp,channel,event,ok,reason) VALUES(?,?,?,?,?)",
                       (int(time.time()),key if key in ALL_CHANNELS else "unknown",
                        event if event in EVENTS else "test",ok,reason))
            db.execute("DELETE FROM attempts WHERE id <= (SELECT max(id)-100 FROM attempts)")
    except (sqlite3.Error,OSError):
        logging.warning("Cannot record notification result")
    return ok, reason


def attempt(m, key, dest, event, text):
    ok, _ = attempt_detail(m, key, dest, event, text)
    return ok


def recent(m):
    path = m.data / "delivery.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path,timeout=1)) as db:
        rows = db.execute("SELECT stamp,channel,event,ok,reason FROM attempts ORDER BY id DESC LIMIT 100")
        return [dict(time=time.strftime("%m-%d %H:%M:%S",time.gmtime(stamp+28800)),
                     channel=key,title=ALL_CHANNELS.get(key,"其他"),event=EVENTS.get(event,"测试通知"),
                     ok=bool(ok),reason=reason) for stamp,key,event,ok,reason in rows]


def _read_alert_state(m, key):
    path = m.data / ("alerts-" + key + ".json")
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def _write_alert_state(m, key, state):
    path = m.data / ("alerts-" + key + ".json")
    with tempfile.NamedTemporaryFile(dir=m.data, delete=False, mode="w", encoding="utf8") as tmp:
        json.dump(state, tmp)
    os.replace(tmp.name, path)


def clear_backoff(m, key):
    state = _read_alert_state(m, key)
    if "_backoff" in state:
        state.pop("_backoff", None)
        _write_alert_state(m, key, state)


def failure_summary(m, now=None):
    """Aggregate consecutive failures and active retry backoff per channel."""
    ts = int(time.time() if now is None else now)
    recent_fails = {}
    for row in recent(m):
        ch = row["channel"]
        if ch not in ALL_CHANNELS or row["ok"]:
            continue
        bucket = recent_fails.setdefault(ch, {"count": 0, "reason": row["reason"]})
        bucket["count"] += 1
    items = []
    for key, title in ALL_CHANNELS.items():
        bo = _read_alert_state(m, key).get("_backoff") or {}
        failures = int(bo.get("failures", 0) or 0)
        suppressed = int(bo.get("suppressed", 0) or 0)
        next_retry = int(bo.get("next_retry", 0) or 0)
        remaining = max(0, next_retry - ts) if next_retry else 0
        win = recent_fails.get(key)
        if failures == 0 and not win:
            continue
        items.append(dict(
            channel=key,
            title=title,
            consecutive_failures=failures,
            recent_failures=win["count"] if win else failures,
            suppressed=suppressed,
            next_retry_in=remaining,
            last_reason=bo.get("last_error") or (win["reason"] if win else ""),
        ))
    return items


def format_message(event,message,policy=None):
    stamp=time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(time.time()+28800))
    title=EVENTS.get(event,"测试通知")
    tpl=(policy or {}).get("template") or DEFAULT_TEMPLATE
    try:
        return tpl.format(title=title,event=event,message=message,time=stamp)
    except (KeyError, ValueError, IndexError):
        return f"Docker Manger · {title}\n{message}\n{stamp} (UTC+8)"


def send(m,event,message,only=None,now_ts=None):
    policy=load_policy(m)
    if not only and event != "test" and in_quiet_hours(policy, now_ts=now_ts):
        critical = event in ("failure", "container", "backup")
        if not (critical and policy.get("allow_critical_in_quiet", True)):
            return {}
    window = int(policy.get("merge_window_seconds") or 0)
    if not only and event != "test" and window > 0:
        ts_now = time.time() if now_ts is None else now_ts
        mkey = (str(getattr(m, "data", "")), event, message)
        if ts_now - _merge_cache.get(mkey, 0) < window:
            return {}
        _merge_cache[mkey] = ts_now
    text=format_message(event,message,policy=policy)
    results={}
    targets = [only] if only else list(CHANNELS) + [k for k in EXTRA_CHANNELS if settings(m, k).get("url")]
    for key in targets:
        try:
            cfg=settings(m,key)
            dest=endpoint(m,key,cfg)
            if not dest or (not only and event not in cfg.get("events",DEFAULT_EVENTS)):
                continue
            results[key]=attempt(m,key,dest,event,text)
        except Exception:
            results[key]=False
    return results


def register(m):

    @m.app.get("/notifications/policy")
    def get_notification_policy():
        return jsonify(load_policy(m))

    @m.app.post("/notifications/policy")
    def post_notification_policy():
        form = request.form
        saved = save_policy(m, {
            "template": form.get("template", ""),
            "quiet_enabled": form.get("quiet_enabled", "0") in ("1", "true", "on", "yes"),
            "quiet_start": form.get("quiet_start", "23:00"),
            "quiet_end": form.get("quiet_end", "07:00"),
            "allow_critical_in_quiet": form.get("allow_critical_in_quiet", "1") in ("1", "true", "on", "yes"),
            "merge_window_seconds": int(form.get("merge_window_seconds", 0) or 0),
        })
        return jsonify(policy=saved, message="通知策略与模板已保存")

    @m.app.post("/notifications/retry")
    def retry_notification_channel():
        key = request.form.get("channel", "").strip()
        if key not in ALL_CHANNELS:
            abort(400, "未知通道")
        ok = bool(send(m, "test", "手动重试投递 · " + ALL_CHANNELS[key], only=key).get(key))
        if ok:
            clear_backoff(m, key)
            return jsonify(ok=True, message="重试送达成功，已解除退避")
        return jsonify(ok=False, message="重试仍未送达，请检查通道地址与网络"), 409

    @m.app.get("/notifications/history")
    def delivery_history():
        try:
            return jsonify(records=recent(m), summary=failure_summary(m)), 200, {"Cache-Control":"no-store"}
        except (sqlite3.Error,OSError):
            return jsonify(message="暂时无法读取投递记录"),503

    @m.app.get("/notifications")
    def notifications():
        rows=[]
        for key,title in ALL_CHANNELS.items():
            cfg=settings(m,key)
            env=(key=="telegram" and os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")) or (key=="webhook" and os.getenv("UPDATE_WEBHOOK"))
            rows.append(dict(key=key,title=title,active=bool(endpoint(m,key,cfg)),env=bool(env),events=cfg.get("events",DEFAULT_EVENTS)))
        examples={
            "available":"容器  demo-web\n当前  example/web:1.2.0\n跨版本升级  1.3.0\n可选版本  1.3.0, 1.2.1\n请在镜像更新中手动选择目标版本",
            "complete":"项目  demo\n操作  更新 · #28\nweb  1.2.0 → 1.3.0\n结果  更新完成\n耗时  32 秒\n可在更新中心回滚",
            "failure":"项目  demo\n操作  更新 · #29\nweb  1.3.0 → 1.3.1\n结果  查询镜像仓库超时\n耗时  20 秒",
            "rollback":"项目  demo\n操作  回滚 · #30\nweb  1.3.1 → 1.3.0\n结果  回滚完成\n耗时  16 秒",
            "backup":"项目  demo\n定时备份失败，请检查挂载和剩余空间"}
        examples.update({k:f"{label}使用率达到 90% · 当前 94%" for k,label in METRICS.items()})
        examples.update(container="demo-web · 健康检查失败", recovered="demo-web · 健康检查失败已解除")
        policy=load_policy(m)
        return render_template("notifications.html",rows=rows,events=EVENTS,revision=m.panel_revision,policy=policy,
                               previews={k:format_message(k,v,policy=policy) for k,v in examples.items()})

    @m.app.post("/notifications/<key>")
    def configure(key):
        if key not in ALL_CHANNELS:
            abort(404)
        action=request.form.get("action")
        if action=="test":
            if not send(m,"test","通道测试 · "+ALL_CHANNELS[key],key).get(key):
                abort(409,"未送达，请检查已保存的地址、机器人权限和网络。")
            clear_backoff(m, key)
            return jsonify(message="测试消息已发送")
        path=m.data / ("push-"+key+".json")
        if action=="disable":
            if key=="telegram":
                result=m.telegram_settings()
                path.unlink(missing_ok=True)
                return result
            if key=="webhook" and os.getenv("UPDATE_WEBHOOK"):
                abort(409,"该通道由环境变量管理，可取消全部订阅")
            path.unlink(missing_ok=True)
            return jsonify(message="已移除通道")
        if action!="save":
            abort(400)
        cfg=settings(m,key)
        cfg["events"]=[k for k in request.form.getlist("events") if k in EVENTS]
        if key=="telegram" and (request.form.get("token") or request.form.get("chat")):
            m.telegram_settings()
        url=request.form.get("url","").strip()
        if url and key!="telegram":
            u=urlsplit(url)
            domain={"wecom":"qyapi.weixin.qq.com","feishu":"open.feishu.cn"}.get(key)
            if u.scheme!="https" or not u.hostname or u.username or "\\" in url or (domain and u.hostname!=domain):
                abort(400,"请填写对应平台的 HTTPS 机器人地址")
            cfg["url"]=url
        if not endpoint(m,key,cfg):
            abort(400,"请先填写完整的通道凭据")
        with tempfile.NamedTemporaryFile(dir=m.data,delete=False,mode="w") as tmp:
            json.dump(cfg,tmp)
        os.replace(tmp.name,path)
        return jsonify(message="配置已保存")



def observations(snapshot, containers):
    """Missing data is unknown, never a recovery."""
    observed = {}
    if snapshot and snapshot["now"] - snapshot["time"] < 15:
        limits = snapshot.get("thresholds") or {}
        for (key, label), value in zip(METRICS.items(), snapshot["percent"]):
            if value is None:
                continue
            limit = int(limits.get(key, 90))
            if value < limit:
                observed[key] = {}
            elif any(line.startswith(label) for line in snapshot["alerts"]):
                observed[key] = {key: f"{label}使用率达到 {limit}% · 当前 {value:.1f}%"}
    if containers is not None:
        import monitor
        observed["container"] = {
            item["id"]: item["name"] + " · " + item["reason"]
            for item in monitor.fleet(containers)["alerts"]
        }
    return observed


def reconcile(m, key, cfg, current, now=None):
    ts = int(time.time() if now is None else now)
    before = _read_alert_state(m, key)
    state = dict(before)
    events = cfg.get("events", DEFAULT_EVENTS)
    target = endpoint(m, key, cfg)
    bo = dict(before.get("_backoff") or {})
    next_retry = int(bo.get("next_retry", 0) or 0)
    cooling = next_retry > ts

    def deliver(event, detail):
        nonlocal bo, cooling
        if cooling:
            bo["suppressed"] = int(bo.get("suppressed", 0) or 0) + 1
            state["_backoff"] = bo
            return False
        ok, reason = attempt_detail(m, key, target, event, format_message(event, detail))
        if ok:
            bo = {}
            state.pop("_backoff", None)
            return True
        failures = int(bo.get("failures", 0) or 0) + 1
        delay = backoff_delay(failures)
        bo = {
            "failures": failures,
            "next_retry": ts + delay if delay else 0,
            "suppressed": int(bo.get("suppressed", 0) or 0),
            "last_error": reason,
        }
        state["_backoff"] = bo
        if delay > 0:
            cooling = True
        return False

    for kind in ALERTS:
        if kind not in events or not target:
            state.pop(kind, None)
            continue
        if kind not in current:
            continue
        active = current[kind]
        known = dict(before.get(kind, {}))
        for identity, detail in active.items():
            if identity in known and (kind != "container" or known[identity] == detail):
                continue
            if deliver(kind, detail):
                known[identity] = detail
        for identity in known.keys() - active.keys():
            detail = known[identity] if kind == "container" else ALERTS[kind]
            if "recovered" not in events or deliver("recovered", detail + "已解除"):
                del known[identity]
        state[kind] = known
    if state != before:
        _write_alert_state(m, key, state)


def monitor_loop(m):
    import logging
    from contextlib import closing
    while True:
        time.sleep(30)
        try:
            configs = {key: settings(m, key) for key in CHANNELS}
            if not any(set(cfg.get("events", ())).intersection(ALERTS) for cfg in configs.values()):
                for key in configs:
                    (m.data / ("alerts-" + key + ".json")).unlink(missing_ok=True)
                continue
            containers = None
            if any("container" in cfg.get("events", ()) for cfg in configs.values()):
                try:
                    with closing(m.docker.from_env(timeout=6)) as client:
                        containers = client.api.containers(all=True)
                except (m.docker.errors.DockerException, OSError):
                    logging.warning("Container alert check unavailable")
            current = observations(m.app.extensions["monitor"].snapshot("live"), containers)
            for key, cfg in configs.items():
                try:
                    reconcile(m, key, cfg, current)
                except Exception:
                    logging.warning("Monitor notification failed for %s", key)
        except Exception:
            logging.warning("Monitor notification scan failed")
