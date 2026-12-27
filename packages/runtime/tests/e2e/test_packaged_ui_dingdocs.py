"""Real Ginno MCP Apps bridge, fixture DWS and isolated Chromium."""
import json
import sys
import time
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


def test_dingdocs_reader_keeps_native_target(tmp_path, monkeypatch):
    harness._require_runtime()
    app = Path(__file__).resolve().parents[4] / "integrations/mcp/dingdocs"
    exe = tmp_path / "dws"
    exe.write_text("#!" + sys.executable + "\n" + """
import json, sys
op = sys.argv[2]
print(json.dumps({'status': {'corpId':'demo','userId':'fixture'},
                  'info': {'extension':'adoc','name':'Fixture document'},
                  'read': {'markdown':'BODY_ONLY_IN_IFRAME'}}[op]))
""")
    exe.chmod(0o700)
    config = tmp_path / "mcp" / "mcp.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"mcpServers": {"dingdocs": {
        "transport": "stdio", "command": sys.executable, "args": [str(app / "server.py")],
        "env": {"PATH": str(tmp_path), "DINGDOCS_HOME": str(tmp_path / "data"), "DINGDOCS_PROFILE":"demo:fixture"},
    }}}))
    show = "mcp_dingdocs_show_workspace"
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"when": "Open DingDocs", "tool_calls": [{"name": show, "args": {}}]},
        {"when": "Open DingDocs", "content": "Workspace ready."},
    ]))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        deadline = time.monotonic() + 18
        while show not in harness._api(port, "GET", "/api/mcp/tools-with-ui")["tools"]:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "DingDocs",
        })["id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 820})
                page.set_default_timeout(8000)
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                capture_socket(page)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)
                composer = page.locator("textarea:visible")
                composer.fill("Open DingDocs")
                composer.press("Enter")
                expect(page.get_by_text("Workspace ready.", exact=True)).to_be_visible(timeout=15000)
                page.get_by_role("button", name="Open in tab", exact=True).click()
                panel = page.locator('[data-app-surface="session"]')
                reader = panel.frame_locator("iframe")
                reader.locator("#url").fill("https://sf-alidocs.dingtalk.com/i/nodes/" + "A" * 32)
                reader.locator("#open button").click()
                confirm = page.get_by_role("dialog", name="Allow this app action?")
                for name in ("open_document", "read_document"):
                    expect(confirm).to_contain_text(name)
                    confirm.get_by_role("button", name="Allow once").click()
                expect(reader.locator("#body")).to_contain_text("BODY_ONLY_IN_IFRAME")
                expect(panel.get_by_text("Fixture document", exact=True)).to_be_visible()
                reader.locator("#expand").click()
                reader.locator("#back").click()
                expect(panel.get_by_text("Fixture document", exact=True)).to_have_count(0)
                assert "BODY_ONLY_IN_IFRAME" not in json.dumps(harness._api(port, "GET", f"/api/sessions/{sid}/history"))
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
