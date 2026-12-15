"""A real stdio MCP server, the chat graph, and the right-panel iframe."""

import json
import sys
import time
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e

SHOW = "mcp_launchboard_show_board"
MOVE = "mcp_launchboard_move_task"
DEMO = Path(__file__).resolve().parents[4] / "integrations/mcp/launchboard/server.py"


def _wait_for_board(port):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        catalog = harness._api(port, "GET", "/api/mcp/tools-with-ui")["tools"]
        if SHOW in catalog:
            assert catalog[MOVE]["resourceUri"] == catalog[SHOW]["resourceUri"]
            return
        time.sleep(0.1)
    status = harness._api(port, "GET", "/api/mcp")
    pytest.fail(f"Launchboard MCP did not register: {status}")


def _wait_for_board_history(port, sid):
    # The streamed reply can render before history includes the third tool call.
    # Wait for the call count only. A wrong final state must fail immediately.
    deadline = time.monotonic() + 10
    while True:
        history = harness._api(port, "GET", f"/api/sessions/{sid}/history")
        snapshots = [
            block["mcpApp"] for row in history["messages"] for block in row["blocks"]
            if "mcpApp" in block
        ]
        if len(snapshots) >= 3 or time.monotonic() >= deadline:
            return snapshots
        time.sleep(0.1)


def test_board_history_waits_for_refresh_not_task_state(monkeypatch):
    calls = [SHOW, MOVE, SHOW]
    reads = iter((2, 3))

    def history(*_):
        blocks = [{"mcpApp": {"tool": tool}} for tool in calls[:next(reads)]]
        return {"messages": [{"blocks": blocks}]}

    monkeypatch.setattr(harness, "_api", history)
    assert [snap["tool"] for snap in _wait_for_board_history(0, "fixture")] == calls


def _send(page, text, response):
    composer = page.locator("textarea:visible")
    composer.fill(text)
    composer.press("Enter")
    expect(page.get_by_text(response, exact=True)).to_be_visible(timeout=15000)


def test_mcp_app_preview_shares_server_state_and_keeps_the_iframe(tmp_path, monkeypatch):
    harness._require_runtime()
    config = tmp_path / "mcp" / "mcp.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"mcpServers": {"launchboard": {
        "transport": "stdio", "command": sys.executable, "args": [str(DEMO)],
    }}}), encoding="utf-8")
    defaults = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **defaults, "bypass_permissions": False,
        "permissions": {"allow": [f"{SHOW}(*)", f"{MOVE}(*)"], "deny": [], "ask": []},
    })
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [{"name": SHOW, "args": {}}]},
        {"content": "Board ready."},
        {"tool_calls": [{"name": MOVE, "args": {"task_id": "LB-28", "status": "doing"}}]},
        {"content": "Release task moved."},
        {"tool_calls": [{"name": SHOW, "args": {}}]},
        {"content": "Board refreshed."},
    ]))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        _wait_for_board(port)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Release board demo",
        })["id"]
        other_sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Separate conversation",
        })["id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 850})
                page.set_default_timeout(8000)
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                requests = []

                def record(request):
                    if request.url.endswith("/api/mcp/call") and request.method == "POST":
                        requests.append(request.post_data_json)

                page.on("request", record)
                capture_socket(page)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)
                _send(page, "Open the release board.", "Board ready.")
                page.get_by_role("button", name="Open on the right", exact=True).click()
                panel = page.locator("#right-panel-content")
                iframe = panel.locator("iframe")
                board = panel.frame_locator("iframe")
                expect(board.get_by_role("heading", name="发布看板")).to_be_visible()
                expect(board.locator('[data-status="todo"] [data-id="LB-28"]')).to_be_visible()
                expect(page.locator('iframe[title="MCP App · launchboard"]')).to_have_count(1)
                assert iframe.get_attribute("sandbox") == "allow-scripts"
                iframe.evaluate("element => element.dataset.testInstance = 'original'")
                assert not requests

                _send(page, "Move LB-28 to doing.", "Release task moved.")
                expect(board.locator('[data-status="doing"] [data-id="LB-28"]')).to_be_visible()
                expect(panel.get_by_role("status")).to_have_text("Updated from chat")
                expect(iframe).to_have_attribute("data-test-instance", "original")
                assert not requests

                board.get_by_role("button", name="核对上线公告，待办").press("Enter")
                expect(board.get_by_role("dialog", name="核对上线公告")).to_be_visible()
                board.get_by_label("状态", exact=True).select_option("done")
                board.get_by_role("button", name="保存状态").click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                expect(panel.get_by_role("status")).to_have_text("Updated from the preview")
                expect(page.get_by_text("From app preview · launchboard updated", exact=True)).to_be_visible()
                assert requests == [{
                    "server": "launchboard", "tool": "move_task", "origin": "mcp-app",
                    "arguments": {"task_id": "LB-31", "status": "done"},
                }]

                _send(page, "Read the updated board.", "Board refreshed.")
                snapshots = _wait_for_board_history(port, sid)
                assert [snap["tool"] for snap in snapshots] == [SHOW, MOVE, SHOW]
                assert snapshots[-1]["instanceId"] == "release-demo"
                statuses = {task["id"]: task["status"] for task in snapshots[-1]["result"]["structuredContent"]["tasks"]}
                assert statuses["LB-28"] == "doing" and statuses["LB-31"] == "done"

                page.evaluate("id => window.__ginnoOpenSession(id)", other_sid)
                expect(panel.get_by_text("Open an MCP App from a card in the conversation.")).to_be_visible()
                expect(iframe).to_have_count(0)
                page.evaluate("id => window.__ginnoOpenSession(id)", sid)
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()

                page.set_viewport_size({"width": 600, "height": 810})
                page.get_by_role("button", name="View app preview", exact=True).last.click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                page.get_by_role("button", name="Collapse panel", exact=True).click()
                expect(iframe).to_have_count(0)
                expect(page.locator("textarea:visible")).to_be_visible()
                assert len(requests) == 1
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
