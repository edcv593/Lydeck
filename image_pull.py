"""One pull at a time for the single-worker panel. Docker SDK reads DOCKER_CONFIG."""
import re
import secrets
import time
import threading
import docker
import image_actions
from flask import jsonify, request
from registries import parse_registry_host


def validate(repo, tag):
    parts = repo.split("/")
    if len(parts)>1 and ("." in parts[0] or ":" in parts[0] or parts[0]=="localhost"):
        host = parts.pop(0)
        if parse_registry_host(host) != host or ".." in host:
            raise ValueError
    if len(repo)>255 or not all(re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*", p) for p in parts):
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}",tag):
        raise ValueError
    return repo+":"+tag


def failure(error):
    text = str(error).lower()
    for patterns,message in [
        (("429","toomanyrequests","too many requests","rate limit"),"仓库限流，请稍后重试或在全局设置配置认证。"),
        (("401","403","denied","unauthorized","authentication"),"访问被拒绝，请核对仓库名称、账号和令牌权限。"),
        (("404","manifest unknown","not found"),"找不到镜像，请检查仓库路径和标签。"),
        (("no matching manifest","no match for platform"),"该镜像没有匹配当前主机架构的版本。"),
        (("timeout","timed out","connection","lookup","tls","no such host"),"网络连接失败，请检查 Docker 的 DNS、代理和证书。")]:
        if any(p in text for p in patterns):
            return message,60 if "429" in patterns else 0
    return "拉取未完成，请检查 Docker 服务和仓库状态。",0


class Pull:
    def __init__(self):
        self.lock = threading.Lock()
        self.job = {"id": "", "state": "idle"}
        self.cooldowns = {}

    def snapshot(self):
        with self.lock:
            snap = dict(self.job,retry=max(0,int(self.job.get("until",0)-time.monotonic()+0.99)))
            layers = snap.get("layers") or {}
            if layers:
                done_layers = sum(1 for v in layers.values() if v.get("label") in ("完成","已存在","下载完成"))
                snap["layers_done"] = done_layers
                snap["layers_total"] = len(layers)
                snap["percent"] = min(100, round(done_layers * 100 / len(layers)))
            else:
                snap["layers_done"] = 0
                snap["layers_total"] = 0
                snap["percent"] = 100 if snap.get("state") == "done" else 0
            return snap

    def start(self,repo,tag):
        ref = validate(repo,tag)
        with self.lock:
            if self.job["state"]=="running":
                return False
            self.cooldowns = {k:v for k,v in self.cooldowns.items() if v>time.monotonic()}
            if ref in self.cooldowns:
                self.job = dict(id=secrets.token_hex(8),state="error",ref=ref,message="仓库限流，请稍后重试。",
                                until=self.cooldowns[ref],finished=time.time())
                return False
            self.job = dict(id=secrets.token_hex(8),state="running",ref=ref,message="正在连接仓库…",
                            layers={},started=time.time(),finished=None)
            threading.Thread(target=self.run,args=(repo,tag),daemon=True).start()
            return True

    def run(self,repo,tag):
        ref = repo+":"+tag
        layers = {}
        try:
            with_client = docker.from_env(timeout=30)
            try:
                complete = False
                for event in with_client.api.pull(repo,tag=tag,stream=True,decode=True):
                    if event.get("error") or event.get("errorDetail"):
                        raise RuntimeError(event.get("error") or event["errorDetail"])
                    status = event.get("status","")
                    if status.startswith(("Status: Downloaded newer image","Status: Image is up to date","Digest: sha256:")):
                        complete = True
                    key = event.get("id","")
                    if re.fullmatch("[a-f0-9]{6,64}",key):
                        progress = event.get("progressDetail") or {}
                        label = {"Downloading":"下载中","Extracting":"解压中","Pull complete":"完成",
                                 "Already exists":"已存在","Waiting":"等待中","Verifying Checksum":"校验中",
                                 "Download complete":"下载完成"}.get(status,"准备中")
                        layers[key] = dict(label=label,current=progress.get("current",0),total=progress.get("total",0))
                        with self.lock:
                            self.job.update(message="正在拉取镜像",layers=layers.copy())
                if not complete:
                    raise RuntimeError("incomplete stream")
                ident = with_client.api.inspect_image(ref)["Id"]
            finally:
                with_client.close()
            with self.lock:
                self.job.update(state="done",finished=time.time(),
                                message="已拉取并核对本地镜像 · "+ident.removeprefix("sha256:")[:12])
        except Exception as exc:
            message,delay = failure(exc)
            with self.lock:
                until = time.monotonic()+delay
                if delay:
                    self.cooldowns[ref] = until
                self.job.update(state="error",finished=time.time(),message=message,until=until)


def register(app):
    pull = Pull()
    image_actions.register(app, pull, validate)

    @app.route("/docker/images/pull",methods=["GET","POST"])
    def image_pull():
        code = 200
        if request.method=="POST":
            try:
                code = 202 if pull.start(request.form.get("repo","").strip(),request.form.get("tag","").strip()) else 409
            except ValueError:
                return jsonify(state="error",message="仓库路径和标签请分开填写，不要包含协议、空格或摘要。"),400
        return jsonify(pull.snapshot()),code,{"Cache-Control":"no-store"}

    @app.post("/docker/images/import")
    def import_image():
        import hashlib
        import json
        import tarfile
        import tempfile
        from contextlib import closing
        from pathlib import PurePosixPath

        upload = request.files.get("archive")
        if not upload:
            return jsonify(message="请选择 docker save 生成的 TAR"), 400
        try:
            with tarfile.open(fileobj=upload.stream, mode="r:") as src, tempfile.TemporaryFile() as clean:
                # Only forward manifest-selected files, never secondary OCI tags.
                index = {}
                for member in src:
                    path = PurePosixPath(member.name)
                    if (path.is_absolute() or ".." in path.parts or member.name in index or
                            not (member.isfile() or member.isdir()) or len(index)>10000):
                        raise ValueError
                    index[member.name] = member
                manifest = index["manifest.json"]
                if manifest.size > 65536:
                    raise ValueError
                item, = json.load(src.extractfile(manifest))
                ref, = item["RepoTags"]
                repo, tag = ref.rsplit(":",1)
                validate(repo, tag)
                config = index[item["Config"]]
                expected = "sha256:" + hashlib.file_digest(src.extractfile(config),"sha256").hexdigest()
                extra = []
                if "index.json" in index:
                    if index["index.json"].size > 65536:
                        raise ValueError
                    descriptor, = json.load(src.extractfile(index["index.json"]))["manifests"]
                    annotations = descriptor.get("annotations", {})
                    if (annotations.get("io.containerd.image.name") not in (ref,"docker.io/"+ref,"docker.io/library/"+ref)
                            or annotations.get("org.opencontainers.image.ref.name", tag) != tag):
                        raise ValueError
                    expected = descriptor["digest"]
                    if not re.fullmatch(r"sha256:[0-9a-f]{64}",expected):
                        raise ValueError
                    extra = ["index.json","oci-layout",*(k for k in index if re.fullmatch("blobs/sha256/[0-9a-f]{64}",k))]
                with tarfile.open(fileobj=clean, mode="w") as dst:
                    for key in dict.fromkeys(["manifest.json",config.name,*item["Layers"],*extra]):
                        member = index[key]
                        if not member.isfile() or member.issparse():
                            raise ValueError
                        info = tarfile.TarInfo(key)
                        info.size = member.size
                        dst.addfile(info, src.extractfile(member))
                clean.seek(0)
                with pull.lock, closing(docker.from_env(timeout=180)) as client:
                    if pull.job["state"] == "running":
                        return jsonify(message="请等待拉取结束"), 409
                    try:
                        client.images.get(ref)
                    except docker.errors.ImageNotFound:
                        pass
                    else:
                        return jsonify(message="标签已存在，禁止覆盖"), 409
                    for event in client.api.load_image(clean):
                        if event.get("error"):
                            raise ValueError
                    if client.images.get(ref).id not in (expected, "sha256:" + hashlib.file_digest(src.extractfile(config),"sha256").hexdigest()):
                        raise ValueError
            return jsonify(message="导入并核对成功 · "+ref+" · "+expected[7:19])
        except (ValueError, KeyError, AttributeError, TypeError, OSError, tarfile.TarError, docker.errors.DockerException):
            return jsonify(message="导入失败，请核对单镜像、单标签 TAR 格式与镜像身份"), 400

    return pull
