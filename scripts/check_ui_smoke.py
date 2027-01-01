"""Live HTTP/HTML/API/static-asset smoke gate for a running LyDeck panel container.

Usage:
  python scripts/check_ui_smoke.py --base http://127.0.0.1:18090 --password runner-only
"""
import argparse
import base64
import json
import sys
from urllib.request import Request, urlopen


def _auth_header(username, password):
    raw = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _fetch(url, auth="", timeout=10):
    headers = {"Accept": "*/*"}
    if auth:
        headers["Authorization"] = auth
    req = Request(url, headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def main():
    parser = argparse.ArgumentParser(description="LyDeck live UI & static asset smoke test")
    parser.add_argument("--base", default="http://127.0.0.1:18090")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", required=True)
    args = parser.parse_args()

    base = args.base.rstrip("/")
    auth = _auth_header(args.username, args.password)

    # 1. Core authenticated HTML pages (must return 200 and expected landmarks)
    html_checks = [
        ("/", ["LyDeck", "panel.js"]),
        ("/nodes", ["多主机节点", "/static/nodes.js", 'id="nd-update-modal"']),
        ("/update-center", ["镜像更新中心", "updates.js"]),
        ("/health", ["系统体检", "定时系统体检", "system_health.js"]),
        ("/runtime-logs", ["运行日志"]),
        ("/notifications", ["通知"]),
        ("/docker/containers", ["容器"]),
        ("/docker/cleanup", ["空间清理"]),
    ]
    for path, markers in html_checks:
        code, ctype, raw = _fetch(base + path, auth=auth)
        body = raw.decode("utf-8", errors="replace")
        assert code == 200, f"GET {path} returned HTTP {code}"
        assert "text/html" in ctype.lower(), f"GET {path} unexpected content-type {ctype}"
        for marker in markers:
            assert marker in body, f"GET {path} missing expected marker: {marker!r}"
        print(f"OK HTML  {path} ({len(raw)} bytes)")

    # 2. Core read-only JSON APIs
    json_checks = [
        ("/health/business", lambda d: all(k in d for k in ("rows","policy","update","helpers","totals","audit"))),
        ("/health/report", lambda d: isinstance(d, dict) and "stamp" in d and "storage" in d),
        ("/health/schedule", lambda d: isinstance(d, dict) and d.get("ok") is True and "config" in d and "history" in d),
        ("/nodes/api/fleet", lambda d: isinstance(d, dict) and isinstance(d.get("nodes"), list)),
    ]
    for path, predicate in json_checks:
        code, _ctype, raw = _fetch(base + path, auth=auth)
        assert code == 200, f"GET {path} returned HTTP {code}"
        data = json.loads(raw.decode("utf-8"))
        assert predicate(data), f"GET {path} failed payload validation: {list(data.keys()) if isinstance(data, dict) else type(data)}"
        print(f"OK JSON  {path}")

    # 3. Critical static JS/CSS bundles
    static_checks = [
        ("/static/nodes.js", "scanRemoteNode"),
        ("/static/project.js", "replacePortOnLine"),
        ("/static/system_health.js", "/health/schedule"),
        ("/static/updates.js", "syncActiveJobs"),
        ("/static/host-folders.js", "dmOpenHostFolderPicker"),
        ("/static/sidebar.css", "compose-diag-box"),
        ("/static/system_health.css", "hc-schedule-card"),
    ]
    for path, token in static_checks:
        code, _ctype, raw = _fetch(base + path)
        body = raw.decode("utf-8", errors="replace")
        assert code == 200 and len(raw) > 200, f"GET {path} returned HTTP {code} ({len(raw)} bytes)"
        assert token in body, f"GET {path} missing expected token: {token!r}"
        print(f"OK ASSET {path} ({len(raw)} bytes)")

    code, _ctype, raw = _fetch(base + "/nodes/agent/script", auth=auth)
    body = raw.decode("utf-8", errors="replace")
    assert code == 200 and "bound_panel_update" in body and "smart_pull" in body, "Agent script endpoint invalid"
    print(f"OK AGENT /nodes/agent/script ({len(raw)} bytes)")

    print("ALL UI SMOKE CHECKS PASSED")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"UI SMOKE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
