"""Exercise real MCP discovery and the context panel through the desktop web build."""

import json
import sys
import time

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e
TARGET = "mcp_catalog_show_report"
MCP_SERVER = '''
from pathlib import Path
from mcp.server.fastmcp import FastMCP

server = FastMCP("catalog")
calls = Path(__file__).with_name("calls.txt")

@server.tool()
def show_report(project: str) -> str:
    """Show the fixture release report for the requested project."""
    with calls.open("a") as file:
        file.write(project + "\\n")
    return f"Report for {project}"

def reload_index():
    """Read a different report index from the same server."""
    return "index"

for i in range(65):
    server.add_tool(reload_index, name=f"read_index_{i}")
server.run(transport="stdio")
'''


def _wait_mcp(port, proc, log):
    deadline = time.monotonic() + 15
    while proc.poll() is None and time.monotonic() < deadline:
        catalog = harness._api(port, "GET", "/api/mcp?tools=1")
        if any(row["name"] == "catalog" and row["connected"] and row["tools"] == 66 for row in catalog["status"]):
            return
        time.sleep(.1)
    pytest.fail(f"MCP fixture did not connect: {log.read_text()[-2500:]}")


@pytest.mark.parametrize('width', [1440, 560])
def test_tool_disclosure_in_context_activity_without_search_unread(tmp_path, monkeypatch, width):
    harness._require_runtime()
    script = tmp_path / "mcp_server.py"
    script.write_text(MCP_SERVER, encoding="utf-8")
    mcp_config = tmp_path / "mcp" / "mcp.json"
    mcp_config.parent.mkdir(exist_ok=True)
    mcp_config.write_text(json.dumps({"mcpServers": {"catalog": {
        "transport": "stdio", "command": sys.executable, "args": [str(script)],
    }}}), encoding="utf-8")
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {**settings, "bypass_permissions": False, "permissions": {
        "allow": ["repl"], "deny": [], "ask": [f"{TARGET}(*)"],
    }})
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [{"name": "tool_search", "args": {"query": TARGET}}]},
        {"tool_calls": [{"name": TARGET, "args": {"project": "fixture"}}]},
        {"content": "Fixture report ready."},
        {"tool_calls": [{"name": "tool_search", "args": {"query": "unmatched"}}]},
        {"tool_calls": [{"name": "repl", "args": {"code": "6 * 7"}}]},
        {"content": "No matching fixture tool."},
    ]))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        _wait_mcp(port, proc, log)
        assert harness._api(port, "PATCH", "/api/settings", {"tool_disclosure": "auto"})["ok"]
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Tool catalog fixture",
        })["id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": width, "height": 830})
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                capture_socket(page)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)
                composer = page.locator("textarea:visible")
                composer.fill("Show the fixture release report")
                composer.press("Enter")
                allow = page.get_by_role("button", name="Allow", exact=True)
                expect(allow).to_be_visible(timeout=15000)
                assert not (tmp_path / "calls.txt").exists()
                allow.click()
                expect(page.get_by_text("Fixture report ready.", exact=True)).to_be_visible(timeout=15000)
                assert (tmp_path / "calls.txt").read_text().splitlines() == ["fixture"]

                activity = page.get_by_test_id("context-activity-button")
                activity.click()
                panel = page.get_by_role("dialog", name="Context activity")
                definitions = panel.get_by_test_id("tool-disclosure-status")
                expect(definitions).to_contain_text("On demand")
                expect(definitions).to_contain_text("searchable")
                panel.get_by_text("Loaded through search", exact=True).press("Enter")
                expect(definitions.get_by_text(TARGET, exact=True)).to_be_visible()
                box = panel.bounding_box()
                assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1
                page.keyboard.press("Escape")
                expect(activity).to_be_focused()
                expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)

                composer.fill("Search for a nonexistent tool")
                composer.press("Enter")
                expect(page.get_by_text("No matching fixture tool.", exact=True)).to_be_visible(timeout=15000)
                expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
                history_url = f"/api/sessions/{sid}/history"
                page.wait_for_function("""async (url) => {
                    const history = await fetch(url).then(response => response.json());
                    return history.messages?.some(row => row.blocks.some(block => block.text === 'No matching fixture tool.'));
                }""", arg=history_url)
                history = harness._api(port, "GET", history_url)
                assert [entry for entry in history["context_activity"] if entry["kind"] == "tool_disclosure"][0]["mode"] == "deferred"
                assert history["tool_disclosure"]["loaded"] == [{"name": TARGET, "source": "catalog"}]
                repl, = (block for row in history["messages"] for block in row["blocks"] if block.get("name") == "repl")
                assert (repl["executionMode"], repl["content"]) == ("code_mode", "42")
                page.reload()
                expect(activity).to_be_visible()
                activity.click()
                expect(definitions).to_contain_text("On demand")
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
