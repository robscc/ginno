"""紧凑桌面「聊天与输入」的打包界面回归（docs/design/ui-style.md）。

真 Chromium + 隔离 sidecar（HOME 指向 tmp_path）+ 假模型剧本，不接触真实
用户数据。按容器宽度而非视口决定收纳，所以在三档窗口各跑一遍：

* 默认 1280×820、最小桌面 900×600、窄屏 390×844。

钉住：

* 输入外框 12px 圆角；小工具 28px 视觉高度；用户与助手正文 14px；
* 低频入口（斜杠 / 工具策略）在容器 < 460px 时收进「更多」；附件 / 模型 /
  思考 / 语音 / 发送始终留在栏上且不溢出视口；把宽窗的输入框压到 400px
  同样触发（证明看的是容器宽度）；
* 「更多」键盘可达：Enter 打开、焦点进弹层、Esc 关闭并把焦点还给触发器；
  模型选择器在窄窗仍可打开关闭；
* 发送与停止互换时位置不漂移：两个按钮的外框逐项相等；Enter 发送恰好一条
  用户帧，运行中 Esc 恰好一条 stop 帧；
* 侧问入口在窄窗照常可用（Esc 只退侧问模式，停止按钮仍在）；
* 工具记录：每行有 1px 轮廓、圆角和左侧状态边，折叠组头保留操作数。
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect, sync_playwright

import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import (
    capture_socket,
    open_session,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e

MARK = "COMPACTJOB"
LONG_REPLY = ("这是一段用来验证阅读宽度与换行的长回复。" * 40).strip()
SCRIPTS = [
    {
        "when": MARK,
        "tool_calls": [
            {"name": "bash", "args": {"command": "sleep 3; echo COMPACT"}},
            {"name": "bash", "args": {"command": "echo SECOND"}},
        ],
    },
    {"when": MARK, "content": f"Compact reply finished. {LONG_REPLY}"},
]
LONG_PROMPT = "请帮我整理这份很长的需求说明。" * 30

COMPOSER = "[data-chat-composer]"
INLINE_BAR = f"{COMPOSER} > div:last-child"  # 工具栏（外框的最后一个子块）
ATTACH = f"{INLINE_BAR} button:has(svg.lucide-paperclip)"
SLASH = f"{INLINE_BAR} button:has(svg.lucide-keyboard)"
MIC = f"{INLINE_BAR} button:has(svg.lucide-mic)"
MORE = "[data-testid=composer-more]"
STOP = 'button[aria-label="Stop"]'
SEND = 'button[aria-label="Send"]'


def _scope(selector):
    """以 `[` 开头的是页面级定位（气泡等），其余都相对输入区。"""
    return selector if selector.startswith("[") else f"{COMPOSER} {selector}"


def _box(page, selector):
    return page.locator(_scope(selector)).evaluate(
        "el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);"
        " return {x: r.x, y: r.y, w: r.width, h: r.height, right: r.right}; }"
    )


def _css(page, selector, prop):
    return page.locator(_scope(selector)).first.evaluate(
        "(el, p) => getComputedStyle(el).getPropertyValue(p)", prop
    )


def _in_viewport(page, selector):
    box = _box(page, selector)
    vw = page.evaluate("window.innerWidth")
    assert box["x"] >= 0 and box["right"] <= vw, (selector, box, vw)


@pytest.mark.parametrize(("width", "height"), [(1280, 820), (900, 600), (390, 844)])
def test_compact_chat_composer(tmp_path, monkeypatch, width, height):
    harness._require_runtime()
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps(SCRIPTS))
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        sid = harness._api(
            port,
            "POST",
            "/api/sessions",
            {
                "project_slug": "default",
                "workspace": str(tmp_path),
                "title": "Compact chat fixture",
            },
        )["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.emulate_media(reduced_motion="reduce")
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                sent = []
                page.on(
                    "websocket", lambda ws: ws.on("framesent", lambda f: sent.append(json.loads(f)))
                )
                capture_socket(page)
                page.goto(f"http://127.0.0.1:{port}/")
                open_session(page, port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                composer = page.locator("textarea:visible")
                expect(composer).to_be_visible(timeout=15000)

                # ── 外框与控件尺寸 ──
                assert _css(page, COMPOSER, "border-top-left-radius") == "12px"
                assert _css(page, COMPOSER, "padding-left") == "12px"
                for tool in (
                    "button:has(svg.lucide-paperclip)",
                    "button:has(svg.lucide-mic)",
                    "[data-testid=model-button]",
                    SEND,
                ):
                    assert _box(page, tool)["h"] == pytest.approx(28, abs=0.5), tool
                    _in_viewport(page, tool)

                # ── 收纳由容器宽度决定 ──
                composer_w = page.locator(COMPOSER).evaluate(
                    "el => el.getBoundingClientRect().width"
                )
                expect(page.locator(MORE)).to_have_count(1 if composer_w < 460 else 0)
                expect(page.locator(SLASH)).to_have_count(0 if composer_w < 460 else 1)
                if width == 1280:
                    # 宽窗把输入框压到 400px：ResizeObserver 触发，斜杠进「更多」
                    page.locator(COMPOSER).evaluate("el => { el.style.maxWidth = '400px'; }")
                    expect(page.locator(MORE)).to_have_count(1)
                    expect(page.locator(SLASH)).to_have_count(0)
                    _in_viewport(page, SEND)
                    page.locator(COMPOSER).evaluate("el => { el.style.maxWidth = ''; }")
                    expect(page.locator(MORE)).to_have_count(0)
                    expect(page.locator(SLASH)).to_have_count(1)

                if page.locator(MORE).count():
                    # ── 「更多」键盘入口 + 打开状态 ──
                    more = page.locator(MORE)
                    assert more.get_attribute("aria-expanded") == "false"
                    more.focus()
                    page.keyboard.press("Enter")
                    menu = page.get_by_role("menu", name="More input options")
                    expect(menu).to_be_visible()
                    assert more.get_attribute("aria-expanded") == "true"
                    assert more.get_attribute("aria-controls") == menu.get_attribute("id")
                    assert page.evaluate(
                        "id => document.getElementById(id).contains(document.activeElement)",
                        menu.get_attribute("id"),
                    )
                    expect(menu.locator("button:has(svg.lucide-keyboard)")).to_be_visible()
                    policy = menu.locator("button:has(svg.lucide-boxes)")
                    policy.focus()
                    page.keyboard.press("Enter")
                    panel = page.locator("[data-tool-policy]")
                    expect(panel).to_be_visible()
                    expect(menu).to_have_count(0)
                    expect(panel.get_by_role("textbox").first).to_be_visible()
                    assert panel.evaluate("""el => {
                        const r = el.getBoundingClientRect();
                        return r.left >= 0 && r.right <= innerWidth && r.top >= 0 &&
                          r.bottom <= innerHeight && el.contains(document.elementFromPoint(r.x+8, r.y+8));
                    }"""), panel.bounding_box()
                    page.keyboard.press("Escape")
                    expect(panel).to_have_count(0)
                    expect(more).to_be_focused()
                    more.press("Enter")
                    expect(menu).to_be_visible()
                    expect(panel).to_have_count(0)
                    page.keyboard.press("Escape")
                    expect(menu).to_have_count(0)
                    assert more.get_attribute("aria-expanded") == "false"
                    expect(more).to_be_focused()

                # ── 模型选择器可达 ──
                model = page.locator("[data-testid=model-button]")
                model.focus()
                page.keyboard.press("Enter")
                expect(page.get_by_role("dialog", name=model.inner_text().strip())).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.get_by_role("dialog")).to_have_count(0)

                # ── 键盘：textarea → Tab 落到附件 ──
                composer.focus()
                page.keyboard.press("Tab")
                assert page.evaluate(
                    "document.activeElement.getAttribute('aria-label') || document.activeElement.title"
                ) == page.locator(ATTACH).get_attribute("title")

                # ── Enter 发送恰好一条用户帧；用户气泡 14px 且不横向溢出 ──
                expect(page.locator("[data-message-bubble=user]")).to_have_count(0)
                send_box = _box(page, SEND)
                composer.fill(f"{MARK} {LONG_PROMPT}")
                composer.press("Enter")  # 一次 Enter = 一条消息
                user_bubble = page.locator("[data-message-bubble=user]")
                expect(user_bubble).to_be_visible()
                expect(user_bubble).to_have_count(1)
                assert _css(page, "[data-message-bubble=user]", "font-size") == "14px"
                assert user_bubble.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
                _in_viewport(page, "[data-message-bubble=user]")

                # ── 运行中：停止替换发送，外框不漂移；侧问入口仍在 ──
                stop = page.locator(f"{COMPOSER} {STOP}")
                expect(stop).to_be_visible(timeout=15000)
                expect(page.locator(f"{COMPOSER} {SEND}")).to_have_count(0)
                assert _box(page, STOP) == pytest.approx(send_box, abs=0.5)
                toggle = page.get_by_test_id("composer-btw-toggle")
                expect(toggle).to_be_visible()
                _in_viewport(page, MIC)
                toggle.focus()
                page.keyboard.press("Enter")
                expect(page.get_by_test_id("composer-btw-badge")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.get_by_test_id("composer-btw-badge")).to_have_count(0)
                expect(stop).to_be_visible()  # Esc 只退侧问模式，没停主回合

                # ── 回合结束：发送回到同一位置 ──
                expect(page.get_by_text("Compact reply finished.", exact=False)).to_be_visible(
                    timeout=30000
                )
                expect(stop).to_have_count(0)
                assert _box(page, SEND)["x"] == pytest.approx(send_box["x"], abs=0.5)
                assert _box(page, SEND)["y"] == pytest.approx(send_box["y"], abs=0.5)
                assert not [f for f in sent if f.get("type") == "stop"]  # Esc 退侧问模式没发 stop

                # ── 工具记录：每行保留轮廓和状态边，折叠头保留操作数 ──
                fold = page.locator("[data-process-fold]")
                expect(fold).to_have_count(1)
                title = fold.locator(":scope > button")
                expect(title).to_contain_text("Completed 2 actions")
                expect(title.locator("[data-process-stats]")).to_contain_text("Command × 2")
                if title.get_attribute("aria-expanded") == "false":
                    title.press("Enter")
                rows = fold.locator("[data-tool-row]")
                expect(rows).to_have_count(2)
                for row in (rows.nth(0), rows.nth(1)):
                    expect(row).to_have_attribute("data-operation-state", "completed")
                    actual = row.evaluate("""el => {
                        const s = getComputedStyle(el), edge = getComputedStyle(el, '::before');
                        return {width: s.borderWidth, style: s.borderStyle, radius: s.borderTopLeftRadius,
                                edge: edge.width, background: edge.backgroundImage};
                    }""")
                    assert actual["width"] == "1px" and actual["style"] == "solid", actual
                    assert actual["radius"] == "8px", actual
                    assert actual["edge"] == "3px" and actual["background"] != "none", actual

                # ── 助手正文 14px，长文不横向溢出 ──
                assert _css(page, "[data-message-bubble=assistant]", "font-size") == "14px"
                assert page.locator("[data-message-bubble=assistant]").last.evaluate(
                    "el => el.scrollWidth <= el.clientWidth + 1"
                )
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

                # ── 第二回合：Esc 恰好一条 stop 帧 ──
                before = len(sent)
                composer.fill(f"{MARK} again")
                composer.press("Enter")
                expect(page.locator(f"{COMPOSER} {STOP}")).to_be_visible(timeout=15000)
                composer.focus()
                page.keyboard.press("Escape")
                for _ in range(50):
                    if len([f for f in sent[before:] if f.get("type") == "stop"]) == 1:
                        break
                    page.wait_for_timeout(100)
                assert [f for f in sent[before:] if f.get("type") == "stop"] == [{"type": "stop"}]
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
