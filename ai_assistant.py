"""Multi-Provider AI Ops Assistant module supporting OpenAI, DeepSeek, Gemini, Claude, Ollama & custom APIs."""
import ipaddress
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
from urllib.parse import urlsplit

import brand
import requests
from flask import abort, jsonify, render_template, request

try:
    import release_hardening
except Exception:
    release_hardening = None

PROVIDERS_FILE = "ai-providers.json"
HISTORY_FILE = "ai-history.json"

PROVIDER_PRESETS = {
    "openai": {
        "label": "OpenAI",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
    },
    "deepseek": {
        "label": "DeepSeek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
    },
    "gemini": {
        "label": "Google Gemini",
        "protocol": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-3-5-sonnet-latest",
    },
    "openrouter": {
        "label": "OpenRouter",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "openai/gpt-4o-mini",
    },
    "dashscope": {
        "label": "阿里云百炼 (DashScope)",
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
    },
    "siliconflow": {
        "label": "硅基流动 (SiliconFlow)",
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "Qwen/Qwen2.5-72B-Instruct",
    },
    "moonshot": {
        "label": "Moonshot (Kimi)",
        "protocol": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-flash",
    },
    "ollama": {
        "label": "Ollama / 本地模型",
        "protocol": "openai",
        "base_url": "http://host.docker.internal:11434/v1",
        "default_model": "qwen2.5:7b",
    },
    "custom": {
        "label": "自定义兼容 API (One-API / New-API / vLLM)",
        "protocol": "openai",
        "base_url": "",
        "default_model": "",
    },
}

DEFAULT_SYSTEM_PROMPT = (
    f"你是 {brand.APP_NAME} 面板内置的资深容器与 Linux/NAS 运维专家。"
    "回答务必简洁、准确、可执行，优先给出排查步骤、Compose 片段或安全建议；"
    "若涉及破坏性命令，先提醒备份数据卷。"
)


def _atomic_write(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        json.dump(payload, tmp, ensure_ascii=False, indent=2)
    os.replace(tmp.name, path)


def _read_json(path, default):
    p = Path(path)
    if not p.is_file():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _is_local_host(hostname):
    h = (hostname or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1", "host.docker.internal", "ollama"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return h.endswith(".local") or h.endswith(".lan")


def _validate_base_url(url):
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username:
        raise ValueError("API 地址格式不合法，且不能包含内嵌凭据")
    if parsed.scheme == "http" and not _is_local_host(parsed.hostname):
        raise ValueError("远程 API 地址必须使用 HTTPS（仅本机或局域网地址允许 HTTP）")
    return parsed.geturl().rstrip("/")


def _mask_key(key):
    s = str(key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:4]}****{s[-4:]}"


def _load_store(data_dir):
    raw = _read_json(Path(data_dir) / PROVIDERS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    providers = raw.get("providers") if isinstance(raw.get("providers"), list) else []
    active_id = str(raw.get("active_id") or "")
    return {"active_id": active_id, "providers": providers}


def list_providers(data_dir):
    store = _load_store(data_dir)
    safe = []
    for p in store["providers"]:
        safe.append({
            "id": p.get("id", ""),
            "name": p.get("name", ""),
            "preset": p.get("preset", "custom"),
            "protocol": p.get("protocol", "openai"),
            "base_url": p.get("base_url", ""),
            "model": p.get("model", ""),
            "temperature": float(p.get("temperature", 0.3)),
            "max_tokens": int(p.get("max_tokens", 1024)),
            "system_prompt": p.get("system_prompt", DEFAULT_SYSTEM_PROMPT),
            "has_key": bool(p.get("api_key")),
            "key_masked": _mask_key(p.get("api_key", "")),
            "active": p.get("id") == store["active_id"],
        })
    return {"active_id": store["active_id"], "providers": safe}


def upsert_provider(data_dir, payload):
    preset = str(payload.get("preset") or "custom").strip().lower()
    if preset not in PROVIDER_PRESETS:
        preset = "custom"
    preset_cfg = PROVIDER_PRESETS[preset]

    name = str(payload.get("name") or preset_cfg["label"]).strip()[:64]
    if not name:
        raise ValueError("配置名称不能为空")
    protocol = str(payload.get("protocol") or preset_cfg["protocol"]).strip().lower()
    if protocol not in ("openai", "anthropic"):
        raise ValueError("协议类型仅支持 openai 或 anthropic")
    base_url = _validate_base_url(payload.get("base_url") or preset_cfg["base_url"])
    model = str(payload.get("model") or preset_cfg["default_model"]).strip()[:120]
    if not model:
        raise ValueError("请填写模型名称（例如 gpt-4o-mini / deepseek-chat / qwen2.5:7b）")

    try:
        temp = max(0.0, min(2.0, float(payload.get("temperature", 0.3))))
    except (TypeError, ValueError):
        temp = 0.3
    try:
        max_tokens = max(128, min(16384, int(payload.get("max_tokens", 1024))))
    except (TypeError, ValueError):
        max_tokens = 1024

    store = _load_store(data_dir)
    pid = str(payload.get("id") or "").strip() or f"ai-{uuid.uuid4().hex[:10]}"
    existing = next((x for x in store["providers"] if x.get("id") == pid), None)

    new_key = str(payload.get("api_key") or "").strip()
    api_key = new_key if new_key else (existing.get("api_key", "") if existing else "")

    record = {
        "id": pid,
        "name": name,
        "preset": preset,
        "protocol": protocol,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "temperature": temp,
        "max_tokens": max_tokens,
        "system_prompt": str(payload.get("system_prompt") or DEFAULT_SYSTEM_PROMPT).strip()[:2000],
    }
    store["providers"] = [x for x in store["providers"] if x.get("id") != pid]
    store["providers"].append(record)
    if not store["active_id"] or str(payload.get("set_active", "")).lower() in ("1", "true", "on"):
        store["active_id"] = pid
    _atomic_write(Path(data_dir) / PROVIDERS_FILE, store)
    return next(x for x in list_providers(data_dir)["providers"] if x["id"] == pid)


def set_active_provider(data_dir, provider_id):
    store = _load_store(data_dir)
    if not any(x.get("id") == provider_id for x in store["providers"]):
        raise ValueError("未找到指定 AI 接口配置")
    store["active_id"] = provider_id
    _atomic_write(Path(data_dir) / PROVIDERS_FILE, store)
    return provider_id


def delete_provider(data_dir, provider_id):
    store = _load_store(data_dir)
    kept = [x for x in store["providers"] if x.get("id") != provider_id]
    if len(kept) == len(store["providers"]):
        return False
    store["providers"] = kept
    if store["active_id"] == provider_id:
        store["active_id"] = kept[0]["id"] if kept else ""
    _atomic_write(Path(data_dir) / PROVIDERS_FILE, store)
    return True


def _resolve_provider(data_dir, provider_id=""):
    store = _load_store(data_dir)
    pid = provider_id or store["active_id"]
    p = next((x for x in store["providers"] if x.get("id") == pid), None)
    if not p:
        raise ValueError("请先在右侧添加并启用一个 AI 模型 API")
    return p


def call_llm(provider, messages, timeout=45):
    """Execute chat completion against OpenAI-compatible or Anthropic Messages API."""
    protocol = provider.get("protocol", "openai")
    base = provider["base_url"].rstrip("/")
    api_key = provider.get("api_key", "")
    model = provider["model"]
    t0 = time.monotonic()

    if protocol == "anthropic":
        sys_parts = [m["content"] for m in messages if m.get("role") == "system"]
        chat_msgs = [{"role": m["role"], "content": m["content"]} for m in messages if m.get("role") in ("user", "assistant")]
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": model,
            "max_tokens": int(provider.get("max_tokens", 1024)),
            "temperature": float(provider.get("temperature", 0.3)),
            "messages": chat_msgs,
        }
        if sys_parts:
            body["system"] = "\n".join(sys_parts)
        url = base + ("/messages" if not base.endswith("/messages") else "")
        resp = requests.post(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(f"AI 接口返回 HTTP {resp.status_code}: {resp.text[:180]}")
        data = resp.json()
        blocks = data.get("content") or []
        reply = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
        usage = data.get("usage") or {}
        return {
            "reply": reply,
            "model": data.get("model") or model,
            "usage": {
                "prompt_tokens": int(usage.get("input_tokens", 0) or 0),
                "completion_tokens": int(usage.get("output_tokens", 0) or 0),
            },
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    # OpenAI-compatible protocol (OpenAI, DeepSeek, Gemini, OpenRouter, DashScope, SiliconFlow, Ollama, One-API...)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {
        "model": model,
        "messages": messages,
        "temperature": float(provider.get("temperature", 0.3)),
        "max_tokens": int(provider.get("max_tokens", 1024)),
    }
    url = base + ("/chat/completions" if not base.endswith("/chat/completions") else "")
    resp = requests.post(url, headers=headers, json=body, timeout=timeout, allow_redirects=False)
    if not 200 <= resp.status_code < 300:
        raise RuntimeError(f"AI 接口返回 HTTP {resp.status_code}: {resp.text[:180]}")
    data = resp.json()
    choices = data.get("choices") or []
    reply = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        reply = str(msg.get("content") or "").strip()
    usage = data.get("usage") or {}
    return {
        "reply": reply,
        "model": data.get("model") or model,
        "usage": {
            "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
        },
        "latency_ms": int((time.monotonic() - t0) * 1000),
    }


def _collect_sanitized_context(module):
    """Build a concise, secret-redacted host summary for AI troubleshooting."""
    lines = []
    engine = None
    try:
        engine = module.docker.from_env()
        cs = engine.containers.list(all=True)
        running = sum(1 for c in cs if getattr(c, "status", "") == "running")
        lines.append(f"容器概况: 共 {len(cs)} 个，运行中 {running} 个。")
        abnormal = [f"{c.name}({c.status})" for c in cs if getattr(c, "status", "") != "running"][:10]
        if abnormal:
            lines.append("非运行容器: " + ", ".join(abnormal))
    except Exception:
        lines.append("容器概况: 当前未连接到宿主机 Docker Daemon。")
    finally:
        if engine:
            try:
                engine.close()
            except Exception:
                pass
    if release_hardening is not None:
        audit = release_hardening.run_security_audit(module.data, app=module.app)
        lines.append(f"安全审计评分: {audit['score']}/100 ({audit['passed']}/{audit['total']} 通过)。")
        text = "\n".join(lines)
        return release_hardening.redact_secrets(text)
    return "\n".join(lines)


def load_history(data_dir, limit=30):
    raw = _read_json(Path(data_dir) / HISTORY_FILE, [])
    return raw[-limit:] if isinstance(raw, list) else []


def append_history(data_dir, user_text, assistant_text, model_name=""):
    hist = load_history(data_dir, limit=40)
    ts = int(time.time())
    hist.append({"role": "user", "content": user_text, "ts": ts})
    hist.append({"role": "assistant", "content": assistant_text, "model": model_name, "ts": ts})
    _atomic_write(Path(data_dir) / HISTORY_FILE, hist[-40:])


def register(module):
    app = module.app

    @app.get("/ai")
    def ai_assistant_page():
        info = list_providers(module.data)
        return render_template(
            "ai_assistant.html",
            panel_revision=module.panel_revision,
            providers=info["providers"],
            active_id=info["active_id"],
            presets=PROVIDER_PRESETS,
            history=load_history(module.data),
        )

    @app.get("/ai/api/providers")
    def ai_api_list_providers():
        return jsonify({**list_providers(module.data), "presets": PROVIDER_PRESETS})

    @app.post("/ai/api/providers")
    def ai_api_save_provider():
        body = request.get_json(silent=True) or request.form
        try:
            saved = upsert_provider(module.data, body)
            return jsonify({"ok": True, "provider": saved, "message": "AI 接口配置已保存"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400

    @app.post("/ai/api/providers/<provider_id>/activate")
    def ai_api_activate_provider(provider_id):
        try:
            set_active_provider(module.data, provider_id)
            return jsonify({"ok": True, "active_id": provider_id, "message": "已切换默认 AI 模型"})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 404

    @app.post("/ai/api/providers/<provider_id>/delete")
    def ai_api_delete_provider(provider_id):
        ok = delete_provider(module.data, provider_id)
        if not ok:
            abort(404)
        return jsonify({"ok": True, "message": "已删除该 AI 接口配置"})

    @app.post("/ai/api/providers/<provider_id>/test")
    def ai_api_test_provider(provider_id):
        try:
            provider = _resolve_provider(module.data, provider_id)
            res = call_llm(
                provider,
                [{"role": "user", "content": "Reply with OK only."}],
                timeout=15,
            )
            return jsonify({
                "ok": True,
                "model": res["model"],
                "latency_ms": res["latency_ms"],
                "reply": res["reply"][:80],
                "message": f"连接成功 ({res['model']} · {res['latency_ms']}ms)",
            })
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 404
        except Exception as exc:
            msg = release_hardening.redact_secrets(str(exc)) if release_hardening else str(exc)
            return jsonify({"ok": False, "message": f"测试失败: {msg}"}), 409

    @app.post("/ai/api/chat")
    def ai_api_chat():
        body = request.get_json(silent=True) or request.form
        prompt = str(body.get("message") or "").strip()
        if not prompt:
            return jsonify({"ok": False, "message": "请输入问题内容"}), 400
        provider_id = str(body.get("provider_id") or "").strip()
        include_ctx = str(body.get("include_context", "1")).lower() in ("1", "true", "on", "yes")
        try:
            provider = _resolve_provider(module.data, provider_id)
            sys_prompt = provider.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
            if include_ctx:
                sys_prompt += "\n\n【当前宿主机脱敏快照】\n" + _collect_sanitized_context(module)
            recent = load_history(module.data, limit=8)
            msgs = [{"role": "system", "content": sys_prompt}]
            for h in recent:
                if h.get("role") in ("user", "assistant"):
                    msgs.append({"role": h["role"], "content": h["content"]})
            safe_prompt = release_hardening.redact_secrets(prompt) if release_hardening else prompt
            msgs.append({"role": "user", "content": safe_prompt})
            res = call_llm(provider, msgs)
            append_history(module.data, prompt, res["reply"], model_name=res["model"])
            return jsonify({"ok": True, **res})
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except Exception as exc:
            msg = release_hardening.redact_secrets(str(exc)) if release_hardening else str(exc)
            return jsonify({"ok": False, "message": f"调用失败: {msg}"}), 502

    @app.post("/ai/api/history/clear")
    def ai_api_clear_history():
        _atomic_write(Path(module.data) / HISTORY_FILE, [])
        return jsonify({"ok": True, "message": "对话记录已清空"})
