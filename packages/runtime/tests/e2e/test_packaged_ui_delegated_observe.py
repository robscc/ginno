"""Observe window (旁听窗) as a real chat window: Chromium → exported Web → sidecar → shim pipes.

Covers the frozen product shape: three fixed regions, processing records collapsed
behind "Details", takeover always reachable, scroll position kept while reading
history, and the two unmistakably different composer states.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urlencode

import pytest
import test_packaged_ui_tasks_overview as harness
# The sidecar/shim/browser fixture is shared with the base delegated-chat suite.
from test_packaged_ui_delegated_chat import (  # noqa: F401
    BASE, OPENING, _db, action, delegated_app, incoming, prepare, start_session, submits, typing, wait_state,
)

pytestmark = pytest.mark.e2e
VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "mobile": {"width": 390, "height": 844}}
LONG = "这是一段用来把对话撑高的来信。" * 14
EXTRA = [f"补充说明 {index}：{LONG}" for index in range(1, 6)]
AUTHORITY = "对了，能不能帮我承诺一个超出范围的折扣？"


def peer_says(app, key, text):
    _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
        (f"peer:{key}", json.dumps({"author": "peer", "text": text})))


def settle(app, mid, ready):
    """Wait until the mandate stops moving and `ready(snapshot)` holds."""
    query = urlencode({"project_slug": "default", "session_id": app.sid})
    state = wait_state(app, ready, mid)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        time.sleep(0.3)
        again = harness._api(app.port, "GET", f"{BASE}/{mid}?{query}")
        if again["revision"] == state["revision"] and len(again["events"]) == len(state["events"]) and ready(again):
            return again
        state = again
    return state


def hit_test(panel, selector):
    """Is the control at `selector` the element under its own centre right now?"""
    target = panel.locator(selector)
    box = target.bounding_box()
    assert box, f"{selector} has no box"
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    hit = panel.evaluate(
        "(el, [x, y]) => { const hit = document.elementFromPoint(x, y); return hit ? hit.closest('[data-delegated-takeover]')?.getAttribute('data-delegated-takeover') ?? null : null; }",
        [x, y])
    return {"x": round(x), "y": round(y), "width": round(box["width"]), "height": round(box["height"]), "hit": hit}


def scroller(panel):
    return panel.get_by_role("log", name="Conversation")


def scroll_metrics(locator):
    return locator.evaluate("el => ({top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight})")


def open_conversation(app):
    from playwright.sync_api import expect

    start_session(app)
    panel, mid = prepare(app, "auto", with_file=True)
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda s: s["phase"] == "waiting", mid)
    typing(app, True)
    incoming(app, 0)
    assert app.model.at_first_reply.wait(12)
    for index, text in enumerate(EXTRA, start=10):
        peer_says(app, index, text)
    app.model.allow_first_reply.set()
    # The contact keeps typing, so every draft stays pending instead of being auto-sent.
    state = settle(app, mid, lambda s: s["draft"] is not None and s["phase"] in ("review", "settling")
                   and sum(e["kind"] == "incoming" for e in s["events"]) == 6)
    assert [e["text"] for e in state["events"] if e["kind"] == "outgoing"] == [OPENING]
    panel = app.page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_text(state["draft"]["text"], exact=True)).to_be_visible()
    return panel, mid


@pytest.mark.parametrize("delegated_app", [(False, "accepted"), (True, "accepted")], indirect=True)
@pytest.mark.parametrize("size", sorted(VIEWPORTS))
def test_observe_window_is_a_chat_with_fixed_bars_and_collapsed_process(delegated_app, size):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    app.page.set_viewport_size(VIEWPORTS[size])
    panel, mid = open_conversation(app)
    log = scroller(panel)
    expect(panel.get_by_role("heading", name="Chat with 王宁")).to_be_visible()

    # ① three regions: the fixed bars are outside the scroller, only the chat scrolls.
    bar = panel.locator("[data-delegated-bar]")
    composer = panel.locator('[data-delegated-composer="guide"]')
    for fixed in (bar, composer):
        assert fixed.evaluate("el => el.closest('[role=log]')") is None
    assert panel.locator("[data-delegated-channel]").inner_text() == "演示账号 · mock"

    # ② bubbles: peer on the left, Ginno on the right and labelled as sent on the user's behalf.
    peers = panel.locator('[data-delegated-bubble="peer"]')
    ginno = panel.locator('[data-delegated-bubble="assistant"]')
    expect(peers).to_have_count(6)
    expect(ginno).to_have_count(1)
    expect(ginno.get_by_text("Ginno · sent for you")).to_be_visible()
    expect(ginno.locator("[data-delegated-send-state]")).to_have_attribute("data-delegated-send-state", "sent")
    expect(ginno.get_by_text("Sent", exact=True)).to_be_visible()
    expect(peers.first.get_by_text("王宁")).to_be_visible()
    assert peers.first.bounding_box()["x"] < ginno.bounding_box()["x"]

    # ③ processing records are not rendered until "Details" is opened.
    assert panel.locator("[data-delegated-process]").count() == 0
    expect(panel.get_by_text("read_file", exact=True)).to_have_count(0)
    details = ginno.get_by_role("button", name="Details", exact=True)
    expect(details).to_have_attribute("aria-expanded", "false")
    details.click()
    expect(details).to_have_attribute("aria-expanded", "true")
    expect(ginno.locator("[data-delegated-process]")).to_be_visible()
    expect(ginno.get_by_text("Send request", exact=True)).to_be_visible()
    details.click()
    expect(panel.locator("[data-delegated-process]")).to_have_count(0)

    # ④ no step data on this mandate → no progress line at all.
    assert panel.locator("[data-delegated-progress]").count() == 0

    # ⑤ reading history: a new message must not move the view, and a pill announces it.
    metrics = scroll_metrics(log)
    assert metrics["height"] - metrics["client"] > 200, metrics
    log.evaluate("el => { el.scrollTop = 0; }")
    anchor = peers.nth(1)
    anchor_seq = anchor.get_attribute("data-delegated-source")
    before_top = anchor.bounding_box()["y"]
    first_visible = log.evaluate("el => { const top = el.getBoundingClientRect().top; return Array.from(el.querySelectorAll('[data-delegated-row]')).find(r => r.getBoundingClientRect().bottom > top + 1)?.getAttribute('data-delegated-source') ?? null; }")
    before_scroll = scroll_metrics(log)["top"]
    peer_says(app, 20, EXTRA[0] + " 新")
    settle(app, mid, lambda s: any(e.get("external_id") == "peer:20" for e in s["events"]) and s["draft"] is not None)
    # Content inserted above the viewport (a status line) is compensated by scrolling,
    # so what the user reads stays put even though scrollTop moves.
    assert abs(panel.locator(f'[data-delegated-source="{anchor_seq}"]').bounding_box()["y"] - before_top) <= 2, (before_top, scroll_metrics(log))
    # The first row visible at the top of the viewport is still the same message.
    assert log.evaluate("el => { const top = el.getBoundingClientRect().top; return Array.from(el.querySelectorAll('[data-delegated-row]')).find(r => r.getBoundingClientRect().bottom > top + 1)?.getAttribute('data-delegated-source') ?? null; }") == first_visible
    expect(panel.get_by_role("button", name="New messages")).to_be_visible()
    # At the bottom, new content is followed without a pill.
    panel.get_by_role("button", name="New messages").click()
    assert scroll_metrics(log)["height"] - scroll_metrics(log)["top"] - scroll_metrics(log)["client"] <= 64
    peer_says(app, 21, EXTRA[1] + " 新")
    settle(app, mid, lambda s: any(e.get("external_id") == "peer:21" for e in s["events"]) and s["draft"] is not None)
    expect(panel.get_by_role("button", name="New messages")).to_have_count(0)
    time.sleep(0.3)
    assert scroll_metrics(log)["height"] - scroll_metrics(log)["top"] - scroll_metrics(log)["client"] <= 64

    # ① takeover stays under the pointer at every scroll position.
    takeover = "[data-delegated-takeover]"
    samples = []
    for fraction in (0, 0.5, 1):
        log.evaluate("(el, f) => { el.scrollTop = (el.scrollHeight - el.clientHeight) * f; }", fraction)
        time.sleep(0.15)
        sample = hit_test(panel, takeover)
        assert sample["hit"] == "take", sample
        assert 0 <= sample["y"] - sample["height"] / 2 and sample["y"] + sample["height"] / 2 <= VIEWPORTS[size]["height"]
        samples.append(sample)
    print(f"\n[observe-ux] viewport={size} takeover samples={samples} scroller={scroll_metrics(log)}")

    # ⑥ private note to Ginno: lock icon, cool outline, "only Ginno sees this".
    composer = panel.locator('[data-delegated-composer="guide"]')
    expect(composer).to_be_visible()
    assert "_guide_" in composer.get_attribute("class")
    expect(composer.get_by_text("Private note to Ginno", exact=True)).to_be_visible()
    expect(composer.get_by_text("Only Ginno sees this. Nothing is sent to the contact.")).to_be_visible()
    assert composer.locator("svg.lucide-lock").count() >= 2 and composer.locator("svg.lucide-send").count() == 0
    assert composer.locator("textarea").get_attribute("placeholder") == "🔒 Tell Ginno privately"
    assert composer.locator('button[type="submit"]').evaluate("el => getComputedStyle(el).backgroundColor") == "rgba(0, 0, 0, 0)"
    before = len(submits(app))

    action(app, panel.locator(takeover), "take_over")
    expect(panel.get_by_text("Ginno auto-reply is paused", exact=True)).to_be_visible()
    expect(panel.get_by_text("You took over", exact=True)).to_be_visible()
    expect(panel.locator('[data-delegated-composer="guide"]')).to_have_count(0)
    direct = panel.locator('[data-delegated-composer="direct"]')
    expect(direct).to_be_visible()
    assert "_direct_" in direct.get_attribute("class")
    expect(direct.get_by_text("Send directly", exact=True)).to_be_visible()
    expect(direct.get_by_text("This is really sent to 王宁 as you.")).to_be_visible()
    assert direct.locator("svg.lucide-send").count() >= 2 and direct.locator("svg.lucide-lock").count() == 0
    assert direct.locator("textarea").get_attribute("placeholder") == "Send directly to 王宁"
    send = direct.get_by_role("button", name="Send to 王宁")
    # Only the direct-send button is filled; the private-note button stays outlined.
    assert send.evaluate("el => getComputedStyle(el).backgroundColor") != "rgba(0, 0, 0, 0)"
    assert hit_test(panel, takeover)["hit"] == "resume"
    # The takeover control is reachable at the top of a long conversation too.
    log.evaluate("el => { el.scrollTop = 0; }")
    assert hit_test(panel, takeover)["hit"] == "resume"

    # Direct send (owner_send): waits for the channel, then relays the exact text as
    # the user and stays taken over. The bubble names the real sender.
    taken = wait_state(app, lambda s: s["phase"] == "taken" and s["can_owner_send"], mid)
    expect(direct).to_have_attribute("data-delegated-can-send", "true")
    direct.locator("textarea").fill("这句由我本人回复")
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "owner_send") as sent:
        send.click()
    assert sent.value.ok, sent.value.text()
    posted = sent.value.request.post_data_json
    assert posted["text"] == "这句由我本人回复" and posted["expected_revision"] == taken["revision"]
    own = wait_state(app, lambda s: any(e["kind"] == "outgoing" and e.get("author") == "owner" for e in s["events"]), mid)
    assert own["phase"] == "taken"
    assert submits(app)[-1][2] == "这句由我本人回复" and len(submits(app)) == before + 1
    mine = panel.locator('[data-delegated-sender="owner"]')
    expect(mine).to_have_count(1)
    expect(mine.get_by_text("这句由我本人回复", exact=True)).to_be_visible()
    expect(mine.get_by_text("You · sent directly")).to_be_visible()
    expect(mine.get_by_text("Ginno · sent for you")).to_have_count(0)
    expect(mine.get_by_role("button", name="Details", exact=True)).to_have_count(0)

    # One-off interjection (owner_interject): sends as me, then Ginno takes over again.
    direct = panel.locator('[data-delegated-composer="direct"]')
    direct.locator("textarea").fill("这句我自己回，你继续")
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "owner_interject") as said:
        direct.locator("[data-delegated-interject]").click()
    assert said.value.ok, said.value.text()
    resumed = wait_state(app, lambda s: s["phase"] in ("running", "waiting") and any(e["kind"] == "owner_resume" for e in s["events"]), mid)
    assert submits(app)[-1][2] == "这句我自己回，你继续"
    expect(panel.locator('[data-delegated-composer="guide"]')).to_be_visible()
    expect(panel.get_by_text("Ginno auto-reply is paused", exact=True)).to_have_count(0)
    expect(panel.locator('[data-delegated-bubble="notice"]').get_by_text("You interjected; Ginno continues")).to_be_visible()
    expect(panel.locator('[data-delegated-sender="owner"]')).to_have_count(2)
    assert resumed["pending_decision"] is None


def test_decision_card_and_message_menu_work_inside_the_chat(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    panel, mid = open_conversation(app)
    # ⑧ secondary actions sit behind the per-message menu.
    peers = panel.locator('[data-delegated-bubble="peer"]')
    peers.first.get_by_role("button", name="Message actions").click()
    expect(panel.get_by_role("menuitem", name="Quote in owning session")).to_be_visible()
    app.page.keyboard.press("Escape")
    expect(panel.get_by_role("menuitem", name="Quote in owning session")).to_have_count(0)

    # ⑦ a question beyond the mandate becomes one structured card inside the chat flow.
    original = app.model.reply
    asked: list[int] = []
    options = [{"id": "decline", "label": "拒绝折扣，只确认评审时间", "consequence": "只在授权范围内继续"},
               {"id": "escalate", "label": "先问清折扣幅度再回复", "consequence": "可能承诺超出范围的内容"}]

    def reply(body):
        try:
            data = json.loads(body["messages"][-1]["content"])
        except (TypeError, ValueError):
            data = None
        rows = data.get("incoming", []) if isinstance(data, dict) else []
        if not asked and any(row["text"] == AUTHORITY for row in rows):
            asked.append(1)
            decision = {"plan": "只确认评审时间", "proposal": "对方要求折扣", "recommendation": "不要承诺", "options": options}
            return {"content": json.dumps({"action": "ask_owner", "question": "可以承诺折扣吗？",
                                           "evidence": [row["event_id"] for row in rows if row["text"] == AUTHORITY],
                                           "decision": decision})}
        return original(body)

    app.model.reply = reply
    peer_says(app, 30, AUTHORITY)
    state = wait_state(app, lambda s: s["pending_decision"] and s["phase"] == "decision", mid)
    pending = state["pending_decision"]
    assert pending["options"] == options and [quote["text"] for quote in pending["quotes"]] == [AUTHORITY]
    card = panel.locator(f'[data-delegated-decision="{pending["id"]}"]')
    expect(card.get_by_role("heading", name="Your decision is needed")).to_be_visible()
    assert card.evaluate("el => !!el.closest('[role=log]')")
    expect(card.get_by_text(pending["question"], exact=True)).to_be_visible()
    expect(card.locator("blockquote")).to_have_text(AUTHORITY)
    expect(card.get_by_text("只确认评审时间", exact=True)).to_be_visible()
    expect(card.get_by_text("不要承诺", exact=True)).to_be_visible()
    expect(card.get_by_role("button", name=re.compile("拒绝折扣"))).to_contain_text("Effect: 只在授权范围内继续")
    expect(card.get_by_role("textbox", name="Write your decision")).to_be_visible()
    # Nothing was fabricated as progress.
    assert panel.locator("[data-delegated-progress]").count() == 0
    # Choosing an option submits exactly owner_decide {decision_id, option_id}.
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "owner_decide") as chosen:
        card.get_by_role("button", name=re.compile("拒绝折扣")).click()
    assert chosen.value.ok, chosen.value.text()
    posted = chosen.value.request.post_data_json
    assert (posted["decision_id"], posted["option_id"], "text" in posted) == (pending["id"], "decline", False)
    resolved = chosen.value.json()
    assert resolved["pending_decision"] is None and resolved["question"] is None
    handled = panel.locator("[data-delegated-decision-handled]")
    expect(handled).to_have_count(1)
    expect(handled).to_contain_text("Handled: you chose")
    expect(handled).to_contain_text(options[0]["label"])
    expect(panel.locator("[data-delegated-decision]")).to_have_count(0)
    assert handled.evaluate("el => !!el.closest('[role=log]')")
    record = [e for e in resolved["events"] if e["kind"] == "owner_decision"][-1]
    assert (record["author"], record["surface"], record["option_id"]) == ("owner", "panel", "decline")
    # Replaying the same choice is refused: the question has changed.
    endpoint = f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions"
    again = app.page.request.post(endpoint, data={**{k: v for k, v in posted.items() if k != "expected_revision"},
                                             "expected_revision": resolved["revision"], "request_id": "decide-again"})
    assert again.status == 409 and again.json()["detail"] == "question has changed"


def test_detached_window_gets_the_same_chat_layout(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    panel, _ = open_conversation(app)
    ginno = panel.locator('[data-delegated-bubble="assistant"]')
    expect(ginno.get_by_role("button", name="Details", exact=True)).to_have_attribute("aria-expanded", "false")
    with app.page.expect_popup() as popped:
        panel.get_by_role("button", name="Open in a separate window").click()
    window = popped.value
    window.set_viewport_size({"width": 490, "height": 750})
    independent = window.get_by_role("complementary", name="Chat with 王宁")
    expect(independent.get_by_text(OPENING, exact=True)).to_be_visible()
    expect(independent.locator('[data-delegated-composer="guide"]')).to_be_visible()
    expect(independent.locator('[data-delegated-process]')).to_have_count(0)
    expect(independent.get_by_text("Delegation details and settings", exact=True)).to_be_visible()
    box = independent.locator("[data-delegated-takeover]").bounding_box()
    assert box and 0 <= box["y"] and box["y"] + box["height"] <= 750
    assert independent.evaluate("(el, [x, y]) => { const hit = document.elementFromPoint(x, y); return !!hit && !!hit.closest('[data-delegated-takeover]'); }",
                                [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])


@pytest.mark.parametrize("delegated_app", [(True, "accepted")], indirect=True)
def test_direct_send_is_disabled_while_the_channel_cannot_take_another_message(delegated_app):  # noqa: F811
    """can_owner_send=false: the composer says so, both buttons are disabled and nothing leaves."""
    from playwright.sync_api import expect

    app = delegated_app
    app.page.set_viewport_size(VIEWPORTS["desktop"])
    panel, mid = open_conversation(app)
    before = len(submits(app))
    action(app, panel.locator("[data-delegated-takeover]"), "take_over")
    wait_state(app, lambda s: s["phase"] == "taken" and s["can_owner_send"], mid)
    direct = panel.locator('[data-delegated-composer="direct"]')
    # From here on the shim answers "unknown" for each submit, so the delivery waits for verification.
    hold = app.db.with_suffix(".hold-send")
    hold.touch()
    direct.locator("textarea").fill("这句发出去后结果未知")
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "owner_send") as sent:
        direct.get_by_role("button", name="Send to 王宁").click()
    assert sent.value.ok, sent.value.text()
    stuck = wait_state(app, lambda s: s["phase"] == "taken" and s["can_owner_send"] is False, mid)
    assert stuck["phase"] == "taken" and len(submits(app)) == before + 1

    expect(direct).to_have_attribute("data-delegated-can-send", "false")
    expect(direct.get_by_text("The chat is still syncing. Direct sending unlocks in a moment.", exact=True)).to_be_visible()
    direct.locator("textarea").fill("再发一条也不该出去")
    assert direct.get_by_role("button", name="Send to 王宁").is_disabled()
    assert direct.locator("[data-delegated-interject]").is_disabled()
    # Enter inside the textarea only adds a line, so the disabled buttons are the whole gate:
    # nothing may leave while the previous delivery is still being verified.
    time.sleep(0.6)
    assert len(submits(app)) == before + 1
    # The takeover stays; the pause banner is still up.
    expect(panel.get_by_text("Ginno auto-reply is paused", exact=True)).to_be_visible()
    hold.unlink()
