"""Agent13 外壳 QA（P01-04 九入口 / P10-01 键盘与缩放 / P02-04 首页与模型）。

对 docs/agent-product-review（v1.3）里「it_20 后仍缺真实端到端 + 显示留证」的三条
在 dist sidecar + 真实 Chromium 上补断言；证据表里已有充分证据的条目不重复。

1. P01-04 九入口：个人 / 团队两空间的页脚入口顺序、文案、图标、等高、版权与测试版
   标识（新设计 2/5 起：四常驻 + 「更多」菜单，低频项经菜单点开）；逐个点开可达且只有一个
   选中态；通知入口有可访问名称。1280×800 与
   390×844、中英、浅深、100% / 200% 四维矩阵，逐格截图留证。
2. P10-01 键盘与窄屏：只用 Tab/Enter 到达入口，焦点环可见；通知弹层 Esc 关闭后焦点
   回到触发项；⌘K 搜索弹窗 Esc 关闭；200% 缩放下最后一个入口仍可到达。
3. P02-04 首页与模型覆盖：本地可记录调用的 OpenAI 兼容替身网关（记录每个请求的
   ``model``）；首页只列本人会话、快捷任务预填可编辑且不建会话；改角色默认模型后
   旧会话仍走显式模型、新建走新默认；模型 chip 的 title 区分「角色绑定」与「本会话」，
   80 字符模型名可看全文。

隔离：HOME 与 GINNO_HOME 同指 tmp（_isolated_sidecar），端口向内核要；模型只走
假模型或本地替身网关。bundle 未构建 / 无 playwright 时跳过（与同类用例一致）。
截图目录：``GINNO_QA_EVIDENCE_DIR``，缺省 ``packages/runtime/dist/qa-evidence/agent13-shell``。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

import pytest

import _isolated_sidecar as iso

pytestmark = pytest.mark.e2e

_RUNTIME_DIST = Path(__file__).resolve().parents[2] / "dist" / "ginno-runtime"
RUNTIME_BIN = _RUNTIME_DIST / "ginno-runtime"
_EVIDENCE = Path(os.environ.get("GINNO_QA_EVIDENCE_DIR") or (_RUNTIME_DIST.parent / "qa-evidence" / "agent13-shell"))

VIEWPORTS = [(1280, 800, "1280x800"), (390, 844, "390x844")]
ZOOMS = [("1", "zoom100"), ("2", "zoom200")]

# 页脚入口（连接器 → 代聊 → 定时任务 → 后台任务 → 知识库 → 本能 → 工作流 → 设置），
# 第 9 个是通知铃（按钮，不是链接）。文案取自 messages/{zh-CN,en}/shell.json 的 nav.*。
NAV_ICONS = ["cable", "messages-square", "alarm-clock", "square-terminal",
             "book-open", "sparkles", "workflow", "settings"]
NAV_LABELS = {
    "zh-CN": ["连接器", "代聊", "定时任务", "后台任务", "知识库", "本能", "工作流", "设置"],
    "en": ["Connectors", "Delegated Chats", "Scheduled Tasks", "Background Tasks",
           "Knowledge Base", "Instincts", "Workflows", "Settings"],
}
NAV_PATHS = ["/connectors", "/delegated-inbox", "/scheduled", "/tasks", "/kb",
             "/instincts", "/workflows", "/settings/connections/model-api"]
BETA = {"zh-CN": "测试版", "en": "BETA"}
BELL_PREFIX = {"zh-CN": "通知收件箱", "en": "Notice inbox"}
BACK_TO_WORKSPACE = {"zh-CN": "返回工作区", "en": "Back to workspace"}
AGENT_TAB = {"zh-CN": "智能体", "en": "Agents"}
TEAM_TAB = {"zh-CN": "团队", "en": "Teams"}


def _settings(lang: str, providers: dict | None = None, **extra) -> dict:
    return {
        "default_provider": "custom",
        "bypass_permissions": True,
        "language": lang,
        "providers": providers or {
            "custom": {"enabled": True, "protocol": "openai-compatible", "name": "t",
                       "api_key": "k", "base_url": "http://127.0.0.1:1", "model": "m",
                       "max_tokens": 100, "temperature": 0.7, "timeout_s": 5},
        },
        "permissions": {"allow": [], "deny": [], "ask": []},
        "hooks": {},
        "knowledge": {"enabled": False},
        **extra,
    }


class Shell(NamedTuple):
    page: object
    port: int
    home: Path
    base: str

    def api(self, path: str, data=None, method=None):
        return _api(self.port, path, data, method)


API_TIMEOUT = 20.0  # 秒；大规模库用例可调大（见 test_packaged_ui_a13_shell_scale）


def _api(port: int, path: str, data=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method=method,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=API_TIMEOUT) as r:
        return json.loads(r.read().decode())


def _require_runtime() -> None:
    if not RUNTIME_BIN.exists():
        pytest.skip("packaged sidecar not built (run `make runtime`)")
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        pytest.skip("playwright not installed")


def _boot(tmp_path, *, lang="zh-CN", theme="light", viewport=(1280, 800), settings=None, env=None,
          fake_llm=True):
    """起隔离 sidecar + Chromium，yield Shell。HOME/GINNO_HOME 同指 tmp_path/home。"""
    _require_runtime()
    from playwright.sync_api import sync_playwright

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(
        json.dumps(settings or _settings(lang), ensure_ascii=False), encoding="utf-8")
    side = iso.spawn_isolated(
        home, str(RUNTIME_BIN),
        extra_env={**({"GINNO_FAKE_LLM": "1"} if fake_llm else {}), **(env or {})},
        err_log=tmp_path / "sidecar-stderr.log")
    try:
        side.wait_health(90)
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            # 浏览器 locale 故意钉 en-US：应用语言由设置决定，不得跟随 navigator.language
            page = browser.new_page(locale="en-US", viewport={"width": viewport[0], "height": viewport[1]})
            page.add_init_script(
                f"localStorage.setItem('ginno.language', {json.dumps(lang)});"
                f"localStorage.setItem('ginno-theme', {json.dumps(theme)});")
            page.goto(f"http://127.0.0.1:{side.port}/", wait_until="load")
            yield Shell(page, side.port, home, f"http://127.0.0.1:{side.port}")
            browser.close()
    finally:
        side.stop()


def _shot(page, case: str, lang: str, theme: str, viewport: str, state: str, extra: str = "") -> Path:
    """按 用例ID_构建_视口_主题_语言_状态 命名截图，返回路径（供报告引用）。"""
    _EVIDENCE.mkdir(parents=True, exist_ok=True)
    # Always label evidence with the runtime used by this browser.
    build_info = RUNTIME_BIN.parent / "_internal" / "build-info.json"
    build = json.loads(build_info.read_text(encoding="utf-8"))["fingerprint"]
    name = f"{case}_{build}_{viewport}_{theme}_{lang}_{state}{('_' + extra) if extra else ''}.png"
    path = _EVIDENCE / name
    page.screenshot(path=str(path))
    return path


def _overflow(page) -> int:
    """页面横向溢出的 CSS 像素数（显示验收：不超过 1）。"""
    return page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth")


def _set_zoom(page, zoom: str) -> None:
    """200% 缩放用 body 的 CSS zoom 触发重排（等价于浏览器重排缩放）。"""
    page.evaluate(f"() => {{ document.body.style.zoom = '{zoom}'; }}")
    page.wait_for_timeout(250)


def _footer(page):
    return page.locator("aside a.nav-item")


_ENTRY_JS = """() => [...document.querySelectorAll("aside [data-sidebar-entry]")].map(a => [
    a.getAttribute('href'), a.innerText.split('\\n')[0],
    (a.querySelector('svg')?.getAttribute('class') || '').split(' ').find(c => c.startsWith('lucide-') && c !== 'lucide') || '',
    Math.round(a.getBoundingClientRect().height * 10) / 10])"""


def _footer_rows(page) -> list:
    """页脚入口行：常驻四项（含「更多」按钮）+ 展开时的菜单项。字段同旧页脚。"""
    return page.evaluate(_ENTRY_JS)


# ---- 新设计 2/5 紧凑页脚（docs/design/ui-style.md「工作区」）-----------------------------
# 原八行入口不变，只是位置变了：任务｜知识库｜更多｜设置 四个高频文字入口常驻一行，
# 连接器/代聊/定时任务/本能/工作流 五个低频入口收进「更多」菜单。顺序、文案、图标、
# 等高、选中态、版权与通知铃的断言强度不降，只是分「常驻」与「菜单」两段查。
DIRECT_KEYS = ["tasks", "kb", "more", "settings"]
DIRECT_ICONS = ["square-terminal", "book-open", "chevron-up", "settings"]
DIRECT_LABELS = {
    "zh-CN": ["任务", "知识库", "更多", "设置"],
    "en": ["Tasks", "Library", "More", "Settings"],
}
MORE_MENU = "aside [data-sidebar-more-menu]"
MORE_BUTTON = "aside [data-sidebar-entry='more']"
MORE_NAV_INDEX = [0, 1, 2, 5, 6]  # 菜单五项对应 NAV_PATHS / NAV_ICONS / NAV_LABELS 的下标


def _open_more(page) -> None:
    """展开「更多」菜单（已展开则不动）。"""
    btn = page.locator(MORE_BUTTON)
    if btn.get_attribute("aria-expanded") != "true":
        btn.click()
    page.locator(MORE_MENU).wait_for(state="visible", timeout=5_000)


def footer_entry(page, href: str):
    """页脚入口链接定位器（供其它用例复用）：低频入口住在「更多」菜单里，未展开时先展开。
    href 为前缀匹配（本能入口带 ?agent= / ?team=1 查询串）。"""
    link = page.locator(f"aside [data-sidebar-footer] a[href^='{href}']").first
    if page.locator(f"aside [data-sidebar-more-menu] a[href^='{href}']").count() == 0:
        btn = page.locator(MORE_BUTTON)
        if btn.get_attribute("aria-expanded") != "true":
            btn.click()
        page.locator(MORE_MENU).wait_for(state="visible", timeout=5_000)
    return link


def _close_more(page) -> None:
    if page.locator(MORE_MENU).count():
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)


def _assert_compact_entries(page, lang: str, where: str) -> None:
    labels = NAV_LABELS[lang]
    nav = page.locator("aside:has(a.nav-item)")
    # 常驻四入口：顺序、文案、图标、等高、命中范围 ≥44px、同一行（顶边一致）
    direct = page.evaluate("""() => [...document.querySelectorAll('[data-sidebar-footer-row] > a, [data-sidebar-footer-row] > div > button')]
        .filter(e => e.offsetParent !== null).map(e => [
        e.getAttribute('data-sidebar-entry'), e.innerText.split('\\n')[0],
        (e.querySelector('svg')?.getAttribute('class') || '').split(' ').find(c => c.startsWith('lucide-') && c !== 'lucide') || '',
        Math.round(e.getBoundingClientRect().height * 10) / 10, Math.round(e.getBoundingClientRect().top)])""")
    assert [r[0] for r in direct] == DIRECT_KEYS, (where, direct)
    for i, (key, text, icon, h, top) in enumerate(direct):
        assert text.startswith(DIRECT_LABELS[lang][i]), (where, i, text)  # 「更多」可带待办角标
        assert icon == f"lucide-{DIRECT_ICONS[i]}", (where, i, icon)
        assert h >= 44, (where, "入口命中范围 <44px", key, h)
    assert max(r[4] for r in direct) - min(r[4] for r in direct) <= 1, (where, "入口不在同一行", direct)
    # 菜单收起时不渲染菜单项（低频入口不占会话列表空间）
    assert page.locator(MORE_MENU).count() == 0, (where, "菜单默认应收起")
    _open_more(page)
    rows = page.evaluate("""() => [...document.querySelectorAll('aside [data-sidebar-more-menu] a.nav-item')].map(a => [
        a.getAttribute('href'), a.innerText.split('\\n')[0],
        (a.querySelector('svg')?.getAttribute('class') || '').split(' ').find(c => c.startsWith('lucide-') && c !== 'lucide') || '',
        Math.round(a.getBoundingClientRect().height * 10) / 10])""")
    assert len(rows) == 5, (where, rows)
    for i, (href, text, icon, _h) in enumerate(rows):
        ni = MORE_NAV_INDEX[i]
        assert href == NAV_PATHS[ni] or (ni == 5 and href.startswith("/instincts")), (where, i, href)
        # 本能项的测试版徽标是行内元素（en 下与文字同一行），只比对前缀
        assert (text.startswith(labels[ni]) if ni == 5 else text == labels[ni]), (where, i, text)
        assert icon == f"lucide-{NAV_ICONS[ni]}", (where, i, icon)
    heights = [r[3] for r in rows]
    assert max(heights) - min(heights) <= 1, (where, "入口不等高", heights)
    # 菜单带语义角色；本能带测试版标识；页脚保留版权；通知铃带可访问名称（含未读数）
    assert page.locator(MORE_MENU).get_attribute("role") == "menu", (where, "菜单角色")
    instinct = page.locator(MORE_MENU).locator("a.nav-item").nth(3)
    assert BETA[lang].upper() in instinct.inner_text().upper(), (where, instinct.inner_text())  # DOM 为「Beta」+ CSS 大写
    footer_text = page.locator("[data-sidebar-footer]").inner_text()
    assert "© 2026 GinnoWork" in footer_text, (where, footer_text)
    bell = nav.locator(f"button[aria-label^='{BELL_PREFIX[lang]}']")
    assert bell.count() == 1, (where, "通知入口", bell.count())
    assert "0" in bell.get_attribute("aria-label")  # 零计数仍有可访问名称
    _close_more(page)
def _open_sessions_pane(page) -> None:
    """窄屏应用壳顶部「会话 / 聊天 / 详情」切换；页脚在「会话」面板里（第 1 个按钮）。"""
    pane = page.locator("nav[aria-label]")
    if pane.count() and pane.first.is_visible() and pane.first.get_by_role("button").count() >= 3:
        pane.first.get_by_role("button").first.click()
        page.wait_for_timeout(200)


def _back_to_workspace(page, lang: str, width: int) -> None:
    """窄屏子页是整屏页（无侧栏），经「返回工作区」链接回到壳，再切回「会话」面板。"""
    if width >= 640:
        return
    page.get_by_role("link", name=BACK_TO_WORKSPACE[lang]).first.click()
    page.wait_for_url(lambda url: url.rstrip("/") == f"http://127.0.0.1:{_port(page)}", timeout=15_000)
    page.locator("nav[aria-label]").first.wait_for(state="visible", timeout=15_000)


def _click_entry(page, index: int) -> None:
    """按原八入口下标点开：常驻项直接点，其余经「更多」菜单（低频新路径）。"""
    _open_sessions_pane(page)
    direct = {3: "tasks", 4: "kb", 7: "settings"}
    if index in direct:
        link = page.locator(f"aside [data-sidebar-entry='{direct[index]}']")
        assert link.get_attribute("href") == NAV_PATHS[index], (index, link.get_attribute("href"))
    else:
        _open_more(page)
        # 本能入口带查询串（?agent= / ?team=1），按前缀匹配
        link = page.locator(f"aside [data-sidebar-more-menu] a.nav-item[href^='{NAV_PATHS[index]}']")
    link.scroll_into_view_if_needed()
    link.click()
    page.wait_for_url(lambda url: url.startswith(_entry_url(page, index)), timeout=15_000)
    if index in direct:
        current = [direct[index]]
    else:
        # 导航后菜单收起，不残留弹层；低频页打开时「更多」自己呈现选中态
        page.wait_for_timeout(300)
        assert page.locator(MORE_MENU).count() == 0, (index, "导航后「更多」菜单应收起")
        current = ["more"]
        # 菜单项只在展开时渲染：重新展开后选中态落在对应项（且只有一项）。
        # 窄屏子页是整屏页，侧栏不可见无法展开——此时由下方 aria-current 断言覆盖。
        if (page.viewport_size or {}).get("width", 1280) >= 640:
            _open_more(page)
            active = page.locator("aside a.nav-item.nav-item-active")
            assert active.count() == 1, index
            assert active.first.get_attribute("href").startswith(NAV_PATHS[index])
            _close_more(page)
    got = page.evaluate("""() => [...document.querySelectorAll("aside [data-sidebar-entry][aria-current='page']")].map(e => e.getAttribute('data-sidebar-entry'))""")
    assert got == current, (index, got)


def _entry_url(page, index: int) -> str:
    base = page.url.split("/")[2]
    path = NAV_PATHS[index]
    return f"http://{base}{path}" if path != "/instincts" else f"http://{base}/instincts"


def _port(page) -> str:
    return page.url.split("/")[2].split(":")[1]


# ---- P01-04 九入口（2026-12-19 起为「四常驻 + 更多菜单」，契约见 _assert_compact_entries） -----------------------------------------------------------------


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("viewport", VIEWPORTS, ids=[v[2] for v in VIEWPORTS])
@pytest.mark.parametrize("zoom", ZOOMS, ids=[z[1] for z in ZOOMS])
def test_p01_04_nine_entries_in_order_reachable_in_both_spaces(tmp_path, lang, theme, viewport, zoom):
    """语言 × 主题 × 视口 × 缩放 = 16 个独立用例（每个自带隔离 sidecar，单例远低于 120s 兜底）。"""
    _require_runtime()
    width, height, vname = viewport
    zoom, zname = zoom
    gen = _boot(tmp_path / f"{lang}-{theme}-{vname}-{zname}", lang=lang, theme=theme,
                viewport=(width, height))
    page = next(gen).page
    try:
        page.locator("aside [data-sidebar-entry='tasks']").first.wait_for(state="attached", timeout=30_000)
        assert page.evaluate("() => document.documentElement.lang") == lang
        cls = page.evaluate("() => document.documentElement.className")
        assert ("light" in cls) == (theme == "light"), cls
        _set_zoom(page, zoom)
        _open_sessions_pane(page)
        _assert_compact_entries(page, lang, "personal")
        assert _overflow(page) <= 1, ("personal", vname, zname, _overflow(page))
        # 200% 缩放：最后一个常驻入口（设置）仍可滚到并完整落在视口内
        last = page.locator("aside [data-sidebar-entry='settings']")
        last.scroll_into_view_if_needed()
        box = last.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (vname, zname, box)
        _shot(page, "P01-04", lang, theme, vname, "initial", zname)

        # 团队空间：同一组入口，文案与图标一致
        tabs = page.get_by_role("tablist").filter(has_text=AGENT_TAB[lang])
        team = tabs.get_by_role("tab").filter(has_text=TEAM_TAB[lang])
        team.click()
        page.wait_for_url(lambda url: url.rstrip("/").endswith("/team"), timeout=15_000)
        assert team.get_attribute("aria-selected") == "true"
        assert BETA[lang].upper() in team.inner_text().upper()
        page.wait_for_timeout(600)
        _open_sessions_pane(page)
        _assert_compact_entries(page, lang, "team")
        assert _overflow(page) <= 1, ("team", vname, zname)
        _shot(page, "P01-04", lang, theme, vname, "team", zname)

        # 逐个点开：URL 命中、只此一项选中、页面有内容、无横向溢出
        for space in ("personal", "team"):
            if space == "personal":
                page.goto(f"http://127.0.0.1:{_port(page)}/", wait_until="load")
                page.wait_for_timeout(500)
                _set_zoom(page, zoom)
            for i in range(8):
                _click_entry(page, i)
                page.wait_for_timeout(500)
                main = page.evaluate(
                    "() => (document.querySelector('main') || document.body).innerText.trim().length")
                assert main > 0, (space, i, NAV_PATHS[i])
                assert _overflow(page) <= 1, (space, i, vname, zname, _overflow(page))
                if i == 4:  # 知识库页留一张「操作后」
                    _shot(page, "P01-04", lang, theme, vname, f"after-{space}-kb", zname)
                _back_to_workspace(page, lang, width)
                if width < 640:
                    _set_zoom(page, zoom)
                    _open_sessions_pane(page)
                    if space == "team":
                        # 观察（非断言）：窄屏「返回工作区」固定回到个人空间，团队空间需重新点页签
                        team_tab = page.get_by_role("tablist").get_by_role("tab").nth(1)
                        if team_tab.get_attribute("aria-selected") != "true":
                            team_tab.click()
                            page.wait_for_url(lambda url: url.rstrip("/").endswith("/team"), timeout=15_000)
                            _set_zoom(page, zoom)
                            _open_sessions_pane(page)
    finally:
        gen.close()



# ---- P10-01 键盘与窄屏 -------------------------------------------------------------


def _tab_until(page, pred_js: str, limit: int = 250):
    """只用 Tab 把焦点移到满足 pred_js(document.activeElement) 的元素，返回该元素描述。"""
    page.evaluate("() => { document.activeElement && document.activeElement.blur(); }")
    for _ in range(limit):
        page.keyboard.press("Tab")
        if page.evaluate(pred_js):
            return page.evaluate("() => ({tag: document.activeElement.tagName, href: document.activeElement.getAttribute('href'), label: document.activeElement.getAttribute('aria-label')})")
    raise AssertionError("Tab 未到达目标: " + pred_js)


def _focus_ring_visible(page) -> bool:
    return page.evaluate("""() => { const e = document.activeElement; const s = getComputedStyle(e);
        return (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0)
            || (s.boxShadow && s.boxShadow !== 'none'); }""")


@pytest.mark.parametrize("lang", ["zh-CN", "en"])
def test_p10_01_keyboard_only_reaches_entries_focus_ring_and_esc_returns(tmp_path, lang):
    _require_runtime()
    problems: list = []
    for width, height, vname in VIEWPORTS:
        for zoom, zname in ZOOMS:
            gen = _boot(tmp_path / f"kb-{lang}-{vname}-{zname}", lang=lang, viewport=(width, height))
            page = next(gen).page
            try:
                page.locator("aside [data-sidebar-entry='tasks']").first.wait_for(state="attached", timeout=30_000)
                _set_zoom(page, zoom)
                _open_sessions_pane(page)
                # 只用键盘到达「知识库」入口：焦点环可见，Enter 打开
                reached = _tab_until(page, "() => document.activeElement?.getAttribute?.('href') === '/kb'")
                assert reached["tag"] == "A", reached
                assert _focus_ring_visible(page), ("焦点环不可见", vname, zname)
                hit_h = page.evaluate("() => document.activeElement.getBoundingClientRect().height")
                assert hit_h >= 24, ("入口可点击区域过矮", hit_h)
                _shot(page, "P10-01", lang, "light", vname, "focus-kb", zname)
                page.keyboard.press("Enter")
                page.wait_for_url(lambda url: url.rstrip("/").endswith("/kb"), timeout=15_000)
                head = page.evaluate(
                    "() => (document.querySelector('main') || document.body).innerText.trim().split('\\n').slice(0, 3)")
                assert head[0] == NAV_LABELS[lang][4] or head[1] == NAV_LABELS[lang][4], head
                assert _overflow(page) <= 1
                if width >= 640:
                    page.go_back(wait_until="load")
                    page.wait_for_url(lambda url: url.rstrip("/") == f"http://127.0.0.1:{_port(page)}", timeout=15_000)
                else:
                    _back_to_workspace(page, lang, width)
                _set_zoom(page, zoom)
                _open_sessions_pane(page)

                # 通知铃：键盘到达 → Enter 打开右侧「通知」面板（焦点不丢到 body）
                bell_js = ("() => (document.activeElement?.getAttribute?.('aria-label') || '')"
                           f".startsWith('{BELL_PREFIX[lang]}')")
                _tab_until(page, bell_js)
                assert _focus_ring_visible(page), ("铃铛焦点环不可见", vname, zname)
                page.keyboard.press("Enter")
                page.wait_for_timeout(600)
                page.locator("#right-panel-content").wait_for(state="visible", timeout=10_000)
                if width >= 640:  # 宽屏是常驻停靠栏：焦点不离开触发项
                    assert page.evaluate(bell_js), "打开通知面板后焦点丢失"
                _shot(page, "P10-01", lang, "light", vname, "notice-open", zname)
                # 窄屏右侧面板是抽屉：Esc 收起后焦点须回到触发项（铃）
                if width < 640:
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)
                    assert not page.evaluate(
                        "() => document.getElementById('right-panel-content')?.offsetParent !== null"), "Esc 后通知抽屉未收起"
                    assert page.evaluate(bell_js), "Esc 收起通知抽屉后焦点未回到通知铃"
                    _open_sessions_pane(page)

                # 搜索弹窗（Enter 触发，role=dialog）：Esc 关闭后焦点须回到触发项
                trigger_js = ("() => (document.activeElement?.innerText || '').startsWith("
                              + json.dumps(("搜索会话" if lang == "zh-CN" else "Search sessions")) + ")")
                _tab_until(page, trigger_js)
                page.keyboard.press("Enter")
                page.wait_for_timeout(500)
                dlg_open = "() => [...document.querySelectorAll('[role=dialog]')].some(e => e.offsetParent !== null)"
                assert page.evaluate(dlg_open), "Enter 后未出现搜索弹窗"
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                assert not page.evaluate(dlg_open), "Esc 后搜索弹窗未关闭"
                assert page.evaluate(trigger_js), "Esc 后焦点未回到触发项（搜索会话）"
                assert _overflow(page) <= 1, (vname, zname)
            except AssertionError as e:
                # 不放宽标准：逐格记录，结尾统一判失败（每格证据独立保留）
                problems.append(f"{vname}/{zname}: {e}")
                _shot(page, "P10-01", lang, "light", vname, "FAILED", zname)
            finally:
                gen.close()
    assert not problems, "P10-01 失败格子：\n" + "\n".join(problems)


# ---- P02-04 首页与模型覆盖 -----------------------------------------------------------


def _gateway(traffic: list):
    """OpenAI 兼容替身：记录每个 chat/completions 请求体，回一句含模型名的流式答案。"""

    class Gateway(BaseHTTPRequestHandler):
        def _body(self, body, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            traffic.append((self.path, {"model": None, "messages": []}))
            self._body(json.dumps({"object": "list", "data": []}).encode(), "application/json")

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            traffic.append((self.path, request))
            chunk = {"id": "chatcmpl_a13", "object": "chat.completion.chunk", "created": 1,
                     "model": request["model"]}
            events = [
                dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": "已回答"},
                                      "finish_reason": None}]),
                dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
            ]
            body = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
            self._body((body + "data: [DONE]\n\n").encode(), "text/event-stream")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _wait_models(traffic: list, needle: str, timeout: float = 20.0) -> list:
    """轮询等含 needle 的用户消息到达网关并拿到模型名（不裸查一次就断言）。"""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = _models_for(traffic, needle)
        if got:
            return got
        time.sleep(0.3)
    raise AssertionError(f"网关未收到含「{needle}」的请求；共记录 {len(traffic)} 条：{[t[0] for t in traffic]}")


def _models_for(traffic: list, needle: str) -> list:
    """含 needle 用户消息的 chat/completions 请求所用模型（按到达顺序）。"""
    out = []
    for path, body in traffic:
        if not path.endswith("/chat/completions") or not body.get("messages"):
            continue
        if any(needle in json.dumps(m.get("content", ""), ensure_ascii=False) for m in body["messages"]):
            out.append(body["model"])
    return out


def test_p02_04_home_lists_only_own_sessions_quick_task_and_model_override(tmp_path):
    _require_runtime()
    long_model = "m3-" + "x" * 77  # 连续 80 字符模型名
    providers = {
        "pa": {"enabled": True, "protocol": "openai-compatible", "name": "甲", "api_key": "k",
               "base_url": "http://127.0.0.1:1", "model": "m1", "models": ["m1", "m2"]},
        "pb": {"enabled": True, "protocol": "openai-compatible", "name": "乙", "api_key": "k",
               "base_url": "http://127.0.0.1:1", "model": long_model, "models": [long_model]},
    }
    traffic: list = []
    server = _gateway(traffic)
    try:
        for p in providers.values():
            p["base_url"] = f"http://127.0.0.1:{server.server_port}/v1"
        gen = _boot(tmp_path / "home", settings=_settings("zh-CN", providers, default_provider="pa"),
                    fake_llm=False)
        shell = next(gen)
        page, port = shell.page, shell.port
        try:
            # 研究员默认甲 M1；旧会话显式指定 M2；开发助手另有一条会话（不得出现在研究员首页）
            assert shell.api("/api/agents/research", {"provider": "pa", "model": "m1"}, "PUT")["ok"]
            old = shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                              "title": "旧会话-显式M2", "agent_id": "research",
                                              "provider": "pa", "model": "m2"})
            shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                        "title": "开发助手专属会话", "agent_id": "dev"})
            assert old["model"] == "m2" and old["agent_id"] == "research"
            before = len(shell.api("/api/sessions?project_slug=default"))

            page.reload(wait_until="load")
            page.locator("[data-agent-group-name='research']").wait_for(state="visible", timeout=30_000)
            page.locator("[data-agent-group-name='research']").click()
            home = page.locator("[data-agent-home='research']")
            home.wait_for(state="visible", timeout=10_000)
            home_text = home.inner_text()
            assert "旧会话-显式M2" in home_text
            assert "开发助手专属会话" not in home_text, "首页列出了别人的会话"
            _shot(page, "P02-04", "zh-CN", "light", "1280x800", "home")

            # 快捷任务：应用语言为中文 → 中文文案；点击只预填、可编辑、不建会话
            quick = home.locator("ul li button")
            first_text = quick.first.inner_text().strip()
            quick.first.click()
            ta = page.locator("textarea:visible").first
            ta.wait_for(state="visible", timeout=10_000)
            assert ta.input_value() == first_text, "快捷任务未预填"
            assert ta.is_editable()
            ta.fill(first_text + "（我改过了）")
            assert ta.input_value().endswith("（我改过了）")
            assert len(shell.api("/api/sessions?project_slug=default")) == before, "点快捷任务创建了会话"
            _shot(page, "P02-04", "zh-CN", "light", "1280x800", "quick-prefilled")

            # 把研究员默认模型改为乙 M3（80 字符名）
            assert shell.api("/api/agents/research", {"provider": "pb", "model": long_model}, "PUT")["ok"]
            page.reload(wait_until="load")
            page.locator("[data-agent-group-name='research']").wait_for(state="visible", timeout=30_000)
            page.locator("[data-agent-group-name='research']").click()
            chip = page.locator("button[title^='下一个会话将使用']")
            chip.wait_for(state="visible", timeout=10_000)
            title = chip.get_attribute("title")
            assert long_model in title, ("长模型名无法查看全文", title)
            assert "调研助手" in title
            # 视觉上省略（文本被裁切）、全文在 title 里可查看
            assert chip.evaluate("e => e.scrollWidth > e.clientWidth || [...e.querySelectorAll('*')].some(x => x.scrollWidth > x.clientWidth)"), "80 字符模型名未被省略，可能撑破布局"
            _shot(page, "P02-04", "zh-CN", "light", "1280x800", "home-after-default-change")

            # 旧会话：chip 标明「本会话」；发送走显式 M2
            page.get_by_text("旧会话-显式M2", exact=True).first.click()
            sess_chip = page.locator("button[title^='切换本会话的模型']")
            sess_chip.first.wait_for(state="visible", timeout=10_000)
            assert "本会话" in sess_chip.first.get_attribute("title"), "会话内 chip 未标明模型来源是本会话"
            assert sess_chip.first.inner_text().strip() == "m2"
            ta = page.locator("textarea:visible").first
            ta.click()
            ta.fill("旧会话提问")
            ta.press("Enter")
            assert _wait_models(traffic, "旧会话提问")[-1] == "m2"

            # 新会话：从研究员组 ＋ 进入，chip 标明「绑定」且为新默认 M3
            page.get_by_role("button", name="+ 调研助手", exact=True).first.click()
            new_chip = page.locator("button[title^='下一个会话将使用']")
            new_chip.first.wait_for(state="visible", timeout=10_000)
            assert long_model in new_chip.first.get_attribute("title")
            _shot(page, "P02-04", "zh-CN", "light", "1280x800", "new-draft")
            ta = page.locator("textarea:visible").first
            ta.click()
            ta.fill("新会话提问")
            ta.press("Enter")
            assert _wait_models(traffic, "新会话提问")[-1] == long_model
            page.get_by_text("已回答", exact=True).last.wait_for(state="visible", timeout=20_000)
            sessions = shell.api("/api/sessions?project_slug=default")
            assert len(sessions) == before + 1
            new = [s for s in sessions if s["title"] not in ("旧会话-显式M2", "开发助手专属会话")]
            assert len(new) == 1 and new[0]["agent_id"] == "research"

            # 显示验收（放在最后，不影响上面功能步骤的留证）：应用语言为中文时快捷任务须为中文
            page.reload(wait_until="load")
            page.locator("[data-agent-group-name='research']").wait_for(state="visible", timeout=30_000)
            page.locator("[data-agent-group-name='research']").click()
            texts = page.locator("[data-agent-home='research'] ul li button").all_inner_texts()
            _shot(page, "P02-04", "zh-CN", "light", "1280x800", "quick-language")
            bad = [t for t in texts if not any("\u4e00" <= ch <= "\u9fff" for ch in t)]
            assert not bad, ("中文界面下快捷任务不是中文（跟随了浏览器语言）", bad)
        finally:
            gen.close()
    finally:
        server.shutdown()
