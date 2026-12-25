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
_HOT_DIR_NAMES = {
    "docker", "containers", "appdata", "media", "movies", "tv", "video",
    "music", "photos", "downloads", "clouddrive", "cloudnas", "strm",
    "share", "public", "nas",
}
_DOCKER_ROOT_NAMES = {"docker", "containers", "appdata"}


def roots(engine):
    # Default entry points, custom disks, ZSpace/NAS pools and existing Docker bind mounts.
    places = ["/opt", "/home", "/srv", "/mnt", "/data", "/media", "/var/www"]
    extra = os.getenv("LYDECK_FOLDER_ROOTS", "").split(":")
    priority_shortcuts = set()
    shortcuts = set()
    for item in engine.api.containers(all=True):
        for mount in item.get("Mounts", []):
            src = mount.get("Source", "")
            if mount.get("Type") != "bind" or not allowed_path(src):
                continue
            p = PurePosixPath(src)
            parts = p.parts
            folders = p.parents
            looks_like_file = p.suffix.lower() in _FILE_EXTS
            dir_path = p.parent if looks_like_file else p
            prop = str(mount.get("Propagation") or "").lower()

            # ZSpace storage pool root: /tmp/zfsv3/<pool>/<uid>/data
            if len(parts) >= 6 and parts[1] == "tmp" and parts[2] == "zfsv3" and parts[5].casefold() == "data":
                pool_data = str(PurePosixPath("/", "tmp", "zfsv3", parts[3], parts[4], parts[5]))
                if allowed_path(pool_data):
                    priority_shortcuts.add(pool_data)

            # Shared/slave FUSE mounts (CloudDrive2, rclone, SMB/WebDAV)
            if prop in ("shared", "rshared", "slave", "rslave") and allowed_path(str(dir_path)):
                priority_shortcuts.add(str(dir_path))

            under_docker_root = False
            for parent in (dir_path, *folders):
                pname = parent.name.casefold()
                if pname in _DOCKER_ROOT_NAMES:
                    under_docker_root = True
                if pname in _HOT_DIR_NAMES and allowed_path(str(parent)):
                    if len(parent.parts) >= 3 or pname in _DOCKER_ROOT_NAMES:
                        priority_shortcuts.add(str(parent))

            # Direct non-Docker mounted folders (e.g. /zspace/Media, /tmp/zfsv3/sata11/.../影视, /mnt/115)
            if not under_docker_root and len(dir_path.parts) >= 3 and allowed_path(str(dir_path)):
                priority_shortcuts.add(str(dir_path))

            top = "/" + src.split("/")[1]
            if top not in ("/tmp", "/var"):
                shortcuts.add(top)
            elif len(folders) >= 3 and str(folders[-3]) not in ("/var/lib", "/var/log"):
                shortcuts.add(str(folders[-3]))
    entries = extra + sorted(priority_shortcuts) + sorted(shortcuts) + places
    return list(dict.fromkeys(p for p in entries if allowed_path(p)))


# Pass only relative components as JSON. Never resolve a user-supplied bind source.
# Supports in-root symlinks and gracefully keeps FUSE/CloudDrive2 mount points visible on EACCES.
PROBE = """
import errno, json, os, sys
parts = json.loads(sys.argv[1])
real_root = os.path.realpath('/probe')
target = os.path.join('/probe', *parts) if parts else '/probe'
real_target = os.path.realpath(target)
if real_target != real_root and not real_target.startswith(real_root + '/'):
    raise PermissionError('outside_root')
names = []
with os.scandir(real_target) as entries:
    for item in entries:
        if item.name.startswith('.'):
            continue
        try:
            if item.is_dir(follow_symlinks=False):
                names.append(item.name)
            elif item.is_symlink():
                cand = os.path.realpath(item.path)
                if (cand == real_root or cand.startswith(real_root + '/')) and os.path.isdir(cand):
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
    allowed = roots(engine)
    if not root and not path:
        return dict(folders=allowed)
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
