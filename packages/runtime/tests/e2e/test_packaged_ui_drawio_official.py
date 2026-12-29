"""Upstream Draw.io MCP App, isolated session writes and the enabled-app picker."""

import json
import shutil
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import open_session

from ginno_runtime import paths

pytestmark = pytest.mark.e2e
APP = Path(__file__).resolve().parents[4] / "integrations/mcp/drawio-official"


def test_official_app(tmp_path, monkeypatch):
    harness._require_runtime()
    node = shutil.which("node")
    if not node or not (APP / ".upstream/mcp-app-server/node_modules").is_dir():
        pytest.skip("Install Draw.io Official with integrations/mcp/drawio-official/install.sh")
    config = tmp_path / "mcp" / "mcp.json"
    config.parent.mkdir(exist_ok=True)
    local = {"transport": "stdio", "command": sys.executable, "args": [str(APP.parent / "launchboard/server.py")]}
    config.write_text(json.dumps({"mcpServers": {
        "drawio-official": {"transport": "stdio", "command": node, "args": [str(APP / "server.mjs")]},
        "launchboard": local, "disabled-example": {**local, "enabled": False},
    }}), encoding="utf-8")
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **settings, "bypass_permissions": False,
        "permissions": {"allow": ["mcp_drawio-official_open_official(*)", "mcp_drawio-official_create_diagram(*)"],
                        "deny": [], "ask": []},
    })
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [{"name": "mcp_drawio-official_create_diagram", "args": {
            "mermaid": "flowchart LR\n A[Request] --> B[Official Review] --> C[Publish]",
        }}]}, {"content": "Diagram ready."},
    ]))
    sidecar = harness._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        port = sidecar.port
        deadline = time.monotonic() + 20
        while True:
            catalog = harness._api(port, "GET", "/api/mcp/tools-with-ui")["tools"]
            if {v["server"] for v in catalog.values() if v.get("entry")} == {"drawio-official", "launchboard"}:
                break
            assert time.monotonic() < deadline, list(catalog)
            time.sleep(0.1)
        assert not any(a["server"] == "disabled-example" for a in catalog.values())
        other, sid = [harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title,
        })["id"] for title in ["Other", "Official demo"]]
        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.set_default_timeout(7500)
                page.set_viewport_size({"width": 1400, "height": 900})
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(f"http://127.0.0.1:{port}/")
                           else r.abort())
                open_session(page, port, sid)
                tabs = page.get_by_role("navigation", name="Session tabs")
                expect(tabs).to_have_count(0)
                page.get_by_role("button", name="Open app", exact=True).click()
                picker = page.get_by_role("dialog", name="Open app")
                server = picker.get_by_role("combobox", name="Filter by MCP server")
                expect(server.locator("option")).to_have_count(3)
                server.select_option("drawio-official")
                expect(picker.get_by_text("发布看板", exact=True)).to_have_count(0)
                picker.get_by_role("searchbox").fill("official")
                picker.get_by_text("Draw.io Official", exact=True).click()
                frame = page.frame_locator('iframe[title="MCP App · drawio-official"]')
                expect(frame.locator("#share-btn")).to_be_visible(timeout=15_000)
                expect(frame.locator("svg").filter(has_text="提交申请").first).to_be_visible()
                surface = page.locator('[data-app-surface="session"]')
                viewer = surface.locator("iframe")
                viewer.evaluate("el => el.dataset.mounted = 'same'")
                composer = page.locator("textarea:visible")
                composer.fill("Keep my draft")
                def bounds():
                    rect = viewer.bounding_box()
                    dock = page.locator('[data-app-composer]').bounding_box()
                    return [round(rect["height"]), round(rect["y"] + rect["height"] - dock["y"])]

                floating, overlap = bounds()
                assert page.locator('[data-app-composer]').get_attribute("data-app-composer") == "floating"
                assert floating > 620
                page.set_viewport_size({"width": 1024, "height": 660})
                frame.locator("#share-btn").click(trial=True)
                assert frame.locator("#share-btn").bounding_box()["y"] < viewer.bounding_box()["y"] + 54
                page.set_viewport_size({"width": 1400, "height": 900})
                assert overlap > 50
                surface.get_by_role("button", name="Dock input", exact=True).click()
                docked, overlap = bounds()
                assert docked < floating - 50 and overlap <= 1
                surface.get_by_role("button", name="Float input", exact=True).click()
                page.get_by_role("button", name="Hide input", exact=True).click()
                expect(composer).to_have_count(0)
                expect(viewer).to_have_attribute("data-mounted", "same")
                assert abs(viewer.bounding_box()["height"] - floating) < 2
                tabs.get_by_role("button", name="Chat", exact=True).click()
                expect(composer).to_have_value("Keep my draft")
                tabs.get_by_role("button", name="Draw.io Official", exact=True).click()
                expect(composer).to_have_count(0)
                surface.get_by_role("button", name="Show input", exact=True).click()
                expect(composer).to_have_value("Keep my draft")
                expect(composer).to_be_focused()
                page.get_by_role("button", name="Hide input", exact=True).click()
                surface.get_by_role("button", name="Discuss page", exact=True).click()
                expect(composer).to_have_value("Keep my draft Analyze this page and suggest the next steps.")
                composer.fill("Draw a Mermaid diagram")
                composer.press("Enter")
                expect(frame.locator("svg").filter(has_text="Official Review").first).to_be_visible(timeout=16_000)
                confirm = page.get_by_role("dialog", name="Allow this app action?")
                for allow in (False, True):
                    frame.locator("#share-btn").click()
                    frame.get_by_text("Export as .drawio", exact=True).click()
                    expect(confirm).to_be_visible()
                    expect(confirm.get_by_role("button", name="Always allow")).to_have_count(0)
                    if not allow:
                        confirm.get_by_role("button", name="Cancel").click()
                        assert not list(tmp_path.rglob("*.drawio"))
                        continue
                    confirm.get_by_role("button", name="Save to this session").click()
                    expect(page.get_by_text("Saved in session artifacts", exact=False)).to_be_visible()
                saved, = tmp_path.rglob("*.drawio")
                assert saved.parent == paths.session_uploads_dir("default", sid)
                assert ET.parse(saved).getroot().tag in ("mxfile", "mxGraphModel")
                files = harness._api(port, "GET", f"/api/files?session_id={sid}")
                assert len(files) == 1 and files[0]["artifact_id"]
                assert not harness._api(port, "GET", f"/api/files?session_id={other}")
                # A disabled service must disappear from the result history as well as launchers.
                page.route("**/api/mcp/tools-with-ui", lambda route: route.fulfill(json={"tools": {
                    k: v for k, v in catalog.items() if v["server"] == "launchboard"
                }}))
                page.set_viewport_size({"width": 390, "height": 844})
                expect(frame.locator("#share-btn")).to_be_visible()
                frame.locator("#share-btn").click(trial=True)
                composer.fill("A long line for the current page.\n" * 12)
                assert surface.evaluate("el => el.scrollWidth <= el.clientWidth")
                assert composer.bounding_box()["height"] <= 160
                page.context.new_cdp_session(page).send("Emulation.setTouchEmulationEnabled", {"enabled": True})
                page.wait_for_function("matchMedia('(pointer: coarse)').matches")
                for btn in [page.get_by_role("button", name="Hide input", exact=True),
                            surface.get_by_role("button", name="Discuss page", exact=True)]:
                    assert min(btn.bounding_box()[axis] for axis in ("width", "height")) >= 44
                assert page.locator('[data-app-composer]').evaluate("el => el.scrollWidth <= el.clientWidth")
                page.get_by_role("button", name="Hide input", exact=True).click()
                expect(composer).to_have_count(0)
                surface.get_by_role("button", name="Show input", exact=True).click()
                expect(composer).to_have_value("A long line for the current page.\n" * 12)
                tabs.get_by_role("button", name="Open app").click()
                expect(picker.get_by_text("发布看板", exact=True)).to_be_visible()
                expect(picker.get_by_text("Draw.io Official", exact=True)).to_have_count(0)
                expect(picker.get_by_text("drawio-official", exact=False)).to_have_count(0)
                assert picker.evaluate("el => el.scrollWidth <= el.clientWidth")
            finally:
                browser.close()
    finally:
        sidecar.stop()
