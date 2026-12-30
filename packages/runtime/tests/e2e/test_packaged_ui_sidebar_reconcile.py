"""Session index reconciliation using the isolated sidecar and real sidebar."""

import json
import uuid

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


def _child(parent, title, status="running"):
    return dict(parent, id=uuid.uuid4().hex, title=title, type="subagent", parent_session_id=parent["id"],
                provider="test", model="fixture", subagent={"status": status, "goal": title, "origin": "agent"})


def _write(index, rows):
    tmp = index.with_suffix(".fixture")
    tmp.write_text(json.dumps(rows))
    tmp.replace(index)


def _open(app):
    page, port, sid = app
    page.set_viewport_size({"width": 1280, "height": 820})
    capture_socket(page)
    page.add_init_script('''
        const original = window.fetch;
        window.stats = {gets:0, heads:0, details:0, busy:0, peak:0};
        window.fetch = async (input, init) => {
          const path = new URL(input.url || input, location.href).pathname;
          if (/^\\/api\\/sessions\\/[^/]+$/.test(path) && window.childrenIds?.includes(path.split('/').pop())) stats.details++;
          if (path !== '/api/sessions' || !['GET','HEAD'].includes(init?.method || 'GET')) return original(input,init);
          const head = init?.method === 'HEAD';
          stats[head ? 'heads' : 'gets']++;
          stats.peak = Math.max(stats.peak, ++stats.busy);
          try {
            if(window.failure) return new Response('{}', {status: window.failure});
            const response = await original(input,init);
            if(window.hold && !head) {
              window.hold = false;
              await new Promise(resolve => window.release = resolve);
            }
            return response;
          } finally { stats.busy--; }
        };
    ''')
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    pane = page.locator('aside[data-workspace-pane="sessions"]')
    expect(pane.get_by_text("Transcript event rows", exact=True)).to_be_visible()
    return pane


def _hold(page):
    page.evaluate("window.release = null; window.hold = true; dispatchEvent(new Event('focus'))")
    page.wait_for_function("!!window.release")
    return page.evaluate("stats.gets")


def _spawn(page, sid, child):
    send_frame(page, sid, "subagent.spawned", session_id=child["id"], parent_session_id=sid,
               title=child["title"], goal=child["title"], provider="test", model="fixture")


def test_focus_spawn_replay_and_delete(app, tmp_path):
    page, _, sid = app
    pane = _open(app)
    index = tmp_path / "projects/default/sessions/_index.json"
    before = _hold(page)
    parent, = json.loads(index.read_text())
    children = [_child(parent, f"Live {i}") for i in range(3)]
    _write(index, [parent, *children])
    for child in [*children, children[1]]:
        _spawn(page, sid, child)
    rows = pane.locator('button[title^="Live "]')
    expect(rows).to_have_count(3)
    pane.evaluate('''pane => {
      window.counts = [];
      new MutationObserver(() => counts.push(pane.querySelectorAll('button[title^="Live "]').length))
        .observe(pane, {childList:true, subtree:true});
      release();
    }''')
    page.wait_for_function("n => stats.gets > n && !stats.busy", arg=before)
    expect(rows).to_have_count(3)
    assert page.evaluate("stats.gets") == before + 1
    assert page.evaluate("counts.every(n => n === 3)")
    before = _hold(page)
    child = children[0]
    child["subagent"]["status"] = "done"
    _write(index, [parent, *children])
    send_frame(page, sid, "subagent.status", session_id=child["id"], status="done", parent_session_id=sid)
    _spawn(page, sid, child)
    pane.get_by_role("button", name="Completed · 1", exact=True).click()
    clear = pane.get_by_role("button", name="Clear finished subtask", exact=True)
    expect(clear).to_be_visible()
    page.evaluate("release()")
    page.wait_for_function("n => stats.gets > n && !stats.busy", arg=before)
    expect(clear).to_be_visible()
    expect(pane.locator('[title^="New unread replies"]')).to_be_visible()
    before = _hold(page)
    with page.expect_response(lambda r: child["id"] in r.url and r.request.method == "DELETE") as deleted:
        clear.click()
    assert deleted.value.ok
    expect(rows).to_have_count(2)
    page.evaluate("counts.length = 0; release()")
    page.wait_for_function("n => stats.gets > n && !stats.busy", arg=before)
    _spawn(page, sid, child)
    expect(rows).to_have_count(2)
    assert page.evaluate("counts.every(n => n <= 2) && stats.peak === 1")


def test_missed_and_stable_many(app, tmp_path):
    page, _, sid = app
    index = tmp_path / "projects/default/sessions/_index.json"
    parent, = json.loads(index.read_text())
    children = [_child(parent, f"Batch {i}") for i in range(128)]
    _write(index, [parent, *children])
    pane = _open(app)
    page.evaluate("ids => {window.childrenIds = ids}", [row["id"] for row in children])
    expect(pane.locator('button[title^="Batch "]')).to_have_count(128)
    page.wait_for_function("stats.heads >= 1 && !stats.busy")
    start = page.evaluate("stats")
    page.wait_for_function("n => stats.heads > n && !stats.busy", arg=start["heads"])
    end = page.evaluate("stats")
    assert end["details"] == 0 and start["gets"] == end["gets"], (start, end)
    hidden = dict(parent, type="scheduled", id=uuid.uuid4().hex, title="Hidden schedule")
    missed = _child(parent, "Missed between probes", "waiting")
    _write(index, [parent, *children[1:], missed, hidden, _child(hidden, "Hidden child")])
    expect(pane.get_by_text("Missed between probes", exact=True)).to_be_visible(timeout=21000)
    expect(pane.get_by_text("Waiting for subtasks", exact=True)).to_be_visible()
    expect(pane.get_by_text("Batch 0", exact=True)).to_have_count(0)
    expect(pane.get_by_text("Hidden child", exact=True)).to_have_count(0)
    assert page.evaluate("stats.details === 0 && stats.peak === 1")
    assert page.evaluate("stats.gets") == end["gets"] + 1


def test_retry_preserves_filter(app):
    page, _, _ = app
    pane = _open(app)
    field = pane.locator('[data-sidebar-search] input')
    field.fill("Transcript")
    start = page.evaluate("stats.gets")
    page.evaluate("window.failure = 503; dispatchEvent(new Event('focus'))")
    retry = pane.get_by_role("button", name="Retry loading sessions")
    expect(retry).to_be_visible()
    assert page.evaluate("stats.gets") == start + 3
    expect(pane.get_by_text("Transcript event rows", exact=True)).to_be_visible()
    expect(field).to_have_value("Transcript")
    page.evaluate("window.failure = 0")
    retry.click()
    expect(pane.locator('[data-sidebar-sync=ready]')).to_be_visible()
    expect(field).to_have_value("Transcript")
    start = page.evaluate("stats.gets")
    page.evaluate("window.failure = 403; dispatchEvent(new Event('focus'))")
    expect(pane.locator('[data-sidebar-sync=denied]')).to_be_visible()
    assert page.evaluate("stats.gets") == start + 1
    page.evaluate("window.failure = 0; dispatchEvent(new Event('online'))")
    expect(pane.locator('[data-sidebar-sync=ready]')).to_be_visible()


def test_unknown_status_checks_scope_and_respects_fold(app, tmp_path):
    page, _, sid = app
    index = tmp_path / "projects/default/sessions/_index.json"
    parent, = json.loads(index.read_text())
    known = _child(parent, "Known task")
    _write(index, [parent, known])
    pane = _open(app)
    pane.locator('button[aria-label^="Collapse subtasks"]').click()
    field = pane.locator('[data-sidebar-search] input')
    field.focus()
    start = page.evaluate("stats.gets")
    missed = _child(parent, "Recovered task")
    _write(index, [parent, known, missed])
    foreign = _child(dict(parent, id=uuid.uuid4().hex), "Foreign task")
    send_frame(page, sid, "subagent.spawned", session_id=foreign["id"], parent_session_id=foreign["parent_session_id"],
               title=foreign["title"], goal=foreign["title"])
    for row in [missed, missed, foreign]:
        send_frame(page, sid, "subagent.status", session_id=row["id"], parent_session_id=row["parent_session_id"],
                   status="running")
    expand = pane.locator('button[aria-label^="Expand subtasks"]')
    expect(expand).to_have_text("2")
    expect(field).to_be_focused()
    expect(pane.get_by_text("Recovered task", exact=True)).to_have_count(0)
    expand.click()
    expect(pane.get_by_text("Recovered task", exact=True)).to_be_visible()
    expect(pane.get_by_text("Foreign task", exact=True)).to_have_count(0)
    assert page.evaluate("stats.gets") == start + 1


def test_scroll_and_active_parent_fallback(app, tmp_path):
    page, _, sid = app
    index = tmp_path / "projects/default/sessions/_index.json"
    parent, = json.loads(index.read_text())
    children = [_child(parent, f"Scroll {i}") for i in range(40)]
    _write(index, [parent, *children])
    pane = _open(app)
    anchor = pane.get_by_text("Scroll 20", exact=True)
    anchor.scroll_into_view_if_needed()
    y = anchor.bounding_box()["y"]
    newest = dict(_child(parent, "Inserted above"), created=parent["created"] + 10)
    _write(index, [parent, newest, *children])
    page.evaluate("dispatchEvent(new Event('focus'))")
    expect(pane.get_by_text("Inserted above", exact=True)).to_have_count(1)
    expect(pane.locator('[aria-current=page]')).to_contain_text("Transcript event rows")
    assert abs(anchor.bounding_box()["y"] - y) < 2
    anchor.click()
    expect(pane.locator('[aria-current=page]')).to_contain_text("Scroll 20")
    wait_for_session_socket(page, children[20]["id"], require_turn_state=True)
    _write(index, [parent, newest, *children[:20], *children[21:]])
    page.evaluate("dispatchEvent(new Event('focus'))")
    expect(anchor).to_have_count(0)
    expect(pane.locator('[aria-current=page]')).to_contain_text("Transcript event rows")
    page.wait_for_function("sid => localStorage.getItem('ginno-last-session') === sid", arg=sid)
