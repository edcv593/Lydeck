"""Notification settings are write-only in the UI, independent per transport."""
import json
import os
import tempfile
import time
from urllib.parse import urlsplit

import requests
from flask import abort, jsonify, render_template, request

CHANNELS = {"telegram":"Telegram","wecom":"企业微信","feishu":"飞书","webhook":"Webhook"}
EVENTS = {"available":"发现新版","complete":"更新成功","failure":"操作失败","rollback":"回滚完成","backup":"备份失败"}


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
    response=requests.post(target,json=payload,timeout=8,allow_redirects=False)
    if not 200<=response.status_code<300:
        raise RuntimeError("delivery rejected")
    if key!="webhook":
        result=response.json()
        if result.get("errcode",result.get("code",result.get("StatusCode")))!=0:
            raise RuntimeError("delivery rejected")
    return True


def format_message(event,message):
    stamp=time.strftime("%Y-%m-%d %H:%M:%S",time.gmtime(time.time()+28800))
    title=EVENTS.get(event,"测试通知")
    text=f"Docker Manger · {title}\n{message}\n{stamp} (UTC+8)"
    return text


def send(m,event,message,only=None):
    text=format_message(event,message)
    results={}
    for key in ([only] if only else CHANNELS):
        try:
            cfg=settings(m,key)
            dest=endpoint(m,key,cfg)
            if not dest or (not only and event not in cfg.get("events",EVENTS)):
                continue
            results[key]=bool(emit(m,key,dest,text))
        except Exception:
            results[key]=False
    return results


def register(m):
    @m.app.get("/notifications")
    def notifications():
        rows=[]
        for key,title in CHANNELS.items():
            cfg=settings(m,key)
            env=(key=="telegram" and os.getenv("TELEGRAM_TOKEN") and os.getenv("TELEGRAM_CHAT_ID")) or (key=="webhook" and os.getenv("UPDATE_WEBHOOK"))
            rows.append(dict(key=key,title=title,active=bool(endpoint(m,key,cfg)),env=bool(env),events=cfg.get("events",EVENTS)))
        examples={
            "available":"容器  demo-web\n当前  example/web:1.2.0\n跨版本升级  1.3.0\n可选版本  1.3.0, 1.2.1\n请在镜像更新中手动选择目标版本",
            "complete":"项目  demo\n操作  更新 · #28\nweb  1.2.0 → 1.3.0\n结果  更新完成\n耗时  32 秒\n可在更新中心回滚",
            "failure":"项目  demo\n操作  更新 · #29\nweb  1.3.0 → 1.3.1\n结果  查询镜像仓库超时\n耗时  20 秒",
            "rollback":"项目  demo\n操作  回滚 · #30\nweb  1.3.1 → 1.3.0\n结果  回滚完成\n耗时  16 秒",
            "backup":"项目  demo\n定时备份失败，请检查挂载和剩余空间"}
        return render_template("notifications.html",rows=rows,events=EVENTS,revision=m.panel_revision,
                               previews={k:format_message(k,v) for k,v in examples.items()})

    @m.app.post("/notifications/<key>")
    def configure(key):
        if key not in CHANNELS:
            abort(404)
        action=request.form.get("action")
        if action=="test":
            if not send(m,"test","通道测试 · "+CHANNELS[key],key).get(key):
                abort(409,"未送达，请检查已保存的地址、机器人权限和网络。")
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

