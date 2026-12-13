"""Public project summaries. Keep Compose values and backup contents off overview pages."""
import json
import re


def diff_summary(lines):
    body = lines.splitlines()[2:]
    return {"added":sum(line.startswith("+") for line in body),
            "removed":sum(line.startswith("-") for line in body)}


def snapshot_info(data, project, key):
    """Presence check only. Restore still verifies checksums and mount bindings."""
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*",project) or not re.fullmatch("[a-f0-9]{32}",key):
        return None
    folder = data / "backups" / project / key
    manifest = folder / "manifest.json"
    try:
        if folder.parent.is_symlink() or folder.is_symlink() or manifest.is_symlink() or manifest.stat().st_size>1048576:
            return None
        meta = json.loads(manifest.read_text("utf8"))
        mounts, database = meta["mounts"], meta["database"]
        entries = mounts + ([database] if database else [])
        if not entries:
            return ""
        for entry in entries:
            name = entry["file"]
            if not re.fullmatch(r"mount-\d+\.tar\.gz|database\.sql",name):
                return None
            file = folder / name
            if file.is_symlink() or not file.is_file() or not file.stat().st_size:
                return None
        return f"{len(mounts)} 个挂载" + (" · 数据库" if database else "")
    except (OSError,ValueError,TypeError,KeyError,RecursionError):
        return None


def health(items):
    running = sum(state=="running" for state,_ in items)
    if not items:
        return "未发现容器"
    if any(check=="unhealthy" for _,check in items):
        return "健康异常"
    if running<len(items):
        return "部分未运行" if running else "未运行"
    if any(check=="starting" for _,check in items):
        return "检查中"
    checked = sum(check=="healthy" for _,check in items)
    if checked==len(items):
        return "健康"
    return f"{checked}/{len(items)} 健康" if checked else "无健康检查"


def overview(conn,data,states):
    projects = {}
    query = """SELECT m.project,s.auto,s.state,p.hours,p.next_run,rtrim(d.spec,char(13)||char(10))!=rtrim(m.spec,char(13)||char(10)),
                     r.phase,u.rollback_spec IS NOT NULL
              FROM managed m LEFT JOIN backup_settings s USING(project)
              LEFT JOIN backup_plans p USING(project) LEFT JOIN compose_drafts d USING(project)
              LEFT JOIN compose_releases r USING(project) LEFT JOIN stack_updates u USING(project)
              ORDER BY m.project"""
    for name,auto,status,hours,due,changed,phase,image in conn.execute(query):
        items = states.get(name,[])
        label = health(items)
        failure = phase in ("failed","rolling_back","applying")
        projects[name]=dict(name=name,auto=bool(auto),status=status or "",hours=hours or 0,
            due=due if hours else None,changed=bool(changed),rollback=bool(phase or image),failure=failure,
            health=label,running=sum(s=="running" for s,_ in items),count=len(items),
            alert=failure or "失败" in (status or "") or label in ("健康异常","部分未运行","未运行","未发现容器"),
            latest=None,points=0,missing=0)
    for name,key,created,kind in conn.execute("SELECT project,key,created,kind FROM backups ORDER BY created DESC,rowid DESC"):
        row = projects.get(name)
        if row is None:
            continue
        summary = snapshot_info(data,name,key)
        if not summary:
            if summary is None:
                row["missing"]+=1
            continue
        row["points"]+=1
        if not row["latest"]:
            row["latest"]=dict(key=key,created=created,kind=kind,summary=summary)
    for row in projects.values():
        row["alert"] = bool(row["alert"] or row["missing"] or not row["points"])
    return projects



def compose_changes(before, after):
    """Only expose selected routing metadata, never raw YAML or environment values."""
    import yaml

    def describe(field, value):
        if value is None:
            return "无"
        if field == "image" and isinstance(value,str) and re.fullmatch(r"[a-zA-Z0-9._:/-]+(?:@sha256:[0-9a-f]{64})?",value):
            return value
        if field not in ("ports", "volumes", "networks"):
            return "已隐藏"
        if not isinstance(value, (list, dict)):
            return "已配置"
        result = []
        for item in value:
            if field == "ports":
                text = (str(item.get("published", "")) + ":" + str(item.get("target", "")) +
                        "/" + str(item.get("protocol", "tcp"))) if isinstance(item, dict) else str(item)
                if not re.fullmatch(r"[0-9.:\[\]-]+(?:/(?:tcp|udp|sctp))?", text):
                    text = "动态端口"
            elif field == "volumes":
                parts = str(item).split(":")
                text = item.get("target") if isinstance(item,dict) else parts[min(1,len(parts)-1)]
                if not isinstance(text,str) or not re.fullmatch(r"/[\w./-]*",text):
                    text = "挂载目标已隐藏"
                readonly = item.get("read_only") if isinstance(item,dict) else "ro" in parts[-1].split(",")
                text += " (只读)" if readonly else " (读写)"
            else:
                text = str(item) if re.fullmatch(r"[\w.-]+",str(item)) else "自定义网络"
            result.append(text)
        return "、".join(result) or "无"

    old, new = yaml.safe_load(before), yaml.safe_load(after)
    labels = {"ports":"端口", "volumes":"挂载", "networks":"网络", "environment":"环境变量",
              "image":"镜像", "command":"启动命令", "secrets":"密钥"}
    rows = []
    def compare(scope, left, right):
        for field in sorted(set(left) | set(right), key=lambda k:(k not in ("ports","volumes","networks"),str(k))):
            if field in left and field in right and left[field] == right[field]:
                continue
            action = "新增" if field not in left else "移除" if field not in right else "修改"
            a, b = describe(field,left.get(field)), describe(field,right.get(field))
            detail = a+" → "+b if a != b else "配置已变更，具体值请在编辑器核对"
            rows.append((scope, labels.get(field, str(field)), action, detail))
    for name in sorted(set(old["services"]) | set(new["services"]), key=str):
        left, right = old["services"], new["services"]
        if name not in left or name not in right:
            rows.append((name,"服务","新增" if name in right else "移除","请核对服务依赖"))
        compare(name,left.get(name) or {},right.get(name) or {})
    compare("项目",{k:v for k,v in old.items() if k!="services"},{k:v for k,v in new.items() if k!="services"})
    return rows
