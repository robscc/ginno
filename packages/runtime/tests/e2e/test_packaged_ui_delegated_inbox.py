"""Global delegated-chat inbox (feat/delegated-inbox): Chromium → exported Web → sidecar → shim pipes.

Covers the frozen product shape: two mandates created in two different sessions show up in one
list with their owning session; the sidebar badge equals the "needs me" count; a decision can be
handled right in the inbox and shows as handled in the owning session; take-over / end act on the
mandate's own session; the entry and the row buttons are hit-testable at 1440×900 and 390×844;
no mandates → one line of guidance.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from test_packaged_ui_a13_shell_nav import footer_entry
import test_packaged_ui_tasks_overview as harness
# The sidecar/shim/browser fixture is shared with the base delegated-chat suite.
from test_packaged_ui_delegated_chat import (  # noqa: F401
    BASE, OPENING, action, delegated_app, open_creation, open_delegations, start_session, wait_state,
)
from test_packaged_ui_transcript_event_rows import open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e
VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "mobile": {"width": 390, "height": 844}}
AUTHORITY = "对了，能不能帮我承诺一个超出范围的折扣？"
INBOX_URL_RE = re.compile(r"/api/delegated-chat/inbox\?")


def host(sid):
    return {"project_slug": "default", "session_id": sid}


def inbox_api(app):
    return harness._api(app.port, "GET", f"{BASE}/inbox?project_slug=default")


def open_inbox(app, size):
    """Reach the inbox through the sidebar entry, like a user would, at the given viewport."""
    from playwright.sync_api import expect

    app.page.set_viewport_size(VIEWPORTS[size])
    if size == "mobile":
        # Narrow layouts hide the sidebar behind the "Sessions" pane switch on the workspace.
        app.page.goto(app.url_root, wait_until="load")
        app.page.get_by_role("button", name="Sessions", exact=True).click()
    entry = footer_entry(app.page, "/delegated-inbox")
    expect(entry).to_be_visible()
    entry.click()
    expect(app.page).to_have_url(re.compile(r"/delegated-inbox$"))
    view = app.page.locator("[data-delegated-inbox]")
    expect(view).to_be_visible()
    return view


def hit(page, selector):
    """Is the control at `selector` the element under its own centre right now?"""
    target = page.locator(selector).first
    box = target.bounding_box()
    assert box, f"{selector} has no box"
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    matched = page.evaluate(
        "([sel, x, y]) => { const hit = document.elementFromPoint(x, y); return !!hit && !!hit.closest(sel); }",
        [selector, x, y])
    return {"x": round(x), "y": round(y), "width": round(box["width"]), "height": round(box["height"]), "hit": matched}


def counts(view):
    return {bucket: int(view.locator(f'[data-delegated-inbox-count="{bucket}"]').inner_text())
            for bucket in ("action", "active", "done") if view.locator(f'[data-delegated-inbox-count="{bucket}"]').count()}


def bring_to_decision(app, mid):
    """Patch the model so the contact's next message becomes a structured question for the owner."""
    original = app.model.reply
    asked: list[int] = []

    def reply(body):
        try:
            data = json.loads(body["messages"][-1]["content"])
        except (TypeError, ValueError):
            data = None
        rows = data.get("incoming", []) if isinstance(data, dict) else []
        if not asked and any(row["text"] == AUTHORITY for row in rows):
            asked.append(1)
            decision = {"plan": "只确认评审时间", "options": [
                {"id": "decline", "label": "拒绝折扣", "consequence": "只在授权范围内继续"},
                {"id": "escalate", "label": "先问清折扣幅度", "consequence": "可能承诺超出范围的内容"}]}
            return {"content": json.dumps({"action": "ask_owner", "question": "可以承诺折扣吗？",
                                           "evidence": [row["event_id"] for row in rows if row["text"] == AUTHORITY],
                                           "decision": decision})}
        return original(body)

    app.model.reply = reply
    # Let the first draft go out and the contact answer; then the authority question lands.
    app.model.allow_first_reply.set()
    from test_packaged_ui_delegated_observe import peer_says
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = harness._api(app.port, "GET", f"{BASE}/{mid}?{urlencode(host(app.sid))}")
        if any(e["kind"] == "incoming" for e in state["events"]) and state["phase"] not in ("ready", "preparing"):
            break
        time.sleep(0.2)
    peer_says(app, 40, AUTHORITY)
    return wait_state(app, lambda s: s["pending_decision"] and s["phase"] == "decision", mid)


def running_mandate(app, sid, instance="mock"):
    """Open `sid` in the page and create + start one mandate there on shim `instance`; returns its id.

    Two mandates at once need two shim instances: a binding is held per (instance, binding_ref)."""
    from playwright.sync_api import expect

    if app.sid != sid or not app.page.url.rstrip("/").endswith(str(app.port)):
        app.sid = sid
        open_session(app.page, app.port, sid)
        wait_for_session_socket(app.page, sid, require_turn_state=True)
    panel = open_creation(app.page)
    panel.get_by_label("Contact and sending account").select_option(label=f"王宁 · 演示账号 · {instance}")
    panel.get_by_label("Goal and completion criteria").fill("Confirm review time and room")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    panel.get_by_label("Sending mode").select_option("auto")
    with app.page.expect_response(lambda r: r.url.endswith(BASE) and r.request.method == "POST") as result:
        panel.get_by_role("button", name="Draft first message").click()
    assert result.value.ok, result.value.text()
    mandate = result.value.json()
    assert (mandate["session_id"], mandate["instance_id"]) == (sid, instance)
    panel = app.page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_text(OPENING, exact=True)).to_be_visible(timeout=12_000)
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda s: s["phase"] == "waiting", mandate["id"])
    return mandate["id"]


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ["mock2"])], indirect=True)
def test_inbox_lists_mandates_across_sessions_and_acts_on_their_own_session(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    app.url_root = f"http://127.0.0.1:{app.port}/"
    sid_a = app.sid
    start_session(app)
    mid_a = running_mandate(app, sid_a)
    decision = bring_to_decision(app, mid_a)
    sid_b = harness._api(app.port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(app.workspace), "title": "Second conversation",
    })["id"]
    mid_b = running_mandate(app, sid_b, instance="mock2")

    # ── the inbox: both mandates, each labelled with its owning session ────────────────
    inbox_requests: list[str] = []
    app.page.on("request", lambda r: inbox_requests.append(r.url) if INBOX_URL_RE.search(r.url) else None)
    view = open_inbox(app, "desktop")
    row_a = view.locator(f'[data-delegated-inbox-row="{mid_a}"]')
    row_b = view.locator(f'[data-delegated-inbox-row="{mid_b}"]')
    expect(row_a).to_have_attribute("data-delegated-session", sid_a)
    expect(row_b).to_have_attribute("data-delegated-session", sid_b)
    expect(row_a.get_by_text("王宁", exact=True)).to_be_visible()
    expect(row_a.get_by_text("Confirm review time and room", exact=True)).to_be_visible()
    expect(row_a.locator("[data-delegated-inbox-why]")).to_have_text("· A decision is waiting for you")
    expect(row_a.locator("[data-delegated-inbox-time]")).not_to_have_text("")
    # Grouping: A waits on a decision → "needs me"; B just runs → "in progress".
    assert row_a.get_attribute("data-delegated-bucket") == "action"
    assert row_b.get_attribute("data-delegated-bucket") == "active"
    assert counts(view) == {"action": 1, "active": 1, "done": 0}
    server = inbox_api(app)
    assert {row["id"]: row["bucket"] for row in server["items"]} == {mid_a: "action", mid_b: "active"}
    assert {row["id"]: row["session_id"] for row in server["items"]} == {mid_a: sid_a, mid_b: sid_b}
    # Badge = "needs me" count.
    expect(footer_entry(app.page, "/delegated-inbox")).to_be_visible()
    badge = app.page.locator("[data-delegated-inbox-nav] [data-delegated-inbox-badge]")
    expect(badge).to_have_text("1")

    # Entry + every row button hit-test at 1440×900.
    samples = {"entry": hit(app.page, "[data-delegated-inbox-nav]")}
    app.page.keyboard.press("Escape")
    for name in ("observe", "decide", "take_over", "end-confirm"):
        samples[name] = hit(app.page, f'[data-delegated-inbox-row="{mid_a}"] [data-delegated-inbox-action="{name}"]')
    assert all(sample["hit"] for sample in samples.values()), samples
    print(f"\n[inbox] viewport=desktop hits={samples}")

    # ── open the observe window for A: it is A's own window (A's session in the URL) ─────
    with app.page.expect_popup() as popped:
        row_a.locator('[data-delegated-inbox-action="observe"]').click()
    window = popped.value
    window.wait_for_load_state()
    query = parse_qs(urlparse(window.url).query)
    assert (query["session_id"], query["mandate_id"]) == ([sid_a], [mid_a]), window.url
    window.close()

    # ── handle the decision here: owner_decide with A's session; A leaves "needs me" ─────
    row_a.locator('[data-delegated-inbox-action="decide"]').click()
    card = row_a.locator(f'[data-delegated-decision="{decision["pending_decision"]["id"]}"]')
    expect(card.get_by_role("heading", name="Your decision is needed")).to_be_visible()
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "owner_decide") as chosen:
        card.get_by_role("button", name=re.compile("拒绝折扣")).click()
    assert chosen.value.ok, chosen.value.text()
    posted = chosen.value.request.post_data_json
    assert (posted["session_id"], posted["decision_id"], posted["option_id"], "text" in posted) == (
        sid_a, decision["pending_decision"]["id"], "decline", False)
    assert posted["project_slug"] == "default" and posted["expected_revision"] == decision["revision"]
    # The inbox re-groups once the event arrives (no polling: the next inbox GET is the refresh).
    expect(view.locator(f'[data-delegated-inbox-row="{mid_a}"]')).to_have_attribute("data-delegated-bucket", "active", timeout=10_000)
    expect(view.locator(f'[data-delegated-inbox-row="{mid_a}"] [data-delegated-inbox-action="decide"]')).to_have_count(0)
    expect(footer_entry(app.page, "/delegated-inbox")).to_be_visible()
    expect(badge).to_have_count(0)
    app.page.keyboard.press("Escape")
    assert counts(view) == {"action": 0, "active": 2, "done": 0}
    # …and the owning session sees the same question as handled.
    after = harness._api(app.port, "GET", f"{BASE}/{mid_a}?{urlencode(host(sid_a))}")
    assert after["pending_decision"] is None and after["phase"] != "decision"
    record = [e for e in after["events"] if e["kind"] == "owner_decision"][-1]
    assert (record["surface"], record["option_id"]) == ("panel", "decline")
    # The mandate still belongs to A: reading it through B is refused by the server.
    wrong = app.page.request.get(f"http://127.0.0.1:{app.port}{BASE}/{mid_a}?{urlencode(host(sid_b))}")
    assert wrong.status == 404

    # ── take over B: take_over with B's session; snapshot phase=taken ──────────────────
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "take_over") as taken:
        row_b.locator('[data-delegated-inbox-action="take_over"]').click()
    assert taken.value.ok, taken.value.text()
    assert taken.value.request.post_data_json["session_id"] == sid_b
    assert taken.value.json()["phase"] == "taken"
    assert harness._api(app.port, "GET", f"{BASE}/{mid_b}?{urlencode(host(sid_b))}")["phase"] == "taken"
    expect(view.locator(f'[data-delegated-inbox-row="{mid_b}"] [data-delegated-inbox-action="take_over"]')).to_have_count(0, timeout=10_000)

    # ── end B: two-step confirm, `end` with B's session; lands in "Completed", still B's ──
    row_b.locator('[data-delegated-inbox-action="end-confirm"]').click()
    with app.page.expect_response(lambda r: r.url.endswith("/actions")
                                  and r.request.post_data_json.get("action") == "end") as ended:
        row_b.locator('[data-delegated-inbox-action="end"]').click()
    assert ended.value.ok, ended.value.text()
    assert ended.value.request.post_data_json["session_id"] == sid_b
    expect(view.locator(f'[data-delegated-inbox-row="{mid_b}"]')).to_have_attribute("data-delegated-bucket", "done", timeout=10_000)
    expect(view.locator(f'[data-delegated-inbox-row="{mid_b}"]')).to_have_attribute("data-delegated-session", sid_b)
    expect(row_b.locator('[data-delegated-inbox-action="take_over"]')).to_have_count(0)
    assert counts(view) == {"action": 0, "active": 1, "done": 1}
    final = harness._api(app.port, "GET", f"{BASE}/{mid_b}?{urlencode(host(sid_b))}")
    assert final["phase"] == "finished" and final["session_id"] == sid_b

    # ── clicking the row jumps to the owning session ───────────────────────────────────
    row_a.locator("[data-delegated-inbox-open]").click()
    expect(app.page).to_have_url(re.compile(r":\d+/$"))
    wait_for_session_socket(app.page, sid_a, require_turn_state=True)
    # The sidebar marks A (the owning session, not the one we came from) as the open one,
    # and A's own "Delegated chats" button is up with its mandate.
    current = app.page.locator('#workspace-sessions [aria-current="page"]')
    expect(current).to_contain_text("Existing review conversation")
    open_delegations(app.page)

    # Refresh discipline: inbox GETs only on entry + one per action/event — never on a timer.
    time.sleep(3)
    before_idle = len(inbox_requests)
    time.sleep(6)
    assert len(inbox_requests) == before_idle, inbox_requests[before_idle:]
    print(f"[inbox] inbox GETs total={len(inbox_requests)} (no growth over 6s idle)")


@pytest.mark.parametrize("delegated_app", [(True, "accepted")], indirect=True)
def test_inbox_entry_and_row_buttons_are_reachable_on_a_narrow_screen(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    app.url_root = f"http://127.0.0.1:{app.port}/"
    sid_a = app.sid
    start_session(app)
    mid_a = running_mandate(app, sid_a)
    bring_to_decision(app, mid_a)
    app.page.set_viewport_size(VIEWPORTS["mobile"])
    # Sidebar on a narrow screen lives behind the "Sessions" pane switch.
    app.page.get_by_role("button", name="Sessions", exact=True).click()
    entry = footer_entry(app.page, "/delegated-inbox")
    expect(entry).to_be_visible()
    entry_sample = hit(app.page, "[data-delegated-inbox-nav]")
    assert entry_sample["hit"], entry_sample
    entry.click()
    expect(app.page).to_have_url(re.compile(r"/delegated-inbox$"))
    view = app.page.locator("[data-delegated-inbox]")
    row = view.locator(f'[data-delegated-inbox-row="{mid_a}"]')
    expect(row).to_be_visible()
    samples = {"entry": entry_sample}
    for name in ("observe", "decide", "take_over", "end-confirm"):
        button = row.locator(f'[data-delegated-inbox-action="{name}"]')
        button.scroll_into_view_if_needed()
        samples[name] = hit(app.page, f'[data-delegated-inbox-row="{mid_a}"] [data-delegated-inbox-action="{name}"]')
        assert samples[name]["hit"], (name, samples[name])
        assert samples[name]["x"] >= 0 and samples[name]["x"] <= 390 and samples[name]["y"] <= 844, samples[name]
    # Buttons wrap instead of overflowing the 390px viewport.
    assert row.locator("[data-delegated-inbox-actions]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    print(f"\n[inbox] viewport=mobile hits={samples}")


@pytest.mark.parametrize("delegated_app", [(False, "accepted")], indirect=True)
def test_inbox_is_empty_with_one_line_of_guidance(delegated_app):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    app.url_root = f"http://127.0.0.1:{app.port}/"
    start_session(app)
    assert inbox_api(app)["items"] == []
    view = open_inbox(app, "desktop")
    expect(view.locator("[data-delegated-inbox-empty]")).to_be_visible()
    expect(view.get_by_text("No delegated chats yet", exact=True)).to_be_visible()
    expect(view.get_by_text(re.compile("tell Ginno in one sentence"))).to_be_visible()
    expect(view.locator("[data-delegated-inbox-row]")).to_have_count(0)
    expect(footer_entry(app.page, "/delegated-inbox")).to_be_visible()
    expect(app.page.locator("[data-delegated-inbox-nav] [data-delegated-inbox-badge]")).to_have_count(0)
    expect(app.page.locator("[data-delegated-inbox-nav]")).to_contain_text("Delegated Chats")


def test_inbox_row_flags_a_due_followup_without_the_user_doing_anything(delegated_app):  # noqa: F811
    """P2 follow-up reminder, browser level: once the peer has not answered for `remind_after`,
    the inbox row itself says so (highlight + reason) with no reload and no click."""
    from playwright.sync_api import expect

    app = delegated_app
    app.url_root = f"http://127.0.0.1:{app.port}/"
    sid = app.sid
    start_session(app)
    mid = running_mandate(app, sid)

    armed = harness._api(app.port, "POST", f"{BASE}/{mid}/actions", {
        "project_slug": "default", "session_id": sid, "request_id": f"set-followup-{mid}",
        "action": "set_followup", "remind_after": 60,
    })
    assert armed["followup"] == {"remind_after": 60, "reminded_at": None, "pending": False}, armed

    view = open_inbox(app, "desktop")
    row = view.locator(f'[data-delegated-inbox-row="{mid}"]')
    expect(row).to_have_count(1)
    assert row.get_attribute("data-delegated-inbox-followup") is None  # not due yet

    deadline = time.time() + 100
    flagged = None
    while time.time() < deadline:
        items = {item["id"]: item for item in inbox_api(app)["items"]}
        if "followup" in items[mid]["needs_action"]:
            flagged = items[mid]
            break
        time.sleep(2)
    assert flagged is not None, "reminder did not become due within 100s"
    detail = wait_state(app, lambda state: state["followup"]["pending"], mid)
    assert detail["followup"]["reminded_at"] and detail["followup"]["pending"], detail["followup"]

    # No reload: the row is updated by the pushed `delegated_chat.updated` event.
    expect(row).to_have_attribute("data-delegated-inbox-followup", "true", timeout=15_000)
    expect(row).to_have_attribute("data-delegated-bucket", "action")
    expect(row.locator("[data-delegated-inbox-why]")).to_have_text(re.compile(r"time to follow up$"))
    assert "followup" in (row.locator("[data-delegated-inbox-reason]").get_attribute("data-delegated-inbox-reason") or "")
