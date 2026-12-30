"""Directory picker with safe mkdir, rename and empty-dir removal for local Docker installations."""
import json
import os
from pathlib import PurePosixPath

import docker


class FolderConflictError(Exception):
    """Raised when a target exists, is non-empty, or is mounted by an existing container."""


def valid(path):
    return (path.startswith("/") and not path.startswith("//") and path != "/"
            and str(PurePosixPath(path)) == path and len(path) <= 4096
            and all(not part.startswith(".") for part in path.split("/"))
            and "$" not in path and path.isprintable() and path == path.strip())


def valid_name(name):
    return (isinstance(name, str) and 1 <= len(name) <= 255 and name == name.strip()
            and "/" not in name and "\\" not in name and not name.startswith(".")
            and "$" not in name and name.isprintable())


BLOCKED = ("/etc", "/root", "/dev", "/proc", "/sys", "/run", "/boot", "/usr",
           "/bin", "/lib", "/lib64", "/sbin", "/var/lib/docker", "/var/run", "/var/lib/containerd")


def allowed_path(path):
    return valid(path) and not any(path == d or path.startswith(d + "/") for d in BLOCKED)


_FILE_EXTS = {
    ".yml", ".yaml", ".json", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".db", ".sqlite", ".sqlite3", ".log", ".txt", ".md", ".xml", ".csv",
    ".crt", ".cer", ".pem", ".key", ".p12", ".pfx", ".sock", ".pid",
    ".sh", ".py", ".js", ".ts", ".css", ".html", ".png", ".jpg", ".jpeg", ".ico",
}
_STANDARD_PLACES = ("/opt", "/home", "/srv", "/mnt", "/data", "/media", "/var/www")
_STANDARD_SET = set(_STANDARD_PLACES)
_DOCKER_ROOT_NAMES = {"docker", "containers", "appdata"}


def _describe_root(path, *, is_custom=False, is_fuse=False):
    p = PurePosixPath(path)
    parts = p.parts
    leaf = p.name or path
    if is_custom:
        return {"path": path, "title": leaf, "badge": "自定义", "group": "storage", "group_label": "存储池与常用入口", "rank": 0}
    if len(parts) == 6 and parts[1] == "tmp" and parts[2] == "zfsv3" and parts[5].casefold() == "data":
        return {"path": path, "title": f"极空间存储池 · {parts[3]}", "badge": "存储池", "group": "storage", "group_label": "存储池与常用入口", "rank": 1}
    if len(parts) == 7 and parts[1] == "tmp" and parts[2] == "zfsv3" and parts[5].casefold() == "data" and parts[6].casefold() in _DOCKER_ROOT_NAMES:
        return {"path": path, "title": f"Docker 数据目录 ({parts[3]})", "badge": "Docker", "group": "storage", "group_label": "存储池与常用入口", "rank": 2}
    if len(parts) == 4 and parts[1] == "zspace" and parts[2] == "extdev":
        return {"path": path, "title": f"外接存储 · {parts[3]}", "badge": "外接盘", "group": "storage", "group_label": "存储池与常用入口", "rank": 3}
    if is_fuse:
        return {"path": path, "title": f"网盘 / 共享挂载 · {leaf}", "badge": "共享挂载", "group": "storage", "group_label": "存储池与常用入口", "rank": 4}
    if leaf.casefold() in _DOCKER_ROOT_NAMES and len(parts) >= 3:
        parent_hint = p.parent.name or str(p.parent)
        return {"path": path, "title": f"Docker 数据目录 ({parent_hint})", "badge": "Docker", "group": "storage", "group_label": "存储池与常用入口", "rank": 2}
    if path not in _STANDARD_SET:
        return {"path": path, "title": f"存储卷 · {leaf}", "badge": "存储卷", "group": "storage", "group_label": "存储池与常用入口", "rank": 5}
    return {"path": path, "title": path, "badge": "系统", "group": "system", "group_label": "系统标准目录", "rank": 10}


def root_entries(engine):
    """Return clean, deduplicated top-level storage roots with friendly labels (never dumping deep 2nd/3rd-level app subdirs)."""
    extra = [p.strip() for p in os.getenv("LYDECK_FOLDER_ROOTS", "").split(":") if allowed_path(p.strip())]
    custom_set = set(extra)
    fuse_roots = set()
    pool_roots = set()
    docker_roots = set()
    extdev_roots = set()
    top_volumes = set()

    for item in engine.api.containers(all=True):
        for mount in item.get("Mounts", []):
            src = mount.get("Source", "")
            if mount.get("Type") != "bind" or not allowed_path(src):
                continue
            p = PurePosixPath(src)
            parts = p.parts
            looks_like_file = p.suffix.lower() in _FILE_EXTS
            dir_path = p.parent if looks_like_file else p
            prop = str(mount.get("Propagation") or "").lower()

            # 1. ZSpace storage pool root: /tmp/zfsv3/<pool>/<uid>/data
            if len(parts) >= 6 and parts[1] == "tmp" and parts[2] == "zfsv3" and parts[5].casefold() == "data":
                pool_data = str(PurePosixPath("/", "tmp", "zfsv3", parts[3], parts[4], parts[5]))
                if allowed_path(pool_data):
                    pool_roots.add(pool_data)
                if len(parts) >= 7 and parts[6].casefold() in _DOCKER_ROOT_NAMES:
                    pool_docker = str(PurePosixPath(pool_data, parts[6]))
                    if allowed_path(pool_docker):
                        docker_roots.add(pool_docker)

            # 2. ZSpace external storage device root: /zspace/extdev/<dev>
            elif len(parts) >= 4 and parts[1] == "zspace" and parts[2] == "extdev":
                ext_root = str(PurePosixPath("/", "zspace", "extdev", parts[3]))
                if allowed_path(ext_root):
                    extdev_roots.add(ext_root)

            # 3. Shared/slave FUSE mounts (CloudDrive2, rclone, SMB/WebDAV)
            if prop in ("shared", "rshared", "slave", "rslave") and allowed_path(str(dir_path)):
                fuse_roots.add(str(dir_path))

            # 4. Shallowest Docker data root on non-ZSpace NAS (e.g. /volume1/docker, /vol1/1000/docker)
            if not (len(parts) >= 3 and parts[1] == "tmp" and parts[2] == "zfsv3"):
                for anc in reversed((dir_path, *dir_path.parents)):
                    if anc.name.casefold() in _DOCKER_ROOT_NAMES and 2 <= len(anc.parts) <= 4 and allowed_path(str(anc)):
                        docker_roots.add(str(anc))
                        break

            # 5. Non-standard top-level storage roots (e.g. /volume1, /vol1, /storage2, /zspace)
            top = "/" + src.split("/")[1]
            if top not in ("/tmp", "/var") and top not in _STANDARD_SET and allowed_path(top):
                top_volumes.add(top)

    # Collapse top-level /zspace when specific /zspace/extdev/<dev> roots are already detected, unless /zspace itself has direct non-extdev mounts
    candidates = []
    seen = set()
    ordered = (
        [(p, True, False) for p in extra]
        + [(p, False, False) for p in sorted(pool_roots)]
        + [(p, False, False) for p in sorted(docker_roots)]
        + [(p, False, False) for p in sorted(extdev_roots)]
        + [(p, False, True) for p in sorted(fuse_roots)]
        + [(p, False, False) for p in sorted(top_volumes)]
        + [(p, False, False) for p in _STANDARD_PLACES]
    )
    for path, is_custom, is_fuse in ordered:
        if not allowed_path(path) or path in seen:
            continue
        seen.add(path)
        candidates.append(_describe_root(path, is_custom=(is_custom or path in custom_set), is_fuse=(is_fuse or path in fuse_roots)))
    return candidates


def roots(engine):
    return [item["path"] for item in root_entries(engine)]


# Pass only relative components as JSON. Never resolve a user-supplied bind source.
# Keeps O_NOFOLLOW symlink isolation while handling FUSE/CloudDrive2 EACCES mount points gracefully.
PROBE = """
import errno, json, os, sys
flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
fd = os.open('/probe', flags)
for name in json.loads(sys.argv[1]):
    child = os.open(name, flags, dir_fd=fd)
    os.close(fd)
    fd = child
names = []
with os.scandir(fd) as entries:
    for item in entries:
        if item.name.startswith('.'):
            continue
        try:
            if item.is_dir(follow_symlinks=False):
                names.append(item.name)
        except PermissionError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                names.append(item.name)
        except OSError:
            continue
        if len(names) > 2000:
            break
print(json.dumps(names))
"""


def _mounted_conflict(engine, full_path):
    prefix = full_path.rstrip("/") + "/"
    for item in engine.api.containers(all=True):
        for mount in item.get("Mounts", []):
            src = str(mount.get("Source") or "").rstrip("/")
            if mount.get("Type") == "bind" and (src == full_path or src.startswith(prefix)):
                return True
    return False


MUTATE = """
import errno, json, os, stat, sys
op = sys.argv[1]
parts = json.loads(sys.argv[2])
args = json.loads(sys.argv[3])
flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
fd = os.open('/probe', flags)
for part in parts:
    child = os.open(part, flags, dir_fd=fd)
    os.close(fd)
    fd = child
try:
    if op == 'mkdir':
        os.mkdir(args[0], 0o755, dir_fd=fd)
    elif op == 'rename':
        old_name, new_name = args[0], args[1]
        st = os.lstat(old_name, dir_fd=fd)
        if not stat.S_ISDIR(st.st_mode):
            print(json.dumps({'error': 'not_dir'}))
            sys.exit(0)
        try:
            os.lstat(new_name, dir_fd=fd)
            print(json.dumps({'error': 'exists'}))
            sys.exit(0)
        except FileNotFoundError:
            pass
        os.rename(old_name, new_name, src_dir_fd=fd, dst_dir_fd=fd)
    elif op == 'rmdir':
        st = os.lstat(args[0], dir_fd=fd)
        if not stat.S_ISDIR(st.st_mode):
            print(json.dumps({'error': 'not_dir'}))
            sys.exit(0)
        os.rmdir(args[0], dir_fd=fd)
except FileExistsError:
    print(json.dumps({'error': 'exists'}))
    sys.exit(0)
except FileNotFoundError:
    print(json.dumps({'error': 'not_found'}))
    sys.exit(0)
except PermissionError:
    print(json.dumps({'error': 'permission'}))
    sys.exit(0)
except OSError as exc:
    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
        print(json.dumps({'error': 'not_empty'}))
        sys.exit(0)
    if exc.errno == errno.EROFS:
        print(json.dumps({'error': 'read_only'}))
        sys.exit(0)
    print(json.dumps({'error': 'os_error'}))
    sys.exit(0)
names = []
with os.scandir(fd) as entries:
    for item in entries:
        if not item.name.startswith('.') and item.is_dir(follow_symlinks=False):
            names.append(item.name)
            if len(names) > 2000:
                break
print(json.dumps({'ok': True, 'names': names}))
"""


def _run_helper(engine, image, cmd, root, read_only=True):
    caps = ["DAC_READ_SEARCH"] if read_only else ["DAC_READ_SEARCH", "DAC_OVERRIDE"]
    base_kwargs = dict(
        entrypoint=["python"], remove=True, network_mode="none", read_only=True,
        mem_limit="96m", cap_drop=["ALL"], cap_add=caps, security_opt=["no-new-privileges"],
    )
    try:
        return engine.containers.run(
            image, cmd,
            mounts=[docker.types.Mount("/probe", root, type="bind", read_only=read_only, propagation="rslave")],
            **base_kwargs,
        )
    except docker.errors.APIError:
        return engine.containers.run(
            image, cmd,
            mounts=[docker.types.Mount("/probe", root, type="bind", read_only=read_only)],
            **base_kwargs,
        )


def _run_mutate(engine, root, path, op, args):
    from self_update import find_self_container
    allowed = roots(engine)
    if root not in allowed or not allowed_path(path) or not PurePosixPath(path).is_relative_to(root):
        raise ValueError("请选择列表中的有效目录。")
    parts = PurePosixPath(path).relative_to(root).parts
    panel = find_self_container(engine)
    output = _run_helper(
        engine, panel.attrs["Image"],
        ["-I", "-c", MUTATE, op, json.dumps(parts), json.dumps(args)],
        root, read_only=False,
    )
    res = json.loads(output)
    err = res.get("error")
    if err == "exists":
        raise FolderConflictError("同名目录或文件已存在，请更换名称。")
    if err == "not_empty":
        raise FolderConflictError("目录非空，仅允许删除空目录。")
    if err == "not_found":
        raise FolderConflictError("目标目录不存在，请刷新后重试。")
    if err == "not_dir":
        raise FolderConflictError("目标不是普通目录，无法操作。")
    if err in ("permission", "read_only"):
        raise PermissionError("当前宿主机目录无写入权限或为只读挂载。")
    if not res.get("ok"):
        raise OSError("目录操作失败，请检查宿主机权限。")
    names = res.get("names") or []
    return dict(
        folders=sorted([n for n in names[:2000] if allowed_path(path + "/" + n)], key=str.casefold),
        truncated=len(names) > 2000,
    )


def mkdir(engine, root, path, name):
    clean = str(name or "").strip()
    if not valid_name(clean) or not allowed_path(path + "/" + clean):
        raise ValueError("目录名不合法（不能包含斜杠、$ 或以点开头）。")
    res = _run_mutate(engine, root, path, "mkdir", [clean])
    return dict(ok=True, created=clean, path=path + "/" + clean, **res)


def rename(engine, root, path, old_name, new_name):
    old_clean = str(old_name or "").strip()
    new_clean = str(new_name or "").strip()
    if not valid_name(old_clean) or not valid_name(new_clean):
        raise ValueError("目录名不合法（不能包含斜杠、$ 或以点开头）。")
    if old_clean == new_clean:
        raise ValueError("新目录名与原名称相同。")
    old_full = path + "/" + old_clean
    new_full = path + "/" + new_clean
    if not allowed_path(old_full) or not allowed_path(new_full):
        raise ValueError("目标路径受系统保护，不允许重命名。")
    if _mounted_conflict(engine, old_full):
        raise FolderConflictError("该目录正被现有容器挂载使用，禁止重命名，请先调整容器挂载。")
    res = _run_mutate(engine, root, path, "rename", [old_clean, new_clean])
    return dict(ok=True, old_name=old_clean, new_name=new_clean, path=new_full, **res)


def rmdir(engine, root, path, name):
    clean = str(name or "").strip()
    if not valid_name(clean):
        raise ValueError("目录名不合法。")
    full = path + "/" + clean
    if not allowed_path(full):
        raise ValueError("目标路径受系统保护，不允许删除。")
    if _mounted_conflict(engine, full):
        raise FolderConflictError("该目录正被现有容器挂载使用，禁止删除。")
    res = _run_mutate(engine, root, path, "rmdir", [clean])
    return dict(ok=True, removed=clean, **res)


def browse(engine, root, path):
    from self_update import find_self_container
    entries = root_entries(engine)
    allowed = [item["path"] for item in entries]
    if not root and not path:
        return dict(folders=allowed, items=entries)
    if root not in allowed or not allowed_path(path) or not PurePosixPath(path).is_relative_to(root):
        raise ValueError
    parts = PurePosixPath(path).relative_to(root).parts
    panel = find_self_container(engine)
    output = _run_helper(
        engine, panel.attrs["Image"],
        ["-I", "-c", PROBE, json.dumps(parts)],
        root, read_only=True,
    )
    names = json.loads(output)
    return dict(folders=sorted([name for name in names[:2000] if allowed_path(path + "/" + name)],
                               key=str.casefold), truncated=len(names) > 2000)


# Bounded BFS directory search inside a read-only helper container with strict O_NOFOLLOW isolation.
SEARCH = """
import collections, errno, json, os, sys, time
parts = json.loads(sys.argv[1])
needle = sys.argv[2].strip().casefold()
max_depth = max(1, min(6, int(sys.argv[3])))
max_results = max(1, min(200, int(sys.argv[4])))
flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
fd = os.open('/probe', flags)
for name in parts:
    child = os.open(name, flags, dir_fd=fd)
    os.close(fd)
    fd = child

deadline = time.monotonic() + 4.0
visited = 0
max_visited = 3500
results = []
truncated = False
queue = collections.deque([(fd, '', 0)])
try:
    while queue:
        cur_fd, rel_prefix, depth = queue.popleft()
        try:
            if time.monotonic() > deadline or visited >= max_visited or len(results) >= max_results:
                truncated = True
                continue
            visited += 1
            with os.scandir(cur_fd) as entries:
                for item in entries:
                    if item.name.startswith('.'):
                        continue
                    is_dir = False
                    try:
                        is_dir = item.is_dir(follow_symlinks=False)
                    except PermissionError as exc:
                        is_dir = exc.errno in (errno.EACCES, errno.EPERM)
                    except OSError:
                        is_dir = False
                    if not is_dir:
                        continue
                    rel = f'{rel_prefix}/{item.name}' if rel_prefix else item.name
                    if needle in item.name.casefold() or needle in rel.casefold():
                        results.append(rel)
                        if len(results) >= max_results:
                            truncated = True
                            break
                    if depth + 1 < max_depth and visited + len(queue) < max_visited and time.monotonic() <= deadline:
                        try:
                            sub_fd = os.open(item.name, flags, dir_fd=cur_fd)
                            queue.append((sub_fd, rel, depth + 1))
                        except OSError:
                            pass
        except OSError:
            pass
        finally:
            try:
                os.close(cur_fd)
            except OSError:
                pass
finally:
    while queue:
        rem_fd, _, _ = queue.popleft()
        try:
            os.close(rem_fd)
        except OSError:
            pass
print(json.dumps({'results': results, 'truncated': truncated}))
"""


def _valid_query(query):
    q = str(query or "").strip()
    return (1 <= len(q) <= 120 and q.isprintable()
            and ".." not in q and "$" not in q and "\\" not in q)


def search(engine, root, path, query, max_depth=4, max_results=80):
    """Search subdirectories safely under a chosen folder or across top-level storage pools."""
    from self_update import find_self_container
    q = str(query or "").strip()
    if not _valid_query(q):
        raise ValueError("请输入有效的目录查找关键词（1–120 个字符，不能包含 .. 或 $）。")
    entries = root_entries(engine)
    allowed = [item["path"] for item in entries]
    panel = find_self_container(engine)
    image = panel.attrs["Image"]

    if root or path:
        if root not in allowed or not allowed_path(path) or not PurePosixPath(path).is_relative_to(root):
            raise ValueError("请选择列表中的有效目录后再查找。")
        targets = [(root, path)]
    else:
        # Prefer storage/pool entries first; skip sub-roots already nested inside another searched root
        storage_first = [it["path"] for it in entries if it.get("group") == "storage"]
        pool_list = storage_first or allowed
        deduped = []
        for cand in sorted(pool_list, key=len):
            if any(PurePosixPath(cand).is_relative_to(parent) for parent in deduped):
                continue
            deduped.append(cand)
        targets = [(r, r) for r in deduped[:8]]

    out = []
    seen = set()
    truncated = False
    for r, base_path in targets:
        if len(out) >= max_results:
            truncated = True
            break
        parts = PurePosixPath(base_path).relative_to(r).parts
        remaining = max(1, max_results - len(out))
        try:
            raw = _run_helper(
                engine, image,
                ["-I", "-c", SEARCH, json.dumps(parts), q, str(int(max_depth)), str(int(remaining))],
                r, read_only=True,
            )
            payload = json.loads(raw)
        except Exception:
            continue
        if payload.get("truncated"):
            truncated = True
        for rel in payload.get("results") or []:
            rel_clean = str(rel or "").strip("/")
            if not rel_clean:
                continue
            full = base_path.rstrip("/") + "/" + rel_clean
            if full in seen or not allowed_path(full):
                continue
            seen.add(full)
            out.append({
                "path": full,
                "root": r,
                "name": PurePosixPath(full).name,
                "rel": rel_clean,
            })
            if len(out) >= max_results:
                truncated = True
                break
    out.sort(key=lambda item: (0 if item["name"].casefold() == q.casefold() else 1, len(item["path"]), item["path"].casefold()))
    return dict(ok=True, query=q, results=out, truncated=truncated)
