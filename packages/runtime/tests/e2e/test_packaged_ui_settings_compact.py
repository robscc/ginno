"""Packaged-UI e2e：紧凑桌面 5/5——设置页 / 智能体详情 / 模型卡 / MCP 菜单（ui-style 2026-12-19）。

CLAUDE.md 红线：前端交互改动必须配 packaged UI 用例。尺寸令牌（``--ui-control-h`` 等）
只作用在设置页子树；本文件用真实 Chromium 读 ``getBoundingClientRect``，全部确定性断言，
不看截图：

1. 默认 1280×800：详情头主按钮 32px、次要按钮 28px、页签 32px、保存栏 48px；
   保存恰好 1 次 PUT，成功反馈 ``role=status``；离线保存失败 ``role=alert`` 且不显示成功。
2. 最小桌面窗口 900×600：同上尺寸，页签面板仍可见、无横向溢出。
3. 窄屏 390×844：设置页左右留白 12px、无横向溢出、保存栏 ≥ 44px。
4. 大字号（根 18px）：保存栏仍 ≥ 48px、按钮 ≥ 32px、不横向溢出（字号与密度独立）。
5. 触控（``has_touch`` → ``pointer: coarse``）：控件恢复 44px 触控目标。
6. 模型配置卡：模型名按钮可 Tab/Enter 打开编辑；旁边的开关不触发展开；Esc 收起并把
   焦点还给模型名按钮。
7. MCP 卡 ⋮ 菜单：触发钮名称为「More actions for …」；Enter 打开后焦点进第一项；
   Esc 关闭并把焦点还给触发钮。

运行：隔离 sidecar（源码 + 静态导出，或 packaged bundle）+ Chromium。
"""

from __future__ import annotations

import json

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.fixture
def page(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        with sync_playwright() as pw:
            browser, pg = smoke._new_page(pw)
            pg.set_viewport_size({"width": 1280, "height": 800})
            try:
                yield pg, port
            finally:
                browser.close()
    finally:
        iso.stop()


def _open_agent(page, port, agent_id: str = "dev", tab: str = "Identity & model") -> None:
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    page.click(f"li[data-agent-id='{agent_id}'] [role='option']")
    page.wait_for_selector("[data-agent-detail] [role='tab']")
    page.locator("[data-agent-detail] [role='tab']", has_text=tab).click()


def _h(page, selector: str) -> float:
    return page.eval_on_selector(selector, "e => e.getBoundingClientRect().height")


def _no_overflow(page) -> None:
    assert page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1


def _compact_sizes(page) -> dict:
    """详情头 / 页签 / 保存栏的实际高度（鼠标环境、中档字号）。"""
    start = page.locator("[data-agent-detail] header button", has_text="Start chat")
    return {
        "start": start.evaluate("e => e.getBoundingClientRect().height"),
        "tab": page.eval_on_selector(
            "[data-agent-detail] [role='tab']", "e => e.getBoundingClientRect().height"
        ),
        "save": page.eval_on_selector(
            "[data-agent-save-bar]", "e => e.getBoundingClientRect().height"
        ),
        "save_btn": page.eval_on_selector(
            "[data-agent-save]", "e => e.getBoundingClientRect().height"
        ),
        "field": page.eval_on_selector(
            "[data-agent-detail] input[id$='-name']", "e => e.getBoundingClientRect().height"
        ),
    }


def test_default_window_sizes_and_single_save(page):
    pg, port = page
    _open_agent(pg, port, "writer")  # 非默认人：头部带更多菜单
    assert _h(pg, "[data-agent-detail] header button:has-text('Start chat')") == 32
    secondary = pg.locator("[data-agent-detail] header button[aria-label=More]")
    assert (
        secondary.count() >= 1
        and secondary.first.evaluate("e => e.getBoundingClientRect().height") == 28
    )
    assert _h(pg, "[data-agent-detail] [role='tab']") == 32
    # 保存栏常驻，无改动时禁用
    assert _h(pg, "[data-agent-save-bar]") == 48
    assert pg.locator("[data-agent-save]").is_disabled()
    assert _h(pg, "[data-agent-detail] [role='tabpanel']") > 200

    puts: list[str] = []
    pg.on(
        "request",
        lambda r: (
            puts.append(r.url)
            if r.method == "PUT" and r.url.endswith("/api/agents/writer")
            else None
        ),
    )
    pg.fill("[id$='-name']", "Writer compact")
    pg.wait_for_selector("[data-agent-save]:not([disabled])")
    s = _compact_sizes(pg)
    assert s == {"start": 32, "tab": 32, "save": 48, "save_btn": 32, "field": 32}, s
    # 标签 / 输入 / 保存栏共用同一左右留白（24px）
    pads = pg.evaluate(
        """() => [document.querySelector('[data-agent-detail] header'),
            document.querySelector("[data-agent-detail] input[id$='-name']").closest('[role=tabpanel]'),
            document.querySelector('[data-agent-save-bar]')].map(e => getComputedStyle(e).paddingLeft)""",
    )
    assert set(pads) == {"24px"}, pads

    pg.click("[data-agent-save]")
    pg.wait_for_selector("[data-agent-feedback='ok']", timeout=8000)
    assert len(puts) == 1, puts
    fb = pg.locator("[data-agent-feedback]")
    assert fb.get_attribute("role") == "status"
    assert "Saved" in fb.inner_text()
    # 成功后保存/放弃禁用（不重复提交），保存栏仍在展示结果
    assert pg.locator("[data-agent-save]").is_disabled()
    assert pg.locator("[data-agent-save-bar]").count() == 1
    _no_overflow(pg)


def test_save_failure_is_alert_not_success(page):
    pg, port = page
    _open_agent(pg, port)
    puts: list[str] = []
    pg.on(
        "request",
        lambda r: puts.append(r.url) if r.method == "PUT" and "/api/agents/" in r.url else None,
    )
    pg.fill("[id$='-name']", "Dev offline")
    pg.context.set_offline(True)
    pg.click("[data-agent-save]")
    pg.wait_for_selector("[data-agent-feedback='error']", timeout=8000)
    fb = pg.locator("[data-agent-feedback]")
    assert fb.get_attribute("role") == "alert"
    assert "Saved" not in fb.inner_text()
    assert fb.evaluate("e => getComputedStyle(e).color") != pg.eval_on_selector(
        "[data-agent-save]", "e => getComputedStyle(e).color"
    )
    # 失败保留输入、仍是脏的：保存可再次点击，且只提交过 1 次
    assert pg.input_value("[id$='-name']") == "Dev offline"
    assert pg.locator("[data-agent-save]").is_enabled()
    assert len(puts) == 1, puts
    pg.context.set_offline(False)


def test_min_desktop_900x600(page):
    pg, port = page
    pg.set_viewport_size({"width": 900, "height": 600})
    _open_agent(pg, port)
    pg.fill("[id$='-name']", "Dev small")
    pg.wait_for_selector("[data-agent-save-bar]")
    s = _compact_sizes(pg)
    assert s == {"start": 32, "tab": 32, "save": 48, "save_btn": 32, "field": 32}, s
    # 面板仍有可用高度，页签在视口内
    assert _h(pg, "[data-agent-detail] [role='tabpanel']") >= 200
    box = pg.locator("[data-agent-detail] [role='tab']").last.bounding_box()
    assert box and 0 <= box["y"] < 600
    _no_overflow(pg)


def test_narrow_390_pad12_and_touch_save_target(page):
    pg, port = page
    pg.set_viewport_size({"width": 390, "height": 844})
    _open_agent(pg, port)
    pg.fill("[id$='-name']", "Dev narrow")
    pg.wait_for_selector("[data-agent-save-bar]")
    pads = pg.evaluate(
        """() => [document.querySelector('[data-agent-detail] header'),
            document.querySelector('[data-agent-save-bar]')].map(e => getComputedStyle(e).paddingLeft)""",
    )
    assert set(pads) == {"12px"}, pads
    assert _h(pg, "[data-agent-save-bar]") >= 44
    assert _h(pg, "[data-agent-save]") >= 32
    _no_overflow(pg)
    assert (
        pg.evaluate(
            "() => document.querySelector('[data-agent-save-bar]').getBoundingClientRect().right"
        )
        <= 390 + 1
    )


def test_large_font_keeps_density(page):
    pg, port = page
    pg.add_init_script(
        "localStorage.setItem('ginno-font-prefs', JSON.stringify({family: 'inter', size: 'large'}))"
    )
    _open_agent(pg, port)
    assert pg.evaluate("() => getComputedStyle(document.documentElement).fontSize") == "18px"
    pg.fill("[id$='-name']", "Dev large")
    pg.wait_for_selector("[data-agent-save-bar]")
    # 字号变大 → 控件允许增高，但下限不破：保存栏 ≥ 48、按钮 ≥ 32
    assert _h(pg, "[data-agent-save-bar]") >= 48
    assert _h(pg, "[data-agent-save]") >= 32
    assert _h(pg, "[data-agent-detail] header button:has-text('Start chat')") >= 32
    assert (
        pg.eval_on_selector(
            "[data-agent-detail] [role='tab']", "e => parseFloat(getComputedStyle(e).fontSize)"
        )
        > 14
    )
    _no_overflow(pg)


def test_coarse_pointer_restores_44px_targets(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 800}, has_touch=True, is_mobile=True
            )
            pg = ctx.new_page()
            pg.add_init_script("window.localStorage.setItem('ginno.language', 'en')")
            try:
                _open_agent(pg, port, "writer")
                assert pg.evaluate("() => matchMedia('(pointer: coarse)').matches"), (
                    "context is not coarse"
                )
                assert _h(pg, "[data-agent-detail] header button:has-text('Start chat')") == 44
                assert _h(pg, "[data-agent-detail] header button[aria-label=More]") == 44
                assert _h(pg, "[data-agent-detail] input[id$='-name']") >= 44
                pg.set_viewport_size({"width": 390, "height": 844})
                for selector in ("[data-agent-back-to-directory]", "[data-agent-detail] header button[aria-label=More]"):
                    target = pg.locator(selector)
                    target.wait_for(state="visible")
                    box = target.bounding_box()
                    assert box and min(box["width"], box["height"]) >= 44, (selector, box)
                _no_overflow(pg)
            finally:
                browser.close()
    finally:
        iso.stop()


# ---------------------------------------------------------------------------
# 模型配置卡：键盘编辑入口 + 开关不触发展开 + Esc 收起
# ---------------------------------------------------------------------------


def test_model_card_keyboard_edit_toggle_isolated_esc(page):
    pg, port = page
    pg.goto(f"http://127.0.0.1:{port}/settings/connections/model-api", wait_until="load")
    name = pg.locator("[data-model-edit]").first
    name.wait_for(timeout=10000)
    assert name.get_attribute("aria-expanded") == "false"
    expanded_before = pg.locator("[data-model-edit][aria-expanded='true']").count()

    # 焦点在模型名按钮上按 Enter → 展开，恰好一张卡处于编辑态
    name.focus()
    assert pg.evaluate("() => document.activeElement?.hasAttribute('data-model-edit')")
    pg.keyboard.press("Enter")
    pg.wait_for_selector("[data-model-edit][aria-expanded='true']")
    assert pg.locator("[data-model-edit][aria-expanded='true']").count() == expanded_before + 1
    card = pg.locator("[data-model-edit][aria-expanded='true']").first
    assert card.get_attribute("aria-label")  # 可读名称
    card_id = card.get_attribute("data-model-edit")

    # 旁边的开关：点它不改变编辑态（不新开、不收起）
    switch = (
        pg.locator("[data-model-edit][aria-expanded='true']")
        .first.locator("xpath=ancestor::div[contains(@class,'rounded-xl')][1]")
        .locator("[role='switch']")
        .first
    )
    puts: list[str] = []
    pg.on(
        "request",
        lambda r: (
            puts.append(r.url)
            if r.method == "PUT" and r.url.endswith("/api/model_configs")
            else None
        ),
    )
    switch.click()
    pg.wait_for_timeout(300)
    assert pg.locator("[data-model-edit][aria-expanded='true']").count() == expanded_before + 1
    assert (
        pg.locator("[data-model-edit][aria-expanded='true']").first.get_attribute("data-model-edit")
        == card_id
    )

    assert len(puts) == 1, puts  # 开关只写一次配置，不触发展开/保存表单

    # Esc → 收起，焦点回到模型名按钮
    pg.keyboard.press("Escape")
    assert pg.locator("[data-model-edit][aria-expanded='true']").count() == expanded_before
    assert pg.evaluate("() => document.activeElement?.hasAttribute('data-model-edit')")
    assert pg.evaluate("() => document.activeElement?.getAttribute('data-model-edit')") == card_id


# ---------------------------------------------------------------------------
# MCP 卡 ⋮ 菜单：名称 / 焦点进出 / Esc
# ---------------------------------------------------------------------------


def test_mcp_card_menu_name_focus_esc(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    (tmp_path / "mcp").mkdir(exist_ok=True)
    (tmp_path / "mcp" / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "fs-demo": {"transport": "stdio", "command": "npx", "args": ["-y", "x"]}
                }
            }
        ),
        encoding="utf-8",
    )
    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        with sync_playwright() as pw:
            browser, pg = smoke._new_page(pw)
            pg.set_viewport_size({"width": 1280, "height": 800})
            try:
                pg.goto(f"http://127.0.0.1:{port}/settings/mcp", wait_until="load")
                btn = pg.locator("[data-mcp-menu='fs-demo']")
                btn.wait_for(timeout=15000)
                assert btn.get_attribute("aria-label") == "More actions for fs-demo"
                assert btn.get_attribute("aria-haspopup") == "menu"
                assert pg.locator("[role='menu']").count() == 0

                btn.focus()
                pg.keyboard.press("Enter")
                menu = pg.locator("[role='menu']")
                menu.wait_for()
                assert btn.get_attribute("aria-expanded") == "true"
                assert (
                    pg.evaluate("() => document.activeElement?.getAttribute('role')") == "menuitem"
                )
                assert (
                    pg.evaluate("() => document.activeElement?.textContent") == "Edit configuration"
                )

                pg.keyboard.press("Escape")
                pg.wait_for_selector("[role='menu']", state="detached")
                assert btn.get_attribute("aria-expanded") == "false"
                assert (
                    pg.evaluate("() => document.activeElement?.getAttribute('data-mcp-menu')")
                    == "fs-demo"
                )

                # 菜单项仍执行真实动作：编辑 → 进详情
                pg.keyboard.press("Enter")
                pg.locator("[role='menu']").wait_for()
                pg.keyboard.press("Enter")
                pg.wait_for_selector("[role='menu']", state="detached")
                pg.get_by_role("button", name="All servers").wait_for(timeout=8000)
            finally:
                browser.close()
    finally:
        iso.stop()
