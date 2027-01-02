"""Coalesced callbacks retain all visible receipts in live chat and history."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import (
    app as app,
    capture_socket,
    open_session,
    save_messages,
    send_frame,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e

PLAN = '<ginno_plan_update plan="pl_batch">Coalesced plan</ginno_plan_update>'
RESULT = '<ginno_subagent_result session="s_batch" goal="Coalesced result">Result details</ginno_subagent_result>'
WORKER = '<ginno_worker_result session="w_batch" msg_id="w_final" from="BatchWorker" status="done">Final report</ginno_worker_result>'
COMBINED = f"Below are the returns from 3 subagents:\n\n{PLAN}\n\n{RESULT}\n\n{WORKER}"
TASKS = [
    {"task": "t_batch1", "kind": "finished", "title": "First background event", "exit": 0},
    {"task": "t_batch2", "kind": "timeout", "title": "Second background event"},
]


def expand_folds(transcript):
    """Open every 「执行过程」 group: report text sits behind the toggle
    (report fold, design A — 2026-11-25)."""
    for button in transcript.locator("[data-process-fold] > button[aria-expanded=false]").all():
        button.click()


def test_mixed_callbacks_live_and_reloaded(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    callback_titles = ["Coalesced plan", "Subagent result · Coalesced result", "Worker return: BatchWorker"]
    send_frame(page, sid, "turn.start", turn_id="batch-turn", agent_id="dev", text=COMBINED)
    # The plan note and the subagent result fold into one group; the worker
    # return is not a report and stays a visible card.
    expect(transcript.get_by_text("Worker return: BatchWorker", exact=True)).to_be_visible()
    fold = transcript.locator("[data-process-fold] > button", has_text="subagent reports")
    expect(fold).to_contain_text("1 subagent reports")
    expect(transcript.get_by_text("Coalesced plan", exact=True)).not_to_be_visible()
    expand_folds(transcript)
    for title in callback_titles:
        expect(transcript.get_by_text(title, exact=True)).to_be_visible()
    send_frame(page, sid, "message.end", turn_id="batch-turn", origin="subagent")
    send_frame(page, sid, "turn.start", turn_id="batch-tasks", agent_id="dev", task_events=TASKS)
    receipts = transcript.locator('[data-task-receipt="bubble"]')
    expect(receipts).to_have_count(len(TASKS))
    for task in TASKS:
        expect(receipts.get_by_text(task["title"], exact=True)).to_be_visible()
    send_frame(page, sid, "message.end", turn_id="batch-tasks", origin="subagent")

    save_messages(sid, [
        HumanMessage(content=COMBINED, id="returns", additional_kwargs={"ginno_subagent_result": "plan-pl_batch,s_batch,w_batch"}),
        AIMessage(content="Returned", id="returned"),
        HumanMessage(content="Two background task events", id="tasks", additional_kwargs={"ginno_task_events": TASKS}),
        AIMessage(content="Acknowledged", id="ack"),
    ])
    open_session(page, port, sid)
    expect(transcript.get_by_text("Acknowledged", exact=True)).to_be_visible()
    expect(receipts).to_have_count(len(TASKS))
    expect(transcript.locator('[data-message-bubble="assistant"] [data-task-receipt]')).to_have_count(0)
    # Same fold after reload: the envelopes lead the "Returned" bubble, where
    # they are detached and rendered exactly like the live row above.
    expect(transcript.locator("[data-process-fold] > button", has_text="subagent reports")).to_be_visible()
    expand_folds(transcript)
    for title in [*callback_titles, *(task["title"] for task in TASKS)]:
        entry = transcript.get_by_text(title, exact=True)
        expect(entry).to_have_count(1)
        expect(entry).to_be_visible()


def test_lastwords_keeps_one_bubble_live_and_after_compaction(app):
    from ginno_runtime.compaction import _copy_with_new_id

    page, port, sid = app
    capture_socket(page)
    messages = [HumanMessage(content="Initial request", id="original-turn"),
                AIMessage(content="First segment", id="a1", additional_kwargs={"agent_id": "dev"})]
    save_messages(sid, messages)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    expect(transcript.get_by_text("First segment", exact=True)).to_be_visible()
    resume = "lw-123456789"
    text = "[lastwords] Recovery context"
    send_frame(page, sid, "turn.start", turn_id=resume, agent_id="dev", text=text)
    send_frame(page, sid, "token.delta", turn_id=resume, content="Second segment")

    def verify():
        card = transcript.locator('[data-recovery-group]')
        expect(card).to_contain_text("Second segment")
        expect(card).to_contain_text("First segment")
        expect(card.get_by_text("Runtime restarted · Work resumed", exact=True)).to_be_visible()
        expect(transcript.locator('[data-message-bubble="assistant"]')).to_have_count(1)
        for short in ("#original", "#lw-12345"):
            expect(card.get_by_text(short, exact=True)).to_be_visible()

    verify()
    send_frame(page, sid, "message.end", turn_id=resume)
    messages.extend([
        HumanMessage(content=text, id=resume, additional_kwargs={
            "ginno_lastwords": {"recovery_id": "r1"},
            "ginno_task_event": {"task": "lastwords-fixture", "kind": "lastwords"},
        }),
        AIMessage(content="Second segment", id="a2", additional_kwargs={"agent_id": "dev"}),
    ])
    save_messages(sid, [_copy_with_new_id(_copy_with_new_id(m)) for m in messages])
    open_session(page, port, sid)
    verify()


def test_lastwords_pending_notification_and_repeated_recovery_share_bubble(app):
    from ginno_runtime.compaction import _copy_with_new_id

    page, port, sid = app
    capture_socket(page)
    first = {"recoveryId": "same", "sourceTurnId": "start", "resumeTurnId": "lw-first"}
    pending = {"recoveryId": "same", "sourceTurnId": "lw-first"}
    second = {**pending, "resumeTurnId": "lw-second"}

    def event(link):
        return HumanMessage(content="[lastwords] restart", id=link.get("resumeTurnId", "lastwords-same"),
                            additional_kwargs={
                                "ginno_lastwords": {"recovery": link},
                                "ginno_task_event": {"kind": "lastwords", "title": "Recovery receipt",
                                                     "task": "lastwords-test"},
                            })

    def answer(mid):
        return AIMessage(content=f"Reply {mid}", id=mid, additional_kwargs={"agent_id": "dev"})

    messages = [HumanMessage(content="Initial request", id="start"), answer("one"), event(first),
                answer("two"), event(pending)]
    save_messages(sid, messages)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    expect(transcript.get_by_text("Recovery receipt", exact=False).last).to_be_visible()
    send_frame(page, sid, "turn.start", turn_id="lw-second", agent_id="dev",
               text="[lastwords] Recovery context", recovery=second)
    send_frame(page, sid, "token.delta", turn_id="lw-second", content="Reply three")

    def verify():
        card = transcript.locator("[data-recovery-group]")
        for name in ("one", "two", "three"):
            expect(card.get_by_text(f"Reply {name}", exact=True)).to_be_visible()
        expect(card.get_by_text("Runtime restarted · Work resumed", exact=True)).to_have_count(2)
        expect(transcript.locator('[data-message-bubble="assistant"]')).to_have_count(1)
        expect(transcript.get_by_text("Recovery receipt", exact=False)).not_to_be_visible()

    verify()
    send_frame(page, sid, "message.end", turn_id="lw-second")
    messages.extend([event(second), answer("three")])
    save_messages(sid, [_copy_with_new_id(_copy_with_new_id(m)) for m in messages])
    open_session(page, port, sid)
    verify()
    messages.extend([HumanMessage(content="New real request", id="next"), answer("four")])
    save_messages(sid, messages)
    open_session(page, port, sid)
    expect(transcript.locator('[data-message-bubble="assistant"]')).to_have_count(2)
    expect(transcript.locator("[data-recovery-group]")).not_to_contain_text("Reply four")


def test_double_backspace_recalls_pending_steers_for_editing(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    # Hold the acknowledgement so we can check both sides of the recall race.
    page.evaluate("""sid => {
        const socket = window.__transcriptTestSockets.find(ws =>
            new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN);
        const send = socket.send.bind(socket);
        window.steerFrames = [];
        socket.send = raw => {
            const frame = JSON.parse(raw);
            if (['steer', 'steer.recall'].includes(frame.type)) window.steerFrames.push(frame);
            else send(raw);
        };
    }""", sid)
    send_frame(page, sid, "turn.start", turn_id="running", agent_id="dev")
    box = page.locator("[data-chat-composer] textarea").first
    for text in ["First", "第二条 🎯"]:
        box.fill(text)
        box.press("Enter")
        expect(box).to_have_value("")
    page.wait_for_function("window.steerFrames.length === 2")
    box.fill("x")
    box.press("Backspace")  # Deleting the last character does not arm recall.
    box.press("Backspace")
    box.press("ArrowLeft")
    page.keyboard.down("Backspace")
    page.keyboard.down("Backspace")  # OS repeat
    page.keyboard.up("Backspace")
    assert page.evaluate("window.steerFrames.length") == 2
    box.press("Backspace")
    page.keyboard.down("Backspace")
    frames = page.evaluate("window.steerFrames")
    ids = [frame["steer_id"] for frame in frames[:2]]
    assert frames[2:] == [{"type": "steer.recall", "steer_ids": ids}]
    expect(box).to_have_value("")
    send_frame(page, sid, "steer.recalled", steer_ids=ids)
    expect(box).to_have_value("First\n第二条 🎯")
    page.keyboard.down("Backspace")
    page.keyboard.up("Backspace")
    assert box.evaluate("el => document.activeElement === el && el.selectionStart === el.value.length && el.selectionEnd === el.value.length")
    page.keyboard.insert_text("!")
    expect(box).to_have_value("First\n第二条 🎯!")


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_background_task_bubble_keeps_title_and_fetches_log_only_on_expand(app, width):
    page, port, sid = app
    page.set_viewport_size({"width": width, "height": 844})
    capture_socket(page)
    title = "#739 · 重跑 WebGL 超时的 UI 检查，完成后核验合并"
    task = {"task": "t_panel1", "kind": "finished", "title": title, "exit": 0, "dur": "37m 38s"}
    requests = []

    def logs(route):
        requests.append(route.request.url)
        route.fulfill(json={"status": "finished", "lines": ["UI checks passed"], "total": 1})

    page.route("**/api/tasks/t_panel1/logs?*", logs)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    send_frame(page, sid, "turn.start", turn_id="wake", agent_id="dev", origin="task", task_events=[task])
    send_frame(page, sid, "token.delta", turn_id="wake", content="验证完成。")
    bubble = transcript.locator('[data-task-receipt="bubble"]')
    expect(bubble).to_have_count(1)
    expect(bubble.get_by_text(title, exact=True)).to_be_visible()
    expect(bubble).to_contain_text("已完成")
    expect(bubble).to_contain_text("exit 0")
    expect(bubble).to_have_attribute("data-tone", "ok")
    if width == 1280:
        assert bubble.bounding_box()["height"] <= 48
    else:
        assert bubble.locator(".task-result-title").bounding_box()["y"] < bubble.locator(".task-result-meta").bounding_box()["y"]
    expect(bubble).to_contain_text("37m 38s")
    assert bubble.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
    assert not requests
    toggle = bubble.locator("summary")
    toggle.press("Enter")
    expect(bubble.get_by_text("UI checks passed")).to_be_visible()
    toggle.click()
    expect(bubble.get_by_text("UI checks passed")).not_to_be_visible()
    toggle.click()
    expect(bubble.get_by_text("UI checks passed")).to_be_visible()
    assert len(requests) == 1
    send_frame(page, sid, "steer.absorbed", steer_id="task-failure", turn_id="wake",
               task={**task, "task": "t_other", "exit": 7, "title": "第二次检查"})
    embedded = transcript.locator('[data-message-bubble="assistant"] [data-task-receipt="inline"]')
    expect(embedded).to_contain_text("第二次检查")
    expect(embedded).to_contain_text("exit 7")
    expect(bubble).to_have_count(1)
