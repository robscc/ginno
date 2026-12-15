"""Real packaged transcript replay. Resource handles are synthetic, never real tabs."""
import pytest
import test_packaged_ui_tasks_overview as harness
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app, open_session, save_messages  # noqa: F401

pytestmark = pytest.mark.e2e


def test_packaged_receipts_and_legacy_output(app):  # noqa: F811
    page, port, sid = app
    messages = [HumanMessage(content="Check action outcomes")]
    for i, (code, sent, verified) in enumerate([
        ("REJECTED", False, None), ("DISPATCHED", True, None), ("TIMEOUT", None, None),
        ("VERIFIED", True, True), (None, None, None),
    ]):
        name = "write_file" if i == 3 else "browser_navigate"
        proof = dict(code=code, dispatched=sent, verified=verified)
        messages.extend([
            AIMessage(content="", tool_calls=[dict(id=str(i), name=name, args={"url": f"https://example.test/{i}"})]),
            ToolMessage(content="sent" if code else 'legacy {"code":"VERIFIED","verified":true}',
                        tool_call_id=str(i), artifact={"ginno_action": proof} if code else None),
            AIMessage(content=f"Checkpoint {i}"),
        ])
    save_messages(sid, messages)
    open_session(page, port, sid)
    expect(page.locator("[data-action-evidence]")).to_have_count(4)
    for code in ("REJECTED", "DISPATCHED", "TIMEOUT", "VERIFIED"):
        expect(page.locator(f'[data-action-evidence="{code}"]')).to_have_count(1)
    expect(page.locator('[data-action-evidence="TIMEOUT"]')).to_contain_text("Do not repeat")
    legacy = page.locator("button[data-reveal-record]").filter(has_text="example.test/4")
    expect(legacy).to_be_visible()
    if legacy.get_attribute("aria-expanded") == "false":
        legacy.press("Enter")
    expect(page.get_by_text("legacy {", exact=False).first).to_be_visible()
    expect(page.locator('[data-action-evidence="VERIFIED"]')).to_have_count(1)
    page.set_viewport_size({"width": 390, "height": 780})
    page.evaluate("document.documentElement.classList.add('dark')")
    assert page.locator('[data-action-evidence="TIMEOUT"]').evaluate("el => el.scrollWidth <= el.clientWidth")


def test_packaged_session_resource_recovery(app):  # noqa: F811
    page, port, sid = app
    key = dict(kind="browser_tab", generation="a" * 32, resource_id="extension:7")
    row = dict(**key, session_id=sid, state="held", actions=["release"], reason="")
    posts = []
    reads = []

    def listing(route):
        reads.append(route.request.url)
        route.fulfill(json=[row, {**row, "session_id": "other", "resource_id": "foreign"}])

    def release(route):
        posts.append(route.request.post_data_json)
        if len(posts) == 1:
            route.fulfill(json={**row, "state": "quarantined", "actions": ["retry"], "reason": "未确认标签已关闭"})
        else:
            route.fulfill(json={**row, "state": "released", "actions": []})

    endpoint = f"**/api/sessions/{sid}/resources"
    page.route(endpoint, listing)
    page.route(endpoint + "/release", release)
    open_session(page, port, sid)
    harness._open_running_tab(page)
    panel = page.locator(f'[data-session-resources="{sid}"]')
    expect(panel).to_contain_text("extension:7")
    expect(panel).not_to_contain_text("foreign")
    button = panel.get_by_role("button", name="Close tab", exact=True)
    button.press("Enter")
    page.get_by_role("dialog").press("Escape")
    expect(button).to_be_focused()
    assert not posts
    for state in ("held", "quarantined"):
        panel.locator(f'[data-resource-state="{state}"] button').press("Enter")
        page.get_by_role("dialog").get_by_role("button", name="Close tab", exact=True).click()
        if state == "held":
            expect(panel).to_contain_text("Close not confirmed")
    expect(panel).to_contain_text("Released · extension:7")
    expect(panel.locator("[data-resource-state]")).to_have_count(0)
    assert len(reads) == 1
    assert posts == [{**key, "action": action} for action in ("release", "retry")]


def test_live_impact_timeout_and_scoped_return(app):  # noqa: F811
    from test_packaged_ui_transcript_event_rows import capture_socket, send_frame, wait_for_session_socket

    page, port, sid = app
    capture_socket(page)
    returns = []

    def hand_back(route):
        returns.append(route.request.post_data_json)
        route.fulfill(json={"ok": False})

    page.route("**/api/connectors/chrome-extension/action", hand_back)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "cua-live"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn, id="create", name="browser_tabs_create")
    expect(page.locator("[data-action-impact]")).to_contain_text("activates the new tab")
    send_frame(page, sid, "tool.end", turn_id=turn, id="create", content="verified=true",
               evidence=dict(code="TIMEOUT", dispatched=None, verified=None, foregroundChanged=False))
    timeout = page.locator('[data-action-evidence="TIMEOUT"]')
    expect(timeout).to_contain_text("No foreground change observed")
    expect(timeout).to_contain_text("Do not repeat")
    send_frame(page, sid, "tool.start", turn_id=turn, id="handoff", name="browser_handoff")
    send_frame(page, sid, "tool.args", turn_id=turn, id="handoff", preview="tabId=17")
    card = page.locator('[data-operation-state="waiting"]').filter(has_text="#17").last
    button = card.get_by_role("button")
    expect(button).to_be_enabled()
    button.press("Enter")
    expect(card.get_by_role("alert")).to_contain_text("Return unconfirmed")
    expect(button).to_be_disabled()
    assert returns == [{"action": "browser_return_control", "sessionId": sid, "tabId": 17}]
