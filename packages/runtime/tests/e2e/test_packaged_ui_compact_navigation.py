"""新设计 2/5：侧栏紧凑化与工作区顶栏（docs/design/ui-style.md「工作区」）。

在 dist sidecar + 真实 Chromium 上补三类断言（契约本身见
apps/web/src/components/shell/compactNavigationContract.test.ts；八入口的顺序/文案/
图标/逐个点开由 test_packaged_ui_a13_shell_nav.py 覆盖）：

1. UIX-01 尺寸与适配：默认窗口 1280×820、最小桌面窗口 900×600、窄屏 390×844，
   左栏 200/288/400px（900 宽时布局把左栏上限收到 200，按实际值断言），中英两语。
   记录页脚高度、会话列表可用高度、搜索行高度、标题栏高度；常驻四入口同行
   （≤240px 折 2×2）、文字不截断、命中范围 ≥44px、「更多」菜单完整落在视口内、
   页面无横向溢出。测量结果写 JSON 证据（供改前/改后对照）。
2. UIX-02 键盘与低频新路径：只用 Tab/Enter/Esc 打开「更多」、走完五项、出界收起、
   Esc 回到按钮；经菜单打开本能页后「更多」呈现当前页；筛选输入只筛选不弹全局搜索
   （Enter 也不弹），Esc 只清筛选；⌘K 与右侧入口都打开全局搜索，Esc 关闭后焦点回原处。
3. UIX-03 偏好与皮肤：三档字号 × 浅/深/像素主题下入口文字不截断、不溢出，字号
   偏好经 localStorage 持久化且根字号按档生效。

隔离：HOME 与 GINNO_HOME 同指 tmp（_isolated_sidecar），端口向内核要，模型只走假模型。
bundle 未构建 / 无 playwright 时跳过。截图与 JSON 证据目录：``GINNO_QA_EVIDENCE_DIR``，
缺省 ``packages/runtime/dist/qa-evidence/compact-navigation``。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import test_packaged_ui_a13_shell_nav as nav

pytestmark = pytest.mark.e2e
_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
_EVIDENCE = Path(os.environ.get("GINNO_QA_EVIDENCE_DIR") or (_RUNTIME_DIST.parent / "qa-evidence" / "compact-navigation"))
# (宽, 高, 名称, 左栏偏好列表)；None = 用默认 288
VIEWPORTS = [(1280, 820, "1280x820", [200, 288, 400]), (900, 600, "900x600", [200, 288, 400]),
             (390, 844, "390x844", [None])]
MORE = "aside [data-sidebar-entry='more']"
MENU = "aside [data-sidebar-more-menu]"
ROW = "[data-sidebar-footer-row]"
SEARCH = "[data-sidebar-search]"
GLOBAL = "[data-sidebar-global-search]"
TITLE = "compact navigation measure"
MORE_LABEL = {"zh-CN": "更多", "en": "More"}

_MEASURE_JS = """() => {
  const box = (e) => { if (!e) return null; const b = e.getBoundingClientRect();
    return {h: Math.round(b.height * 10) / 10, w: Math.round(b.width * 10) / 10,
            top: Math.round(b.top), bottom: Math.round(b.bottom)}; };
  const aside = document.querySelector('aside[data-workspace-pane="sessions"]');
  const scroller = aside.querySelector('.overflow-y-auto');
  const labels = [...document.querySelectorAll('[data-sidebar-footer-row] [class*="label"], [data-sidebar-footer-row] span')]
    .filter(e => e.innerText.trim() && !e.classList.contains('sr-only') && e.querySelector('span') === null);
  return {
    aside: box(aside), footer: box(aside.lastElementChild), list: box(scroller),
    search: box(document.querySelector('[data-sidebar-search]')),
    topbar: box(document.querySelector('[data-session-topbar]')),
    rootFont: getComputedStyle(document.documentElement).fontSize,
    labelsClipped: labels.filter(e => e.scrollWidth > e.clientWidth + 1).map(e => e.innerText),
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  };
}"""


def _new_session(shell) -> str:
    return shell.api("/api/sessions", {"project_slug": "default", "workspace": str(shell.home),
                                       "title": TITLE, "agent_id": "dev"})["id"]


def _set_sidebar_width(page, width: int | None) -> None:
    if width is None:
        page.evaluate("() => localStorage.removeItem('ginno-sidebar-width')")
    else:
        page.evaluate(f"() => localStorage.setItem('ginno-sidebar-width', '{width}')")


def _goto_workspace(page, shell, sid: str) -> None:
    page.goto(f"{shell.base}/", wait_until="load")
    page.locator("aside [data-sidebar-entry='tasks']").first.wait_for(state="attached", timeout=30_000)
    nav._open_sessions_pane(page)
    row = page.locator("aside .nav-item.group", has_text=TITLE).first
    row.click()
    page.locator("[data-session-topbar]").wait_for(state="visible", timeout=15_000)
    page.wait_for_timeout(300)


def _measure(page) -> dict:
    nav._open_sessions_pane(page)
    return page.evaluate(_MEASURE_JS)


def _assert_topbar(page, key: str, m: dict) -> None:
    """标题栏：中栏 ≥560px 时单行基准 48px；更窄时功能按钮允许折行（规范：换行按内容增高），
    但最多两行（≤96px），且会话标题始终可见、不被操作挤没（≥80px 宽）。"""
    if not m["topbar"] or m["topbar"]["h"] == 0:
        return  # 窄屏停在会话面板（会话栏全屏）时中栏不可见，不适用
    if m["topbar"]["w"] >= 560:
        assert 47 <= m["topbar"]["h"] <= 50, (key, "标题栏单行基准 48px", m["topbar"])
    else:
        assert m["topbar"]["h"] <= 96, (key, "标题栏超过两行", m["topbar"])
    title = page.evaluate("() => { const h = document.querySelector('[data-session-topbar] h1'); const b = h.getBoundingClientRect(); return {w: b.width, h: b.height, text: h.innerText}; }")
    assert title["w"] >= 80 and title["h"] > 0 and title["text"].strip(), (key, "会话标题被挤没", title, m["topbar"])


def _write_evidence(name: str, data: dict) -> Path:
    _EVIDENCE.mkdir(parents=True, exist_ok=True)
    path = _EVIDENCE / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---- UIX-01 尺寸与适配 ---------------------------------------------------------------


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
def test_uix01_sizes_across_sidebar_widths_viewports_and_languages(tmp_path, lang):
    nav._require_runtime()
    measurements: dict = {}
    for width, height, vname, widths in VIEWPORTS:
        gen = nav._boot(tmp_path / f"uix01-{lang}-{vname}", lang=lang, viewport=(width, height))
        shell = next(gen)
        page = shell.page
        try:
            sid = _new_session(shell)
            for pref in widths:
                _set_sidebar_width(page, pref)
                _goto_workspace(page, shell, sid)
                m = _measure(page)
                key = f"{vname}/pref-{pref or 'default'}/{lang}"
                measurements[key] = m
                actual = m["aside"]["w"]
                if vname == "390x844":
                    assert actual == width, (key, "窄屏单面板应占满", actual)
                else:
                    # 900 宽时布局把左栏上限收到 200（给对话与详情留位）——按实际上限断言
                    expect_w = min(pref or 288, 400 if width >= 1280 else 200)
                    assert actual == expect_w, (key, "左栏宽度", actual, expect_w)
                _assert_topbar(page, key, m)
                # 搜索行：一行、≥28px，输入与全局入口同一垂直中心
                sr = page.evaluate("""() => { const r = document.querySelector('[data-sidebar-search]'); if (!r) return null;
                    const i = r.querySelector('input').getBoundingClientRect(), g = r.querySelector('[data-sidebar-global-search]').getBoundingClientRect();
                    return {ih: i.height, gh: g.height, dy: Math.abs((i.top + i.height / 2) - (g.top + g.height / 2))}; }""")
                assert sr and sr["gh"] >= 28 and sr["dy"] <= 3, (key, "搜索行", sr)
                # 常驻入口：同行（≤240px 折成两行两列）、≥44px、文字不截断
                tops = page.evaluate(
                    "() => [...document.querySelectorAll('[data-sidebar-footer-row] > a, [data-sidebar-footer-row] > div > button')].map(e => Math.round(e.getBoundingClientRect().top))")
                hs = page.evaluate(
                    "() => [...document.querySelectorAll('[data-sidebar-footer-row] > a, [data-sidebar-footer-row] > div > button')].map(e => Math.round(e.getBoundingClientRect().height * 10) / 10)")
                assert len(tops) == 4 and min(hs) >= 44, (key, "入口命中范围", hs)
                rows = len(set(tops))
                assert rows == (2 if actual <= 240 else 1), (key, "入口行数", actual, tops)
                assert not m["labelsClipped"], (key, "入口文字被截断", m["labelsClipped"])
                assert m["overflow"] <= 1, (key, "页面横向溢出", m["overflow"])
                # 「更多」菜单向上展开，五项完整落在视口内
                page.locator(MORE).click()
                page.locator(MENU).wait_for(state="visible", timeout=5_000)
                mb = page.evaluate("() => { const b = document.querySelector('[data-sidebar-more-menu]').getBoundingClientRect(); return {top: b.top, bottom: b.bottom, n: document.querySelectorAll('[data-sidebar-more-menu] a.nav-item').length}; }")
                assert mb["n"] == 5 and mb["top"] >= 0 and mb["bottom"] <= height + 1, (key, "菜单越出视口", mb, height)
                nav._close_more(page)
                nav._shot(page, "UIX-01", lang, "light", vname, "workspace", f"pref-{pref or 'default'}")
        finally:
            gen.close()
    _write_evidence(f"UIX-01-sizes-{lang}.json", measurements)


# ---- UIX-02 键盘与低频新路径 -----------------------------------------------------------


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
@pytest.mark.parametrize("width,height,vname", [(1280, 820, "1280x820"), (900, 600, "900x600"), (390, 844, "390x844")])
def test_uix02_keyboard_reaches_more_menu_and_search_row_keeps_both_functions(tmp_path, lang, width, height, vname):
    nav._require_runtime()
    gen = nav._boot(tmp_path / f"uix02-{lang}-{vname}", lang=lang, viewport=(width, height))
    shell = next(gen)
    page = shell.page
    try:
        _new_session(shell)
        page.reload(wait_until="load")
        page.locator("aside [data-sidebar-entry='tasks']").first.wait_for(state="attached", timeout=30_000)
        nav._open_sessions_pane(page)

        # 1) 只用 Tab 到达「更多」，焦点环可见，Enter 打开，焦点落到第一项（连接器）
        reached = nav._tab_until(page, "() => document.activeElement?.getAttribute?.('data-sidebar-entry') === 'more'")
        assert reached["tag"] == "BUTTON", reached
        assert nav._focus_ring_visible(page), "「更多」焦点环不可见"
        page.keyboard.press("Enter")
        page.locator(MENU).wait_for(state="visible", timeout=5_000)
        assert page.locator(MORE).get_attribute("aria-expanded") == "true"
        hrefs = []
        for i in range(5):
            if i:
                page.keyboard.press("Tab")
            state = page.evaluate("() => ({tag: document.activeElement.tagName, href: document.activeElement.getAttribute('href')})")
            assert state["tag"] == "A" and state["href"], (i, state, "菜单项应可用 Tab 逐个到达")
            hrefs.append(state["href"].split("?")[0])
        assert hrefs == ["/connectors", "/delegated-inbox", "/scheduled", "/instincts", "/workflows"], hrefs
        assert nav._focus_ring_visible(page), "菜单项焦点环不可见"
        # 2) Tab 走出末项即收起，焦点落到「设置」
        page.keyboard.press("Tab")
        page.wait_for_timeout(200)
        assert page.locator(MENU).count() == 0, "Tab 出界后菜单未收起"
        assert page.evaluate("() => document.activeElement?.getAttribute?.('data-sidebar-entry')") == "settings"
        # 3) Shift+Tab 回到「更多」，Space 打开；Esc 关闭且焦点回到按钮
        page.keyboard.press("Shift+Tab")
        page.keyboard.press(" ")
        page.locator(MENU).wait_for(state="visible", timeout=5_000)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
        assert page.locator(MENU).count() == 0, "Esc 未关闭菜单"
        assert page.evaluate("() => document.activeElement?.getAttribute?.('data-sidebar-entry')") == "more", "Esc 后焦点未回到「更多」"
        # 4) 点击菜单外收起
        page.locator(MORE).click()
        page.locator(MENU).wait_for(state="visible", timeout=5_000)
        page.mouse.click(width - 5, 5)
        page.wait_for_timeout(200)
        assert page.locator(MENU).count() == 0, "点击菜单外未收起"

        # 5) 低频新路径：经菜单打开本能页 → URL 命中、菜单收起、「更多」是当前页、只有它一个选中
        nav._open_more(page)
        page.locator(f"{MENU} a.nav-item[href^='/instincts']").click()
        page.wait_for_url(lambda url: "/instincts" in url, timeout=15_000)
        page.wait_for_timeout(400)
        if width >= 640:
            # 宽屏侧栏常驻：菜单收起，「更多」是当前页，且只有它一个选中
            assert page.locator(MENU).count() == 0
            current = page.evaluate("() => [...document.querySelectorAll(\"aside [data-sidebar-entry][aria-current='page']\")].map(e => e.getAttribute('data-sidebar-entry'))")
            assert current == ["more"], current
            # 菜单项只在展开时渲染：重新展开后，选中态落在对应那一项（且只有一项）
            nav._open_more(page)
            active = page.locator("aside a.nav-item.nav-item-active")
            assert active.count() == 1 and active.first.get_attribute("href").startswith("/instincts")
            nav._close_more(page)
            page.go_back(wait_until="load")
            page.wait_for_timeout(400)
        else:
            # 窄屏子页是整屏页（无侧栏）：经「返回工作区」回壳
            nav._back_to_workspace(page, lang, width)
            page.wait_for_timeout(300)
        nav._open_sessions_pane(page)

        # 6) 搜索行：键入只筛选（Enter 也不弹全局搜索），显示 N/M，Esc 只清筛选
        inp = page.locator(f"{SEARCH} input")
        inp.click()
        # 先按标题命中：列表只剩本会话，计数 1/总数；再换成无匹配词：0/总数
        page.keyboard.type("compact navigation")
        page.wait_for_timeout(300)
        shown = page.locator("aside .nav-item.group:visible").count()
        text = page.locator(f"{SEARCH}").inner_text()
        total = text.split("/")[1].split("\n")[0]
        assert shown == 1 and text.startswith(f"1/{total}"), (shown, text)
        inp.fill("")
        page.keyboard.type("zz-no-such-session")
        page.wait_for_timeout(250)
        # 列表里没有匹配项：计数 0/总数（总数取自上一步的计数，不依赖列表加载时序）
        assert page.locator(f"{SEARCH}").inner_text().startswith(f"0/{total}"), page.locator(f"{SEARCH}").inner_text()
        assert page.locator("aside .nav-item.group:visible").count() == 0
        page.keyboard.press("Enter")
        page.wait_for_timeout(400)
        dlg = "() => [...document.querySelectorAll('[role=dialog]')].some(e => e.offsetParent !== null)"
        assert not page.evaluate(dlg), "在筛选输入里按 Enter 不应打开全局搜索"
        assert inp.input_value() == "zz-no-such-session"
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        assert inp.input_value() == "", "Esc 未清空筛选"
        assert page.evaluate("() => document.activeElement?.tagName") == "INPUT", "清空筛选后焦点应留在输入框"
        assert not page.evaluate(dlg)

        # 7) 右侧入口与 ⌘K 都打开全局搜索；Esc 关闭后焦点回到触发它的元素
        page.locator(GLOBAL).click()
        page.wait_for_timeout(400)
        assert page.evaluate(dlg), "点击全局入口未打开搜索"
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        assert not page.evaluate(dlg), "Esc 未关闭搜索"
        assert page.evaluate("() => document.activeElement?.hasAttribute?.('data-sidebar-global-search')"), "Esc 后焦点未回到全局入口"
        page.keyboard.press("Meta+k")
        page.wait_for_timeout(400)
        assert page.evaluate(dlg), "⌘K 未打开搜索"
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        assert not page.evaluate(dlg)
        assert nav._overflow(page) <= 1
        nav._shot(page, "UIX-02", lang, "light", vname, "after-keyboard")
    finally:
        gen.close()


# ---- UIX-03 三档字号与皮肤 -------------------------------------------------------------


@pytest.mark.parametrize("theme", ["light", "dark", "pixel-desktop"])
@pytest.mark.parametrize("size", ["small", "medium", "large"])
def test_uix03_font_sizes_and_skins_keep_entries_readable(tmp_path, theme, size):
    nav._require_runtime()
    gen = nav._boot(tmp_path / f"uix03-{theme}-{size}", lang="zh-CN", theme=theme, viewport=(1280, 820))
    shell = next(gen)
    page = shell.page
    try:
        _new_session(shell)
        page.evaluate(f"() => localStorage.setItem('ginno-font-prefs', JSON.stringify({{family: 'inter', size: '{size}'}}))")
        for pref in (200, 288, 400):
            _set_sidebar_width(page, pref)
            page.reload(wait_until="load")
            page.locator("aside [data-sidebar-entry='tasks']").first.wait_for(state="attached", timeout=30_000)
            m = _measure(page)
            where = (theme, size, pref)
            assert m["rootFont"] == {"small": "14px", "medium": "16px", "large": "18px"}[size], (where, "字号偏好未生效", m["rootFont"])
            assert not m["labelsClipped"], (where, "入口文字被截断", m["labelsClipped"])
            hs = page.evaluate(
                "() => [...document.querySelectorAll('[data-sidebar-footer-row] > a, [data-sidebar-footer-row] > div > button')].map(e => Math.round(e.getBoundingClientRect().height * 10) / 10)")
            assert min(hs) >= 44, (where, "大字号下入口命中范围", hs)
            assert m["overflow"] <= 1, (where, "页面横向溢出", m["overflow"])
            _assert_topbar(page, str(where), m)
            nav._open_more(page)
            rows = page.evaluate(
                "() => [...document.querySelectorAll('[data-sidebar-more-menu] a.nav-item')].map(a => Math.round(a.getBoundingClientRect().height * 10) / 10)")
            assert len(rows) == 5 and max(rows) - min(rows) <= 1, (where, "菜单项不等高", rows)
            nav._close_more(page)
            if pref == 288:
                nav._shot(page, "UIX-03", "zh-CN", theme, "1280x820", f"font-{size}")
        # 偏好仍持久化（本用例没改过它以外的键）
        assert json.loads(page.evaluate("() => localStorage.getItem('ginno-font-prefs')"))["size"] == size
    finally:
        gen.close()


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
@pytest.mark.parametrize("touch", [False, True])
def test_footer_menu_uses_sidebar_width_and_preserves_labels(tmp_path, lang, touch):
    gen = nav._boot(tmp_path, lang=lang, viewport=(1280, 820))
    shell = next(gen)
    page = shell.page
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": touch})
        assert page.evaluate("matchMedia('(pointer: coarse)').matches") == touch
        for width in (200, 288, 400):
            _set_sidebar_width(page, width)
            page.reload(wait_until="load")
            page.locator(MORE).wait_for(state="visible")
            nav._open_more(page)
            menu = page.locator(MENU)
            footer = page.locator("[data-sidebar-footer]")
            box = menu.bounding_box()
            assert abs(box["width"] - footer.bounding_box()["width"]) <= 2, (width, box)
            labels = menu.locator("a .truncate").evaluate_all(
                "els => els.map(e => [e.textContent, e.scrollWidth, e.clientWidth])")
            assert len(labels) == 5 and all(text and 0 < sw <= cw + 1 for text, sw, cw in labels), labels
            if touch:
                targets = footer.locator("a, button").evaluate_all(
                    "els => els.map(e => [e.offsetWidth, e.offsetHeight])")
                assert len(targets) >= 10 and min(map(min, targets)) >= 44, targets
            nav._close_more(page)
    finally:
        gen.close()
