"""Return from a real waiting turn, including when the transcript was hidden."""

import json

import pytest
import test_packaged_ui_tasks_overview as smoke
from ginno_runtime.session_meta import _session_meta_patch
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import (
    capture_socket,
    open_session,
    save_messages,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e


@pytest.fixture
def waiting(tmp_path):
    smoke._require_runtime()
    server = smoke._spawn_isolated(tmp_path, extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps([
            {"tool_calls": [{"name": "ask_user", "args": {
                "question": "Which period?", "options": ["Delivery month", "Order month"],
            }}]},
            {"content": "Period selected."},
        ]),
    })
    try:
        server.wait_health()
        target, source, other = [smoke._api(server.port, "POST", "/api/sessions", {
            "project_slug": "default", "title": title, "workspace": str(tmp_path),
        })["id"] for title in ("Report", "Original reading", "Another session")]
        save_messages(source, [
            (HumanMessage if i % 2 == 0 else AIMessage)(id=f"row-{i}", content=f"Line {i} " + "reading " * 18)
            for i in range(36)
        ])
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.answers = []

                def record(frame):
                    if isinstance(frame, str) and frame.startswith("{") and json.loads(frame).get("type") == "user_answer":
                        page.answers.append(frame)

                page.on("websocket", lambda socket: socket.on("framesent", record))
                capture_socket(page)
                open_session(page, server.port, target)
                wait_for_session_socket(page, target, require_turn_state=True)
                smoke._open_running_tab(page)
                box = page.locator('[data-chat-composer] textarea')
                box.fill("Create report")
                box.press("Enter")
                page.locator('[data-question-composer] textarea').fill("answer draft")
                page.evaluate("sid => window.__ginnoOpenSession(sid)", source)
                wait_for_session_socket(page, source, require_turn_state=True)
                expect(page.locator('[data-msg-id="row-10"]')).to_be_visible()
                yield page, server.port, target, source, other
            finally:
                browser.close()
    finally:
        server.stop()


@pytest.mark.parametrize("width,height", [(1280, 820), (900, 600), (390, 844)])
def test_return_before_and_after_answer(waiting, width, height):
    page, port, target, source, _ = waiting
    page.set_viewport_size({"width": width, "height": height})
    box = page.locator('[data-chat-composer] textarea')
    box.fill("unsent parent draft")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/files")) as upload:
        page.locator('input[type="file"]').set_input_files({
            "name": "parent-draft.txt", "mimeType": "text/plain", "buffer": b"keep this file",
        })
    assert upload.value.ok
    scroll = page.locator('[data-chat-scroll]')
    scroll.hover()
    page.mouse.wheel(0, -500)
    page.wait_for_function("() => {const e=document.querySelector('[data-chat-scroll]'); return e.scrollHeight-e.scrollTop-e.clientHeight>100}")
    row = page.locator('[data-msg-id="row-10"]')
    row.evaluate("e => {e.scrollIntoView({block:'start'}); e.closest('[data-chat-scroll]').scrollTop += 13}")
    page.wait_for_function("id => JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.messageId==='row-10'", arg=source)
    offset = "e => e.getBoundingClientRect().top - e.closest('[data-chat-scroll]').getBoundingClientRect().top"
    before = row.evaluate(offset)
    assert abs(before + 13) < 2
    action = page.locator(f'[data-handle-id="{target}"] [data-testid="tasks-overview-resolve-turn"]')
    back = page.locator('[data-task-return]')
    for complete in (False, True):
        if width < 1000:
            page.get_by_role("button", name="Details" if width == 390 else "Toggle details panel", exact=True).click()
        action.press("Enter")
        question = page.locator('[data-question-composer]')
        expect(question).to_be_focused()
        expect(question.locator("textarea")).to_have_value("answer draft")
        expect(back).to_be_in_viewport()
        if complete:
            question.get_by_role("button", name="Order month").click()
            expect(page.get_by_text("Period selected.", exact=True)).to_be_visible(timeout=15000)
            expect(page.locator(f'[data-chat-session="{target}"]')).to_be_visible()
            assert smoke._api(port, "GET", "/api/tasks/overview")["counts"]["phases"]["waiting"] == 0
        back.press("Enter")
        expect(page.locator(f'[data-chat-session="{source}"]')).to_have_count(1)
        expect(page.locator('[data-workspace-pane="details"]')).to_be_visible()
        expect(back).to_have_count(0)
        if complete:
            expect(action).to_have_count(0)
            expect(page.locator("#right-panel-tab-running")).to_be_focused()
        else:
            expect(action).to_be_focused()
            assert smoke._api(port, "GET", "/api/tasks/overview")["counts"]["phases"]["waiting"] == 1
        if width == 390:
            page.get_by_role("button", name="Chat", exact=True).click()
        elif width == 900:
            page.keyboard.press("Escape")
        expect(box).to_have_value("unsent parent draft")
        expect(page.get_by_text("parent-draft.txt", exact=True).first).to_be_visible()
        expect(row).to_be_in_viewport()
        after = row.evaluate(offset)
        print("return offset", width, complete, before, after)
        assert abs(after - before) <= 2
        assert len(page.answers) == int(complete)
    if width == 1280:
        for visit in range(2):
            if visit == 0:
                page.locator('#workspace-sessions a[href="/tasks"]').click()
            else:
                page.go_forward()
            page.wait_for_url("**/tasks*")
            page.go_back()
            expect(page.locator(f'[data-chat-session="{source}"]')).to_be_visible()
            expect(back).to_have_count(0)
        assert len(page.answers) == 1


@pytest.mark.parametrize("reason", ["switch", "delete", "archive"])
def test_return_scope_and_source_access(waiting, reason):
    page, port, target, source, other = waiting
    page.get_by_test_id("tasks-overview-resolve-turn").click()
    back = page.locator('[data-task-return]')
    expect(back).to_be_visible()
    if reason == "switch":
        page.keyboard.press("Control+n")
        expect(page.locator("[data-chat-session]")).to_have_count(0)
        expect(back).to_have_count(0)
        for sid in (other, target):
            page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
            expect(page.locator(f'[data-chat-session="{sid}"]')).to_be_visible()
            expect(back).to_have_count(0)
    else:
        url = f"http://127.0.0.1:{port}/api/sessions/{source}"
        if reason == "delete":
            assert page.request.delete(url).ok
        else:
            result = smoke._api(port, "POST", "/api/sessions/bulk", {"action": "archive", "ids": [source]})
            assert result["done"] == [source]
        back.click()
        expect(page.get_by_text("Source session deleted, archived or inaccessible. Choose a session from the list.")).to_be_visible()
        expect(page.locator('[data-workspace-pane="sessions"]')).to_be_visible()
        expect(page.locator('[data-chat-session]')).to_have_count(0)
    assert smoke._api(port, "GET", "/api/tasks/overview")["counts"]["phases"]["waiting"] == 1


def test_waiting_child_returns_to_parent_and_filter(waiting):
    page, port, target, source, _ = waiting
    assert _session_meta_patch("default", target, {
        "type": "subagent", "parent_session_id": source, "depth": 1,
        "subagent": {"status": "waiting", "goal": "Check period", "origin": "agent"},
    })
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    child = page.locator(f'[data-session-subagents] [data-task-child="{target}"]')
    expect(child).to_be_visible()
    query = page.get_by_placeholder("Filter sessions (title / initials)")
    query.fill("Original")
    child.press("Enter")
    expect(page.locator(f'[data-chat-session="{target}"]')).to_be_visible()
    expect(page.get_by_role("button", name="Back to main session")).to_have_count(0)
    query.fill("Report")
    page.locator('[data-task-return]').click()
    expect(page.locator(f'[data-chat-session="{source}"]')).to_be_visible()
    expect(query).to_have_value("Original")
    expect(child).to_be_focused()
    assert smoke._api(port, "GET", "/api/tasks/overview")["counts"]["phases"]["waiting"] == 1
