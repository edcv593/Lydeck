"""Read-only template analysis. Only the existing deployment route may start services."""
import hashlib
import json
import platform
import re
import time
from pathlib import PurePosixPath
from urllib.error import HTTPError

import docker
import yaml
from flask import abort, g, jsonify, request, session

import online_store as store
import store_compose
import store_routes


def newer(path):
    match = re.fullmatch(store.REPOSITORIES["1panel"][1], path)
    if not match:
        return None
    app = match[1]
    url = f"https://api.github.com/repos/1Panel-dev/appstore/contents/apps/{app}?ref=main"
    entries = json.loads(store._fetch_bytes(url, timeout=8, max_bytes=131073))
    candidates = [x["name"] for x in entries if x.get("type") == "dir"
                  and re.fullmatch(r"v?\d+(?:\.\d+){1,4}", x.get("name", ""))]
    if candidates:
        latest = max(candidates, key=lambda v: tuple(map(int, v.lstrip("v").split("."))))
        replacement = f"apps/{app}/{latest}/docker-compose.yml"
        if replacement != path:
            return replacement


def env_schema(source, path, filename):
    if not isinstance(filename, str) or not re.fullmatch(r"(?:\./)?[\w.-]+(?:/[\w.-]+)*", filename, re.ASCII):
        raise ValueError("环境文件只允许模板目录中的相对路径")
    rel = PurePosixPath(filename)
    if ".." in rel.parts or not rel.name or not re.fullmatch(r"(?:\.env(?:\.[\w.-]+)?|[\w.-]+\.env(?:\.example)?)", rel.name):
        raise ValueError("环境文件路径不在允许范围，请在原生 Compose 中核对")
    repo, pattern = store.REPOSITORIES[source]
    if not re.fullmatch(pattern, path) or ".." in PurePosixPath(path).parts:
        raise ValueError("模板路径无效")
    base = f"https://raw.githubusercontent.com/{repo}/{store._repo_branch(source)}/{PurePosixPath(path).parent}"
    for suffix in ("", ".example"):
        try:
            raw = store._fetch_bytes(f"{base}/{rel}{suffix}", timeout=6, max_bytes=32769)
        except HTTPError as error:
            if error.code in (404, 410):
                continue
            raise
        if len(raw) > 32768:
            raise ValueError("环境文件超过 32 KiB")
        # Never return upstream values, even examples. User supplies literal values.
        keys, defaults = set(), {}
        for line in raw.decode("utf-8-sig").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            m = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=.*", line, re.ASCII)
            if not m:
                raise ValueError("多行或特殊环境文件需人工编辑")
            key = m[1]
            value = line.partition("=")[2].strip()
            if key in keys:
                defaults.pop(key, None)
            elif not suffix and safe_default(key, value):
                defaults[key] = value
            keys.add(key)
        return sorted(keys), bool(suffix), defaults
    return None, False, {}


SAFE_DEFAULTS = {
    "TZ": r"UTC|Etc/UTC|Asia/Shanghai",
    "LOG_LEVEL": r"info|warn|warning|error",
    "APP_ENV": r"production",
    "APP_DEBUG": r"false|0",
}


# Typed settings shared by mail stacks. Never copy free text, hosts or credentials.
MAIL_OPTIONS = {
    "DMS_TRUSTED_NETWORKS": "none",
    "FAIL2BAN_BLOCKTYPE": "drop|reject",
    "POSTSCREEN_ACTION": "enforce|drop",
    "LOGROTATE_INTERVAL": "daily|weekly|monthly",
    "POSTFIX_INET_PROTOCOLS": "all|ipv4|ipv6",
    "DOVECOT_INET_PROTOCOLS": "all|ipv4|ipv6",
    "DOVECOT_MAILBOX_FORMAT": "maildir|sdbox|mdbox",
    "UPDATE_CHECK_INTERVAL": "[1-9][0-9]{0,3}[mhd]",
    "ENABLE_SASLAUTHD": "0",
    **dict.fromkeys(("ONE_DIR","RSPAMD_LEARN","RSPAMD_CHECK_AUTHENTICATED",
                     "RSPAMD_GREYLISTING","RSPAMD_HFILTER","POSTFIX_REJECT_UNKNOWN_CLIENT_HOSTNAME",
                     "SPAMASSASSIN_SPAM_TO_INBOX","MOVE_SPAM_TO_JUNK","MARK_SPAM_AS_READ"), "[01]"),
    **dict.fromkeys(("RSPAMD_HFILTER_HOSTNAME_UNKNOWN_SCORE","AMAVIS_LOGLEVEL",
                     "POSTGREY_MAX_AGE","POSTGREY_AUTO_WHITELIST_CLIENTS"), "[0-9]{1,3}"),
    **dict.fromkeys(("SA_TAG","SA_TAG2","SA_KILL"), r"[0-9]{1,2}(?:\.[0-9]{1,3})?"),
}


def safe_default(key, value):
    if key in MAIL_OPTIONS:
        return bool(re.fullmatch(MAIL_OPTIONS[key],value))
    if value == "" and not re.search(r"(?:^|_)(?:PASSWORD|PASS|SECRET|TOKEN|KEY|CREDENTIALS?)$",key):
        return True
    if re.search("PASS|SECRET|KEY|TOKEN|AUTH|CREDENTIAL|COOKIE|TRUST|PROXY|URL|ADMIN|PRIVATE|USER|ACCESS", key, re.I):
        return False
    if re.fullmatch(r"(ENABLE|DISABLE|USE)_[A-Z][A-Z0-9_]*",key):
        return value in {"0","1","true","false"}
    if re.fullmatch(r"[A-Z][A-Z0-9_]*_(PORT|TIMEOUT|DELAY|INTERVAL|POLL)",key):
        return value.isdigit() and value.isascii() and len(value)<=5 and 0<int(value)<=65535
    return key in SAFE_DEFAULTS and bool(re.fullmatch(SAFE_DEFAULTS[key],value))


def env_keys(source, path, filename):
    return env_schema(source, path, filename)[:2]


def optional_fields(image, keys, settings):
    """Only omit fields controlled by a known disabled feature or optional integration."""
    repo = str(image).split("@")[0].split(":")[0].removeprefix("docker.io/")
    optional = set()
    if repo == "snipe/snipe-it" and not any(str(k).startswith("MAIL_") and k!="MAIL_PORT" for k in settings):
        optional.update(k for k in keys if k.startswith("MAIL_"))
    if repo == "ghcr.io/docker-mailserver/docker-mailserver":
        if (all(settings.get(k)=="" for k in ("RELAY_HOST","DEFAULT_RELAY_HOST","RELAY_USER"))
                and str(settings.get("ENABLE_RELAY_HOST","0")).lower() in ("0","false")):
            optional.add("RELAY_PASSWORD")
        for switch,fields in (
            ("ENABLE_SRS",("SRS_SECRET","SRS_SENDER_CLASSES")),
            ("ENABLE_SASLAUTHD",("SASLAUTHD_LDAP_PASSWORD",)),
            ("ENABLE_POSTGREY",("POSTGREY_TEXT",)),
            ("ENABLE_RELAY_HOST",("RELAY_PASSWORD",)),
        ):
            if str(settings.get(switch,"")).lower() in ("0","false"):
                optional.update(fields)
    return optional.intersection(keys)


def prebuilt_candidate(service,source,path):
    ref = service.get("image")
    if isinstance(ref,str) and re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*(?::[\w.-]+|@sha256:[0-9a-f]{64})",ref):
        return ref
    php = re.fullmatch(r"apps/php/([578])/docker-compose\.yml",path)
    if source=="1panel" and php:
        return "php:"+{"5":"5.6","7":"7.4","8":"8"}[php[1]]+"-fpm"
    return ""


def adapt_php(source, path, services):
    """Only translate the known 1Panel scaffold. Leave custom Dockerfiles and binds alone."""
    if source!="1panel" or not re.fullmatch(r"apps/php/[578]/docker-compose\.yml",path) or set(services)!={"php"}:
        return []
    svc = services["php"]
    if not isinstance(svc,dict) or svc.get("image")!='${IMAGE_NAME}':
        return []
    build = svc.get("build")
    if not isinstance(build,dict) or build.get("context")!="./build" or set(build)-{"context","args"}:
        return []
    if set(svc)-{"build","image","container_name","restart","networks","volumes","ports","labels","cap_add"}:
        return []
    if svc.get("cap_add")!=["SYS_PTRACE"] or svc.get("ports") not in (
            ["127.0.0.1:${PANEL_APP_PORT_HTTP}:9000"],["127.0.0.1:18080:9000"]):
        return []
    known = {
        "${PANEL_WEBSITE_DIR}:/www/", "./conf/conf.d:/usr/local/etc/php/conf.d",
        "./conf/php.ini:/usr/local/etc/php/php.ini","./conf/php-fpm.conf:/usr/local/etc/php-fpm.conf",
        "./log:/var/log/php","./extensions:/usr/local/lib/php/extensions",
        "./supervisor/supervisord.conf:/etc/supervisord.conf",
        "./supervisor/supervisor.d/php-fpm.ini:/etc/supervisor.d/php-fpm.ini",
        "./supervisor/supervisor.d:/etc/supervisor.d","./supervisor/log:/var/log/supervisor",
        "./composer:/tmp/composer","./composer:/tmp/composerer",
    }
    mounts = svc.get("volumes")
    if not isinstance(mounts,list) or any(not isinstance(v,str) or v not in known for v in mounts):
        return []
    image = prebuilt_candidate(svc,source,path)
    svc.pop("build")
    svc.pop("cap_add")
    svc.update(image=image,ports=["127.0.0.1:18080:9000"],volumes=["/srv/docker/php/www:/www:ro"])
    notes = [f"PHP-FPM 已适配 {image}，仅本机 FastCGI 端口 18080。请确认站点只读目录 /srv/docker/php/www 与 FastCGI 脚本路径 /www。",
             "采用镜像默认配置，不加载 1Panel 专用配置、扩展、Supervisor 和 SYS_PTRACE，请确认扩展需求。"]
    if not image.startswith("php:8"):
        notes.append("旧版 PHP 仅作兼容候选，请优先使用 PHP 8")
    return notes


def adapt(source, path, doc):
    """Apply shared rules before validation, never to native Compose or running projects."""
    notes, schemas = [], {}
    services = doc.get("services") if isinstance(doc,dict) else None
    if not isinstance(services,dict):
        return notes
    notes.extend(adapt_php(source,path,services))
    for name, svc in services.items():
        if not isinstance(svc,dict):
            continue
        if svc.get("network_mode") == "host" and svc.get("ports"):
            ports = svc["ports"]
            if isinstance(ports,list):
                targets = [str(p.get("target") if isinstance(p,dict) else str(p).split("/")[0].split(":")[-1]) for p in ports]
                if all(re.fullmatch("[0-9]{1,5}",t) and 0<int(t)<=65535 for t in targets):
                    del svc["ports"]
                    notes.append(f"{name} · Host 网络已去除无效映射，核对实际监听端口 {', '.join(targets)} 和访问范围")
        if "build" in svc:
            suggestion = prebuilt_candidate(svc,source,path)
            if suggestion:
                notes.append(f"{name} · build 可在修复中心选择预构建镜像 {suggestion}，需验证平台与扩展")
        refs = svc.get("env_file")
        if not refs:
            continue
        refs = refs if isinstance(refs,list) else [refs]
        env = svc.get("environment") or {}
        if isinstance(env,list) and all(isinstance(x,str) and "=" in x for x in env):
            if len(set(x.partition("=")[0] for x in env)) != len(env):
                continue
            env = dict(x.split("=",1) for x in env)
        if not isinstance(env,dict) or len(refs)>8:
            continue
        inferred = {}
        for ref in refs:
            obj = ref if isinstance(ref,dict) else {"path":ref}
            filename = obj.get("path")
            if not isinstance(filename,str) or set(obj)-{"path","required"} or type(obj.get("required",True)) is not bool:
                break
            if filename not in schemas:
                if len(schemas)>=8:
                    break
                try:
                    schemas[filename] = env_schema(source,path,filename)
                except (ValueError,OSError,RuntimeError):
                    break
            keys,example,defaults = schemas[filename]
            if keys is None or example:
                if obj.get("required") is False:
                    continue
                notes.append(f"{name} · env_file 需要补充，无法从原文件确认变量")
                break
            missing = set(keys)-env.keys()-defaults.keys()
            optional = optional_fields(svc.get("image"),missing,{**defaults,**env}) if len(refs)==1 else set()
            if optional:
                notes.append(f"{name} · 跳过 {len(optional)} 个可选变量，未配置的邮件功能需另行设置")
                missing -= optional
                if "MAIL_MAILER" in optional and "MAIL_PORT" not in env:
                    defaults = {k:v for k,v in defaults.items() if not k.startswith("MAIL_")}
            if missing:
                notes.append(f"{name} · env_file 仍需补充 {len(missing)} 项，未导入外部凭据")
                break
            inferred.update(defaults)
        else:
            if inferred:
                svc["environment"] = {**inferred, **env}
            del svc["env_file"]
            notes.append(f"{name} · 已适配 env_file，保留显式变量")
    return notes


def inspect_template(source, path, version=None):
    slug, raw, warnings = store.fetch_raw_compose(source, path, version, automatic=False)
    doc = yaml.safe_load(raw)
    changes, files, builds, ports, images = [], [], [], [], {}
    for name, svc in doc["services"].items():
        if not isinstance(svc, dict):
            raise ValueError("服务格式无效")
        if svc.get("network_mode") == "host" and svc.get("ports"):
            for port in svc["ports"]:
                target = port.get("target") if isinstance(port, dict) else str(port).split("/")[0].split(":")[-1]
                if not str(target).isdigit() or not 0 < int(target) <= 65535:
                    raise ValueError("无法识别 Host 监听端口，请手动核对")
                ports.append(int(target))
            changes.append(f"{name} · 移除 Host 模式下的 ports，保留设备和网络模式。实际监听范围取决于应用配置")
        if "build" in svc:
            builds.append(name)
            images[name] = prebuilt_candidate(svc,source,path)
            if images[name].startswith(("php:5.","php:7.")):
                changes.append("旧版 PHP 仅作为兼容候选，请优先迁移到仍受支持的版本")
            context = svc["build"]
            context = context.get("context", ".") if isinstance(context,dict) else context
            changes.append(f"{name} · 原构建目录 {str(context)[:120]}，镜像 {svc.get('image') or '未指定'}，不执行本地构建")
            changes.append(f"{name} · 用指定预构建镜像替换 build。请核对架构、PHP 扩展及挂载路径，扩展差异需人工验证")
        refs = svc.get("env_file") or []
        for ref in refs if isinstance(refs, list) else [refs]:
            if len(files) >= 8:
                raise ValueError("单份模板最多解析 8 个环境文件")
            obj = ref if isinstance(ref, dict) else {"path":ref}
            if set(obj) - {"path","required"}:
                raise ValueError("环境文件使用特殊格式，请手动核对")
            filename = obj.get("path")
            keys, example, defaults = env_schema(source, path, filename)
            current = svc.get("environment") or {}
            if isinstance(current,list):
                current = {str(x).partition("=")[0]:str(x).partition("=")[2] for x in current}
            explicit = set(current)
            optional = obj.get("required") is False
            if example and optional:
                keys = []
            if keys is not None:
                keys = sorted(set(keys)-explicit-defaults.keys())
            defaults = {k:v for k,v in defaults.items() if k not in explicit}
            extra = optional_fields(svc.get("image"),keys or [],{**defaults,**current}) if not isinstance(refs,list) or len(refs)==1 else set()
            files.append(dict(service=name, path=filename, keys=keys, defaults=defaults, optional=optional,
                              optional_keys=sorted(extra), example=example))
            changes.append(f"{name} · {filename} → environment，原有显式变量优先")
    plan = dict(slug=slug, changes=changes, files=files, images=images, builds=builds, ports=ports, warnings=warnings)
    plan["digest"] = hashlib.sha256((raw+json.dumps(plan, sort_keys=True)).encode()).hexdigest()
    return plan, doc


def draft(plan, doc, values, images):
    grouped = {}
    for i, item in enumerate(plan["files"]):
        name = item["service"]
        fields = grouped.setdefault(name, {})
        fields.update(item.get("defaults", {}))
        text = values.get(str(i), "")
        if not text.strip() and not item["optional"] and item["keys"] is None:
            raise ValueError(f"{name} 需要填写环境文件内容")
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_]\w*", key, re.ASCII):
                raise ValueError(f"{name} 请使用每行 KEY=值 格式")
            fields[key] = value.replace("$", "$$")
    for name, svc in doc["services"].items():
        if name in grouped:
            env = svc.get("environment") or {}
            if isinstance(env, list):
                env = {x.split("=",1)[0]:x.partition("=")[2] if "=" in x else None for x in env}
            merged = {**grouped[name], **env}
            for f in plan["files"]:
                if f["service"] == name and not f["optional"]:
                    missing = [k for k in f["keys"] or [] if k not in merged and k not in f.get("optional_keys",[])]
                    if missing:
                        raise ValueError(f"{name} 缺少变量："+", ".join(missing))
            svc["environment"] = merged
            svc.pop("env_file", None)
        if name in plan["builds"]:
            image = images.get(name,plan.get("images",{}).get(name,"")).strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*(?::[\w.-]+|@sha256:[0-9a-f]{64})", image):
                raise ValueError("请指定带版本标签或摘要的预构建镜像")
            svc["image"] = image
            del svc["build"]
        if svc.get("network_mode") == "host":
            svc.pop("ports",None)
    risks, blockers = store.deployment_review(doc)
    if blockers:
        raise ValueError("；".join(blockers))
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), risks

def event(conn, source, name, action):
    conn.execute("INSERT INTO repair_events(ts,source,name,action) VALUES(?,?,?,?)",
                 (int(time.time()),source,name,action))
    conn.execute("DELETE FROM repair_events WHERE id <= (SELECT max(id)-300 FROM repair_events)")


def candidates(m, conn):
    for row in store_routes.snapshot(m,conn):
        if row["status"] in ("ok","pending"):
            continue
        status,reason = row["status"],row["reason"]
        label = ("刷新版本" if status=="skip" or reason.partition("\n")[0].endswith("上游已移除这个模板版本") else
                 "填写变量" if "env_file" in reason else "替换镜像" if "build" in reason else
                 "人工授权" if "network_mode" in reason or status=="advanced" else "核对配置")
        yield dict(row,label=label)


def register(m):
    @m.app.route("/store/repairs",methods=["GET","POST"])
    def store_repairs():
        if (getattr(g,"current_role",None) or session.get("role")) != "admin":
            abort(403)
        with m.status_db() as conn:
            items = list(candidates(m,conn))
            if request.method=="GET":
                events = [list(row) for row in conn.execute("SELECT ts,name,action FROM repair_events ORDER BY id DESC LIMIT 50")]
                return jsonify(items=items,events=events)
        body = request.get_json(silent=True) or {}
        item = next((x for x in items if x["identity"]==body.get("identity")),None)
        if not item:
            return jsonify(message="预检记录已变化，请刷新"),409
        source,name,path = item["source"],item["name"],item["path"]
        try:
            if body.get("action")=="discard":
                with m.status_db() as conn:
                    event(conn,source,name,"撤销草稿")
                return jsonify(ok=True)
            plan,doc = inspect_template(source,path,item["version"])
            if body.get("action")!="apply":
                return jsonify(plan)
            if plan["digest"]!=body.get("digest") or body.get("confirmed") is not True:
                return jsonify(message="模板已变化或尚未确认，请重新预览"),409
            spec,risks = draft(plan,doc,body.get("values",{}),body.get("images",{}))
            if len(spec.encode())>131072:
                raise ValueError("草稿超过 128 KiB")
            report = store_compose.run_preflight(doc,host_arch=platform.machine(),data_dir=str(m.data),mount_paths=[])
            if plan["ports"] or plan["builds"] or "nvidia" in spec.lower() or "nvidia" in plan["slug"].lower():
                from contextlib import closing
                import ports
                with closing(docker.from_env(timeout=10)) as engine, m.status_db() as conn:
                    if plan["ports"]:
                        busy = ports.reserved(engine,conn).intersection(plan["ports"])
                        if busy:
                            raise ValueError("Host 端口已占用："+str(sorted(busy)))
                        risks.append("请另行确认应用实际监听范围、GPU 运行时及设备可用性")
                    if "nvidia" in spec.lower() or "nvidia" in plan["slug"].lower():
                        info = engine.info()
                        if "nvidia" not in (info.get("Runtimes") or {}):
                            risks.append("未检测到 NVIDIA 运行时，请确认 GPU 和驱动可用后再部署")
                        else:
                            risks.append("检测到 NVIDIA 运行时，仍需核对实际 GPU 设备授权")
                    for key in plan["builds"]:
                        result = store_compose.image_preflight(engine, doc["services"][key]["image"],
                                                               store_compose._norm_arch(platform.machine()))
                        if result["status"]!="ok":
                            raise ValueError(result["detail"])
                        risks.append(result["detail"])
            with m.status_db() as conn:
                event(conn,source,name,"生成草稿并检查 · 未部署")
            return jsonify(spec=spec,risks=risks,checks=report["checks"],slug=plan["slug"])
        except HTTPError as exc:
            return jsonify(message=f"上游 HTTP {exc.code}，请先单项重检"),409
        except (OSError,docker.errors.DockerException,RuntimeError):
            return jsonify(message="无法读取上游文件或主机状态，请稍后重试"),503
        except (yaml.YAMLError,UnicodeError,TypeError,AttributeError,KeyError):
            return jsonify(message="模板格式需要人工处理，请改用原生 Compose"),400
        except ValueError as exc:
            return jsonify(message=str(exc)[:240]),400
