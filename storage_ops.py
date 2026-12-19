"""Local-volume snapshots. Never unpack user archives on the panel host."""
import hashlib
from pathlib import Path
import re
import socket
import tarfile
import uuid
from contextlib import closing, contextmanager
from pathlib import PurePosixPath

import docker
from flask import jsonify, request

LIMIT = 512 * 1024**2
NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,127}"


def validate_snapshot(path):
    with tarfile.open(path, "r:") as archive:
        for i, member in enumerate(archive):
            p = PurePosixPath(member.name)
            if (i >= 50000 or p.is_absolute() or ".." in p.parts or
                    not (member.isdir() or member.isfile()) or member.size > LIMIT):
                raise ValueError("仅支持普通文件和目录，最多 5 万项")


@contextmanager
def helper(client, name, writable=False):
    mounts = Path("/proc/self/mountinfo").read_text()
    match = re.search(r"/containers/([a-f0-9]{64})/hostname /etc/hostname ", mounts)
    identity = match[1] if match else socket.gethostname()
    panel = None
    if re.fullmatch("[a-f0-9]{12,64}", identity):
        try:
            panel = client.containers.get(identity)
        except Exception:
            panel = None
    if panel is None:
        try:
            import self_update
            panel = self_update.find_self_container(client)
        except Exception:
            panel = None
    if panel is None:
        raise ValueError("无法确认面板身份")
    if any(m.get("Name") == name for m in panel.attrs["Mounts"]):
        raise ValueError("禁止操作面板自身数据卷")
    worker = client.containers.create(
        panel.attrs["Image"], entrypoint=["sleep", "600"], command=[],
        network_mode="none", read_only=True, cap_drop=["ALL"], mem_limit="128m",
        volumes={name: {"bind": "/store", "mode": "rw" if writable else "ro"}})
    try:
        worker.start()
        yield worker
    finally:
        worker.remove(force=True, v=True)


def manage(client, root, name, action, form):
    if not re.fullmatch(NAME, name):
        raise ValueError("卷名不合法")
    volume = client.volumes.get(name)
    if volume.attrs["Driver"] != "local" or volume.attrs.get("Options"):
        raise ValueError("仅支持无驱动参数的本地卷")
    root = root / name
    path = root / "snapshot.tar"
    if action == "delete":
        if form.get("confirm") != name or client.api.containers(all=True, filters={"volume": name}):
            raise ValueError("卷名未确认或仍有容器引用")
        volume.remove(force=False)
        return "已删除未引用卷"
    if action == "restore":
        target = form.get("target", "")
        if not re.fullmatch(NAME, target) or any(v.name == target for v in client.volumes.list()):
            raise ValueError("需要全新且合法的目标卷名")
        if not path.exists():
            raise ValueError("暂无快照")
        with path.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        if checksum != (root/"sha256").read_text():
            raise ValueError("没有快照或校验不通过")
        validate_snapshot(path)
        marker = uuid.uuid4().hex
        dest = client.volumes.create(target, labels={"restore-id":marker})
        if (dest.attrs.get("Labels") or {}).get("restore-id") != marker:
            raise ValueError("目标卷已存在")
        with helper(client, target, True) as worker, path.open("rb") as stream:
            if worker.exec_run(["ls","-A","/store"]).output or not worker.put_archive("/store", stream):
                raise ValueError("恢复未完成，请检查新卷")
        return "已恢复至独立卷 " + target
    if action == "browse":
        with helper(client, name) as worker:
            result = worker.exec_run(["python","-c",
                "import os,itertools;print(*itertools.islice((os.path.join(d,f) for d,ds,fs in os.walk('/store') for f in ds+fs),501),sep=chr(10))"])
            if result.exit_code: raise ValueError("无法浏览目录")
            return ("已有快照" if path.exists() else "暂无快照")+" · 前 501 项\\n"+result.output.decode(errors="replace")
    if action != "backup":
        raise ValueError("未知操作")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = root / "pending.tar"
    try:
        digest = hashlib.sha256()
        with helper(client, name) as worker, tmp.open("wb") as out:
            chunks, _ = worker.get_archive("/store/.")
            for chunk in chunks:
                if out.tell()+len(chunk) > LIMIT:
                    raise ValueError("快照超过 512 MiB，请使用项目备份")
                digest.update(chunk)
                out.write(chunk)
        validate_snapshot(tmp)
        tmp.replace(path)
        (root/"sha256").write_text(digest.hexdigest())
        return "快照已保存 · SHA256 " + digest.hexdigest()
    finally:
        tmp.unlink(missing_ok=True)


def register(app, data, operations):
    @app.post("/docker/volumes/<name>/manage/<action>")
    def manage_volume(name, action):
        try:
            with operations, closing(docker.from_env(timeout=90)) as client:
                result = manage(client, data/"volume-snapshots", name, action, request.form)
            return jsonify(message=result)
        except ValueError as exc:
            return jsonify(message=str(exc)), 409
        except (docker.errors.DockerException, OSError, tarfile.TarError):
            return jsonify(message="卷操作失败，请检查权限、卷状态和可用空间"), 409
