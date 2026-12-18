"""Packaged-UI e2e：设置 → 智能体目录（agent-product-review v1.3 P04 / P14）。

CLAUDE.md 红线：前端交互改动必须配 packaged UI 用例。本文件覆盖 feat/agent13-settings
的目录双栏与七页签，全部用可确定断言（DOM 角色 / API 回读 / 请求计数），不看像素：

1. P04-01 目录与七页签可达、顺序契约：Overview · Identity & model · Tools & permissions
   · Skills · Memory · Instincts · Sub-agents；详情头有 Start chat。
2. P04-02 键盘排序（Alt+↓）改变列表顺序但默认人不变；☆ 设默认后徽标跟随。
3. P14-01/02 子智能体页签：给 researcher 选模型并保存 → API 回读 subagent_models 含
   该项；恢复继承再保存 → 只移除该目标项。保存请求恰好各 1 次（PUT /api/agents/{id}）。
4. P04-03 复制对话框默认三项全不勾；复制后新 id 的 tools_allow = 只读基线，
   无记忆目录，subagent_models 为空。
5. P04-05 归档默认人：确认按钮禁用（未替换默认）；归档非默认人后目录不列、
   勾选 Show archived 出现 Archived 徽标；恢复后重新可选。
6. P10-02 空态：搜索无匹配显示明确空态文案（不显示加载骨架）。

运行：隔离 sidecar（packaged bundle 优先，缺 bundle 走源码）+ Chromium。
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

TAB_ORDER = [
    "Overview",
    "Identity & model",
    "Tools & permissions",
    "Skills",
    "Memory",
    "Instincts",
    "Sub-agents",
]


@pytest.fixture
def agents_page(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.set_viewport_size({"width": 1280, "height": 800})
            try:
                yield page, port, Path(iso.home)
            finally:
                browser.close()
    finally:
        iso.stop()


def _get(port: int, path: str):
    return smoke._api(port, "GET", path)


def _tab_labels(page) -> list[str]:
    return page.eval_on_selector_all(
        "[data-agent-detail] [role='tab']",
        "els => els.map(e => (e.textContent||'').trim().replace(/\\s*\\(\\d+\\)$/, ''))",
    )


def _row_ids(page) -> list[str]:
    return page.eval_on_selector_all(
        "[role='option']", "els => els.map(e => e.querySelector('[data-agent-label]')?.parentElement?.textContent || '')"
    )


def _click_row(page, agent_id: str) -> None:
    page.click(f"li[data-agent-id='{agent_id}'] [role='option']")


def test_directory_tabs_order_and_start_chat(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[data-agent-detail] [role='tab']")
    assert _tab_labels(page) == TAB_ORDER, _tab_labels(page)
    assert page.get_by_role("button", name="Start chat").count() == 1
    rows = page.locator("[role='option']")
    assert rows.count() >= 3  # dev / research / writer (+ workflow-dev)
    # 七页签逐个可切换且面板挂载
    for i in range(len(TAB_ORDER)):
        page.locator("[data-agent-detail] [role='tab']").nth(i).click()
        assert page.locator("[data-agent-detail] [role='tabpanel']").count() == 1
    # 技能 / 记忆 / 本能 = 占位面板（集成时由对应分支替换；此处只钉契约：带 agentId）
    page.locator("[data-agent-detail] [role='tab']", has_text="Skills").click()
    slot = page.locator("[data-agent-panel-slot='skills'] > [data-agent-id]")
    assert slot.get_attribute("data-agent-id") == "dev"


def test_reorder_keeps_default_and_star_sets_default(agents_page):
    page, port, _ = agents_page
    before = [a["id"] for a in _get(port, "/api/agents")]
    default0 = _get(port, "/api/agents/default")["id"]
    assert default0 == before[0]
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    # Alt+↓ 把第一行下移一位
    page.locator(f"li[data-agent-id='{before[0]}'] [role='option']").focus()
    page.keyboard.press("Alt+ArrowDown")
    page.wait_for_function(
        "ids => Array.from(document.querySelectorAll('li[data-agent-id]')).map(e => e.dataset.agentId).join() === ids",
        arg=",".join([before[1], before[0], *before[2:]]),
        timeout=5000,
    )
    after = [a["id"] for a in _get(port, "/api/agents")]
    assert after[0] == before[1]
    # 排序不改默认：默认人仍是原值，徽标跟随它
    assert _get(port, "/api/agents/default")["id"] == default0
    badge_row = page.locator(f"li[data-agent-id='{default0}'] >> text=Default")
    assert badge_row.count() == 1
    # ☆ 设 research 为默认
    page.click(f"li[data-agent-id='research'] button[aria-label^='Set as default']")
    page.wait_for_function(
        "() => document.querySelector(\"li[data-agent-id='research']\")?.textContent.includes('Default')",
        timeout=5000,
    )
    assert _get(port, "/api/agents/default") == {"id": "research", "source": "explicit", "configured": "research"}


def test_subagent_override_save_and_reset(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    _click_row(page, "dev")
    page.locator("[data-agent-detail] [role='tab']", has_text="Sub-agents").click()
    row = page.locator("li[data-subagent-type='researcher']")
    row.wait_for(timeout=5000)
    # 类型默认文案与工具范围可读
    assert "Unrestricted" in row.inner_text() or "mcp_" in row.inner_text()
    puts = []
    page.on(
        "request",
        lambda r: puts.append(r.url) if r.method == "PUT" and r.url.endswith("/api/agents/dev") else None,
    )
    sel = row.locator("select")
    # 跟随父会话 → 选 custom 的模型（唯一 option 为 provider 默认或其模型）
    val = sel.locator("option").nth(1).get_attribute("value")
    assert val and val.startswith("[")  # JSON [provider, model]
    sel.select_option(val)
    page.wait_for_selector("[data-agent-save]:not([disabled])")
    page.click("[data-agent-save]")
    page.wait_for_function(
        "() => !document.querySelector('[data-agent-save]') || document.querySelector('[data-agent-save]').disabled",
        timeout=5000,
    )
    assert len(puts) == 1, puts  # 保存恰好一次 PUT
    saved = next(a for a in _get(port, "/api/agents") if a["id"] == "dev")
    assert set(saved["subagent_models"]) == {"researcher"}
    # 恢复继承：只移除目标项
    sel.select_option("")
    page.wait_for_selector("[data-agent-save]:not([disabled])")
    page.click("[data-agent-save]")
    page.wait_for_function(
        "() => !document.querySelector('[data-agent-save]') || document.querySelector('[data-agent-save]').disabled",
        timeout=5000,
    )
    assert len(puts) == 2
    saved2 = next(a for a in _get(port, "/api/agents") if a["id"] == "dev")
    assert saved2["subagent_models"] == {}


def test_clone_defaults_and_readonly_copy(agents_page):
    page, port, home = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    _click_row(page, "research")
    page.get_by_role("button", name="Duplicate", exact=True).click()
    page.wait_for_selector("[data-clone-opt]")
    # P04-03 / P14-08：默认全不勾
    for k in ("tools", "connectors", "subagentModels"):
        assert page.locator(f"[data-clone-opt='{k}']").is_checked() is False
    page.get_by_role("button", name="Duplicate", exact=True).last.click()
    page.wait_for_selector("[role='dialog']", state="detached", timeout=8000)
    agents = _get(port, "/api/agents")
    copies = [a for a in agents if a["id"].startswith("research")]
    assert len(copies) == 2, [a["id"] for a in agents]
    copy = next(a for a in copies if a["id"] != "research")
    assert copy["tools_allow"] == ["read_file", "glob_files", "grep_files", "todo_*"]
    assert copy["subagent_models"] == {} and copy["is_default"] is False
    assert not (home / "agents" / copy["id"]).exists()  # 记忆目录不带入


def test_archive_guard_and_restore(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    # 默认人（dev）：未选替代时确认禁用
    _click_row(page, "dev")
    page.get_by_role("button", name="Archive dev").click()
    page.wait_for_selector("[role='dialog'] select")
    # 未选替代（无其它可用角色时）确认禁用；有替代则先确认初始禁用态不可知，
    # 这里直接断言：选中替代前若已启用则说明 needDefault 判定失效
    sel = page.locator("[role='dialog'] select")
    assert sel.get_attribute("disabled") is None
    btn = page.get_by_role("button", name="Archive", exact=True).last
    assert btn.is_disabled(), "默认人未选替代时归档确认必须禁用"
    sel.select_option(index=0)
    assert btn.is_enabled()
    btn.click()
    page.wait_for_selector("[role='dialog']", state="detached", timeout=8000)
    ids = [a["id"] for a in _get(port, "/api/agents")]
    assert "dev" not in ids
    new_default = _get(port, "/api/agents/default")["id"]
    assert new_default != "dev"
    # 显示已归档 → 出现带 Archived 徽标的行；详情只读
    page.get_by_label("Show archived").check()
    page.wait_for_selector("li[data-agent-id='dev']", timeout=5000)
    page.click("li[data-agent-id='dev'] [role='option']")
    page.wait_for_selector("[data-agent-archived='true']")
    assert "Start chat" in page.locator("[data-agent-detail]").inner_text()
    # 恢复
    page.get_by_role("button", name="Restore").click()
    page.wait_for_function("() => document.querySelector('[data-agent-detail]')?.dataset.agentArchived === 'false'", timeout=8000)
    assert "dev" in [a["id"] for a in _get(port, "/api/agents")]


def test_search_empty_state_is_explicit(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    page.get_by_label("Search name, id or duties").fill("zzz-no-such-agent")
    page.get_by_text("No matching agents.").wait_for(timeout=3000)
    assert page.locator("[role='option']").count() == 0
