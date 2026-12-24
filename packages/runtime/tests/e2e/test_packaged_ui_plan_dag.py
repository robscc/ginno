"""Session progress and the existing running panel against static web export."""

import time

import pytest
import test_packaged_ui_tasks_overview as smoke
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

from ginno_runtime import jsonx as json

pytestmark = pytest.mark.e2e


def _item(item_id: str, deps: list[str], status: str = "pending", **fields) -> dict:
    return {
        "item_id": item_id,
        "goal": f"goal of {item_id}",
        "depends_on": deps,
        "status": status,
        **fields,
    }


def _plan(sid: str, plan_id: str, title: str, items: list[dict], status: str, created: float) -> dict:
    return {
        "plan_id": plan_id,
        "session_id": sid,
        "project_slug": "default",
        "title": title,
        "status": status,
        "version": 1,
        "created": created,
        "updated": created,
        "author": "agent",
        "items": items,
    }


def _save_plan(tmp_path, plan):
    plans = tmp_path / "projects" / "default" / "sessions" / plan["session_id"] / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    (plans / f'{plan["plan_id"]}.json').write_text(json.dumps(plan), encoding="utf-8")


def _scroll_top(locator):
    return locator.evaluate("el => el.scrollTop")


@pytest.mark.parametrize("width", [390, 900, 1440], ids=["single-pane", "drawer", "inline"])
def test_packaged_ui_plan_dag_view(app, tmp_path, width):
    page, port, sid = app
    other = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Other conversation",
    })["id"]
    now = time.time()
    diamond = _plan(sid, "pl_diamond", "Diamond Plan", [
        _item("it_a", [], "done"),
        _item("it_b", ["it_a"], "failed", error="Dependency test failure"),
        _item("it_c", ["it_a"], "running"),
        _item("it_d", ["it_b", "it_c"]),
    ], "pending_confirm", now - 1)
    flat = _plan(sid, "pl_flat", "Flat Plan", [
        _item(f"flat_{index}", [], "stopped" if index == 1 else "pending") for index in range(15)
    ], "active", now)
    other_plan = _plan(other, "pl_other", "Other Plan", [_item("other_item", [])], "active", now)
    for plan in [diamond, flat, other_plan]:
        _save_plan(tmp_path, plan)
    save_messages(sid, [
        msg
        for i in range(20)
        for msg in (HumanMessage(id=f"ask-{i}", content=f"Fixture question {i}"),
                    AIMessage(id=f"answer-{i}", content=f"Fixture answer {i}\n\nMore transcript text."))
    ])

    page.set_viewport_size({"width": width, "height": 800})
    page.add_init_script("""localStorage.setItem('ginno-right-panel', JSON.stringify({
        open: false, hidden: ['running']
    }))""")
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    details_panel = page.locator('[data-workspace-pane="details"]')
    running = page.locator("#right-panel-tab-running")
    scroller = page.locator("#right-panel-content")
    progress = page.get_by_test_id("session-progress")
    trigger = progress.get_by_role("button", name="View issues")
    expect(progress).to_contain_text("Diamond Plan")
    expect(progress).to_contain_text("Waiting")
    expect(progress).to_contain_text("1 failed")
    expect(transcript.get_by_text("Fixture answer 19", exact=False)).to_be_visible()
    assert not progress.evaluate("el => Boolean(el.closest('[data-chat-scroll]'))")
    bar = progress.bounding_box()
    chat = transcript.bounding_box()
    assert bar["y"] + bar["height"] <= chat["y"]
    expect(transcript.get_by_text("Fixture question 0", exact=True)).to_be_attached()
    transcript.hover()
    page.mouse.wheel(0, -380)
    page.wait_for_function("""() => {
        const el = document.querySelector('[data-chat-scroll]');
        return el.scrollTop > 0 && el.scrollHeight - el.clientHeight - el.scrollTop > 100;
    }""")

    # The hidden preference is handled by the same explicit tab activation as other deep links.
    trigger.click()
    expect(running).to_have_attribute("aria-selected", "true")
    expect(page.locator(f'[data-session-work="{sid}"]')).to_be_visible()
    card = page.locator('[data-plan-id="pl_diamond"]')
    expect(card).to_be_in_viewport()
    expect(card.get_by_role("button", name="Confirm (4 items)")).to_be_visible()
    expect(page.get_by_test_id("tasks-overview-panel")).to_be_attached()
    expect(page.locator('[data-plan-id="pl_other"]')).to_have_count(0)
    expect(page.locator('[data-testid="tasks-overview-item-plan"][data-handle-id="pl_other"]')).to_be_attached()

    dag_btn = card.get_by_role("button", name="Dependency graph view")
    list_btn = card.get_by_role("button", name="List view")
    expect(dag_btn).to_have_attribute("aria-pressed", "true")
    dag = card.get_by_test_id("plan-dag")
    edges = dag.locator("path[data-from]").evaluate_all("edges => edges.map(e => [e.dataset.from, e.dataset.to])")
    assert {tuple(edge) for edge in edges} == {("it_a", "it_b"), ("it_a", "it_c"), ("it_b", "it_d"), ("it_c", "it_d")}
    assert dag.locator('[data-id="it_b"]').get_attribute("data-layer") == dag.locator('[data-id="it_c"]').get_attribute("data-layer")
    statuses = {"it_a": "Completed", "it_b": "Failed", "it_c": "Running", "it_d": "Blocked"}
    for item_id, status in statuses.items():
        node = dag.locator(f'g[data-id="{item_id}"]')
        label = node.get_by_text(status, exact=True)
        expect(label).to_be_visible()
        assert label.evaluate("""el => {
            const label = el.getBoundingClientRect();
            const node = el.closest('foreignObject').getBoundingClientRect();
            return label.left >= node.left && label.right <= node.right + 1;
        }""")
    assert dag.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

    node = dag.get_by_role("button", name="it_b, goal of it_b, Failed")
    node.hover()
    expect(dag.locator('g[data-id="it_c"]')).to_have_attribute("opacity", "0.22")
    expect(card.get_by_test_id("plan-dag-tip")).to_contain_text("goal of it_b")
    node.focus()
    right_before = _scroll_top(scroller)
    chat_before = _scroll_top(transcript)
    node.press("Enter")
    item_details = card.get_by_test_id("plan-item-details")
    expect(item_details).to_contain_text("Dependency test failure")
    expect(node).to_be_focused()
    assert _scroll_top(scroller) == right_before
    assert _scroll_top(transcript) == chat_before
    node.press("Space")
    expect(item_details).to_have_count(0)
    expect(node).to_be_focused()
    assert _scroll_top(scroller) == right_before

    list_btn.click()
    expect(list_btn).to_have_attribute("aria-pressed", "true")
    expect(dag).to_have_count(0)
    for item_id, status in statuses.items():
        expect(card.get_by_role("button", name=f"{item_id} ", exact=False).get_by_text(status, exact=True)).to_be_visible()
    row = card.get_by_role("button", name="it_d Blocked", exact=False)
    row.click()
    expect(item_details).to_contain_text("Depends on: it_b, it_c")
    right_before = _scroll_top(scroller)
    chat_before = _scroll_top(transcript)
    diamond["version"] += 1
    diamond["updated"] = now + 1
    diamond["items"][2]["status"] = "done"
    send_frame(page, sid, "plan.updated", plan=diamond)
    expect(card.get_by_role("button", name="it_c Completed", exact=False)).to_be_visible()
    expect(row).to_be_focused()
    expect(item_details).to_contain_text("Depends on: it_b, it_c")
    assert _scroll_top(scroller) == right_before
    assert _scroll_top(transcript) == chat_before
    dag_btn.click()
    expect(dag).to_be_visible()
    expect(page.locator('[data-plan-id="pl_flat"]').get_by_role("button", name="List view")).to_have_attribute("aria-pressed", "true")

    if width < 1440:
        page.keyboard.press("Escape")
        expect(details_panel).to_be_hidden()
        expect(trigger).to_be_focused()
        trigger.click()
        if width == 390:
            page.get_by_role("navigation", name="Workspace panels").get_by_role("button", name="Chat").click()
        else:
            details_panel.get_by_role("button", name="Collapse panel", exact=True).click()
        expect(trigger).to_be_focused()
        trigger.click()

    # Switching sessions replaces scoped plans and selection. Global task groups still include both sessions.
    page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
    if width == 390:
        expect(details_panel).to_be_hidden()
        page.get_by_test_id("session-progress").get_by_role("button", name="View progress").click()
    expect(page.locator(f'[data-session-work="{other}"]')).to_be_visible()
    expect(card).to_have_count(0)
    expect(page.locator('[data-plan-id="pl_other"]')).to_be_visible()
    expect(page.locator('[data-testid="tasks-overview-item-plan"][data-handle-id="pl_flat"]')).to_be_attached()
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    if width == 390:
        trigger.click()
    expect(card).to_be_visible()

    # Terminal plans remain in the existing running area and release the chat row.
    if width < 1440:
        details_panel.get_by_role("button", name="Collapse panel", exact=True).click()
    expect(trigger).to_be_visible()
    active_height = transcript.bounding_box()["height"]
    progress_space = progress.evaluate("el => el.getBoundingClientRect().height + parseFloat(getComputedStyle(el).marginBottom)")
    for plan in [diamond, flat]:
        plan["version"] += 1
        plan["status"] = "completed"
        _save_plan(tmp_path, plan)
        send_frame(page, sid, "plan.updated", plan=plan)
    expect(progress).to_have_count(0)
    assert transcript.bounding_box()["height"] == active_height + progress_space
    if width == 390:
        page.get_by_role("navigation", name="Workspace panels").get_by_role("button", name="Details").click()
    elif width == 900:
        page.get_by_role("button", name="Toggle details panel").click()
    expect(card).to_contain_text("Completed")


@pytest.mark.parametrize("legacy", [False, True])
def test_live_subagent_model_before_list_reload(app, tmp_path, legacy):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    model = "codex/gpt-6.3-astra"
    child = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Live child",
        "type": "subagent", "parent_session_id": sid, "provider": "custom", "model": model,
        "subagent": {"goal": "Live child", "status": "running", "origin": "agent"},
    })
    assert child["model"] == model
    binding = {} if legacy else {"model": child["model"], "provider": child["provider"]}
    send_frame(page, sid, "subagent.spawned", session_id=child["id"], parent_session_id=sid,
               goal="Live child", title="Live child", **binding)
    page.evaluate("id => window.__ginnoOpenSession(id)", child["id"])
    wait_for_session_socket(page, child["id"], require_turn_state=True)
    chip = page.locator('button[title^="Switch this session"]')
    expect(chip).to_have_text(model, timeout=5000)
    assert chip.locator("span").first.bounding_box()["width"] > 0


def test_packaged_ui_session_progress_opens_independent_delegation(app, tmp_path):
    page, port, sid = app
    child = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Delegation target",
    })["id"]
    page.set_viewport_size({"width": 390, "height": 800})
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    progress = page.get_by_test_id("session-progress")
    expect(progress).to_have_count(0)
    send_frame(page, sid, "subagent.spawned", session_id=child, parent_session_id=sid,
               type="delegation", goal="Delegated QA")
    expect(progress.get_by_role("button", name="View progress")).to_be_visible()
    send_frame(page, sid, "subagent.status", session_id=child, parent_session_id=sid, status="failed", error="Test")
    expect(progress).to_contain_text("1 failed")
    progress.get_by_role("button", name="View issues").click()
    subagents = page.locator("[data-session-subagents]")
    child_button = subagents.get_by_role("button", name="Delegated QA")
    expect(child_button).to_be_in_viewport()
    child_button.click()
    expect(page.locator(f'[data-session-work="{sid}"]')).to_have_count(0)
    page.get_by_role("navigation", name="Workspace panels").get_by_role("button", name="Chat").click()
    expect(page.get_by_role("heading", name="Delegation target")).to_be_visible()


def test_session_progress_replaces_previous_session_on_each_switch(app, tmp_path):
    page, port, sid = app
    other = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Second conversation",
    })["id"]
    empty = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "No work here",
    })["id"]
    for session_id, label in [(sid, "First"), (other, "Second")]:
        _save_plan(tmp_path, _plan(session_id, f"pl_{label}", f"{label} Plan", [
            _item("work", [], "running"),
        ], "active", time.time()))
    capture_socket(page)
    open_session(page, port, sid)
    progress = page.get_by_test_id("session-progress")
    expect(progress).to_contain_text(["First Plan"])
    page.evaluate("id => window.__ginnoOpenSession(id)", empty)
    expect(page.get_by_role("heading", name="No work here")).to_be_visible()
    expect(progress).to_have_count(0)
    for target, title in [(other, "Second Plan"), (sid, "First Plan")] * 2:
        page.evaluate("id => window.__ginnoOpenSession(id)", target)
        expect(progress.filter(has_text=title)).to_have_count(1)
        expect(progress).to_have_count(1)
    page.evaluate("id => window.__ginnoOpenSession(id)", empty)
    expect(page.get_by_role("heading", name="No work here")).to_be_visible()
    expect(progress).to_have_count(0)


def test_packaged_ui_plan_delivery_preview(app, tmp_path):
    from ginno_runtime import subagent_exchange as exchange
    from ginno_runtime.subagent_scheduler.exchange import _publish

    page, port, sid = app
    attempt = exchange.prepare(
        slug="default", parent_session_id=sid, child_session_id="child1",
        plan_id="pl_delivery", item_id="chapter", attempt_id="a" * 32,
        expected_outputs=[{"path": "one.md"}, {"path": "optional.md", "required": False}],
    )
    (attempt.output_dir / "one.md").write_text("# Published chapter one", encoding="utf-8")
    delivery = _publish(exchange.collect(attempt, success=True))
    item = _item("chapter", [], "failed", child_session_id="oldchild", attempts=1,
                 error="File exchange failed: Missing required output: one.md",
                 expected_outputs=[{"path": "one.md"}])
    plan = _plan(sid, "pl_delivery", "Chapter delivery", [item], "completed", time.time())
    _save_plan(tmp_path, plan)
    page.set_viewport_size({"width": 1440, "height": 900})
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    smoke._open_running_tab(page)
    card = page.locator('[data-plan-id="pl_delivery"]')
    card.get_by_role("button", name="List view").click()
    card.get_by_role("button", name="chapter Failed", exact=False).click()
    details = card.get_by_test_id("plan-item-details")
    expect(details).to_contain_text("Missing required file one.md")
    expect(details).to_contain_text("retry task chapter")
    preview = details.get_by_role("button", name="Preview one.md")
    expect(preview).to_have_count(0)
    item.update(status="done", error="", child_session_id="child1", attempts=2, delivery=delivery)
    plan.update(version=2, updated=time.time())
    send_frame(page, sid, "plan.updated", plan=plan)
    expect(card).to_contain_text("Retry")
    expect(details).to_contain_text("Delivered files (1)")
    expect(details).not_to_contain_text("optional.md")
    row = delivery["files"][0]
    endpoint = f"**/api/artifacts/{row['artifact_id']}/metadata?*"
    page.route(endpoint, lambda route: route.fulfill(json={"ok": True, "exists": False}), times=1)
    preview.click()
    expect(details.get_by_role("alert")).to_contain_text("File unavailable")
    with page.expect_request(f"**/api/files/{row['file_id']}/preview*"):
        preview.click()
    expect(page.get_by_role("heading", name="Published chapter one")).to_be_visible()


def test_packaged_ui_standalone_delivery_preview(app):
    from ginno_runtime import subagent_exchange as exchange
    from ginno_runtime.subagent_scheduler.exchange import _publish

    page, port, sid = app
    child = "standalone1"
    attempt = exchange.prepare(slug="default", parent_session_id=sid, child_session_id=child,
                               attempt_id="b" * 32, expected_outputs=[{"path": "review.md"}])
    (attempt.output_dir / "review.md").write_text("# Standalone review", encoding="utf-8")
    delivery = _publish(exchange.collect(attempt, success=True))
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    smoke._open_running_tab(page)
    send_frame(page, sid, "subagent.spawned", session_id=child, parent_session_id=sid,
               provider="custom", model="test", goal="Review draft")
    board = page.locator("[data-session-subagents]")
    expect(board).to_contain_text("Review draft")
    send_frame(page, sid, "subagent.status", session_id=child, parent_session_id=sid,
               status="done", delivery=delivery)
    board.locator('button[aria-expanded="false"]').first.click()
    board.locator('button[aria-expanded="false"]').first.click()
    board.get_by_role("button", name="Preview review.md").click()
    expect(page.get_by_role("heading", name="Standalone review")).to_be_visible()
