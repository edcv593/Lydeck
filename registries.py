"""HTTPS Registry v2 tag discovery using Docker's configured credentials."""

from base64 import b64encode
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, parse_http_list, parse_keqv_list, Request

import docker.auth
import net_accel


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_registry_host(value):
    value = value.strip().lower()
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?|\[[a-f0-9:]+\])(?::[0-9]{1,5})?", value):
        raise ValueError("请输入仓库主机名和可选端口。")
    parsed = urlsplit("https://" + value)
    if parsed.port == 0:
        raise ValueError("仓库端口无效。")
    return value


def read_json(url, authorization=""):
    headers = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    with net_accel.urllib_opener(no_redirect=True).open(Request(url, headers=headers), timeout=8) as response:
        return json.loads(response.read(2 * 1024 * 1024)), response.headers


def registry_tags(host, repository, auth_host=""):
    if net_accel.relay_config(scope="inspect") and host in ("ghcr.io", "quay.io", "lscr.io", "docker.io", "registry-1.docker.io", "registry.k8s.io", "gcr.io"):
        try:
            rel = net_accel.relay_inspect(f"{host}/{repository}:latest", need_tags=True)
            if isinstance(rel, dict) and isinstance(rel.get("tags"), list) and rel["tags"]:
                return [str(t) for t in rel["tags"] if isinstance(t, str)]
        except Exception:
            pass
    credential = docker.auth.load_config().resolve_authconfig(host) or {}
    basic = ""
    if credential.get("username") is not None and credential.get("password") is not None:
        raw = f'{credential["username"]}:{credential["password"]}'.encode()
        basic = "Basic " + b64encode(raw).decode()
    path = "/v2/" + repository + "/tags/list"
    url = "https://" + host + path + "?n=1000"
    authorization = ""
    tags = []
    for page in range(5):
        try:
            payload, headers = read_json(url, authorization)
        except HTTPError as error:
            if error.code != 401 or authorization:
                raise
            scheme, _, challenge = error.headers.get("WWW-Authenticate", "").partition(" ")
            error.close()
            if scheme.lower() == "basic" and basic:
                authorization = basic
            elif scheme.lower() == "bearer":
                parts = parse_keqv_list(parse_http_list(challenge))
                realm = urlsplit(parts.get("realm", ""))
                allowed_hosts = {host, auth_host or host}
                if (realm.scheme != "https" or realm.netloc.lower() not in allowed_hosts
                        or realm.username or realm.fragment):
                    raise ValueError("仓库令牌服务未获授权，请配置对应的认证主机。")
                token_query = {"scope":f"repository:{repository}:pull"}
                if parts.get("service"):
                    token_query["service"] = parts["service"]
                token_url = realm.geturl() + ("&" if realm.query else "?") + urlencode(token_query)
                response, _ = read_json(token_url, basic)
                token = response.get("token") or response.get("access_token")
                if not isinstance(token, str) or not token or any(ch in token for ch in "\r\n"):
                    raise ValueError("认证服务未返回有效令牌。")
                authorization = "Bearer " + token
            else:
                raise ValueError("仓库需要登录，请先保存凭据。")
            payload, headers = read_json(url, authorization)
        tags.extend(payload.get("tags") or [])
        next_page = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', headers.get("Link", ""))
        if not next_page:
            return tags
        url = urljoin(url, next_page[1])
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != host or parsed.path != path or parsed.fragment:
            raise ValueError("仓库返回了无效的标签分页地址。")
    return tags


def registry_host_type(ref):
    """Identify (host, kind) for Docker Hub, GHCR, or private/custom registries."""
    repo = str(ref or "").split("@", 1)[0]
    first = repo.split("/", 1)[0].lower()
    if "/" not in repo or ("." not in first and ":" not in first and first != "localhost"):
        return "docker.io", "dockerhub"
    if first in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        return "docker.io", "dockerhub"
    if first == "ghcr.io":
        return "ghcr.io", "ghcr"
    if first in ("quay.io", "lscr.io"):
        return first, "public"
    return first, "private"
