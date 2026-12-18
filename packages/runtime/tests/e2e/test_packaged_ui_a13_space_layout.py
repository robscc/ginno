"""Packaged-UI e2e（agent13 QA space · 显示补缺）：P06 / P08 / P09 窄屏与放大布局。

对应 ``docs/agent-product-review/qa-space.md`` 记录的两处显示缺项：

* P08-03 缺项：390 @150%（260 CSS px）下**话题公共流整体不可见**——团队左栏
  （固定 176px、``shrink-0``）把对话列挤出视口；
* P08「私有条目授权」缺项：授权弹窗只有 1280 zh 截图，390 窄屏 / 英文无留证；
  P06-02 缺项：私有原件与共享副本没有同屏分区留证。

本文件不看 ``document.scrollWidth``（团队页根是 ``overflow:hidden`` 的 flex 列，
内容被挤出时文档宽度照样等于视口——旧断言因此假绿），改用三件套：

1. **几何**：目标元素自身的 bounding box 必须落在视口内，且对话列 / 回帖卡 /
   弹窗有**最小可用宽度**（被挤成一条缝不算可见）；
2. **命中**：对元素中心做 ``elementFromPoint``，命中的必须是它自己或它的后代
   （没被别的层盖住）；
3. **键盘**：从页面起点按真实 Tab 走到停止 / 续开 / 授权开关，focus-visible 有轮廓，
   Enter / Space 能真正改变 runtime 状态（停止 → 续开 → 授予 → 撤销）。

隔离模型同 test_packaged_ui_a13_space_harness（隔离 HOME + 假模型路由剧本，零外发）。
"""

from __future__ import annotations

import json
import time

import pytest
from playwright.sync_api import expect, sync_playwright

import test_packaged_ui_a13_space_harness as H

pytestmark = pytest.mark.e2e

TOPIC = "同题"
REPLY_NEEDLE = "QAASK-LAYOUT"


# --------------------------------------------------------------------------- #
# 夹具与测量工具                                                               #
# --------------------------------------------------------------------------- #

def _seed(port: int, tmp_path) -> dict:
    """一个团队、两个同名成员实例、一个上下文目录、一个带真实回帖的命名话题。"""
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "brief.txt").write_text("layout-brief\n", encoding="utf-8")
    folder = H._api(port, "POST", "/api/folders", {"path": str(docs), "name": "Docs"})["folder"]
    team = H._api(port, "POST", "/api/teams", {
        "name": "研发群", "project_slug": "default", "mode": "mention",
        "context_folders": [folder["id"]]})["team"]
    members = [
        H._api(port, "POST", f"/api/teams/{team['id']}/members",
               {"agent_id": "research", "display_name": "研究员"})["member"]
        for _ in range(2)
    ]
    topic = H._api(port, "POST", f"/api/teams/{team['id']}/topics", {"title": TOPIC})["topic"]
    r = H._api(port, "POST", f"/api/teams/{team['id']}/deliver",
               {"instance_id": members[0]["instance_id"], "text": f"请回答 {REPLY_NEEDLE}",
                "topic_id": topic["topic_id"]})
    assert r.get("delivery_id"), r
    H.wait_delivery_settled(port, team["id"], topic["topic_id"])
    return {"id": team["id"], "members": members, "topic": topic, "folder": folder}


# 对话列 / 回帖卡的「最小可用宽度」：低于它文字只剩 1–2 个字一行，等于不可读。
MIN_COLUMN_W = 150
MIN_CARD_W = 120

_MEASURE = """
([sel, minW]) => {
  const el = document.querySelector(sel);
  if (!el) { return {found: false}; }
  const r = el.getBoundingClientRect();
  const vw = window.innerWidth, vh = window.innerHeight;
  const cx = Math.min(Math.max(r.left + r.width / 2, 0), vw - 1);
  const cy = Math.min(Math.max(r.top + r.height / 2, 0), vh - 1);
  const hit = document.elementFromPoint(cx, cy);
  const inView = r.left >= -1 && r.right <= vw + 1 && r.top >= -1 && r.bottom <= vh + 1;
  return {
    found: true,
    x: r.left, y: r.top, w: r.width, h: r.height,
    vw, vh, inView,
    wideEnough: r.width >= minW,
    hitSelf: !!hit && (hit === el || el.contains(hit)),
    hitTag: hit ? (hit.getAttribute('data-testid') || hit.tagName) : null,
    scrollW: document.documentElement.scrollWidth,
  };
}
"""


def measure(page, selector: str, *, min_w: float = 0, scroll: bool = True) -> dict:
    """元素几何 + 命中实测；``scroll`` 先把它滚进视口（允许竖向滚动到达）。"""
    loc = page.locator(selector).first
    loc.wait_for(state="attached", timeout=15_000)
    if scroll:
        loc.scroll_into_view_if_needed()
    return loc.evaluate(
        """(el, [minW]) => {
          const r = el.getBoundingClientRect();
          const vw = window.innerWidth, vh = window.innerHeight;
          const cx = Math.min(Math.max(r.left + r.width / 2, 0), vw - 1);
          const cy = Math.min(Math.max(r.top + r.height / 2, 0), vh - 1);
          const hit = document.elementFromPoint(cx, cy);
          const cs = getComputedStyle(el);
          return {
            x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
            vw, vh,
            inView: r.left >= -1 && r.right <= vw + 1 && r.top >= -1 && r.bottom <= vh + 1,
            wideEnough: r.width >= minW,
            hitSelf: !!hit && (hit === el || el.contains(hit)),
            hitTag: hit ? (hit.getAttribute('data-testid') || hit.tagName + '.' + String(hit.className).slice(0, 40)) : null,
            scrollW: document.documentElement.scrollWidth,
            display: cs.display, visibility: cs.visibility,
          };
        }""", [min_w])


def assert_fits_unscrolled(page, selector: str, label: str, *, min_w: float = 24, hit: bool = True) -> dict:
    """不触发任何滚动时元素已水平落在视口内且不被遮挡。scroll_into_view 会把
    overflow:hidden 的祖先程序性横移（用户自己滚不动），所以「滚后可达」不能替代这条。"""
    m = measure(page, selector, scroll=False, min_w=min_w)
    vw = m["vw"]
    assert m["x"] >= -1 and m["x"] + m["w"] <= vw + 1, f"{label}: 未滚动时水平越界 {m}"
    if hit and m["y"] >= -1 and m["y"] + m["h"] <= m["vh"] + 1:
        assert m["hitSelf"], f"{label}: 未滚动时中心点被 {m['hitTag']} 遮挡 {m}"
    return m


def assert_reachable(page, selector: str, label: str, *, min_w: float = 24) -> dict:
    m = measure(page, selector, min_w=min_w)
    assert m.get("found", True), f"{label}: 元素不存在 {selector}"
    assert m["inView"], f"{label}: 不在视口内 {m}"
    assert m["wideEnough"], f"{label}: 宽度 {m['w']}px 不可用 {m}"
    assert m["hitSelf"], f"{label}: 中心点被 {m['hitTag']} 遮挡 {m}"
    return m


def _tab_until(page, testid: str, label: str, *, max_presses: int = 80) -> dict:
    """真实键盘：从当前焦点按 Tab 直到焦点落在 testid 上；返回焦点轮廓实测。"""
    for _ in range(max_presses):
        if page.evaluate(
            "(t) => { const a = document.activeElement; return !!a && a.getAttribute && a.getAttribute('data-testid') === t; }",
            testid):
            return page.evaluate(
                """() => { const a = document.activeElement; const cs = getComputedStyle(a);
                   return {tid: a.getAttribute('data-testid'), outline: cs.outlineStyle, width: cs.outlineWidth,
                           shadow: cs.boxShadow}; }""")
        page.keyboard.press("Tab")
    focused = page.evaluate("() => document.activeElement?.outerHTML?.slice(0, 160)")
    raise AssertionError(f"{label}: Tab 80 次未到达 {testid}，当前焦点 {focused}")


def _assert_outline(f: dict, label: str) -> None:
    visible = (f["outline"] not in ("none", "") and f["width"] not in ("0", "0px")) or (
        f["shadow"] and f["shadow"] != "none")
    assert visible, f"{label}: 焦点无可见轮廓 {f}"


def _context(browser, width: int, height: int, locale: str, theme: str, zoom: float):
    css_vp = {"width": round(width / zoom), "height": round(height / zoom)}
    ctx = browser.new_context(viewport=css_vp, locale=locale, device_scale_factor=2 * zoom,
                              color_scheme=theme)
    ctx.add_init_script(
        f"window.localStorage.setItem('ginno.language', {json.dumps(locale)});"
        f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});")
    return ctx, css_vp


def _open_topic(page, port: str | int) -> None:
    page.goto(f"http://127.0.0.1:{port}/team")
    page.locator('[aria-current="true"][role="button"]').filter(has_text="研发群").wait_for(timeout=20_000)
    H.select_topic(page, TOPIC)




def _drawer_steps(page, label: str) -> dict:
    """窄屏进团队必经的抽屉路径：初始左栏不可见 → 开关可达 → 打开后左栏整列在
    视口内 → 选中团队后自动收起。桌面视口（≥640）左栏常驻，直接返回。"""
    aside = page.get_by_test_id("team-teams-aside")
    aside.wait_for(state="attached", timeout=15_000)
    vw = page.evaluate("window.innerWidth")
    if aside.is_visible():
        return {"mode": "docked", "aside_w": aside.bounding_box()["width"]}
    toggle = page.get_by_test_id("team-teams-toggle")
    assert_reachable(page, '[data-testid="team-teams-toggle"]', f"{label} teams toggle", min_w=24)
    assert toggle.get_attribute("aria-expanded") == "false"
    toggle.click()
    expect(aside).to_be_visible()
    assert toggle.get_attribute("aria-expanded") == "true"
    m = measure(page, '[data-testid="team-teams-aside"]', scroll=False, min_w=150)
    assert m["inView"] and m["wideEnough"] and m["hitSelf"], (label, m)
    row = page.locator('#ginno-team-list [role="button"]').filter(has_text="研发群").first
    rm = measure(page, '#ginno-team-list [aria-current="true"][role="button"]', scroll=False, min_w=120)
    assert rm["inView"] and rm["hitSelf"], (label, rm)
    row.click()
    expect(aside).to_be_hidden()
    assert page.get_by_test_id("team-teams-toggle").get_attribute("aria-expanded") == "false"
    return {"mode": "drawer", "aside_w": m["w"], "aside_x": m["x"], "row_w": rm["w"]}


def _topic_state(port, tid: str, topic_id: str) -> dict:
    return H.topic(port, tid, topic_id)


def _hbox(loc) -> dict:
    bb = loc.bounding_box()
    assert bb, "no box"
    return bb


# 话题公共流：390 窄屏 × 100/150/200% 放大 + 桌面 1280 × 100/200%（对照，布局不得回退）
_STREAM_CTX = [
    # (物理视口, zoom, locale, theme, 停止态文案, 授权后文案)
    ((390, 844), 1.0, "en", "light", "Discussion stopped"),
    ((390, 844), 1.5, "zh-CN", "dark", "讨论已停止"),
    ((390, 844), 2.0, "en", "dark", "Discussion stopped"),
    ((1280, 720), 2.0, "zh-CN", "light", "讨论已停止"),
    ((1280, 800), 1.0, "en", "light", "Discussion stopped"),
]


@pytest.mark.parametrize("vp,zoom,locale,theme,stopped_text", _STREAM_CTX,
                         ids=[f"{c[0][0]}x{c[0][1]}@{c[1]}-{c[2]}" for c in _STREAM_CTX])
def test_p09_topic_stream_and_controls_reachable(tmp_path, vp, zoom, locale, theme, stopped_text):
    """真实团队话题 + 真实成员回帖：对话列 / 回帖卡 / 输入框有可用宽度且不被遮挡；
    停止 → 续开 → 目录授权 → 撤销全部靠真实键盘完成，runtime 状态为证；
    停止态提示条、被禁用的输入框、续开按钮在视口内可命中。"""
    H._require_runtime()
    sidecar, _log = H.spawn(tmp_path, lang=locale, routed={REPLY_NEEDLE: f"ok {REPLY_NEEDLE}"})
    port = sidecar.port
    reply_body = f"ok {REPLY_NEEDLE}"
    try:
        g = _seed(port, tmp_path)
        tid, tp, folder = g["id"], g["topic"]["topic_id"], g["folder"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx, css_vp = _context(browser, vp[0], vp[1], locale, theme, zoom)
            page = ctx.new_page()
            tag = f"{vp[0]}x{vp[1]}-zoom{zoom}-{locale}-{theme}"
            out = H.evidence_dir("P09-layout")
            rec: dict = {"tag": tag, "css_viewport": css_vp, "zoom": zoom, "build": H.build_fingerprint(port)}
            try:
                page.goto(f"http://127.0.0.1:{port}/team")
                rec["drawer"] = _drawer_steps(page, tag)
                H.select_topic(page, TOPIC)
                reply_p = page.get_by_text(reply_body).first
                expect(reply_p).to_be_visible(timeout=15_000)
                reply_p.scroll_into_view_if_needed()

                # 公共流本体：回帖卡与输入框宽度可用、水平在视口内、中心点命中自身。
                card = reply_p.locator("xpath=ancestor::div[contains(@class,'rounded-xl')][1]")
                rec["reply_card"] = assert_reachable(page, "text=" + reply_body, f"{tag} reply text", min_w=40)
                cb = card.bounding_box()
                assert cb and cb["width"] >= MIN_CARD_W, (tag, "reply card", cb)
                assert cb["x"] >= -1 and cb["x"] + cb["width"] <= css_vp["width"] + 1, (tag, cb)
                rec["reply_card_w"] = cb["width"]
                ta = page.locator("textarea:visible").first
                ta.scroll_into_view_if_needed()
                tb = _hbox(ta)
                # 195 CSS px（390@200%）下扣掉流两侧留白后输入框 125px：仍可读可点；
                # 阈值随视口收窄，但不得低于视口的 60%。
                assert tb["width"] >= min(MIN_COLUMN_W, css_vp["width"] * 0.6), (tag, "composer", tb)
                assert tb["x"] >= -1 and tb["x"] + tb["width"] <= css_vp["width"] + 1, (tag, tb)
                assert page.evaluate(
                    "([x, y]) => { const el = document.elementFromPoint(x, y); return !!el && el.tagName === 'TEXTAREA'; }",
                    [tb["x"] + tb["width"] / 2, tb["y"] + tb["height"] / 2]), (tag, "composer covered")
                rec["composer"] = tb
                # 顶栏入口：团队名、记忆审核入口可命中（放大后顶栏换行而不是溢出）。
                assert H.team_header_name(page) == "研发群"
                rec["memory_review_open_unscrolled"] = assert_fits_unscrolled(
                    page, '[data-testid="team-memory-review-open"]', f"{tag} memory review", min_w=24)
                rec["stop_unscrolled"] = assert_fits_unscrolled(
                    page, '[data-testid="topic-stop"]', f"{tag} stop", min_w=24)
                rec["composer_unscrolled"] = assert_fits_unscrolled(
                    page, "textarea:visible", f"{tag} composer", min_w=min(MIN_COLUMN_W, css_vp["width"] * 0.6))
                # 回帖正文只断水平边界：首屏位置可能正落在悬浮控件下方（竖向滚开即可，
                # 下方 assert_reachable 已验证滚后命中自身）。
                rec["reply_unscrolled"] = assert_fits_unscrolled(
                    page, "text=" + reply_body, f"{tag} reply text", min_w=40, hit=False)
                rec["memory_review_open"] = assert_reachable(
                    page, '[data-testid="team-memory-review-open"]', f"{tag} memory review", min_w=24)
                page.screenshot(path=str(out / f"stream-{tag}.png"))

                # —— 停止：真实 Tab 到停止键（焦点轮廓可见）→ Enter → runtime 状态 stopped ——
                H.topic_tab(page, TOPIC).focus()
                f = _tab_until(page, "topic-stop", f"{tag} stop")
                _assert_outline(f, f"{tag} stop")
                rec["stop_focus"] = f
                sm = assert_reachable(page, '[data-testid="topic-stop"]', f"{tag} stop button", min_w=24)
                rec["stop"] = sm
                page.keyboard.press("Enter")
                deadline = time.time() + 15
                while time.time() < deadline and _topic_state(port, tid, tp)["state"] != "stopped":
                    page.wait_for_timeout(200)
                assert _topic_state(port, tid, tp)["state"] == "stopped"
                locked = page.get_by_test_id("topic-locked")
                expect(locked).to_be_visible()
                assert stopped_text in locked.inner_text()
                lm = assert_reachable(page, '[data-testid="topic-locked"]', f"{tag} locked banner", min_w=MIN_CARD_W)
                rec["locked_banner"] = lm
                box = page.get_by_test_id("composer-input-locked")
                expect(box).not_to_be_editable()
                expect(page.get_by_test_id("composer-send-locked")).to_be_disabled()
                box.scroll_into_view_if_needed()
                bb = _hbox(box)
                assert bb["width"] >= min(MIN_COLUMN_W, css_vp["width"] * 0.6) and bb["x"] >= -1 and bb["x"] + bb["width"] <= css_vp["width"] + 1, (tag, bb)
                rec["locked_composer"] = bb
                rm = assert_reachable(page, '[data-testid="topic-resume-inline"]', f"{tag} resume", min_w=24)
                rec["resume"] = rm
                page.screenshot(path=str(out / f"stopped-{tag}.png"))

                # —— 续开：Tab 到提示条里的续开 → Enter → runtime 状态回到 active、提示条消失 ——
                f2 = _tab_until(page, "topic-resume-inline", f"{tag} resume")
                _assert_outline(f2, f"{tag} resume")
                page.keyboard.press("Enter")
                expect(locked).to_have_count(0, timeout=15_000)
                assert _topic_state(port, tid, tp)["state"] == "active"

                # —— 目录授权：Tab 到开关 → Enter 开面板 → Tab 到第一个授权开关 → Space 授予 / 再 Space 撤销 ——
                f3 = _tab_until(page, "topic-mounts-toggle", f"{tag} mounts toggle")
                _assert_outline(f3, f"{tag} mounts toggle")
                page.keyboard.press("Enter")
                panel = page.get_by_test_id("topic-mounts")
                expect(panel).to_be_visible()
                f4 = _tab_until(page, "topic-mount-switch", f"{tag} mount switch")
                _assert_outline(f4, f"{tag} mount switch")
                sw = panel.locator('[data-testid="topic-mount-switch"]').first
                sm = assert_reachable(page, '[data-testid="topic-mount-switch"]', f"{tag} mount switch button", min_w=24)
                rec["mount_switch"] = sm
                page.keyboard.press("Space")
                expect(sw).to_have_attribute("aria-checked", "true")
                deadline = time.time() + 10
                while time.time() < deadline and _topic_state(port, tid, tp)["mounts"] == []:
                    page.wait_for_timeout(200)
                assert _topic_state(port, tid, tp)["mounts"] == [{"folder": folder["id"], "instance_ids": [g["members"][0]["instance_id"]]}]
                page.screenshot(path=str(out / f"mounts-{tag}.png"))
                page.keyboard.press("Space")
                expect(sw).to_have_attribute("aria-checked", "false")
                deadline = time.time() + 10
                while time.time() < deadline and _topic_state(port, tid, tp)["mounts"] != []:
                    page.wait_for_timeout(200)
                assert _topic_state(port, tid, tp)["mounts"] == []
                # 文档本身也不得横向溢出（补充断言，不作为唯一依据）。
                assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 1, tag
            finally:
                H.save_evidence("P09-layout", f"{tag}.json", rec)
                ctx.close()
            browser.close()
    finally:
        sidecar.stop()


_GRANT_CTX = [
    ((390, 844), 1.0, "en", "light", "Master switch is off", "only the entries ticked below", "Grant saved", "Grant revoked"),
    ((390, 844), 1.0, "zh-CN", "dark", "总开关已关闭", "仅下面勾选的条目", "授权已保存", "授权已撤销"),
    ((390, 844), 1.5, "en", "dark", "Master switch is off", "only the entries ticked below", "Grant saved", "Grant revoked"),
    ((390, 844), 1.5, "zh-CN", "light", "总开关已关闭", "仅下面勾选的条目", "授权已保存", "授权已撤销"),
    ((1280, 720), 2.0, "zh-CN", "light", "总开关已关闭", "仅下面勾选的条目", "授权已保存", "授权已撤销"),
]


@pytest.mark.parametrize("vp,zoom,locale,theme,off_text,on_text,saved_text,revoked_text", _GRANT_CTX,
                         ids=[f"{c[0][0]}x{c[0][1]}@{c[1]}-{c[2]}" for c in _GRANT_CTX])
def test_p08_team_memory_grant_modal_reachable(tmp_path, vp, zoom, locale, theme, off_text, on_text,
                                               saved_text, revoked_text):
    """团队记忆授权弹窗（英文 / 中文 × 390 窄屏 × 100/150% 放大）：键盘打开；弹窗整体在
    视口内且有可用宽度；授权前后的状态文案、风险提示、条目勾选、总开关、保存 / 撤销按钮
    全部在视口内可命中；授权与撤销以 runtime 的 granted 列表为证。"""
    H._require_runtime()
    M = "QA-GRANT-私有条目-layout-5d2b"
    sidecar, _log = H.spawn(tmp_path, lang=locale)
    port = sidecar.port
    try:
        entry = H._api(port, "POST", "/api/agents/research/memories", {"text": M})["entry"]
        g = _seed(port, tmp_path)
        tid, iid = g["id"], g["members"][0]["instance_id"]
        url = f"/api/teams/{tid}/private-memory"

        def granted() -> list[str]:
            v = {x["scope"]: x for x in H._api(port, "GET", url)["grants"]}
            return sorted(v[f"member:{iid}"]["entries"])

        assert granted() == []
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx, css_vp = _context(browser, vp[0], vp[1], locale, theme, zoom)
            page = ctx.new_page()
            tag = f"{vp[0]}x{vp[1]}-zoom{zoom}-{locale}-{theme}"
            out = H.evidence_dir("P08-grant-layout")
            rec: dict = {"tag": tag, "css_viewport": css_vp, "build": H.build_fingerprint(port)}
            try:
                page.goto(f"http://127.0.0.1:{port}/team")
                _drawer_steps(page, tag)
                f = _tab_until(page, "team-memory-review-open", f"{tag} review open")
                _assert_outline(f, f"{tag} review open")
                page.keyboard.press("Enter")
                modal = page.get_by_test_id("team-memory-modal")
                expect(modal).to_be_visible()
                mb = _hbox(modal.locator("div").first)
                assert mb["width"] >= 200 and mb["x"] >= -1 and mb["x"] + mb["width"] <= css_vp["width"] + 1, (tag, mb)
                assert mb["y"] >= -1 and mb["y"] + mb["height"] <= css_vp["height"] + 1, (tag, mb)
                rec["modal"] = mb
                modal.get_by_test_id("tmm-tab-grants").click()
                grant = modal.locator(f'[data-testid="tmm-grant"][data-scope="member:{iid}"]')
                state = grant.get_by_test_id("tmm-switch-state")
                expect(state).to_contain_text(off_text)
                rec["risk"] = assert_reachable(page, '[data-testid="tmm-grant-risk"]', f"{tag} risk", min_w=MIN_CARD_W)
                rec["switch_state"] = assert_reachable(
                    page, f'[data-scope="member:{iid}"] [data-testid="tmm-switch-state"]', f"{tag} switch state", min_w=MIN_CARD_W)
                chk = grant.locator(f'[data-entry-id="{entry["id"]}"] [data-testid="tmm-entry-check"]')
                rec["entry_check"] = assert_reachable(
                    page, f'[data-scope="member:{iid}"] [data-entry-id="{entry["id"]}"] [data-testid="tmm-entry-check"]',
                    f"{tag} entry check", min_w=12)
                rec["entry_text"] = assert_reachable(
                    page, f'[data-scope="member:{iid}"] [data-entry-id="{entry["id"]}"]', f"{tag} entry row", min_w=MIN_CARD_W)
                page.screenshot(path=str(out / f"grants-before-{tag}.png"))
                # 总开关的 label（整句长文案）必须留在弹窗内：换行而不是横向溢出。
                sw_label = grant.locator("label", has=page.get_by_test_id("tmm-team-private"))
                sw_label.scroll_into_view_if_needed()
                lb = _hbox(sw_label)
                assert lb["x"] >= mb["x"] - 1 and lb["x"] + lb["width"] <= mb["x"] + mb["width"] + 1, (tag, lb, mb)
                rec["switch_label"] = lb
                rec["master_switch"] = assert_reachable(
                    page, f'[data-scope="member:{iid}"] [data-testid="tmm-team-private"]', f"{tag} master switch", min_w=12)

                chk.click()
                grant.get_by_test_id("tmm-team-private").click()
                save = grant.get_by_test_id("tmm-grant-save")
                save.scroll_into_view_if_needed()
                rec["save"] = assert_reachable(page, f'[data-scope="member:{iid}"] [data-testid="tmm-grant-save"]', f"{tag} save", min_w=24)
                save.click()
                expect(modal.get_by_test_id("tmm-notice")).to_contain_text(saved_text)
                expect(state).to_contain_text(on_text)
                assert granted() == [entry["id"]]
                page.screenshot(path=str(out / f"grants-saved-{tag}.png"))
                rec["revoke"] = assert_reachable(
                    page, f'[data-scope="member:{iid}"] [data-testid="tmm-grant-revoke"]', f"{tag} revoke", min_w=24)
                grant.get_by_test_id("tmm-grant-revoke").click()
                expect(modal.get_by_test_id("tmm-notice")).to_contain_text(revoked_text)
                assert granted() == []
                page.screenshot(path=str(out / f"grants-revoked-{tag}.png"))
                page.keyboard.press("Escape")
                expect(modal).to_have_count(0)
            finally:
                H.save_evidence("P08-grant-layout", f"{tag}.json", rec)
                ctx.close()
            browser.close()
    finally:
        sidecar.stop()


_P06_CTX = [
    (1.0, "en", "light", "This agent has no copies", "Private original is still listed above",
     "Private original was deleted", "Delete"),
    (1.0, "zh-CN", "dark", "没有分享到全局的副本", "私有原件仍在上方", "私有原件已删除", "删除"),
    (1.5, "en", "dark", "This agent has no copies", "Private original is still listed above",
     "Private original was deleted", "Delete"),
]


@pytest.mark.parametrize("zoom,locale,theme,empty_text,alive_text,deleted_text,del_name", _P06_CTX,
                         ids=[f"390@{c[0]}-{c[1]}" for c in _P06_CTX])
def test_p06_02_private_and_global_partition_narrow(tmp_path, zoom, locale, theme, empty_text,
                                                    alive_text, deleted_text, del_name):
    """P06-02 分区显示：私有记忆面板里「私有记忆」与「全局共享副本」是两张分开的卡，
    各自带范围说明；分享后副本卡出现该条且标注原件仍在；删除原件后私有计数归 0、
    全局副本仍为 1 并标注原件已删除。两张卡在 390 / 150% 下都在视口内可读。"""
    H._require_runtime()
    M = "QA-P06-分区标记-91ce"
    sidecar, _log = H.spawn(tmp_path, lang=locale)
    port = sidecar.port
    memory_md = tmp_path / "MEMORY.md"
    try:
        entry = H._api(port, "POST", "/api/agents/dev/memories", {"text": M})["entry"]
        assert M not in memory_md.read_text(encoding="utf-8")
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx, css_vp = _context(browser, 390, 844, locale, theme, zoom)
            page = ctx.new_page()
            tag = f"390x844-zoom{zoom}-{locale}-{theme}"
            out = H.evidence_dir("P06-02-layout")
            rec: dict = {"tag": tag, "css_viewport": css_vp, "build": H.build_fingerprint(port)}
            dialogs: list[str] = []

            def _on_dialog(d):
                dialogs.append(d.message)
                d.accept()

            page.on("dialog", _on_dialog)
            try:
                page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
                panel = page.get_by_test_id("agent-memory-panel")
                expect(panel.get_by_test_id("mem-entry-count")).to_have_text("1", timeout=10_000)
                glob = panel.get_by_test_id("agent-memory-global")
                expect(glob.get_by_test_id("mem-global-count")).to_have_text("0")
                expect(glob.get_by_test_id("mem-global-empty")).to_contain_text(empty_text)
                # 两张卡是前后两个独立区块，各自有范围说明。
                order = page.evaluate(
                    """() => [...document.querySelectorAll('[data-testid="agent-memory-entries"],[data-testid="agent-memory-global"]')]
                        .map((e) => e.getAttribute('data-testid'))""")
                assert order == ["agent-memory-entries", "agent-memory-global"], order
                rec["private_scope"] = assert_reachable(page, '[data-testid="mem-private-scope"]', f"{tag} private scope", min_w=MIN_CARD_W)
                rec["global_scope"] = assert_reachable(page, '[data-testid="mem-global-scope"]', f"{tag} global scope", min_w=MIN_CARD_W)

                share = panel.locator(f'[data-testid="mem-entry"][data-entry-id="{entry["id"]}"]').get_by_role("button", name="Share to global" if locale == "en" else "分享到全局")
                share.scroll_into_view_if_needed()
                rec["share"] = assert_reachable(
                    page, f'[data-entry-id="{entry["id"]}"] button:has-text("{"Share to global" if locale == "en" else "分享到全局"}")',
                    f"{tag} share", min_w=24)
                share.click()
                expect(glob.get_by_test_id("mem-global-count")).to_have_text("1", timeout=10_000)
                copy = glob.locator(f'[data-testid="mem-global-copy"][data-entry-id="{entry["id"]}"]')
                expect(copy).to_contain_text(M)
                expect(copy.get_by_test_id("mem-global-origin")).to_contain_text(alive_text)
                assert copy.get_attribute("data-origin") == "alive"
                assert memory_md.read_text(encoding="utf-8").count(M) == 1
                rec["copy"] = assert_reachable(page, f'[data-testid="mem-global-copy"][data-entry-id="{entry["id"]}"]', f"{tag} copy", min_w=MIN_CARD_W)
                page.screenshot(path=str(out / f"partition-shared-{tag}.png"))

                dele = panel.locator(f'[data-testid="mem-entry"][data-entry-id="{entry["id"]}"]').get_by_role("button", name=del_name, exact=True)
                dele.scroll_into_view_if_needed()
                dele.click()
                expect(panel.get_by_test_id("mem-entry-count")).to_have_text("0", timeout=10_000)
                expect(glob.get_by_test_id("mem-global-count")).to_have_text("1")
                expect(copy.get_by_test_id("mem-global-origin")).to_contain_text(deleted_text)
                assert copy.get_attribute("data-origin") == "deleted"
                assert H._api(port, "GET", "/api/agents/dev/memories")["total"] == 0
                assert memory_md.read_text(encoding="utf-8").count(M) == 1
                rec["copy_after_delete"] = assert_reachable(page, f'[data-testid="mem-global-copy"][data-entry-id="{entry["id"]}"]', f"{tag} copy after delete", min_w=MIN_CARD_W)
                page.screenshot(path=str(out / f"partition-deleted-{tag}.png"))
                # 确认框说明目标范围（全局 MEMORY.md、其他智能体可读）；删除另有独立确认。
                assert len(dialogs) == 2 and "MEMORY.md" in dialogs[0], dialogs
                rec["dialogs"] = dialogs
            finally:
                H.save_evidence("P06-02-layout", f"{tag}.json", rec)
                ctx.close()
            browser.close()
    finally:
        sidecar.stop()
