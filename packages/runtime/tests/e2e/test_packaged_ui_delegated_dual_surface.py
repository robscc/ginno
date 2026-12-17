"""Decision card synced across both surfaces + owner direct send, at browser level.

Two real interfaces of the same mandate are open at once:

* the owning session page (Chromium main page): the transcript carries the
  "Delegation report" card whose free-text form is the session surface;
* the detached listening window (旁听窗, a `window.open` popup with its own
  session WebSocket): the chat timeline carries the structured decision card.

Each surface is driven by the events the *sidecar* pushes over its own socket
(`delegated_chat.updated`), so a choice made on one side must show up on the
other without any reload. Also covered: owner_send / owner_interject end to
end through the shim, request-id de-duplication and NOT_TAKEN_OVER.
"""

from __future__ import annotations

import json
import re
import time

import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_delegated_chat import (  # noqa: F401
    BASE, BINDING, OPENING, _db, action, delegated_app, more_settings, open_creation, start_session, submits, wait_state,
)
from test_packaged_ui_delegated_observe import AUTHORITY, peer_says
from test_packaged_ui_transcript_event_rows import wait_for_session_socket

pytestmark = pytest.mark.e2e
OPTIONS = [{"id": "decline", "label": "拒绝折扣，只确认评审时间", "consequence": "只在授权范围内继续"},
           {"id": "escalate", "label": "先问清折扣幅度再回复", "consequence": "可能承诺超出范围的内容"}]
QUESTION = "可以承诺折扣吗？"
WINDOW = {"width": 490, "height": 760}


def snapshot(app, mid):
    return harness._api(app.port, "GET", f"{BASE}/{mid}?project_slug=default&session_id={app.sid}")


class SocketLog:
    """Every frame the browser received on any WebSocket of one page (main page or popup)."""

    def __init__(self, page):
        self.frames: list[str] = []
        page.on("websocket", lambda ws: ws.on("framereceived", lambda payload: self.frames.append(str(payload))))

    def updates(self, mid):
        received = []
        for frame in self.frames:
            try:
                data = json.loads(frame)
            except ValueError:
                continue
            if data.get("type") == "delegated_chat.updated" and data.get("mandate_id") == mid:
                received.append(frame)
        return received


def raise_question(app, mid):
    """The contact asks for something outside the mandate → one structured pending decision."""
    original = app.model.reply
    asked: list[int] = []

    def reply(body):
        try:
            data = json.loads(body["messages"][-1]["content"])
        except (TypeError, ValueError):
            data = None
        rows = data.get("incoming", []) if isinstance(data, dict) else []
        if any(row["text"] == AUTHORITY for row in rows):
            if not asked:
                asked.append(1)
                decision = {"plan": "只确认评审时间", "proposal": "对方要求折扣", "recommendation": "不要承诺", "options": OPTIONS}
                return {"content": json.dumps({"action": "ask_owner", "question": QUESTION,
                                                "evidence": [row["event_id"] for row in rows if row["text"] == AUTHORITY],
                                                "decision": decision})}
            # After the owner has answered, Ginno holds the line: nothing else goes out.
            return {"content": json.dumps({"action": "wait"})}
        return original(body)

    app.model.reply = reply
    peer_says(app, 40, AUTHORITY)
    state = wait_state(app, lambda s: s["pending_decision"] and s["phase"] == "decision", mid)
    pending = state["pending_decision"]
    assert pending["question"] == QUESTION and pending["options"] == OPTIONS
    assert [quote["text"] for quote in pending["quotes"]] == [AUTHORITY]
    return pending


def prepare_with_reports(app, mode="auto", *, with_file=True):
    """Same form as `prepare`, plus "Reports to this session" so the owning session
    gets the decision form (feedback_policy) — without it the session has no surface at all."""
    from playwright.sync_api import expect

    page = app.page
    panel = open_creation(page)
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm review time and room")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    panel.get_by_label("Sending mode").select_option(mode)
    more_settings(panel)
    panel.get_by_role("checkbox", name="Enable progress reports and plan assessment").check()
    if with_file:
        panel.get_by_label("File path").fill(str(app.agenda))
        panel.get_by_role("button", name="Add path").click()
    with page.expect_response(lambda r: r.url.endswith(BASE) and r.request.method == "POST") as result:
        panel.get_by_role("button", name="Draft first message").click()
    assert result.value.ok, result.value.text()
    mandate = result.value.json()
    assert (mandate["session_id"], mandate["binding_ref"], mandate["mode"]) == (app.sid, BINDING, mode)
    panel = page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_text(OPENING, exact=True)).to_be_visible(timeout=12_000)
    return panel, mandate["id"]


def open_both_surfaces(app):
    """Main page = owning session with its report card; popup = 旁听窗 on its own socket."""
    from playwright.sync_api import expect

    page = app.page
    main_socket = SocketLog(page)
    start_session(app)
    side_panel, mid = prepare_with_reports(app)
    action(app, side_panel.get_by_role("button", name="Start with this exact message"), "start")
    waiting = wait_state(app, lambda s: s["phase"] == "waiting", mid)
    assert [row[2] for row in submits(app)] == [OPENING]
    assert waiting["feedback"] is not None, "the owning session must have a report surface"
    with page.expect_popup() as popped:
        side_panel.get_by_role("button", name="Open in a separate window").click()
    window = popped.value
    window_socket = SocketLog(window)
    window.set_viewport_size(WINDOW)
    observe = window.get_by_role("complementary", name="Chat with 王宁")
    expect(observe.get_by_text(OPENING, exact=True)).to_be_visible()
    # Detaching closed the side panel: the main page now shows the owning session transcript.
    expect(side_panel).to_have_count(0)
    expect(page.get_by_role("heading", name="Existing review conversation")).to_be_visible()
    report = page.get_by_role("region", name="Delegation report · 王宁")
    app.sockets = {"main": main_socket, "window": window_socket}
    return window, observe, report, mid


def evidence(app, mid, label):
    state = snapshot(app, mid)
    print(f"\n[dual-surface:{label}] submits={submits(app)}")
    print(f"[dual-surface:{label}] phase={state['phase']} can_owner_send={state['can_owner_send']} "
          f"pending_decision={state['pending_decision']}")
    print(f"[dual-surface:{label}] events={[(e['seq'], e['kind'], e.get('author'), e.get('surface'), e.get('text', '')[:24]) for e in state['events'] if e['kind'] in ('outgoing', 'decision', 'private', 'owner_decision', 'owner_resume', 'dispatch')]}")
    print(f"[dual-surface:{label}] pushed delegated_chat.updated frames: main page={len(app.sockets['main'].updates(mid))} "
          f"popup={len(app.sockets['window'].updates(mid))}")


def card(observe, pending):
    return observe.locator(f'[data-delegated-decision="{pending["id"]}"]')


def handled(observe):
    return observe.locator("[data-delegated-decision-handled]")


def decision_events(state):
    return [e for e in state["events"] if e["kind"] == "owner_decision"]


def settle_state(app, mid, ready):
    state = wait_state(app, ready, mid)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        time.sleep(0.3)
        again = snapshot(app, mid)
        if again["revision"] == state["revision"] and len(again["events"]) == len(state["events"]) and ready(again):
            return again
        state = again
    return state


def assert_second_submission_refused(app, mid, pending, posted):
    """One decision takes effect once: the same decision_id from the other surface → 409, nothing new leaves."""
    endpoint = f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions"
    current = snapshot(app, mid)
    assert current["pending_decision"] is None
    before = submits(app)
    replay = app.page.request.post(endpoint, data={
        **posted, "expected_revision": current["revision"], "request_id": "other-surface-again",
    })
    assert replay.status == 409, replay.text()
    assert replay.json()["detail"] == "question has changed"
    print(f"\n[dual-surface] replay owner_decide from the other surface → {replay.status} {replay.text()}")
    # The session surface's own entry (free-text answer) is refused for the same reason.
    feedback = app.page.request.post(f"http://127.0.0.1:{app.port}{BASE}/{mid}/feedback", data={
        "project_slug": "default", "session_id": app.sid, "request_id": "session-again",
        "command": {"kind": "answer", "ref": pending["id"], "text": "再答一次"},
    })
    assert feedback.status == 409, feedback.text()
    after = settle_state(app, mid, lambda s: s["pending_decision"] is None)
    assert len(decision_events(after)) == 1
    assert before == submits(app) and [row[2] for row in before] == [OPENING]
    time.sleep(0.8)
    assert len(submits(app)) == 1
    return after


def test_decision_handled_in_listening_window_reaches_the_owning_session(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    pending = raise_question(app, mid)
    expect(card(observe, pending).get_by_role("heading", name="Your decision is needed")).to_be_visible()
    # The owning session shows the same question as its own (free-text) decision form.
    expect(report.get_by_text(QUESTION, exact=True)).to_be_visible()
    decision_form = report.get_by_role("textbox", name="Your decision")
    expect(decision_form).to_be_visible()
    expect(report.get_by_role("button", name="Send decision for assessment")).to_be_disabled()

    pushed_before = len(app.sockets["main"].updates(mid))
    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "owner_decide") as chosen:
        card(observe, pending).get_by_role("button", name=re.compile("拒绝折扣")).click()
    assert chosen.value.ok, chosen.value.text()
    posted = chosen.value.request.post_data_json
    assert (posted["decision_id"], posted["option_id"], "text" in posted) == (pending["id"], "decline", False)
    resolved = chosen.value.json()
    assert resolved["pending_decision"] is None and resolved["question"] is None

    # 旁听窗: the card is replaced in place by "Handled".
    expect(handled(observe)).to_have_count(1)
    expect(handled(observe)).to_contain_text("Handled: you chose")
    expect(handled(observe)).to_contain_text(OPTIONS[0]["label"])
    expect(observe.locator("[data-delegated-decision]")).to_have_count(0)

    # 原会话 (other page, no reload): the question is no longer waiting for an answer.
    expect(decision_form).to_have_count(0)
    expect(report.get_by_role("button", name="Send decision for assessment")).to_have_count(0)
    # Processing record (surface=panel) in the mandate timeline; the owning session
    # dropped the question from its report. NOTE: the session card shows no "handled"
    # record of its own (feedback.operations stays empty) — see PR description.
    state = settle_state(app, mid, lambda s: s["pending_decision"] is None)
    [record] = decision_events(state)
    assert (record["author"], record["surface"], record["option_id"], record["text"], record["decision_id"]) == (
        "owner", "panel", "decline", OPTIONS[0]["label"], pending["id"])
    assert [e["seq"] for e in state["events"] if e["kind"] == "private"] == [record["seq"] - 1]
    assert state["feedback"]["question"] is None and state["phase"] != "decision"
    expect(report.get_by_text(QUESTION, exact=True)).to_have_count(0)
    # The main page was never reloaded and never polled the action: it learned it from a
    # delegated_chat.updated frame pushed on its own session socket.
    pushed = app.sockets["main"].updates(mid)[pushed_before:]
    assert len(pushed) >= 1, app.sockets["main"].frames[-3:]
    evidence(app, mid, "panel→session")
    # Reload the owning session: the handling is served from the mandate, not from page memory.
    app.page.reload()
    wait_for_session_socket(app.page, app.sid, require_turn_state=True)
    expect(report.get_by_role("textbox", name="Your decision")).to_have_count(0)
    assert_second_submission_refused(app, mid, pending, posted)


def test_decision_answered_in_the_owning_session_reaches_the_listening_window(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    pending = raise_question(app, mid)
    expect(card(observe, pending)).to_be_visible()
    answer = "折扣不归我定，请只确认评审时间"
    report.get_by_role("textbox", name="Your decision").fill(answer)
    pushed_before = len(app.sockets["window"].updates(mid))
    with app.page.expect_response(lambda r: r.url.endswith(f"{BASE}/{mid}/feedback")) as sent:
        report.get_by_role("button", name="Send decision for assessment").click()
    assert sent.value.ok, sent.value.text()
    command = sent.value.request.post_data_json["command"]
    assert (command["kind"], command["ref"], command["text"]) == ("answer", pending["id"], answer)

    # 原会话: form gone; 旁听窗 (other page): card → handled, carrying the typed answer.
    expect(report.get_by_role("textbox", name="Your decision")).to_have_count(0)
    expect(handled(observe)).to_have_count(1)
    expect(handled(observe)).to_contain_text(answer)
    expect(observe.locator("[data-delegated-decision]")).to_have_count(0)
    state = settle_state(app, mid, lambda s: s["pending_decision"] is None)
    [record] = decision_events(state)
    assert (record["author"], record["surface"], record["option_id"], record["text"], record["decision_id"]) == (
        "owner", "session", None, answer, pending["id"])
    assert state["feedback"]["question"] is None and state["phase"] != "decision"
    # The popup was not reloaded: its card changed because of a frame pushed on its own socket.
    pushed = app.sockets["window"].updates(mid)[pushed_before:]
    assert len(pushed) >= 1, app.sockets["window"].frames[-3:]
    window.reload()
    expect(window.get_by_role("complementary", name="Chat with 王宁").locator("[data-delegated-decision-handled]")).to_have_count(1)
    evidence(app, mid, "session→panel")
    assert_second_submission_refused(app, mid, pending, {
        "project_slug": "default", "session_id": app.sid, "action": "owner_decide",
        "decision_id": pending["id"], "option_id": "decline",
    })


def rest_action(app, mid, **body):
    return app.page.request.post(f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions",
                                 data={"project_slug": "default", "session_id": app.sid, **body})


def test_owner_direct_send_is_verbatim_and_not_taken_over_is_refused(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    before = submits(app)
    text = "这句由我本人回复：按原价，不打折。\n第二行也原样发出 ✅"

    # Before the takeover: owner_send is refused and nothing reaches the channel.
    refused = rest_action(app, mid, action="owner_send", text=text, request_id="before-takeover")
    assert refused.status == 409, refused.text()
    assert refused.json() == {"code": "NOT_TAKEN_OVER", "message": "只有在你接管代聊期间才能以本人身份发送"}
    assert submits(app) == before

    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "take_over") as taken:
        observe.locator("[data-delegated-takeover]").click()
    assert taken.value.ok, taken.value.text()
    state = wait_state(app, lambda s: s["phase"] == "taken" and s["can_owner_send"], mid)
    direct = observe.locator('[data-delegated-composer="direct"]')
    expect(direct).to_have_attribute("data-delegated-can-send", "true")

    direct.locator("textarea").fill(text)
    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "owner_send") as sent:
        direct.get_by_role("button", name="Send to 王宁").click()
    assert sent.value.ok, sent.value.text()
    posted = sent.value.request.post_data_json
    assert posted["text"] == text and posted["request_id"]
    own = wait_state(app, lambda s: any(e["kind"] == "outgoing" and e.get("author") == "owner" for e in s["events"]), mid)
    rows = submits(app)
    assert len(rows) == len(before) + 1 and rows[-1][2] == text, rows
    assert rows[-1][1] == "demo:chat-01"
    outgoing = [e for e in own["events"] if e["kind"] == "outgoing"]
    assert [(e["text"], e.get("author")) for e in outgoing[-1:]] == [(text, "owner")]
    assert own["phase"] == "taken" and own["can_owner_send"]
    mine = observe.locator('[data-delegated-sender="owner"]')
    expect(mine).to_have_count(1)
    expect(mine.get_by_text(text, exact=True)).to_be_visible()
    expect(mine.get_by_text("You · sent directly")).to_be_visible()

    # Same request_id again (double click / retry): accepted as the same request, nothing new leaves.
    replay = rest_action(app, mid, **posted)
    assert replay.status == 200, replay.text()
    assert [e["send_key"] for e in replay.json()["events"] if e["kind"] == "outgoing" and e.get("author") == "owner"] == \
        [e["send_key"] for e in own["events"] if e["kind"] == "outgoing" and e.get("author") == "owner"]
    time.sleep(0.8)
    assert submits(app) == rows
    evidence(app, mid, "owner_send")
    state = settle_state(app, mid, lambda s: s["phase"] == "taken")
    assert len([e for e in state["events"] if e["kind"] == "outgoing" and e.get("author") == "owner"]) == 1
    assert _db(app, "SELECT text FROM mock_remote WHERE text = ?", (text,)) == [(text,)]


def test_owner_interjection_sends_once_then_ginno_resumes(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "take_over") as taken:
        observe.locator("[data-delegated-takeover]").click()
    assert taken.value.ok, taken.value.text()
    wait_state(app, lambda s: s["phase"] == "taken" and s["can_owner_send"], mid)
    before = submits(app)
    text = "这句我自己回，你继续"
    direct = observe.locator('[data-delegated-composer="direct"]')
    direct.locator("textarea").fill(text)
    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "owner_interject") as said:
        direct.locator("[data-delegated-interject]").click()
    assert said.value.ok, said.value.text()
    resumed = wait_state(app, lambda s: s["phase"] in ("running", "waiting")
                         and any(e["kind"] == "owner_resume" for e in s["events"]), mid)
    sequence = [(e["kind"], e.get("author")) for e in resumed["events"]
                if e["kind"] in ("outgoing", "owner_resume") and (e["kind"] == "owner_resume" or e.get("author") == "owner")]
    assert sequence == [("outgoing", "owner"), ("owner_resume", "owner")], sequence
    assert resumed["can_owner_send"] is False
    rows = submits(app)
    assert len(rows) == len(before) + 1 and rows[-1][2] == text
    expect(observe.locator('[data-delegated-composer="guide"]')).to_be_visible()
    expect(observe.locator('[data-delegated-composer="direct"]')).to_have_count(0)
    expect(observe.get_by_text("Ginno auto-reply is paused", exact=True)).to_have_count(0)
    expect(observe.locator('[data-delegated-bubble="notice"]').get_by_text("You interjected; Ginno continues")).to_be_visible()
    # Ginno is back in control: a direct send is refused again and the channel sees nothing more.
    refused = rest_action(app, mid, action="owner_send", text="接管已经结束了", request_id="after-resume")
    assert refused.status == 409 and refused.json()["code"] == "NOT_TAKEN_OVER"
    time.sleep(0.8)
    assert submits(app) == rows
    evidence(app, mid, "owner_interject")
