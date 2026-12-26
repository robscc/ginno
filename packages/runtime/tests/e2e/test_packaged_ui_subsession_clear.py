"""侧栏「清除已结束的子会话」：一键清掉终态子会话（成功 / 失败 / 已停止 / 委托终态）。

2026-12-26 用户需求「快速清理子 session」：
- 父行 hover 出「Clear finished subtasks (N)」按钮；确认弹窗展示数量、保留数
  与不可撤销说明；
- 一次清掉全部已结束且后代皆已结束的直接子会话（含级联删除的后代行）；
- 运行中 / 等待中的子会话保留；父会话保留；刷新后一致。
"""

import pytest
import test_packaged_ui_ask_user as ask
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.fixture
def app(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    scripts = tmp_path / "scripts.json"
    ask._ask_scripts(scripts)
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts))
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                yield page, port, f"http://127.0.0.1:{port}"
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def test_quick_clear_finished_subsessions(app):
    from uuid import uuid4

    from playwright.sync_api import expect

    from ginno_runtime.session_meta import _session_meta_upsert

    page, port, base = app
    parent = smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": "", "agent_id": "dev", "title": "Quick clear parent",
    })
    pid = parent["id"]
    smoke._api(port, "PATCH", f"/api/sessions/{pid}", {"pinned": True})

    def child(sid, title, *, status="done", kind="subagent", parent_id=pid, depth=1, stop_reason=None):
        meta = {
            **parent,
            "id": sid,
            "title": title,
            "type": kind,
            "parent_session_id": parent_id,
            "depth": depth,
        }
        if kind == "delegation":
            meta["stop_reason"] = stop_reason if stop_reason is not None else "running"
        else:
            meta["subagent"] = {"status": status, "goal": title, "origin": "agent", "agent_type": "implementer"}
        _session_meta_upsert("default", meta)

    ids = {name: uuid4().hex for name in (
        "done", "failed", "stopped", "running", "delegation", "grand",
    )}
    child(ids["done"], "Clear me done", status="done")
    child(ids["grand"], "Clear me grand", status="failed", parent_id=ids["done"], depth=2)
    child(ids["failed"], "Clear me failed", status="failed")
    child(ids["stopped"], "Clear me stopped", status="stopped")
    child(ids["running"], "Clear me running", status="running")
    child(ids["delegation"], "Clear me delegation", kind="delegation", stop_reason="error")

    page.goto(base)
    parent_row = page.locator(".nav-item").filter(has=page.get_by_text("Quick clear parent", exact=True))
    expect(parent_row).to_be_visible()
    expect(page.get_by_role("button", name="Completed · 1", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Failed · 3", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Running · 1", exact=True)).to_be_visible()

    parent_row.hover()
    clear = parent_row.get_by_role("button", name="Clear finished subtasks (4)", exact=True)
    expect(clear).to_be_visible()
    clear.click()

    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Clear 4 finished subtasks?")
    expect(dialog).to_contain_text("will be kept")
    expect(dialog).to_contain_text("cannot be undone")
    # 取消不删
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_have_count(0)
    expect(page.get_by_text("Clear me running", exact=True)).to_be_visible()
    assert ids["done"] in {s["id"] for s in smoke._api(port, "GET", "/api/sessions")}

    parent_row.hover()
    clear.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role("button", name="Clear 4", exact=True).click()
    expect(dialog).to_have_count(0)

    # 已结束的全部消失（组收起时行不渲染），运行中的保留
    expect(page.get_by_role("button", name="Completed · 1", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Failed · 3", exact=True)).to_have_count(0)
    expect(page.get_by_text("Clear me running", exact=True)).to_be_visible()
    expect(page.get_by_text("Quick clear parent", exact=True)).to_be_visible()
    expect(parent_row.get_by_role("button", name="Clear finished subtasks (4)", exact=True)).to_have_count(0)

    # 服务端索引：清掉的（含级联孙代）不在，父会话与运行中的在
    remaining = {s["id"] for s in smoke._api(port, "GET", "/api/sessions")}
    for name in ("done", "grand", "failed", "stopped", "delegation"):
        assert ids[name] not in remaining, name
    assert ids["running"] in remaining and pid in remaining

    # 刷新后一致
    page.reload()
    expect(page.get_by_text("Clear me running", exact=True)).to_be_visible()
    expect(page.get_by_text("Quick clear parent", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Completed · 1", exact=True)).to_have_count(0)
