"""The main chat displays streamed tool arguments before the final preview."""

import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import (
    app as app,
    capture_socket,
    open_session,
    send_frame,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e


def test_pending_tool_shows_streamed_args(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    # A late idle turn.state reconciles from history and clears a synthetic turn.
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn_id = "args-turn"
    call = {"turn_id": turn_id, "id": "call-args"}
    send_frame(page, sid, "turn.start", turn_id=turn_id, agent_id="dev")
    send_frame(page, sid, "tool.start", **call, name="bash")
    send_frame(page, sid, "tool.args_delta", **call, tail="audit argument snapshot one", total=28)

    process = page.locator("[data-process-active]")
    toggle = process.locator(":scope > button")
    preview = process.locator("[data-process-preview]")
    # 直播过程卡固定高度：不自动内联展开；参数尾部直接出现在预览行里。
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(preview.get_by_text("· audit argument snapshot one", exact=True)).to_be_visible()
    toggle.click()
    dialog = process.locator("[data-process-dialog]")
    first = dialog.get_by_text("· audit argument snapshot one", exact=True)
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(first).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(first).to_be_visible()

    second = dialog.get_by_text("· audit argument snapshot two", exact=True)
    send_frame(page, sid, "tool.args_delta", **call, tail="audit argument snapshot two", total=30)
    expect(second).to_be_visible()
    expect(first).to_have_count(0)
    expect(preview.get_by_text("· audit argument snapshot two", exact=True)).to_be_visible()
    send_frame(page, sid, "tool.args", **call, preview="audit final argument preview")
    expect(dialog.get_by_text("· audit final argument preview", exact=True)).to_be_visible()
    expect(second).to_have_count(0)
    expect(preview.get_by_text("· audit final argument preview", exact=True)).to_be_visible()
