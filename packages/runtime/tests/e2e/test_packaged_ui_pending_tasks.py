"""Regression for the running panel -> waiting conversation path, with a real interrupt."""

import json
import re
import shlex

import pytest
import test_packaged_ui_tasks_overview as smoke
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


def test_question_choices_fit_and_do_not_cover_the_prompt(tmp_path):
    smoke._require_runtime()
    options = ["去海边等一场日落", "去山里住一晚木屋", "去陌生城市逛吃一天", "去草原躺着看星星"]
    server = smoke._spawn_isolated(tmp_path, extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps([
            {"tool_calls": [{"name": "ask_user", "args": {
                "header": "周末小旅行", "question": "如果周末可以去一个地方，你想去哪儿？", "options": options,
            }}]},
            {"content": "Answer received."},
        ]),
    })
    try:
        server.wait_health()
        sid = smoke._api(server.port, "POST", "/api/sessions", {
            "title": "Question layout", "project_slug": "default", "workspace": str(tmp_path),
        })["id"]
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                capture_socket(page)
                open_session(page, server.port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                field = page.locator('[data-chat-composer] textarea')
                field.fill("Weekend")
                field.press("Enter")
                editor = page.locator('[data-question-composer="single"]')
                expect(editor).to_be_visible(timeout=15000)
                choices = [editor.get_by_role("button", name=label) for label in options]
                expect(choices[0]).to_be_visible()
                assert editor.get_attribute("data-operation-state") is None
                assert editor.evaluate("el => getComputedStyle(el, '::before').content === 'none'")
                submit = editor.get_by_test_id("question-next")
                expect(submit).to_be_disabled()
                for width, columns in [(1440, 4), (390, 2), (1440, 4)]:
                    page.set_viewport_size({"width": width, "height": 800})
                    page.wait_for_function("""n => {
                      const el = document.querySelector('[data-question-composer] [data-count="4"]');
                      return el && new Set([...el.children].map(b => b.offsetLeft)).size === n;
                    }""", arg=columns, timeout=5000)
                    assert editor.evaluate("el => el.scrollWidth <= el.clientWidth")
                    assert abs(field.bounding_box()["y"] - submit.bounding_box()["y"]) < 5
                field.fill("在家读书")
                field.press("Shift+Enter")
                expect(submit).to_be_enabled()
                field.press("Enter")
                expect(page.get_by_text("Answer received.", exact=True)).to_be_visible(timeout=15000)
            finally:
                browser.close()
    finally:
        server.stop()


@pytest.mark.parametrize("width,same_session", [(1280, False), (900, False), (390, True)])
def test_waiting_turn_opens_in_chat_and_settles_without_polling(tmp_path, width, same_session):
    smoke._require_runtime()
    # Hold the continuation open until the browser sees the phase change.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "runtime").mkdir()
    gate = workspace / "continue"
    wait = f"for i in $(seq 1 100); do test -f {shlex.quote(str(gate))} && break; sleep 0.1; done"
    server = smoke._spawn_isolated(tmp_path / "runtime", extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps([
            {"tool_calls": [{"name": "ask_user", "args": {
                "question": "Which period?", "options": ["Delivery month", "Order month"],
            }}]},
            *([{"tool_calls": [{"name": "bash", "args": {"command": wait}}]}] if width == 1280 else []),
            {"content": "Period selected."},
        ]),
    })
    try:
        server.wait_health()

        def create(title):
            return smoke._api(server.port, "POST", "/api/sessions", {
                "title": title, "project_slug": "default", "workspace": str(workspace),
            })["id"]

        sid, other = create("Monthly report"), create("Unrelated draft")
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.set_viewport_size({"width": 1280, "height": 820})
                capture_socket(page)
                stopped = []
                page.on("request", lambda r: stopped.append(r.url) if smoke._is_stop_request(r) else None)
                open_session(page, server.port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                smoke._open_running_tab(page)
                expect(page.get_by_test_id("tasks-overview-empty")).to_be_visible()
                box = page.locator('[data-chat-composer] textarea')
                box.fill("Help me create a report")
                box.press("Enter")
                question = page.locator('[data-question-composer="single"]')
                expect(question).to_be_visible(timeout=15000)
                question.locator("textarea").fill("keep this answer")
                row = page.locator(f'[data-handle-id="{sid}"][data-phase="waiting"]')
                expect(row).to_be_visible(timeout=3000)
                expect(row.get_by_test_id("tasks-overview-stop-turn")).to_have_count(0)
                badge = page.locator('[role="tab"][aria-label^="Running"]').first
                expect(badge).to_have_attribute("aria-label", re.compile("[Ww]aiting.*1|1.*[Ww]aiting"), timeout=3000)
                if not same_session:
                    page.evaluate("id => window.__ginnoOpenSession(id)", other)
                    wait_for_session_socket(page, other, require_turn_state=True)
                    box.fill("keep my ordinary draft")
                page.set_viewport_size({"width": width, "height": 844 if width == 390 else 600})
                panel = page.locator('[data-workspace-pane="details"]')
                if width == 390:
                    page.get_by_role("button", name="Details", exact=True).click()
                elif width == 900:
                    page.get_by_role("button", name="Toggle details panel", exact=True).click()
                expect(row).to_be_visible()
                action = row.get_by_role("button", name="Answer", exact=True)
                expect(action).to_be_visible()
                if width == 900:
                    row.get_by_role("button", name=re.compile("^Open ")).press("Enter")
                else:
                    action.click()
                expect(page.locator(f'[data-chat-session="{sid}"]')).to_be_visible()
                if width < 1000:
                    expect(panel).not_to_be_visible()
                else:
                    expect(panel).to_be_visible()
                expect(question.locator("textarea")).to_have_value("keep this answer")
                pick = question.get_by_role("button", name="Order month")
                expect(pick).to_be_in_viewport()
                assert pick.evaluate("""e => {const r=e.getBoundingClientRect();
                  return e.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2))}""")
                expect(question).to_be_focused()
                pick.click()
                if width == 1280:
                    running = page.locator(f'[data-handle-id="{sid}"][data-phase="running"]')
                    expect(running).to_be_visible(timeout=3000)
                    expect(badge).to_have_attribute("aria-label", re.compile("0 waiting"), timeout=3000)
                    gate.touch()
                expect(page.get_by_text("Period selected.", exact=True)).to_be_visible(timeout=15000)
                # Re-check against history after returning to the foreground.
                with page.expect_response(lambda r: f"/{sid}/history?turns=" in r.url) as synced:
                    page.evaluate("window.dispatchEvent(new Event('focus'))")
                assert synced.value.ok
                if width == 390:
                    page.get_by_role("button", name="Details", exact=True).click()
                elif width == 900:
                    page.get_by_role("button", name="Toggle details panel", exact=True).click()
                expect(panel).to_be_visible()
                expect(page.get_by_test_id("tasks-overview-empty")).to_be_visible(timeout=3000)
                expect(badge).to_have_attribute("aria-label", "Running", timeout=3000)
                assert not stopped
                expect(page.get_by_text("Period selected.", exact=True)).to_have_count(1)
                if not same_session:
                    page.evaluate("id => window.__ginnoOpenSession(id)", other)
                    expect(box).to_have_value("keep my ordinary draft")
            finally:
                browser.close()
    finally:
        server.stop()


def test_waiting_permission_navigation_does_not_approve(tmp_path, monkeypatch):
    smoke._require_runtime()
    settings = smoke._settings()
    settings.update(bypass_permissions=False, permissions={"allow": [], "deny": [], "ask": ["write_file(*)"]})
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    server = smoke._spawn_isolated(tmp_path, extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps([
            {"tool_calls": [{"name": "write_file", "args": {"path": "approval-test.txt", "content": "fixture"}}]},
            {"content": "The write was declined."},
        ]),
    })
    try:
        server.wait_health()
        sid = smoke._api(server.port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Review draft",
        })["id"]
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                capture_socket(page)
                open_session(page, server.port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                smoke._open_running_tab(page)
                box = page.locator('[data-chat-composer] textarea')
                box.fill("Prepare the file")
                box.press("Enter")
                decision = page.locator('[data-waiting-turn]')
                expect(decision).to_be_visible(timeout=15000)
                row = page.locator(f'[data-handle-id="{sid}"]')
                row.get_by_role("button", name="Review permission").press("Enter", timeout=3000)
                expect(decision).to_be_focused()
                page.keyboard.press("Enter")
                expect(decision).to_be_visible()
                assert smoke._api(server.port, "GET", "/api/tasks/overview")["counts"]["phases"]["waiting"] == 1
                decision.get_by_role("button", name="Deny", exact=True).click()
                expect(page.get_by_text("The write was declined.", exact=True)).to_be_visible(timeout=10000)
                expect(row).to_have_count(0, timeout=3000)
                assert not list(tmp_path.rglob("approval-test.txt"))
            finally:
                browser.close()
    finally:
        server.stop()
