"""A real stdio MCP server, the chat graph, and the in-session app surface."""

import json
import re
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
    model_log = tmp_path / "model-requests.jsonl"
    monkeypatch.setenv("GINNO_FAKE_LLM_LOG", str(model_log))
    monkeypatch.setenv("GINNO_FAKE_LLM_DELAY", "0.7")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"when": "Open the release board.", "tool_calls": [{"name": SHOW, "args": {}}]},
        {"when": "Open the release board.", "content": "Board ready."},
        {"when": "Move LB-28 to doing.", "tool_calls": [{"name": MOVE, "args": {"task_id": "LB-28", "status": "doing"}}]},
        {"when": "Move LB-28 to doing.", "content": "Release task moved."},
        {"when": "Read the updated board.", "tool_calls": [{"name": SHOW, "args": {}}]},
        {"when": "Read the updated board.", "content": "Board refreshed."},
        {"when": "Check a team.", "tool_calls": [{"name": "ask_user", "args": {
            "question": "Which team should I review?", "options": ["Review QA", "Review release"],
        }}]},
        {"when": "Check a team.", "content": "QA selected."},
        {"when": "Check LB-28.", "content": "Task detail read."},
        {"when": "From old chat.", "content": "Legacy reference saved."},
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
                sent = []

                def record_frame(payload):
                    if isinstance(payload, str) and payload.startswith("{"):
                        frame = json.loads(payload)
                        if isinstance(frame.get("message"), str):
                            sent.append(frame["message"])

                page.on("websocket", lambda ws: ws.on("framesent", record_frame))

                def record(request):
                    if request.url.endswith("/api/mcp/call") and request.method == "POST":
                        requests.append(request.post_data_json)

                page.on("request", record)
                capture_socket(page)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)
                _send(page, "Open the release board.", "Board ready.")
                tabs = page.get_by_role("navigation", name="Session tabs")
                right = page.locator("#right-panel-content")
                page.get_by_role("button", name="Toggle details panel").click()
                page.locator("#right-panel-tab-running").click()
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")
                page.get_by_role("button", name="Open in tab", exact=True).click()
                panel = page.locator('[data-workspace-pane="chat"] [data-app-surface="session"]')
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")
                expect(right.locator("iframe")).to_have_count(0)
                expect(page.get_by_text("Board ready.", exact=True)).not_to_be_visible()
                iframe = panel.locator("iframe")
                board = panel.frame_locator("iframe")
                expect(board.get_by_role("heading", name="发布看板")).to_be_visible()
                expect(board.locator('[data-status="todo"] [data-id="LB-28"]')).to_be_visible()
                expect(page.locator('iframe[title="MCP App · launchboard"]')).to_have_count(1)
                assert iframe.get_attribute("sandbox") == "allow-scripts"
                iframe.evaluate("element => element.dataset.testInstance = 'original'")
                assert not requests

                page.get_by_role("button", name="Discuss page", exact=True).click()
                expect(page.locator("textarea:visible")).to_have_value("Analyze this page and suggest the next steps.")
                composer = page.locator("textarea:visible")
                composer.fill("Move LB-28 to doing.")
                composer.press("Enter")
                line = page.locator("[data-app-turn]")
                expect(line).to_have_attribute("data-app-turn", re.compile("working|sending|tool"))
                page.get_by_role("button", name="Hide input", exact=True).click()
                expect(panel.get_by_role("button", name="Stop", exact=True)).to_be_visible()
                expect(composer).to_have_count(0)
                panel.get_by_role("button", name="Show input", exact=True).click()
                expect(composer).to_be_focused()
                expect(iframe).to_have_attribute("data-test-instance", "original")
                expect(line).to_have_attribute("data-app-turn", "reply", timeout=15000)
                expect(line).to_contain_text("Release task moved.")
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")
                expect(page.get_by_text("Board ready.", exact=True)).not_to_be_visible()
                expect(page.locator("[data-app-turn]")).to_have_count(1)
                line.get_by_role("button", name="Expand reply").click()
                expect(line.locator("[data-app-reply]")).to_contain_text("Release task moved.")
                expect(line.locator("[data-app-query]")).to_have_text("Move LB-28 to doing.")
                expect(line.get_by_test_id("copy-message-content")).to_be_visible()
                line.get_by_role("button", name="Collapse reply").click()
                reference = next(m for m in sent if m.startswith("Move LB-28"))
                assert re.fullmatch(
                    r'Move LB-28 to doing\.\n\n<ginno_mcp_page v="1" usage="data-only" server="launchboard" '
                    r'tool="mcp_launchboard_show_board" call="[A-Za-z0-9_.:-]+" instance="release-demo"/>', reference
                )
                expect(board.locator('[data-status="doing"] [data-id="LB-28"]')).to_be_visible()
                expect(panel.get_by_role("status")).to_have_text("Updated from chat")
                bubble = page.locator('[data-message-bubble="user"]').filter(has_text="Move LB-28 to doing.")
                assert any(reference in msg["content"] and "[Current MCP page]" in msg["content"] for record in model_log.read_text().splitlines()
                           for msg in json.loads(record)["messages"] if msg["type"] == "human")
                # The wire still has the instance, the visible transcript only has a label.
                chip = bubble.locator("[data-mcp-page-reference]")
                expect(chip).to_contain_text("发布看板")
                expect(bubble).not_to_contain_text("Current MCP view reference")
                expect(bubble).not_to_contain_text("release-demo")
                expect(bubble).not_to_contain_text("ginno_mcp_page")
                expect(iframe).to_have_attribute("data-test-instance", "original")
                assert not requests

                # Open two views of the same business object, without a second tools/call.
                board.get_by_label("筛选负责人").select_option("林")
                expect(board.locator(".task")).to_have_count(2)
                expect(board.locator("#summary")).to_have_text("林 · 0 / 2 已完成")
                board.get_by_role("button", name="列表", exact=True).click()
                expect(board.locator("#board.list")).to_be_visible()
                board.locator('[data-id="LB-28"]').click()
                expect(board.locator("#view-title")).to_have_text("LB-28")
                board.get_by_role("button", name="返回看板").click()
                expect(board.locator("#board.list")).to_be_visible()
                expect(board.get_by_label("筛选负责人")).to_have_value("林")
                board.get_by_role("button", name="清除筛选").click()
                expect(board.locator(".task")).to_have_count(7)
                board.get_by_role("button", name="看板", exact=True).click()
                board.locator('[data-id="LB-31"]').click()
                expect(tabs.get_by_role("button", name="LB-31 核对上线公告", exact=True)).to_have_count(1)
                board.get_by_role("button", name="修改状态").click()
                expect(board.get_by_role("dialog", name="核对上线公告")).to_be_visible()
                expect(board.get_by_role("button", name="保存状态")).to_be_disabled()
                board.get_by_label("状态", exact=True).select_option("done")
                board.get_by_role("button", name="保存状态").click()
                confirm = page.get_by_role("dialog", name="Allow this app action?")
                expect(confirm.locator("dd")).to_have_text(['"LB-31"', '"done"'])
                confirm.get_by_role("button", name="Cancel").click()
                expect(board.locator("#notice")).to_contain_text("已取消")
                assert not requests
                board.get_by_role("button", name="修改状态").click()
                board.get_by_label("状态", exact=True).select_option("done")
                board.get_by_role("button", name="保存状态").click()
                confirm.get_by_role("button", name="Allow once").click()
                expect(board.locator("#detail p")).to_contain_text("已完成")
                board.get_by_role("button", name="返回看板").click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                expect(panel.get_by_role("status")).to_have_text("Updated from the app")
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")
                assert re.fullmatch(r"[0-9a-f]{64}", requests[0]["sourceVersion"])
                assert requests == [{
                    "server": "launchboard", "tool": "move_task", "origin": "mcp-app",
                    "sourceVersion": requests[0]["sourceVersion"],
                    "arguments": {"task_id": "LB-31", "status": "done"},
                }]

                board.get_by_role("button", name="进度分析").click()
                expect(board.locator("#stats")).to_be_visible()
                expect(line).to_have_count(0)
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")
                board.get_by_role("button", name="返回看板").click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                assert len(requests) == 1
                page.get_by_role("button", name="Page attached", exact=False).click()
                composer.fill("Read the updated board.")
                composer.press("Enter")
                expect(line).to_contain_text("Board refreshed.", timeout=15000)
                expect(line).not_to_contain_text("Release task moved.")
                expect(panel).to_be_visible()
                assert "Read the updated board." in sent
                snapshots = _wait_for_board_history(port, sid)
                assert [snap["tool"] for snap in snapshots] == [SHOW, MOVE, SHOW]
                assert snapshots[-1]["instanceId"] == "release-demo"
                statuses = {task["id"]: task["status"] for task in snapshots[-1]["result"]["structuredContent"]["tasks"]}
                assert statuses["LB-28"] == "doing" and statuses["LB-31"] == "done"

                # A parked prompt stays actionable while the transcript is hidden.
                iframe.evaluate("element => element.dataset.testInstance = 'question'")
                composer.fill("Check a team.")
                composer.press("Enter")
                expect(line).to_have_attribute("data-app-turn", "waiting", timeout=15000)
                expect(iframe).to_have_attribute("data-test-instance", "question")
                question = page.locator('[data-question-composer="single"]')
                expect(question).to_have_count(1)
                answer = question.locator("textarea")
                answer.fill("Draft answer")
                hide_input = page.get_by_role("button", name="Hide input", exact=True)
                show_input = panel.get_by_role("button", name="Show input", exact=True)
                hide_input.click()
                expect(line).not_to_be_visible()
                expect(question).to_be_visible()
                expect(answer).to_have_value("Draft answer")
                show_input.click()
                expect(line).to_have_attribute("data-app-turn", "waiting")
                expect(answer).to_have_value("Draft answer")
                hide_input.click()
                page.get_by_role("button", name="Review QA").click()
                expect(question).to_have_count(0)
                expect(composer).to_have_count(0)
                show_input.click()
                expect(line).to_contain_text("QA selected.", timeout=15000)
                expect(iframe).to_have_attribute("data-test-instance", "question")
                expect(right).to_have_attribute("aria-labelledby", "right-panel-tab-running")

                tabs.get_by_role("button", name="Pin tab LB-31 核对上线公告").click()
                open_session(page, port, sid)
                expect(tabs.get_by_role("button", name="Unpin tab LB-31 核对上线公告")).to_be_visible()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                assert len(requests) == 1
                page.evaluate("id => window.__ginnoOpenSession(id)", other_sid)
                expect(panel).to_have_count(0)
                expect(line).to_have_count(0)
                expect(iframe).to_have_count(0)
                expect(tabs.get_by_text("LB-31 核对上线公告")).to_have_count(0)
                page.evaluate("id => window.__ginnoOpenSession(id)", sid)
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()

                page.set_viewport_size({"width": 600, "height": 810})
                tabs.get_by_role("button", name="Chat", exact=True).click()
                expect(page.get_by_text("Board refreshed.", exact=True)).to_be_visible()
                expect(chip).to_be_visible()
                expect(chip).to_contain_text("发布看板")
                expect(bubble).not_to_contain_text("mcp_launchboard_show_board")
                expect(bubble).not_to_contain_text("ginno_mcp_page")
                plain = page.locator('[data-message-bubble="user"]').filter(has_text="Read the updated board.")
                expect(plain.locator("[data-mcp-page-reference]")).to_have_count(0)
                detached = [msg["content"] for record in model_log.read_text().splitlines()
                            for msg in json.loads(record)["messages"] if msg["type"] == "human"
                            and "Read the updated board." in msg["content"]]
                assert detached and all("[Current MCP page]" not in text for text in detached)
                page.evaluate("navigator.clipboard.writeText = async t => { window.__copiedText = t; }")
                bubble.locator('xpath=ancestor::*[@data-find-row][1]').get_by_test_id("copy-message-content").click()
                assert page.evaluate("window.__copiedText") == "Move LB-28 to doing."
                # The page reference itself navigates back to the unique existing tab.
                chip.click()
                expect(board.locator('#board')).to_be_visible()
                expect(tabs.get_by_role("button", name="发布看板", exact=True)).to_have_count(1)
                tabs.get_by_role("button", name="Chat", exact=True).click()
                page.get_by_role("button", name="View tab", exact=True).last.click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                tabs.get_by_role("button", name="Chat", exact=True).click()
                expect(iframe).to_have_count(0)
                expect(page.locator("textarea:visible")).to_be_visible()
                assert len(requests) == 1
                page.set_viewport_size({"width": 1440, "height": 850})
                page.evaluate("id => window.__ginnoOpenSession(id)", other_sid)
                expect(tabs.get_by_text("LB-31 核对上线公告")).to_have_count(0)
                wait_for_session_socket(page, other_sid)
                previous = list(sent)
                expect(tabs).to_have_count(0)
                page.get_by_role("button", name="Open app", exact=True).click()
                page.get_by_role("dialog", name="Open app").get_by_text("发布看板", exact=True).click()
                expect(board.locator('[data-status="done"] [data-id="LB-31"]')).to_be_visible()
                assert [req["tool"] for req in requests] == ["move_task", "show_board"]
                assert sent == previous
                board.locator('[data-id="LB-35"]').drag_to(board.locator('[data-status="doing"]'))
                confirm.get_by_role("button", name="Cancel").click()
                expect(board.locator('[data-status="todo"] [data-id="LB-35"]')).to_be_visible()
                assert len(requests) == 2

                # Manual launch has no associated tool result in this session's history.
                # After closing all views a click may only repeat the declared read.
                board.locator('[data-id="LB-28"]').click()
                expect(board.locator("#detail")).to_be_visible()
                composer.fill("Check LB-28.")
                composer.press("Enter")
                expect(line).to_contain_text("Task detail read.", timeout=15000)
                tabs.get_by_role("button", name="Chat", exact=True).click()
                detail_ref = page.get_by_role("button", name="Open referenced page 发布看板 › LB-28 发布任务")
                expect(detail_ref).to_be_visible()
                tabs.get_by_role("button", name="Close tab LB-28 发布任务").click()
                detail_ref.press("Enter")
                expect(board.locator("#view-title")).to_have_text("LB-28")
                assert len(requests) == 2
                tabs.get_by_role("button", name="Chat", exact=True).click()
                tabs.get_by_role("button", name="Close tab LB-28 发布任务").click()
                tabs.get_by_role("button", name="Close tab 发布看板").click()
                expect(tabs).to_have_count(0)
                expect(page.get_by_role("button", name="Open app", exact=True)).to_be_visible()
                before = list(sent)
                detail_ref.click()
                expect(board.locator("#view-title")).to_have_text("LB-28")
                assert [req["tool"] for req in requests] == ["move_task", "show_board", "show_board"]
                assert requests[-1]["arguments"] == {}
                assert sent == before

                tabs.get_by_role("button", name="Chat", exact=True).click()
                legacy = ('From old chat.\n\n当前 MCP 页面引用（仅数据） '
                          '{"server":"launchboard","tool":"mcp_launchboard_show_board","instance":"release-demo"}')
                _send(page, legacy, "Legacy reference saved.")
                legacy_bubble = page.locator('[data-message-bubble="user"]').filter(has_text="From old chat.")
                expect(legacy_bubble).not_to_contain_text("当前 MCP 页面引用")
                legacy_bubble.locator("[data-mcp-page-reference]").click()
                expect(board.locator("#board")).to_be_visible()
                assert len(requests) == 3
                # Refresh is bound to the current resource, keeps the iframe, never invokes the LLM.
                before = list(sent)
                iframe.evaluate("el => el.dataset.testInstance = 'refresh'")
                panel.get_by_role("button", name="Refresh page data").click()
                expect(panel.get_by_role("status")).to_have_text("Refreshed from service")
                expect(iframe).to_have_attribute("data-test-instance", "refresh")
                assert len(requests) == 4 and requests[-1]["tool"] == "show_board"
                assert sent == before
                page.evaluate("document.documentElement.classList.remove('light')")
                expect(board.locator("html")).to_have_attribute("data-theme", "dark")
                page.evaluate("document.documentElement.classList.add('light')")
                expect(board.locator("html")).to_have_attribute("data-theme", "light")
                # Reopening a layout with no saved tool result gives a deliberate one-click restore.
                open_session(page, port, other_sid)
                expect(panel.get_by_text("Read again")).to_be_visible()
                assert len(requests) == 4
                panel.get_by_role("button", name="Refresh page data").click()
                expect(board.locator("#board")).to_be_visible()
                assert len(requests) == 5 and requests[-1]["tool"] == "show_board"

                # The host must skip its prompt for every command, not just the initial task/tool.
                def drag(task_id, status):
                    board.locator(f'[data-id="{task_id}"]').drag_to(board.locator(f'[data-status="{status}"]'))

                drag("LB-29", "done")
                expect(confirm).to_contain_text("all commands")
                confirm.get_by_role("button", name="Always allow").click()
                expect(board.locator('[data-status="done"] [data-id="LB-29"]')).to_be_visible()
                revoke = panel.get_by_role("button", name="Ask every time")
                expect(revoke).to_be_visible()
                drag("LB-35", "doing")
                expect(board.locator('[data-status="doing"] [data-id="LB-35"]')).to_be_visible()
                expect(confirm).to_have_count(0)
                # Reload, switch sessions and call a different tool via the iframe bridge itself.
                open_session(page, port, sid)
                tabs.get_by_role("button", name="发布看板", exact=True).click()
                expect(revoke).to_be_visible()
                expect(board.locator("#board")).to_be_visible()
                board.locator("body").evaluate("""() => parent.postMessage({jsonrpc:'2.0', id:8001,
                    method:'tools/call', params:{name:'show_board', arguments:{}}}, '*')""")
                expect(board.locator('[data-status="done"] [data-id="LB-29"]')).to_be_visible()
                expect(confirm).to_have_count(0)
                assert [r["tool"] for r in requests[5:]] == ["move_task", "move_task", "show_board"]
                revoke.click()
                drag("LB-35", "done")
                expect(confirm).to_be_visible()
                confirm.get_by_role("button", name="Cancel").click()
                expect(board.locator("#notice")).to_contain_text("已取消")
                assert len(requests) == 8
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)


def test_local_drawio_page_is_bound_to_the_session_copy(tmp_path, monkeypatch):
    harness._require_runtime()
    model_log = tmp_path / "model-requests.jsonl"
    monkeypatch.setenv("GINNO_FAKE_LLM_LOG", str(model_log))
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([{"content": "Review complete."}, {"content": "Plain received."}]))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Diagram test",
        })["id"]
        xml = '<mxfile>' + ''.join(
            f'<diagram name="Sheet {i}"><mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/>'
            f'<mxCell id="2" parent="1" vertex="1" value="node-{i}">'
            '<mxGeometry x="20" y="20" width="80" height="30" as="geometry"/></mxCell>'
            '</root></mxGraphModel></diagram>' for i in (1, 2)) + '</mxfile>'
        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.set_default_timeout(7000)
                open_session(page, port, sid)
                panel = page.locator('[data-app-surface="session"]')
                for _ in range(2):
                    page.get_by_role("button", name="Open app", exact=True).click()
                    page.locator('dialog input[type="file"]').set_input_files({
                        "name": "test.drawio", "mimeType": "application/xml", "buffer": xml.encode(),
                    })
                    expect(page.locator("dialog[open]")).to_have_count(0)
                    expect(panel.get_by_text("Sheet 1", exact=True)).to_be_visible()
                entries = harness._api(port, "GET", f"/api/files?session_id={sid}")
                first, second = sorted(entries, key=lambda f: f["created"])
                assert first["id"] != second["id"]
                panel.get_by_text("Sheet 2", exact=True).click()
                expect(panel.locator("iframe")).to_have_attribute("title", "test.drawio — Sheet 2")
                page.set_viewport_size({"width": 760, "height": 820})
                composer = page.locator("textarea:visible").first
                ref = page.get_by_role("button", name=re.compile("^Page attached"))
                expect(ref).to_contain_text("#" + second["id"][:6])
                expect(ref).to_contain_text("Page 2")
                expect(page.get_by_text(re.compile("^Modified "))).to_be_visible()
                expect(page.get_by_text(re.compile("Unsynced edits"))).to_be_visible()
                page.locator('input[type="file"][multiple][accept*=".xlsx"]').first.set_input_files({
                    "name": "notes.txt", "mimeType": "text/plain", "buffer": b"notes",
                })
                remove = page.get_by_role("button", name=re.compile("notes.txt"))
                expect(remove).to_have_count(1)
                panel.get_by_text("Sheet 1", exact=True).click()
                page.get_by_role("button", name="Stay here").click()
                expect(ref).to_contain_text("Page 2")
                remove.click()
                composer.fill("Explain the nodes")
                panel.get_by_text("Sheet 1", exact=True).click()
                page.get_by_role("button", name="Stay here").click()
                expect(panel.locator("iframe")).to_have_attribute("title", "test.drawio — Sheet 2")
                expect(composer).to_have_value("Explain the nodes")
                panel.get_by_text("Sheet 1", exact=True).click()
                page.get_by_role("button", name="Move draft").click()
                expect(ref).to_contain_text("Page 1")
                panel.get_by_text("Sheet 2", exact=True).click()
                page.get_by_role("button", name="Move draft").click()
                expect(ref).to_contain_text("Page 2")
                composer.press("Enter")
                expect(page.locator("[data-app-turn]")).to_contain_text("Review complete.", timeout=15000)
                sent = [msg["content"] for row in model_log.read_text().splitlines()
                        for msg in json.loads(row)["messages"] if msg["type"] == "human" and "Explain the nodes" in msg["content"]]
                assert sent and second["id"] in sent[-1] and second["path"] in sent[-1]
                assert first["id"] not in sent[-1] and 'view="page-2"' in sent[-1] and "diagram 2" in sent[-1]
                assert "<mxfile>" not in sent[-1]
                page.reload()
                expect(panel.locator("iframe")).to_have_attribute("title", "test.drawio — Sheet 2")
                # Delete only an upload in this isolated sidecar. No name fallback.
                copy_path = Path(second["path"]).resolve()
                assert copy_path.is_relative_to(tmp_path.resolve())
                panel.get_by_text("Sheet 1", exact=True).click()
                expect(ref).to_contain_text("Page 1")
                expect(panel.locator("iframe")).to_have_attribute("title", "test.drawio — Sheet 1")
                copy_path.unlink()
                composer.fill("Without a diagram")
                composer.press("Enter")
                expect(page.get_by_text(re.compile("Copy unavailable"))).to_be_visible()
                expect(composer).to_have_value("Without a diagram")
                send = page.get_by_role("button", name="Send", exact=True)
                expect(send).to_be_disabled()
                tabs = page.get_by_role("navigation", name="Session tabs")
                # Reopen page 2 of the missing copy through its actual history reference.
                composer.fill("")
                tabs.get_by_role("button", name="Chat", exact=True).click()
                page.locator("[data-mcp-page-reference]").click()
                expect(ref).to_contain_text("Page 2")
                expect(page.get_by_text(re.compile("Copy unavailable"))).to_be_visible()
                composer.fill("Without a diagram")
                expect(send).to_be_disabled()
                other = tabs.locator('button[aria-pressed]').filter(has_text="#" + first["id"][:6])
                other.click()
                page.get_by_role("button", name="Stay here").click()
                expect(send).to_be_disabled()
                other.click()
                page.get_by_role("button", name="Move draft").click()
                expect(ref).to_contain_text("#" + first["id"][:6])
                expect(send).to_be_enabled()
                ref.click()
                composer.press("Enter")
                expect(composer).to_have_value("")
                expect(page.locator("[data-app-turn]")).to_contain_text("Plain received.", timeout=15000)
                plain = [msg["content"] for row in model_log.read_text().splitlines()
                         for msg in json.loads(row)["messages"] if msg["type"] == "human"
                         and "Without a diagram" in msg["content"]]
                assert plain and all("ginno_mcp_page" not in msg and "[Current MCP page]" not in msg for msg in plain)
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
