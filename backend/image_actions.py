"""Non-destructive local tags and streaming Docker save downloads."""
from contextlib import closing
from itertools import chain
import re

import docker
from flask import Response, flash, jsonify, redirect, request


def selected_id():
    value = request.form.get("image", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError
    return value


def register(app, pull, validate):
    @app.post("/docker/images/tag")
    def add_tag():
        repo = request.form.get("repo", "").strip()
        tag = request.form.get("tag", "").strip()
        try:
            ident = selected_id()
            ref = validate(repo, tag)
        except ValueError:
            return jsonify(message="请检查镜像 ID、仓库路径和标签格式。"), 400
        # Serialize check + write with other tag requests and panel pull starts.
        if not pull.lock.acquire(blocking=False):
            return jsonify(message="镜像操作进行中，请稍后重试。"), 409
        try:
            if pull.job["state"] == "running":
                return jsonify(message="请等待镜像拉取完成。"), 409
            with closing(docker.from_env(timeout=12)) as client:
                api = client.api
                if api.inspect_image(ident)["Id"] != ident:
                    return jsonify(message="镜像已变化，请刷新。"), 409
                try:
                    existing = api.inspect_image(ref)
                except docker.errors.NotFound:
                    existing = None
                if existing is not None:
                    if existing["Id"] == ident:
                        return jsonify(message="此标签已指向当前镜像。", ref=ref)
                    return jsonify(message="此标签已被其他镜像占用，请更换标签。"), 409
                if not api.tag(ident, repo, tag=tag, force=False) or api.inspect_image(ref)["Id"] != ident:
                    return jsonify(message="无法确认标签写入结果，请刷新后核对。"), 409
                return jsonify(message="已添加本地标签，原标签已保留。", ref=ref)
        except docker.errors.NotFound:
            return jsonify(message="找不到镜像，请刷新列表。"), 404
        except (docker.errors.DockerException, OSError, KeyError):
            return jsonify(message="无法确认标签操作结果，请检查 Docker 后刷新。"), 502
        finally:
            pull.lock.release()

    @app.post("/docker/images/export")
    def export_image():
        client = stream = None
        try:
            ident = selected_id()
            ref = request.form.get("ref") or ident
            client = docker.from_env(timeout=120)
            meta = client.api.inspect_image(ident)
            if (meta["Id"] != ident or
                    (ref != ident and ref not in (meta.get("RepoTags") or [])) or
                    client.api.inspect_image(ref)["Id"] != ident):
                raise ValueError
            stream = client.api.get_image(ref, chunk_size=256*1024)
            first = next(stream)
            if not first:
                raise ValueError
        except (ValueError, KeyError, StopIteration, docker.errors.DockerException, OSError):
            if stream is not None:
                stream.close()
            if client is not None:
                client.close()
            flash("无法导出，请检查镜像和标签是否仍然存在以及 Docker 服务状态。", "error")
            return redirect("/docker/images", code=303)
        filename = re.sub(r"[^A-Za-z0-9_.-]", "_", ref)[:96] if ref != ident else "image"
        response = Response(chain([first], stream), mimetype="application/x-tar", headers={
            "Content-Disposition": f'attachment; filename="{filename}-{ident[7:19]}.tar"',
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })
        response.call_on_close(stream.close)
        response.call_on_close(client.close)
        return response

