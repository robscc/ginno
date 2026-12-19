"""Packaged-UI e2e：全局视觉基础（新设计 1/5）——弹窗标题对比度、紧凑令牌、键盘焦点。

CLAUDE.md 红线：前端交互改动必须配 packaged UI 用例。本文件覆盖 fix/ui-compact-foundation：

1. 三处弹窗（ImageSaveDialog / DelegatedGuideDialog / RunConfirmation）的标题与外层
   ``<dialog>`` 使用**源码里的真实 className**（测试运行时从 tsx 解析，不手抄）注入到
   真实页面，在暗色 / 浅色 / 像素皮肤下读计算样式，断言文字色对弹窗底色 ≥4.5:1；
   同时用修复前的 ``text-base font-semibold`` 做对照，断言它在真实 Chromium 里
   确实退化到接近 1:1（风险复现）。
2. 紧凑令牌：``.ui-control`` 32px、``.ui-action`` 28px、``.ui-panel-pad`` 12px、
   ``.text-ui-font`` 13px（中档），三档根字号下按比例缩放；body 字号未被缩小；
   裸 ``<button>`` 没有被全局加高。
3. 键盘焦点：无自带样式的按钮聚焦后有 2px 品牌紫描边；``outline-none`` +
   ``focus:ring`` 的控件保持原有环（无双重描边）；``.field`` 仍是边框色变化；
   ``tabindex=-1`` 的标题不出现描边；真实页面 Tab 8 站每一站都有可见焦点指示。

运行：``GINNO_E2E_RUNTIME=source GINNO_E2E_STRICT=1``——源码 sidecar + 静态导出，
隔离 HOME（公共夹具），fake LLM，不触碰真实数据。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

WEB_SRC = smoke.WEB_OUT.parent / "src"
DIALOGS = {
    "ImageSaveDialog": WEB_SRC / "components/chat/blocks/ImageSaveDialog.tsx",
    "DelegatedGuideDialog": WEB_SRC / "components/chat/delegated/DelegatedGuideDialog.tsx",
    "RunConfirmation": WEB_SRC / "components/workflow/studio/RunConfirmation.tsx",
}
THEMES = ("dark", "light", "pixel-desktop")
FONT_TIERS = {"small": 14, "medium": 16, "large": 18}

# 注入页面的测量脚本：用真实 className 造弹窗，返回计算样式与对比度。
_MEASURE = r"""
(args) => {
  const parse = (s) => {
    const m = s.match(/[\d.]+/g) || [];
    return { r: +m[0], g: +m[1], b: +m[2], a: m.length > 3 ? +m[3] : 1 };
  };
  const lin = (c) => { c /= 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
  const lum = (c) => 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
  const ratio = (fg, bg) => {
    const a = lum(fg), b = lum(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  };
  const root = document.createElement('div');
  root.id = 'uix-probe';
  document.body.append(root);
  const out = { dialogs: {}, tokens: {} };
  for (const [name, cls] of Object.entries(args.dialogs)) {
    const dlg = document.createElement('dialog');
    dlg.setAttribute('open', '');
    dlg.className = cls;
    const fixed = document.createElement('h2');
    fixed.textContent = 'Title';
    fixed.className = args.fixed[name];
    const legacy = document.createElement('h2');
    legacy.textContent = 'Title';
    legacy.className = args.LEGACY;
    dlg.append(fixed, legacy);
    root.append(dlg);
    const cs = getComputedStyle(dlg);
    const bg = parse(cs.backgroundColor);
    if (bg.a < 0.99) { // 底色不透明时才可比；透底则取 html 背景
      Object.assign(bg, parse(getComputedStyle(document.documentElement).backgroundColor));
    }
    const f = parse(getComputedStyle(fixed).color);
    const l = parse(getComputedStyle(legacy).color);
    out.dialogs[name] = {
      bg: cs.backgroundColor, fg: getComputedStyle(fixed).color, legacyFg: getComputedStyle(legacy).color,
      ratio: ratio(f, bg), legacyRatio: ratio(l, bg),
      fontSize: getComputedStyle(fixed).fontSize, fontWeight: getComputedStyle(fixed).fontWeight,
    };
  }
  const mk = (tag, cls, text) => { const e = document.createElement(tag); e.className = cls; e.textContent = text || 'x'; root.append(e); return e; };
  const ctl = mk('button', 'ui-control');
  const act = mk('button', 'ui-action');
  const ico = mk('button', 'ui-action-icon');
  const pad = mk('div', 'ui-panel-pad');
  const uf = mk('span', 'text-ui-font');
  const plain = mk('button', 'uix-plain');
  const h = (e, p) => getComputedStyle(e).getPropertyValue(p);
  out.tokens = {
    controlMinH: h(ctl, 'min-height'), actionMinH: h(act, 'min-height'), iconMinW: h(ico, 'min-width'),
    panelPadL: h(pad, 'padding-left'), uiFont: h(uf, 'font-size'), uiLine: h(uf, 'line-height'),
    controlFont: h(ctl, 'font-size'), controlColor: h(ctl, 'color'),
    bodyFont: getComputedStyle(document.body).fontSize,
    rootFont: getComputedStyle(document.documentElement).fontSize,
    plainMinH: h(plain, 'min-height'), plainFont: h(plain, 'font-size'),
    txt: getComputedStyle(document.body).color,
  };
  return out;
}
"""

_FOCUS = r"""
() => {
  const mk = (tag, cls, extra) => { const e = document.createElement(tag); e.className = cls; e.textContent = 'f'; for (const [k, v] of Object.entries(extra || {})) e.setAttribute(k, v); document.body.append(e); return e; };
  mk('button', 'uix-f-before');
  mk('button', 'uix-bare');
  mk('button', 'outline-none focus-visible:ring-2 focus-visible:ring-violet uix-ring');
  mk('input', 'field uix-field');
  mk('h2', 'uix-h', { tabindex: '-1' });
}
"""


def _classes(path: Path) -> tuple[str, str]:
    """从组件源码解析 <dialog> 与标题 <h2> 的真实 className。"""
    src = path.read_text(encoding="utf-8")
    dlg = re.search(r"<dialog[\s\S]*?className=\"([^\"]+)\"", src)
    title = re.search(r"<h2[^>]*className=\"([^\"]+)\"", src)
    assert dlg and title, f"cannot parse {path.name}"
    return dlg.group(1), title.group(1)


@pytest.fixture
def page(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        with sync_playwright() as pw:
            browser, pg = smoke._new_page(pw)
            pg.set_viewport_size({"width": 1280, "height": 820})
            try:
                yield pg, f"http://127.0.0.1:{iso.port}"
            finally:
                browser.close()
    finally:
        iso.stop()


def _open(page, base: str, theme: str):
    page.add_init_script(
        f"window.localStorage.setItem('ginno-theme', {theme!r});"
        "window.localStorage.setItem('ginno-font-prefs', JSON.stringify({family:'inter', size:'medium'}))"
    )
    page.goto(base, wait_until="load")
    page.wait_for_function(
        "document.documentElement.classList.length >= 0 && getComputedStyle(document.body).backgroundColor !== 'rgba(0, 0, 0, 0)'"
    )
    page.evaluate("() => document.querySelector('dialog[open]')?.close()")
    page.evaluate(
        "() => document.querySelectorAll('#uix-probe,.uix-f-before,.uix-bare,.uix-ring,.uix-field,.uix-h').forEach(e => e.remove())"
    )


def _dialog_classes() -> dict[str, str]:
    out = {}
    for name, path in DIALOGS.items():
        dlg, _ = _classes(path)
        # 弹窗本体要能看见：去掉尺寸约束之外的定位无影响；open 由测量脚本加
        out[name] = dlg
    return out


def _title_classes() -> dict[str, str]:
    return {name: _classes(path)[1] for name, path in DIALOGS.items()}


@pytest.mark.parametrize("theme", THEMES)
def test_dialog_title_contrast(page, theme):
    """三处弹窗标题在真实页面对比度 ≥4.5:1；修复前的 text-base 对照 <1.5:1。"""
    pg, base = page
    _open(pg, base, theme)
    cls = pg.evaluate("() => document.documentElement.className")
    assert ("light" in cls) == (theme != "dark"), cls
    assert ("pixel-desktop" in cls) == (theme == "pixel-desktop"), cls
    out = pg.evaluate(
        _MEASURE,
        {
            "dialogs": _dialog_classes(),
            "fixed": _title_classes(),
            "LEGACY": "text-base font-semibold",
        },
    )
    for name, row in out["dialogs"].items():
        assert row["legacyRatio"] < 1.5, (theme, name, row)  # 风险在真实 Chromium 复现
        assert row["ratio"] >= 4.5, (theme, name, row)
        assert row["fontSize"] == "16px" and row["fontWeight"] == "600", (theme, name, row)


def test_tokens_scale_with_font_tiers_and_no_global_override(page):
    """紧凑令牌尺寸钉死；--ui-font 随三档根字号缩放；裸按钮与正文字号未被改。"""
    pg, base = page
    _open(pg, base, "dark")
    for size, px in FONT_TIERS.items():
        pg.evaluate("px => document.documentElement.style.fontSize = px", f"{px}px")
        t = pg.evaluate(_MEASURE, {"dialogs": {}, "fixed": {}, "LEGACY": ""})["tokens"]
        assert t["rootFont"] == f"{px}px"
        assert (
            t["controlMinH"] == "32px" and t["actionMinH"] == "28px" and t["iconMinW"] == "28px"
        ), t
        assert t["panelPadL"] == "12px", t
        assert abs(float(t["uiFont"][:-2]) - px * 0.8125) < 0.01, (size, t)
        assert abs(float(t["controlFont"][:-2]) - px * 0.8125) < 0.01, t
        assert t["controlColor"] == t["txt"], t
        # 正文没有被额外缩小：body 仍跟随根字号（未被 --ui-font / 固定 px 改写）
        assert t["bodyFont"] == f"{px}px", t
        assert float(t["plainMinH"][:-2]) == 0, t


def test_coarse_pointer_controls_keep_full_hit_area(page):
    desktop, base = page
    touch = desktop.context.browser.new_page(has_touch=True, viewport={"width": 390, "height": 844})
    try:
        _open(touch, base, "light")
        assert touch.evaluate("matchMedia('(pointer: coarse)').matches")
        sizes = touch.evaluate("""() => ['ui-control','ui-action','ui-action-icon'].map(cls => {
            const el = document.createElement('button');
            el.className = cls;
            el.textContent = 'X';
            document.body.append(el);
            const {width, height} = el.getBoundingClientRect();
            return [width, height];
        })""")
        assert all(min(size) >= 44 for size in sizes), sizes
    finally:
        touch.close()


def test_keyboard_focus_rules(page):
    """键盘焦点：裸按钮有品牌紫描边；自带环的控件无双环；.field 与 tabindex=-1 标题无外框。"""
    pg, base = page
    _open(pg, base, "dark")
    pg.evaluate(_FOCUS, {})
    # 设键盘调制：按一次修饰键，再真实 Tab 到裸按钮
    pg.keyboard.press("Shift")
    pg.focus(".uix-f-before")
    pg.keyboard.press("Tab")
    assert pg.evaluate("() => document.activeElement.className") == "uix-bare"
    bare = pg.evaluate(
        "() => { const c = getComputedStyle(document.activeElement); return { fv: document.activeElement.matches(':focus-visible'), style: c.outlineStyle, width: c.outlineWidth, color: c.outlineColor, offset: c.outlineOffset }; }"
    )
    assert bare["fv"] is True, bare
    assert bare["style"] == "solid" and bare["width"] == "2px" and bare["offset"] == "2px", bare
    assert bare["color"] == "rgb(139, 92, 246)", bare
    # 自带 focus-visible:ring 的按钮：真实 Tab 到达；outline 是 Tailwind 的 2px 透明
    # 描边（不可见），可见指示只有它自己的紫环——没有叠加全局描边形成双环
    pg.keyboard.press("Tab")
    assert pg.evaluate("() => document.activeElement.className").endswith("uix-ring")
    ringed = pg.evaluate(
        "() => { const c = getComputedStyle(document.activeElement); return { style: c.outlineStyle, color: c.outlineColor, shadow: c.boxShadow }; }"
    )
    assert ringed["color"] == "rgba(0, 0, 0, 0)", ringed
    assert "rgb(139, 92, 246)" in ringed["shadow"], ringed
    # .field：保持「outline 透明 + 只换边框色」
    pg.keyboard.press("Tab")
    assert pg.evaluate("() => document.activeElement.className").endswith("uix-field")
    field = pg.evaluate(
        "() => { const c = getComputedStyle(document.activeElement); return { style: c.outlineStyle, color: c.outlineColor, border: c.borderTopColor }; }"
    )
    assert field["color"] == "rgba(0, 0, 0, 0)", field
    # tabindex=-1 的程序化聚焦标题：不套全局紫环（保留浏览器默认 / 组件自带行为，
    # 与改动前一致）
    heading = pg.evaluate(
        """() => { const e = document.querySelector('.uix-h'); e.focus(); const c = getComputedStyle(e); return { style: c.outlineStyle, color: c.outlineColor }; }"""
    )
    assert not (heading["style"] == "solid" and heading["color"] == "rgb(139, 92, 246)"), heading


def test_real_page_tab_stops_have_visible_focus(page):
    """真实页面（工作区首页）连按 8 次 Tab，每一站都有可见的键盘焦点指示。"""
    pg, base = page
    _open(pg, base, "dark")
    seen = []
    for _ in range(8):
        pg.keyboard.press("Tab")
        info = pg.evaluate(
            """() => { const e = document.activeElement; if (!e || e === document.body) return null;
                  const c = getComputedStyle(e);
                  return { tag: e.tagName, label: (e.getAttribute('aria-label') || e.textContent || '').trim().slice(0, 30),
                           outline: c.outlineStyle !== 'none' && parseFloat(c.outlineWidth) > 0,
                           shadow: c.boxShadow !== 'none' }; }"""
        )
        assert info is not None, "Tab left the document early"
        seen.append(info)
    assert len({(s["tag"], s["label"]) for s in seen}) >= 3, seen
    invisible = [s for s in seen if not (s["outline"] or s["shadow"])]
    assert invisible == [], invisible
