"""Isolated Chromium regression for remote-update modal races.

Install playwright and Chromium, then run from the repository root:
PYTHONPATH=backend python -m scripts.test_remote_update_browser
No Docker or remote Agent calls are made. All browser requests use fixed fixtures.
"""
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from tests.test_lydeck_upgrades import LyDeckUpgradesTests
import app as dm_app
import multi_host


def main():
    case = LyDeckUpgradesTests()
    case.setUp()
    try:
        case._login(case.client)
        nodes = [multi_host.upsert_node(dm_app.data, n, f"https://{n.lower()}.example.test", token="fixture")[0]
                 for n in ("A", "B")]
        with patch("multi_host.fetch_node_containers", return_value={"containers": []}):
            response = case.client.get("/nodes")
        assert response.status_code == 200, response.status_code
        html = response.get_data(as_text=True)
    finally:
        case.tearDown()

    a, b = (n["id"] for n in nodes)
    pending, posted = {}, []

    def scan(node, tag, fast=True, ambiguous=False, capable=True):
        panel = {
            "found": True, "can_update": capable, "name": f"panel-{node}",
            "current_image": "ghcr.io/edcv593/lydeck:v2.20.0",
            "container_id": ("a" if node == a else "b") * 64,
            "image_id": "sha256:" + ("1" if node == a else "2") * 64,
            "target_tag": tag, "latest_version": tag, "has_update": True, "is_lydeck": True,
        }
        if ambiguous:
            panel = {"found": False, "ambiguous": True, "names": ["old", "candidate"],
                     "reason": "多个面板"}
        return {"ok": True, "node_id": node, "supports_fast_scan": fast, "plan_token": f"plan-{node}",
                "lydeck_panel": panel,
                "updatable": [{"name": "app", "current_image": "app:latest", "has_update": True}] if fast else [],
                "skipped": [] if fast else [{"name": "app", "current_image": "app:latest", "status": "unchecked"}]}

    static_root = Path(__file__).resolve().parents[1] / "static"

    def route(request_route):
        req = request_route.request
        path = urlsplit(req.url).path
        if path == "/nodes":
            return request_route.fulfill(status=200, content_type="text/html", body=html)
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            candidate = (static_root / rel).resolve()
            if candidate.is_file() and static_root.resolve() in candidate.parents:
                ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
                return request_route.fulfill(status=200, content_type=ctype, body=candidate.read_bytes())
        if "/update" in path and req.method == "POST":
            posted.append((path, parse_qs(req.post_data or "")))
            pending.setdefault(path, []).append(request_route)
            return
        return request_route.fulfill(status=200, content_type="application/json", json={"ok": True, "containers": []})

    def url(node, action):
        return f"/nodes/api/{node}/update" + (f"/{action}" if action else "")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.getenv("CHROMIUM", "/usr/bin/chromium"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("**/*", route)
        page.goto("http://lydeck.test/nodes")
        def wait_request(node, action):
            path = url(node, action)
            for _ in range(200):
                if pending.get(path):
                    return pending[path].pop(0)
                page.wait_for_timeout(10)
            raise AssertionError(f"missing request {path}")
        def open_node(node, dedicated=True):
            cls = "update-lydeck-node" if dedicated else "update-node"
            page.locator(f".{cls}[data-id='{node}']").click()
            return wait_request(node, "scan")
        def close():
            page.locator("#nd-upd-close").click()
        def answer(route_obj, data, status=200):
            route_obj.fulfill(status=status, json=data)
            page.wait_for_timeout(100)
        def assert_b(tag="v2.27.7"):
            assert page.locator("#nd-upd-title").inner_text().endswith(" · B")
            assert f"panel-{b}" in page.locator("#nd-lydeck-info").inner_text()
            assert page.locator("#nd-lydeck-tag").input_value() == tag
            assert page.locator("#nd-lydeck-apply-btn").is_enabled()

        # Both entry points, reversed response arrival, target identity in submitted form.
        old = open_node(a, False)
        close()
        answer(open_node(b), scan(b, "v2.27.7"))
        answer(old, scan(a, "v2.25.1"))
        assert_b()
        page.locator("#nd-lydeck-apply-btn").click()
        apply = wait_request(b, "lydeck")
        assert posted[-1][1]["target_tag"] == ["v2.27.7"]
        assert posted[-1][1]["container_id"] == ["b" * 64]
        assert posted[-1][1]["image_id"] == ["sha256:" + "2" * 64]
        # A late apply result must not modify a newer modal or launch a delayed scan.
        close()
        answer(open_node(a), scan(a, "v2.25.1"))
        before = len(posted)
        answer(apply, {"ok": True, "status": "succeeded", "container": f"panel-{b}"})
        page.wait_for_timeout(1350)
        assert len(posted) == before
        assert page.locator("#nd-lydeck-tag").input_value() == "v2.25.1"
        close()
        # Late old errors/finally cannot enable controls during B's in-flight scan.
        old = open_node(a)
        close()
        current = open_node(b, False)
        answer(old, {"message": "OLD ERROR"}, 409)
        assert page.locator("#nd-upd-rescan-btn").is_disabled()
        assert page.locator("#nd-lydeck-apply-btn").is_disabled()
        answer(current, scan(b, "v2.27.7"))
        assert_b()
        close()
        # Legacy Agent preview response cannot populate B's plan or selection.
        answer(open_node(a, False), scan(a, "v2.25.1", fast=False))
        page.locator(".nd-upd-cb").check()
        page.locator("#nd-upd-preview-btn").click()
        old = wait_request(a, "preview")
        close()
        answer(open_node(b), scan(b, "v2.27.7"))
        answer(old, {"ok": True, "node_id": a, "plan_token": "old-plan", "items": [
            {"name": "app", "current_image": "app:old", "has_update": True}]})
        assert_b()
        assert page.locator("#nd-upd-preview").is_hidden()
        page.locator("#nd-upd-apply-btn").click()
        old_apply = wait_request(b, "")
        assert posted[-1][1]["plan_token"] == [f"plan-{b}"]
        close()
        answer(open_node(a), scan(a, "v2.25.1"))
        answer(old_apply, {"ok": True, "status": "succeeded"})
        page.wait_for_timeout(1000)
        assert page.locator("#nd-update-modal").is_visible()
        assert page.locator("#nd-lydeck-tag").input_value() == "v2.25.1"
        close()
        # A timer scheduled before closing must also be scoped to its generation.
        answer(open_node(b), scan(b, "v2.27.7"))
        page.locator("#nd-lydeck-apply-btn").click()
        answer(wait_request(b, "lydeck"), {"ok": True, "status": "succeeded"})
        close()
        answer(open_node(a), scan(a, "v2.25.1"))
        before = len(posted)
        page.wait_for_timeout(1400)
        assert len(posted) == before
        close()
        # Ambiguous or incapable Agent: no one-click operation and no panel in batch.
        for report in (scan(b, "v2.27.7", ambiguous=True), scan(b, "v2.27.7", capable=False)):
            report["updatable"].append({"name": "panel", "is_lydeck": True, "current_image": "lydeck:old"})
            answer(open_node(b), report)
            assert page.locator("#nd-lydeck-apply-btn").is_disabled()
            assert page.locator(".nd-upd-cb").count() == 1
            assert page.locator(".nd-upd-cb").input_value() == "app"
            close()
        browser.close()
    print("PASS: reversed scans, stale errors, preview/apply responses, timer, two panels, old Agent")


if __name__ == "__main__":
    main()
