"""A settled decision keeps its card in the OWNING session: Chromium → exported Web → sidecar → shim pipes.

Two real interfaces of one mandate are open at once: the owning session page (report card,
free-text decision form) and the detached listening window (structured decision card).
Whichever side settles the question, the session's report card must stay and turn into a
"handled" record — handled mark, the chosen option or the typed answer, and the surface —
rendered from the mandate's `owner_decision` events (no reload, no extra backend field).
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

pytestmark = pytest.mark.e2e
OPTIONS = [{"id": "decline", "label": "拒绝折扣，只确认评审时间", "consequence": "只在授权范围内继续"},
           {"id": "escalate", "label": "先问清折扣幅度再回复", "consequence": "可能承诺超出范围的内容"}]
QUESTION = "可以承诺折扣吗？"
WINDOW = {"width": 490, "height": 760}


def snapshot(app, mid):
    return harness._api(app.port, "GET", f"{BASE}/{mid}?project_slug=default&session_id={app.sid}")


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
            return {"content": json.dumps({"action": "wait"})}
        return original(body)

    app.model.reply = reply
    peer_says(app, 40, AUTHORITY)
    state = wait_state(app, lambda s: s["pending_decision"] and s["phase"] == "decision", mid)
    assert state["pending_decision"]["options"] == OPTIONS
    return state["pending_decision"]


def prepare_with_reports(app, mode="auto"):
    """Same form as `prepare`, plus "Reports to this session" so the owning session has a surface."""
    from playwright.sync_api import expect

    page = app.page
    panel = open_creation(page)
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm review time and room")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    panel.get_by_label("Sending mode").select_option(mode)
    more_settings(panel)
    panel.get_by_role("checkbox", name="Enable progress reports and plan assessment").check()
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
    from playwright.sync_api import expect

    page = app.page
    start_session(app)
    side_panel, mid = prepare_with_reports(app)
    action(app, side_panel.get_by_role("button", name="Start with this exact message"), "start")
    waiting = wait_state(app, lambda s: s["phase"] == "waiting", mid)
    assert waiting["feedback"] is not None, "the owning session must have a report surface"
    with page.expect_popup() as popped:
        side_panel.get_by_role("button", name="Open in a separate window").click()
    window = popped.value
    window.set_viewport_size(WINDOW)
    observe = window.get_by_role("complementary", name="Chat with 王宁")
    expect(observe.get_by_text(OPENING, exact=True)).to_be_visible()
    expect(side_panel).to_have_count(0)
    expect(page.get_by_role("heading", name="Existing review conversation")).to_be_visible()
    report = page.get_by_role("region", name="Delegation report · 王宁")
    return window, observe, report, mid


def decision_events(state):
    return [e for e in state["events"] if e["kind"] == "owner_decision"]


def settle(app, mid, ready):
    state = wait_state(app, ready, mid)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        time.sleep(0.3)
        again = snapshot(app, mid)
        if again["revision"] == state["revision"] and len(again["events"]) == len(state["events"]) and ready(again):
            return again
        state = again
    return state


def assert_session_card_is_handled(report, *, surface, choice, label):
    from playwright.sync_api import expect

    # The card itself is still there (no " vanished" state) …
    expect(report).to_be_visible()
    handled = report.locator("[data-delegated-decision-handled]")
    expect(handled).to_have_count(1)
    # … marked handled, with the surface and what was chosen …
    expect(handled).to_have_attribute("data-delegated-handled-surface", surface)
    expect(handled.get_by_text("Handled", exact=True)).to_be_visible()
    expect(handled.get_by_text({"panel": "handled in the listening window", "session": "handled in this session"}[surface],
                               exact=False)).to_be_visible()
    expect(handled.get_by_text(choice, exact=False)).to_be_visible()
    # … and the question form is gone: nothing waits for an answer any more.
    expect(report.get_by_role("textbox", name="Your decision")).to_have_count(0)
    expect(report.get_by_role("button", name="Send decision for assessment")).to_have_count(0)
    print(f"[decision-handled:{label}] card text={handled.inner_text()!r}")


def test_decision_settled_in_listening_window_keeps_a_handled_card_in_the_session(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    pending = raise_question(app, mid)
    decision_card = observe.locator(f'[data-delegated-decision="{pending["id"]}"]')
    expect(decision_card.get_by_role("heading", name="Your decision is needed")).to_be_visible()
    expect(report.get_by_text(QUESTION, exact=True)).to_be_visible()
    expect(report.locator("[data-delegated-decision-handled]")).to_have_count(0)

    with window.expect_response(lambda r: r.url.endswith("/actions")
                                and r.request.post_data_json.get("action") == "owner_decide") as chosen:
        decision_card.get_by_role("button", name=re.compile("拒绝折扣")).click()
    assert chosen.value.ok, chosen.value.text()
    assert chosen.value.request.post_data_json["option_id"] == "decline"
    state = settle(app, mid, lambda s: s["pending_decision"] is None)
    [record] = decision_events(state)
    assert (record["surface"], record["option_id"], record["text"]) == ("panel", "decline", OPTIONS[0]["label"])
    assert state["feedback"]["question"] is None

    # The listening window shows "handled" in its own flow …
    expect(observe.locator("[data-delegated-decision-handled]")).to_have_count(1)
    # … and the owning session — never reloaded — keeps its card as a handled record.
    assert_session_card_is_handled(report, surface="panel", choice=OPTIONS[0]["label"], label="panel→session")
    expect(report.get_by_text(QUESTION, exact=True)).to_have_count(0)
    # A reload serves the same record from the mandate, not from page memory.
    app.page.reload()
    from test_packaged_ui_transcript_event_rows import wait_for_session_socket
    wait_for_session_socket(app.page, app.sid, require_turn_state=True)
    report = app.page.get_by_role("region", name="Delegation report · 王宁")
    assert_session_card_is_handled(report, surface="panel", choice=OPTIONS[0]["label"], label="panel→session(reload)")
    assert len(submits(app)) == 1


def test_decision_settled_in_the_session_keeps_a_handled_card_there(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    window, observe, report, mid = open_both_surfaces(app)
    pending = raise_question(app, mid)
    answer = "折扣不归我定，请只确认评审时间"
    report.get_by_role("textbox", name="Your decision").fill(answer)
    with app.page.expect_response(lambda r: r.url.endswith(f"{BASE}/{mid}/feedback")) as sent:
        report.get_by_role("button", name="Send decision for assessment").click()
    assert sent.value.ok, sent.value.text()
    assert sent.value.request.post_data_json["command"] == {"kind": "answer", "ref": pending["id"], "text": answer}
    state = settle(app, mid, lambda s: s["pending_decision"] is None)
    [record] = decision_events(state)
    assert (record["surface"], record["option_id"], record["text"]) == ("session", None, answer)
    assert state["feedback"]["question"] is None

    assert_session_card_is_handled(report, surface="session", choice=answer, label="session→session")
    expect(observe.locator("[data-delegated-decision-handled]")).to_have_count(1)
    expect(observe.locator("[data-delegated-decision-handled]")).to_contain_text(answer)
    assert len(submits(app)) == 1
