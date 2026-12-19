"""Back up application mounts and explicitly selected MySQL databases."""
from contextlib import contextmanager
import gzip
import tarfile
import tempfile
import zlib
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import uuid

from project_updates import service_containers

MYSQL = r'''
set -eu
password=${MYSQL_ROOT_PASSWORD:-${MARIADB_ROOT_PASSWORD:-}}
file=${MYSQL_ROOT_PASSWORD_FILE:-${MARIADB_ROOT_PASSWORD_FILE:-}}
if [ -n "$file" ]; then password=$(cat "$file"); fi
export MYSQL_PWD="$password"
if [ "$1" = dump ]; then
    client=$(command -v mysqldump || command -v mariadb-dump)
    exec "$client" -uroot --single-transaction --quick --routines --events --triggers --add-drop-database --databases "$2"
else
    client=$(command -v mysql || command -v mariadb)
    exec "$client" -uroot
fi
'''
ARCHIVE = r'''
set -eu
if [ "$1" = dump ]; then
    if [ -n "${2:-}" ] && [ "${2:-0}" -gt 0 ]; then
        if [ ! -d /payload ]; then
            exit 42
        fi
        python -c '
import os, sys, time
limit = int(sys.argv[1])
deadline = time.monotonic() + 5.0
total = 0
files = 0
stack = ["/payload"]
while stack:
    if time.monotonic() > deadline:
        sys.exit(42)
    cur = stack.pop()
    try:
        with os.scandir(cur) as it:
            for entry in it:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    files += 1
                    try:
                        total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
                    if total > limit or files > 5000:
                        sys.exit(42)
    except OSError:
        pass
' "$2"
    fi
    exec tar -czf - -C /payload .
fi
tmp=$(mktemp -d /payload/.docker-manger-restore.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
python -c '
import sys, tarfile
def safe_member(member, target):
    checked = tarfile.data_filter(member, target)
    return checked.replace(uid=member.uid, gid=member.gid)
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as archive:
    archive.extractall(sys.argv[1], filter=safe_member, numeric_owner=True)
' "$tmp"
for item in /payload/* /payload/.[!.]* /payload/..?*; do
    [ "$item" = "$tmp" ] && continue
    if [ -e "$item" ] || [ -L "$item" ]; then rm -rf -- "$item"; fi
done
for item in "$tmp"/* "$tmp"/.[!.]* "$tmp"/..?*; do
    if [ -e "$item" ] || [ -L "$item" ]; then mv -- "$item" /payload/; fi
done
'''


def verify_database(name):
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name) or name.lower() in {
        "mysql", "sys", "performance_schema", "information_schema"
    }:
        raise ValueError("请输入普通 MySQL 数据库名")


def target_key(mount):
    return (mount["Type"], mount["Name"] if mount["Type"] == "volume" else mount["Source"])


def backup_targets(engine, project, spec, db_container, database):
    containers = service_containers(engine, project, spec)
    database_container = None
    if db_container or database:
        verify_database(database)
        if not db_container:
            raise ValueError("请选择 MySQL 容器")
        database_container = engine.containers.get(db_container)
        if database_container.status != "running":
            raise ValueError("MySQL 容器需要运行")
    excluded = set()
    if database_container:
        excluded = {target_key(m) for m in database_container.attrs.get("Mounts", [])
                    if m.get("Type") in {"volume", "bind"}}
    targets = {}
    for container in containers.values():
        for mount in container.attrs.get("Mounts", []):
            if mount.get("Type") not in {"bind", "volume"} or not mount.get("RW"):
                continue
            key = target_key(mount)
            if key not in excluded:
                if "," in key[1] or key[1] == "/":
                    raise ValueError("无法安全归档此挂载来源")
                targets[key] = {"type": key[0], "source": key[1]}
    return containers, database_container, [targets[k] for k in sorted(targets)]


@contextmanager
def quiesce(containers, database):
    stopped = []
    try:
        for container in containers.values():
            if container.status == "running" and (database is None or container.id != database.id):
                container.stop(timeout=15)
                stopped.append(container)
        yield
    finally:
        failures = []
        for container in reversed(stopped):
            try:
                container.start()
            except Exception:
                failures.append(container.name)
        if failures:
            raise RuntimeError("部分服务无法重新启动")


def _helper_image(engine):
    env_img = (os.getenv("BACKUP_HELPER_IMAGE") or "").strip()
    if env_img:
        return env_img
    host = socket.gethostname().strip()
    if host:
        try:
            c = engine.containers.get(host)
            img_id = getattr(getattr(c, "image", None), "id", None) or (getattr(c, "attrs", None) or {}).get("Image")
            if img_id:
                return img_id
        except Exception:
            pass
    try:
        import self_update
        me = self_update.find_self_container(engine)
        if me is not None:
            img_id = getattr(getattr(me, "image", None), "id", None) or (getattr(me, "attrs", None) or {}).get("Image")
            if img_id:
                return img_id
    except Exception:
        pass
    try:
        for img in engine.images.list():
            tags = [str(t).lower() for t in (getattr(img, "tags", None) or [])]
            if any(("lydeck" in t or "docker-manger" in t or "docker-manager" in t) for t in tags):
                if getattr(img, "id", None):
                    return img.id
    except Exception:
        pass
    raise RuntimeError("无法识别面板容器镜像以执行更新前备份，请检查容器运行状态或设置 BACKUP_HELPER_IMAGE")


class _LargeMountSkipped(Exception):
    pass


def _pre_update_max_bytes():
    raw = (os.getenv("PRE_UPDATE_BACKUP_MAX_MB") or "256").strip()
    try:
        mb = int(raw)
    except ValueError:
        mb = 256
    return max(0, mb) * 1024 * 1024


def helper_args(engine, target, mode, max_bytes=0):
    image = _helper_image(engine)
    read_only = ",readonly" if mode == "dump" else ""
    mount = f"type={target['type']},source={target['source']},target=/payload{read_only}"
    cmd = ["run", "--rm", "-i", "--network", "none", "--mount", mount, "--entrypoint", "sh",
           image, "-c", ARCHIVE, "backup", mode]
    if mode == "dump" and max_bytes and int(max_bytes) > 0:
        cmd.append(str(int(max_bytes)))
    return cmd


def mysql_args(container, mode, name):
    return ["exec", "-i", container.id, "sh", "-c", MYSQL, "backup", mode, name]


def transfer(args, path, write):
    with path.open("wb" if write else "rb") as archive:
        result = subprocess.run(["docker", *args], stdin=subprocess.DEVNULL if write else archive,
                                stdout=archive if write else subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=240)
    if write and result.returncode == 42:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise _LargeMountSkipped()
    if result.returncode or (write and path.stat().st_size == 0):
        raise RuntimeError("数据库导出或卷归档操作失败")
    if write:
        path.chmod(0o600)


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_snapshot(engine, root, targets, db, name, allow_empty=False):
    import shutil
    key = uuid.uuid4().hex
    draft = root / (key + ".partial")
    draft.mkdir(mode=0o700, parents=True)
    max_bytes = _pre_update_max_bytes() if allow_empty else 0
    try:
        records = []
        skipped = []
        for i, target in enumerate(targets):
            filename = f"mount-{i}.tar.gz"
            args = helper_args(engine, target, "dump", max_bytes=max_bytes) if max_bytes else helper_args(engine, target, "dump")
            try:
                transfer(args, draft / filename, True)
            except _LargeMountSkipped:
                if not allow_empty:
                    raise RuntimeError("卷归档超过大小限制")
                skipped.append({**target, "reason": "exceeds_pre_update_limit"})
                continue
            records.append({**target, "file": filename, "sha256": checksum(draft / filename)})
        database = None
        if db:
            filename = "database.sql"
            transfer(mysql_args(db, "dump", name), draft / filename, True)
            database = {"name": name, "container": db.name, "file": filename,
                        "sha256": checksum(draft / filename)}
        if not records and not database and not allow_empty:
            raise ValueError("没有可备份的挂载或数据库")
        manifest = {"project": root.name, "mounts": records, "database": database}
        if skipped:
            manifest["skipped_mounts"] = skipped
        (draft / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        draft.rename(root / key)
        return key
    except Exception:
        shutil.rmtree(draft)
        raise


def check_volume_archive(path):
    # Stream through the gzip trailer as well as the tar member headers.
    try:
        with tempfile.TemporaryDirectory() as empty, gzip.open(path, "rb") as stream:
            with tarfile.open(fileobj=stream, mode="r|") as archive:
                found = False
                for member in archive:
                    found = True
                    if member.name.startswith("/") or ".." in member.name.split("/"):
                        raise ValueError("卷归档包含不安全的路径")
                    tarfile.data_filter(member, empty)
                if not found:
                    raise ValueError("卷归档没有文件或根目录记录")
            while stream.read(1024 * 1024):
                pass
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise ValueError("卷归档损坏或包含不支持的文件，请更换恢复点") from exc


def validated_snapshot(root, key, targets, db, name):
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("快照编号无效")
    folder = root / key
    manifest = folder / "manifest.json"
    if folder.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("恢复点清单缺失或路径异常")
    try:
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        mounts, database = meta["mounts"], meta["database"]
        if not isinstance(mounts,list) or (database is not None and not isinstance(database,dict)):
            raise TypeError()
        if meta.get("project", root.name) != root.name:
            raise ValueError("恢复点不属于当前项目")
        if not mounts and database is None:
            raise ValueError("仅配置检查点，无法恢复数据")
        if [(m["type"],m["source"]) for m in mounts] != [(m["type"],m["source"]) for m in targets]:
            raise ValueError("备份与当前挂载不匹配，请核对卷和目录")
        if (database is None) != (db is None) or (database is not None and
                (database["name"] != name or database["container"] != db.name)):
            raise ValueError("备份与当前数据库配置不匹配，请核对容器和库名")
        files = mounts + ([database] if database is not None else [])
        for index,item in enumerate(files):
            filename = "database.sql" if index == len(mounts) else f"mount-{index}.tar.gz"
            path = folder / filename
            if item["file"] != filename or path.is_symlink() or not path.is_file() or not path.stat().st_size:
                raise ValueError("备份文件缺失、为空或与清单位置不符")
            if checksum(path) != item["sha256"]:
                raise ValueError("备份校验失败，请更换恢复点")
            if index < len(mounts):
                check_volume_archive(path)
    except (KeyError, TypeError, UnicodeError, json.JSONDecodeError, OSError) as exc:
        raise ValueError("恢复点清单无效或文件不可读") from exc
    return folder, meta


def apply_snapshot(engine, folder, meta, db):
    for target in meta["mounts"]:
        transfer(helper_args(engine, target, "restore"), folder / target["file"], False)
    database = meta["database"]
    if database:
        transfer(mysql_args(db, "restore", database["name"]), folder / database["file"], False)


def bundle_signature(secret, project, manifest_digest):
    import hmac
    return hmac.digest(secret, f"v1\n{project}\n{manifest_digest}".encode(), "sha256").hex()


def export_bundle(root, key, project, secret, output):
    import tarfile

    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("快照编号无效")
    folder = root / key
    manifest = folder / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    digest = checksum(manifest)
    payload = json.dumps({"project": project, "signature": bundle_signature(secret, project, digest)}).encode()
    from io import BytesIO
    with tarfile.open(fileobj=output, mode="w|") as bundle:
        header = tarfile.TarInfo("bundle.json")
        header.size = len(payload)
        header.mode = 0o600
        bundle.addfile(header, BytesIO(payload))
        bundle.add(manifest, arcname="manifest.json", recursive=False)
        for item in meta["mounts"] + ([meta["database"]] if meta["database"] else []):
            name = item["file"]
            if not re.fullmatch(r"(mount-[0-9]+\.tar\.gz|database\.sql)", name):
                raise ValueError("归档文件名无效")
            bundle.add(folder / name, arcname=name, recursive=False)


def stage_bundle(root, project, secret, stream, max_bytes):
    import hmac
    import shutil
    import tarfile

    key = uuid.uuid4().hex
    draft = root / (key + ".partial")
    draft.mkdir(mode=0o700)
    names = set()
    total = 0
    moved = False
    try:
        with tarfile.open(fileobj=stream, mode="r|") as bundle:
            for entry in bundle:
                name = entry.name
                total += entry.size
                if (not entry.isfile() or name in names or len(names) >= 1024 or
                    not re.fullmatch(r"(bundle\.json|manifest\.json|mount-[0-9]+\.tar\.gz|database\.sql)", name)):
                    raise ValueError("备份包包含不受支持的文件")
                if total > max_bytes or (name.endswith(".json") and entry.size > 1048576):
                    raise ValueError("备份包超过大小限制")
                names.add(name)
                with bundle.extractfile(entry) as source, (draft / name).open("xb") as dest:
                    shutil.copyfileobj(source, dest, length=1048576)
                (draft / name).chmod(0o600)
        if not {"bundle.json", "manifest.json"} <= names:
            raise ValueError("备份包缺少校验清单")
        header = json.loads((draft / "bundle.json").read_text(encoding="utf-8"))
        digest = checksum(draft / "manifest.json")
        if header.get("project") != project or not hmac.compare_digest(
            str(header.get("signature", "")), bundle_signature(secret, project, digest)
        ):
            raise ValueError("备份包签名无效或不属于此项目")
        meta = json.loads((draft / "manifest.json").read_text(encoding="utf-8"))
        files = meta["mounts"] + ([meta["database"]] if meta["database"] else [])
        if names != {"bundle.json", "manifest.json"} | {entry["file"] for entry in files}:
            raise ValueError("备份包文件与清单不符")
        if any(checksum(draft / entry["file"]) != entry["sha256"] for entry in files):
            raise ValueError("备份包文件校验失败")
        (draft / "bundle.json").unlink()
        draft.rename(root / key)
        moved = True
        return key
    finally:
        if not moved:
            shutil.rmtree(draft)
