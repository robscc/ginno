"""Progress card in the OWNING session's chat flow + bubble time: Chromium → exported Web → sidecar → shim pipes.

Covers the frozen P1 shape against the real backend contract (feat/delegated-inbox-api):
one card per started delegation that updates in place from `snapshot.progress` (no new
conversation message), quiet unless `pending_decision` / an anomaly / closure shows up,
three actions reachable without scrolling at 1440×900 and 390×844, takeover through the
existing `take_over` action, and bubble stamps from `events[].at` (HH:mm today, month-day
earlier, `#seq` when the record has no clock).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
import test_packaged_ui_tasks_overview as harness
# The sidecar/shim/browser fixture is shared with the base delegated-chat suite.
from test_packaged_ui_delegated_chat import (  # noqa: F401
    BASE, EARLY, OPENING, _db, action, delegated_app, incoming, open_creation, prepare, start_session, submits, typing,
    wait_state,
)

pytestmark = pytest.mark.e2e
VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "mobile": {"width": 390, "height": 844}}
PEER_ASK = "Could we also book the room?"
PEER_PROPOSAL = "Could we do 5 pm instead?"
CARD = '[data-testid="delegated-progress-card"]'
STAMP_TIME = re.compile(r"^\d{2}:\d{2}$")


def card_view(page):
    card = page.locator(CARD)
    return {
        "cards": card.count(),
        "revision": card.get_attribute("data-delegated-card-revision"),
        "alert": card.get_attribute("data-delegated-card-alert"),
        "alerts_in_card": card.locator('[role="alert"]').count(),
        "live_in_card": card.locator("[aria-live], [role=status]").count(),
        "bubbles": page.locator("[data-chat-scroll] [data-message-bubble]").count(),
    }


def history_count(app):
    history = harness._api(app.port, "GET", f"/api/sessions/{app.sid}/history")
    return len(history["messages"])


def at_least(view, revision):
    """The card never goes back, but it may already be ahead of the API state the test just read."""
    return view["revision"] is not None and int(view["revision"]) >= int(revision)


def wait_card(page, test, timeout=15):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = card_view(page)
        if test(last):
            return last
        time.sleep(0.05)
    pytest.fail(f"Progress card did not reach the requested view: {last}")


def wait_text(page, text):
    from playwright.sync_api import expect

    expect(page.locator(CARD).get_by_text(text, exact=True)).to_be_visible(timeout=12_000)


def hit(page, selector):
    """Is the control at `selector` the element under its own centre right now (no scrolling here)?"""
    box = page.locator(selector).bounding_box()
    assert box, f"{selector} has no box"
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    found = page.evaluate(
        "([x, y]) => { const el = document.elementFromPoint(x, y); return el ? el.closest('[data-delegated-card-action]')?.getAttribute('data-delegated-card-action') ?? null : null; }",
        [x, y])
    return {"x": round(x), "y": round(y), "w": round(box["width"]), "h": round(box["height"]), "hit": found}


def hit_all(page, size):
    """Scroll the card into view once; then all three actions must be under the pointer inside the viewport."""
    page.locator(CARD).scroll_into_view_if_needed()
    time.sleep(0.2)
    scroller = page.locator("[data-chat-scroll]").evaluate("el => el.scrollTop")
    samples = {}
    for name in ("observe", "guide", "takeover"):
        sample = hit(page, f'[data-delegated-card-action="{name}"]')
        assert sample["hit"] == name, (name, sample)
        assert 0 <= sample["y"] - sample["h"] / 2 and sample["y"] + sample["h"] / 2 <= VIEWPORTS[size]["height"], (name, sample)
        assert sample["x"] - sample["w"] / 2 >= 0 and sample["x"] + sample["w"] / 2 <= VIEWPORTS[size]["width"], (name, sample)
        samples[name] = sample
    assert page.locator("[data-chat-scroll]").evaluate("el => el.scrollTop") == scroller, "hit test needed scrolling"
    return samples


def peer_says(app, key, text):
    _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
        (f"peer:{key}", json.dumps({"author": "peer", "text": text})))


def start_automatic(app):
    """Full-auto delegation (as in test_automatic_delegation_…): started at once, so the card shows up right away."""
    from playwright.sync_api import expect

    page = app.page
    start_session(app, with_history=True)  # one real conversation message, so "no new message" is meaningful
    assert page.locator(CARD).count() == 0
    form = open_creation(page)
    form.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    form.get_by_label("Goal and completion criteria").fill("Confirm the review time and meeting link")
    form.get_by_label("What Ginno may discuss or promise").fill("Only scheduling. Ask me for a different time.")
    form.get_by_label("Sending mode").select_option("full_auto")
    form.locator('input[type="datetime-local"]').fill((datetime.now() + timedelta(hours=5)).isoformat(timespec="minutes"))
    form.locator("details", has_text="More settings").first.locator("summary").click()
    # The reply model reads the agenda file before answering; without a path it would fail.
    form.get_by_label("File path").fill(str(app.agenda))
    form.get_by_role("button", name="Add path").click()
    form.get_by_role("checkbox", name="Allow a free/busy check for this DingTalk account").check()
    with page.expect_response(lambda response: response.url.endswith(BASE) and response.request.method == "POST") as created:
        form.get_by_role("button", name="Review automatic authorization").click()
    assert created.value.ok, created.value.text()
    mid = created.value.json()["id"]
    panel = page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_role("heading", name="Authorize this automatic delegation")).to_be_visible()
    action(app, panel.get_by_role("button", name="Authorize and start"), "authorize_automatic")
    state = wait_state(app, lambda s: s["phase"] == "waiting" and any(e["kind"] == "outgoing" for e in s["events"]), mid)
    # Let the reply model through its first reply; full-auto then sends it without asking.
    app.model.allow_first_reply.set()
    page.get_by_role("button", name="Close delegated chats").click()
    expect(page.get_by_role("complementary", name="Chat with 王宁")).to_have_count(0)
    return mid, state


@pytest.mark.parametrize("delegated_app", [(False, "full_auto"), (True, "full_auto")], indirect=True)
@pytest.mark.parametrize("size", sorted(VIEWPORTS))
def test_progress_card_updates_in_place_and_calls_for_attention_only_when_needed(delegated_app, size):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    page.set_viewport_size(VIEWPORTS[size])
    mid, first = start_automatic(app)
    assert first["progress"] == {"steps": [{"key": "open", "state": "done"}, {"key": "finish", "state": "todo"}],
                                 "latest_reply": OPENING}
    assert all(isinstance(e.get("at"), str) for e in first["events"])

    # ① Started: one card with contact, goal, the backend's steps and the latest line. Quiet.
    view = wait_card(page, lambda v: v["cards"] == 1 and v["alert"] is None and at_least(v, first["revision"]))
    card = page.locator(CARD)
    expect(card.get_by_text("王宁", exact=False)).to_be_visible()
    expect(card.get_by_text("Confirm the review time and meeting link", exact=False)).to_be_visible()
    wait_text(page, "First message sent")
    expect(card.get_by_text("Still running — will report back", exact=True)).to_be_visible()
    expect(card.locator('[data-delegated-card-step="done"]')).to_have_count(1)
    expect(card.locator('[data-delegated-card-step="todo"]')).to_have_count(1)
    expect(card.get_by_text(OPENING, exact=False)).to_be_visible()
    messages = history_count(app)
    assert messages >= 1
    quiet_1 = card_view(page)
    assert quiet_1["alerts_in_card"] == 0 and quiet_1["live_in_card"] == 0, quiet_1

    # ② The contact replies and Ginno answers: steps and the latest line change on the same card,
    #    no alert, no new conversation message.
    peer_says(app, "room", PEER_ASK)
    seen = wait_state(app, lambda s: sum(e["kind"] == "outgoing" for e in s["events"]) == 2
                      and any(step["key"] == "peer_reply" for step in s["progress"]["steps"])
                      and s["progress"]["latest_reply"] == EARLY, mid)
    assert seen["phase"] in ("waiting", "running", "settling") and seen["pending_decision"] is None, seen["phase"]
    quiet_2 = wait_card(page, lambda v: at_least(v, seen["revision"]) and v["cards"] == 1)
    wait_text(page, "The contact has replied")
    expect(card.get_by_text(EARLY, exact=False)).to_be_visible()
    expect(card.get_by_text(OPENING, exact=False)).to_have_count(0)
    assert quiet_2["alert"] is None and quiet_2["alerts_in_card"] == 0, quiet_2
    assert quiet_2["bubbles"] == quiet_1["bubbles"], (quiet_1, quiet_2)
    assert history_count(app) == messages, "the card must not add conversation messages"

    # ③ The three actions are all under the pointer without scrolling at this viewport.
    samples = hit_all(page, size)

    # ④ "Listen in" opens the observe window; "Add a note" is the existing private `guide` action.
    page.locator('[data-delegated-card-action="observe"]').click()
    expect(page.get_by_role("complementary", name="Chat with 王宁")).to_be_visible()
    page.get_by_role("button", name="Close delegated chats").click()
    card.scroll_into_view_if_needed()
    page.locator('[data-delegated-card-action="guide"]').click()
    form = card.locator("[data-delegated-card-guide]")
    expect(form).to_be_visible()
    form.locator("textarea").fill("Only confirm the time; leave the room to me.")
    action(app, form.locator('button[type="submit"]'), "guide")
    guided = wait_state(app, lambda s: any(e["kind"] == "private" and "Only confirm the time" in e["text"] for e in s["events"]), mid)
    assert guided["pending_decision"] is None
    expect(card.get_by_text("Sent to Ginno privately. The delegated chat keeps running.", exact=True)).to_be_visible()
    assert all("Only confirm the time" not in (row[2] or "") for row in submits(app)), "a private note is never sent to the contact"
    wait_card(page, lambda v: at_least(v, guided["revision"]))
    assert card_view(page)["alert"] is None

    # ⑤ A question awaiting the owner → one prominent banner, still no new message.
    peer_says(app, "five", PEER_PROPOSAL)
    asked = wait_state(app, lambda s: s["pending_decision"] is not None, mid)
    assert asked["progress"]["steps"] == [{"key": "open", "state": "done"}, {"key": "peer_reply", "state": "done"},
                                          {"key": "decision", "state": "blocked"}, {"key": "finish", "state": "todo"}]
    alert = wait_card(page, lambda v: v["alert"] == "decision" and at_least(v, asked["revision"]))
    assert alert["alerts_in_card"] == 1 and alert["cards"] == 1, alert
    expect(card.get_by_text("Needs your decision", exact=True)).to_be_visible()
    wait_text(page, "Waiting for your decision")
    assert alert["bubbles"] == quiet_1["bubbles"] and history_count(app) == messages, alert
    samples_alert = hit_all(page, size)

    # ⑥ Takeover goes through the existing take_over action; a taken-over chat is quiet again.
    action(app, card.locator('[data-delegated-card-action="takeover"]'), "take_over")
    taken = wait_state(app, lambda s: s["phase"] == "taken", mid)
    after = wait_card(page, lambda v: at_least(v, taken["revision"]) and v["alert"] is None)
    expect(card.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    expect(card.get_by_text("Paused for now", exact=True)).to_be_visible()
    assert after["cards"] == 1 and after["bubbles"] == quiet_1["bubbles"] and history_count(app) == messages, after
    print(f"\n[progress-card] viewport={size} hits={samples} alert_hits={samples_alert} bubbles={quiet_1['bubbles']}→{after['bubbles']} "
          f"history={messages}→{history_count(app)} revisions={view['revision']}→{quiet_2['revision']}→{alert['revision']}→{after['revision']}")


@pytest.mark.parametrize("delegated_app", [(True, "unknown")], indirect=True)
def test_progress_card_flags_an_unverified_delivery_as_an_anomaly(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    start_session(app)
    panel, mid = prepare(app, "auto")
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda s: s["phase"] == "unknown", mid)
    page.get_by_role("button", name="Close delegated chats").click()
    card = page.locator(CARD)
    alert = wait_card(page, lambda v: v["cards"] == 1 and v["alert"] == "error")
    assert alert["alerts_in_card"] == 1, alert
    expect(card.get_by_text("Could not confirm a message was delivered. Please verify it.", exact=True)).to_be_visible()
    expect(card.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    print(f"\n[progress-card-anomaly] viewport=mobile alert={alert}")


def _runtime_db(app):
    path = app.db.parent / "ginno" / "delegated-chat.sqlite3"
    assert path.exists(), path
    return path


def set_event_times(app, mid, at_by_seq):
    """Rewrite `at` on recorded events: the backend writes ISO 8601 with the timezone; records written
    before the field existed (or directly through the store) carry null."""
    with sqlite3.connect(_runtime_db(app), timeout=5) as db:
        for seq, at in at_by_seq.items():
            value = json.loads(db.execute("SELECT value FROM events WHERE mandate=? AND seq=?", (mid, seq)).fetchone()[0])
            value["at"] = at.isoformat(timespec="seconds") if at else None
            db.execute("UPDATE events SET value=? WHERE mandate=? AND seq=?", (json.dumps(value, ensure_ascii=False), mid, seq))


def stamps(container):
    rows = container.locator("[data-delegated-bubble]")
    out = {}
    seen = {}
    for index in range(rows.count()):
        row = rows.nth(index)
        stamp = row.locator("[data-delegated-stamp]").first
        bubble = row.get_attribute("data-delegated-bubble")
        seen[bubble] = seen.get(bubble, -1) + 1
        out[f"{bubble}#{seen[bubble]}"] = (
            stamp.get_attribute("data-delegated-stamp"), stamp.inner_text().replace("\u202f", " "))
    return out


@pytest.mark.parametrize("delegated_app", [(False, "accepted")], indirect=True)
def test_bubbles_show_time_of_day_today_month_day_earlier_and_sequence_without_clock(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    start_session(app)
    panel, mid = prepare(app, "auto", with_file=True)
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda s: s["phase"] == "waiting" and any(e["kind"] == "outgoing" for e in s["events"]), mid)
    typing(app, True)
    app.model.allow_first_reply.set()
    incoming(app, 0)
    incoming(app, 1)
    state = wait_state(app, lambda s: sum(e["kind"] == "incoming" for e in s["events"]) == 2, mid)
    # Real backend records: every event carries an ISO 8601 `at`.
    assert all(isinstance(e.get("at"), str) and e["at"].endswith("+00:00") for e in state["events"]), state["events"]
    outgoing = [e["seq"] for e in state["events"] if e["kind"] == "outgoing"]
    peer_seqs = [e["seq"] for e in state["events"] if e["kind"] == "incoming"]
    earlier = datetime.now(timezone.utc).astimezone() - timedelta(days=10)
    set_event_times(app, mid, {peer_seqs[0]: earlier, peer_seqs[1]: None})
    # A third record makes the panel refetch everything through delegated_chat.updated.
    incoming(app, 2)
    state = wait_state(app, lambda s: sum(e["kind"] == "incoming" for e in s["events"]) == 3, mid)
    third = [e["seq"] for e in state["events"] if e["kind"] == "incoming"][-1]
    by_seq = {e["seq"]: e.get("at") for e in state["events"]}
    assert by_seq[peer_seqs[0]] is not None and by_seq[peer_seqs[1]] is None and by_seq[third] is not None
    panel = page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.locator('[data-delegated-bubble="peer"]')).to_have_count(3)
    expect(panel.locator('[data-delegated-bubble="assistant"]')).to_have_count(1)
    embedded = stamps(panel)
    assert embedded["assistant#0"][0] == "time" and STAMP_TIME.match(embedded["assistant#0"][1]), embedded
    assert embedded["peer#0"][0] == "date", embedded
    assert embedded["peer#0"][1] in (f"{earlier.strftime('%b')} {earlier.day}", f"{earlier.month}/{earlier.day}",
                                      f"{earlier.month}月{earlier.day}日"), embedded
    assert embedded["peer#1"] == ("seq", f"#{peer_seqs[1]}"), embedded
    assert embedded["peer#2"][0] == "time" and STAMP_TIME.match(embedded["peer#2"][1]), embedded
    # The detached window renders the same timeline with the same stamps.
    with page.expect_popup() as event:
        panel.get_by_role("button", name="Open in a separate window").click()
    child = event.value
    independent = child.get_by_role("complementary", name="Chat with 王宁")
    expect(independent.locator('[data-delegated-bubble="peer"]')).to_have_count(3)
    detached = stamps(independent)
    # The pending draft is a "candidate" row in one surface and not yet in the other; the sent bubbles must match.
    shared = {key: value for key, value in embedded.items() if key.startswith(("assistant#", "peer#"))}
    assert {key: detached.get(key) for key in shared} == shared, (embedded, detached)
    print(f"\n[stamps] embedded={embedded} detached_equal=True")
