"""Local session filters and compact titles in an isolated packaged workspace."""

import re

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app as app, open_session

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(("app", "width"), [
    ("zh-CN", 200), ("zh-CN", 288), ("en", 200), ("en", 288),
], indirect=["app"])
def test_sidebar_filter_recovery_and_title_ends(app, width, tmp_path):
    page, port, sid = app
    page.set_viewport_size({"width": 1280, "height": 820})
    page.add_init_script(f"localStorage.setItem('ginno-sidebar-width', '{width}')")
    prefix = "退货与差异对账 · 2026 年 12 月华南区 · "
    for title, agent in [(prefix + "汇总表", "dev"), (prefix + "明细表", "writer"),
                         ("Invoice review", "dev"), ("Planning", "writer")]:
        harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title, "agent_id": agent,
        })
    open_session(page, port, sid)
    zh = page.evaluate("localStorage.getItem('ginno.language')") == "zh-CN"
    pane = page.locator('aside[data-workspace-pane="sessions"]')
    expect(pane).to_have_css("width", f"{width}px")
    project = pane.get_by_role("group", name="会话分组方式" if zh else "Group sessions by").get_by_role(
        "button", name="项目" if zh else "Projects", exact=True,
    )
    project.click()
    search = pane.locator("[data-sidebar-search]")
    field = search.locator("input")
    rows = pane.locator(".nav-item.group")
    expect(rows).to_have_count(5)
    for ending in ("汇总表", "明细表"):
        title = prefix + ending
        button = pane.get_by_role("button", name=re.compile(re.escape(title)))
        expect(button).to_have_attribute("title", re.compile(re.escape(title)))
        expect(button.get_by_text(title, exact=True)).to_have_count(1)
        assert button.text_content().count(title) == 1
        tail = button.locator("[data-sidebar-title-end]")
        expect(tail).to_have_text(ending)
        expect(tail).to_be_visible()
        button.hover()
        # Verify actual text bounds and hit testing, including the adjacent menu.
        assert tail.evaluate("""el => {
            const row = el.closest('.nav-item'), pane = row.closest('aside').getBoundingClientRect();
            const range = document.createRange(); range.selectNodeContents(el);
            const text = range.getBoundingClientRect(), box = el.getBoundingClientRect();
            const action = row.querySelector('button[aria-haspopup="menu"]').getBoundingClientRect();
            return text.width > 0 && text.left >= box.left - 1 && text.right <= box.right + 1 &&
                box.left >= pane.left && box.right <= action.left && action.right <= pane.right &&
                row.scrollWidth <= row.clientWidth + 1;
        }""")
        menu = button.locator("xpath=..").locator('button[aria-haspopup="menu"]')
        menu.click(trial=True)
        menu.focus()
        page.keyboard.press("Shift+Tab")
        expect(button).to_be_focused()
        assert tail.evaluate("el => getComputedStyle(el).whiteSpace === 'normal'")
        field.focus()

    empty = pane.locator("[data-sidebar-empty]")
    clear = empty.get_by_role("button", name="清除关键词" if zh else "Clear keyword")
    remove = empty.get_by_role("button", name="取消智能体筛选" if zh else "Clear agent filter")
    field.fill("zz-never-matches")
    expect(empty.get_by_role("status")).to_have_text(
        "没有匹配该关键词的会话。" if zh else "No sessions match this keyword."
    )
    expect(remove).to_have_count(0)
    expect(search).to_contain_text("0/5")
    clear.click()
    expect(field).to_be_focused()
    expect(field).to_have_value("")
    expect(rows).to_have_count(5)
    expect(project).to_have_attribute("aria-pressed", "true")

    research = pane.locator('[data-sidebar-agent="research"]')
    research.click()
    expect(empty.get_by_role("status")).to_have_text("该智能体暂无会话。" if zh else "No sessions for this agent.")
    expect(clear).to_have_count(0)
    remove.click()
    expect(research).to_have_attribute("aria-pressed", "false")
    dev = pane.locator('[data-sidebar-agent="dev"]')
    dev.click()
    field.fill("明细表")
    expect(empty.get_by_role("status")).to_have_text(
        "该智能体下没有匹配该关键词的会话。" if zh else "No sessions match this keyword for the selected agent."
    )
    expect(search).to_contain_text("0/5")
    clear.click()
    expect(dev).to_have_attribute("aria-pressed", "true")
    expect(project).to_have_attribute("aria-pressed", "true")
    expect(pane.get_by_role("button", name=re.compile("汇总表"))).to_be_visible()
    field.fill("mxb")
    remove.click()
    expect(field).to_have_value("mxb")
    expect(dev).to_have_attribute("aria-pressed", "false")
    expect(rows).to_have_count(1)
    expect(pane.get_by_role("button", name=re.compile("明细表"))).to_be_visible()
    field.press("Escape")
    expect(rows).to_have_count(5)
    expect(project).to_have_attribute("aria-pressed", "true")
