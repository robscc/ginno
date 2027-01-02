"""Packaged-UI e2e: 会话回顾「下一步」hover 显形按钮 → 输入并发送（2026-12-31）。

真实 sidecar + Chromium（source harness）。断言：
* 默认按钮不可见（opacity 0 + pointer-events none），hover 下一步行后显形；
* 点击「执行」→ 该步文字填入输入框并发出：用户气泡出现同文、假模型回复
  落位、输入框清空；
* 两条下一步各有一个按钮，点击第二条发送的是第二条文本。
"""

from __future__ import annotations

import json
import time

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


def test_recap_step_button_hover_reveal_and_send(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    from ginno_runtime.session_meta import _session_meta_patch

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    step1, step2 = "补上回滚路径的单元测试", "更新 CHANGELOG 并准备发布"
    recap = {
        "summary": "修完了登录重试竞态，还差测试和发布说明。",
        "next_steps": [step1, step2],
        "generated_at": int(time.time()),
        "trigger": "manual",
    }
    sidecar = smoke._spawn_isolated(
        home,
        extra_env={
            "GINNO_FAKE_LLM_SCRIPTS": json.dumps([{"content": "recap-step-reply-ok"}]),
        },
    )
    try:
        sidecar.wait_health()
        port = sidecar.port
        sid = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": "", "title": "Recap step session",
        })["id"]
        _session_meta_patch("default", sid, {"recap": recap}, touch=False)
        assert smoke._api(port, "GET", f"/api/sessions/{sid}/recap")["recap"]["next_steps"] == [step1, step2]

        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                ta = page.locator("textarea").first
                ta.wait_for(state="visible", timeout=20_000)
                page.locator(".nav-item").filter(has_text="Recap step session").first.click()

                card = page.locator('[data-testid="session-recap-card"]')
                card.wait_for(state="visible", timeout=10_000)
                card.locator("button[aria-expanded]").click()

                steps = card.locator('[data-testid="recap-step"]')
                assert steps.count() == 2
                buttons = card.locator('[data-testid="recap-step-run"]')
                assert buttons.count() == 2

                first_btn = buttons.nth(0)
                # The action follows this step's last line, even in a wide chat.
                assert first_btn.evaluate("""button => {
                  const text = button.previousElementSibling.getClientRects();
                  const end = text[text.length - 1];
                  const rect = button.getBoundingClientRect();
                  return rect.left - end.right >= 0 && rect.left - end.right <= 10 && rect.top < end.bottom;
                }""")
                # 默认不可见且不可点
                assert first_btn.evaluate("el => getComputedStyle(el).opacity") == "0"
                assert first_btn.evaluate("el => getComputedStyle(el).pointerEvents") == "none"

                # hover 第一步 → 按钮显形并可点
                steps.nth(0).hover()
                page.wait_for_function(
                    """(el) => getComputedStyle(el).opacity === '1'
                        && getComputedStyle(el).pointerEvents !== 'none'""",
                    arg=first_btn.element_handle(), timeout=5_000,
                )

                # 点击 → 填入并发送第一步文本
                assert ta.input_value() == ""
                toggle = card.locator('button[aria-expanded]')
                first_btn.click()
                expect(toggle).to_have_attribute("aria-expanded", "false")
                expect(steps).to_have_count(0)
                transcript = page.locator("[data-chat-scroll]")
                expect(transcript.get_by_text(step1, exact=True)).to_be_visible()
                page.locator("text=recap-step-reply-ok").first.wait_for(timeout=30_000)
                assert ta.input_value() == ""

                toggle.click()
                page.set_viewport_size({"width": 390, "height": 800})
                steps.nth(1).hover()
                second_btn = buttons.nth(1)
                page.wait_for_function(
                    "(el) => getComputedStyle(el).opacity === '1'",
                    arg=second_btn.element_handle(), timeout=5_000,
                )
                expect(second_btn).to_be_in_viewport()
                assert steps.nth(1).evaluate("el => el.scrollWidth <= el.clientWidth")
                second_btn.click()
                expect(toggle).to_have_attribute("aria-expanded", "false")
                expect(transcript.get_by_text(step2, exact=True)).to_be_visible()
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_recap_settings_roundtrip(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    sidecar = smoke._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.goto(f"http://127.0.0.1:{sidecar.port}/settings/connections/model-api/")
                page.get_by_role("button", name="Session recap", exact=True).click()
                model = page.get_by_role("combobox", name="Recap model")
                expect(model).to_have_value("")
                model.select_option(index=1)
                save = page.get_by_role("button", name="Save", exact=True)
                with page.expect_response(lambda r: r.request.method == "PATCH" and r.url.endswith("/settings")) as saved:
                    save.click()
                assert saved.value.ok
                choice = {"provider": "custom", "model": "m"}
                assert smoke._api(sidecar.port, "GET", "/api/settings")["recap_model"] == choice
                page.reload()
                expect(model).to_have_value('["custom","m"]')
                model.select_option(value="")
                with page.expect_response(lambda r: r.request.method == "PATCH" and r.url.endswith("/settings")) as cleared:
                    save.click()
                assert cleared.value.ok
                assert smoke._api(sidecar.port, "GET", "/api/settings")["recap_model"] is None
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_recap_dismissal_is_per_session_and_generation(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    sidecar = smoke._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        base = f"http://127.0.0.1:{sidecar.port}"
        sessions = [smoke._api(sidecar.port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": "", "title": title,
        })["id"] for title in ("Recap A", "Recap B")]
        old = {"summary": "Prior decisions", "next_steps": ["Review change", "Check scope"],
               "trigger": "manual", "generated_at": int(time.time()), "content_hash": "original"}
        new = {**old, "summary": "Fresh recap", "content_hash": "new"}
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
                  value: { writeText: async text => { window.copiedText = text; } }
                })""")
                path = f"/api/sessions/{sessions[0]}/recap"
                outcome = "cached"
                held = []

                def reply(route):
                    kind = outcome if route.request.method == "POST" else "cached"
                    if kind == "hold":
                        held.append(route)
                        return
                    route.fulfill(json={"ok": kind != "model_unavailable", "outcome": kind,
                                        "recap": new if kind == "success" else old, "cached": kind == "cached"})

                page.route("**/api/sessions/*/recap", reply)
                page.goto(base + "/", wait_until="load")
                card = page.get_by_test_id("session-recap-card")
                entry = page.get_by_test_id("recap-entry")
                ta = page.locator("[data-chat-composer] textarea")

                def visit(index):
                    page.wait_for_function("typeof window.__ginnoOpenSession === 'function'")
                    page.evaluate("id => window.__ginnoOpenSession(id)", sessions[index])
                    expect(page.locator(f'[data-chat-session="{sessions[index]}"]')).to_be_visible()

                visit(0)
                card.get_by_text("Prior decisions", exact=True).click()
                card.get_by_role("button", name="Copy handoff").click()
                page.wait_for_function("window.copiedText?.startsWith('Prior decisions')")
                assert page.evaluate("window.copiedText").endswith("- [ ] Review change\n- [ ] Check scope")
                card.get_by_role("button", name="Copy checklist").click()
                page.wait_for_function("window.copiedText?.startsWith('- [ ] Review')")
                ta.fill("Keep my draft")
                expect(card.get_by_test_id("recap-step-run")).to_have_count(0)
                card.get_by_test_id("recap-step").first.hover()
                card.get_by_test_id("recap-step-edit").first.click()
                expect(ta).to_have_value("Keep my draft\nReview change")
                expect(ta).to_be_focused()
                expect(card.get_by_role("button", name="Expand recap")).to_be_visible()
                card.get_by_role("button", name="Dismiss recap").click()
                expect(card).to_have_count(0)
                visit(1)
                expect(card).to_contain_text("Prior decisions")
                with page.expect_response(base + path):
                    visit(0)
                expect(ta).to_have_value("Keep my draft\nReview change")
                expect(card).to_have_count(0)
                page.reload()
                visit(0)
                for outcome in ("cached", "model_unavailable"):
                    with page.expect_response(lambda res: res.url.endswith(path) and res.request.method == "POST"):
                        entry.click()
                    expect(entry).to_be_enabled()
                    expect(card).to_have_count(0)
                outcome = "hold"
                with page.expect_request(lambda req: req.url.endswith(path) and req.method == "POST"):
                    entry.click()
                expect(card).to_have_count(0)
                visit(1)
                expect(card).to_contain_text("Prior decisions")
                visit(0)
                outcome = "success"
                entry.click()
                expect(card).to_contain_text("Fresh recap")
                held[0].fulfill(json={"ok": True, "outcome": "cached", "recap": old, "cached": True})
                page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
                expect(card).to_contain_text("Fresh recap")
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_touch_recap_stays_hidden_on_auto_cache_until_new_generation(tmp_path, monkeypatch):
    smoke._require_runtime()
    from langchain_core.messages import AIMessage, HumanMessage
    from playwright.sync_api import expect, sync_playwright
    from test_packaged_ui_transcript_event_rows import open_session, save_messages

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    sidecar = smoke._spawn_isolated(home)
    try:
        sidecar.wait_health()
        port = sidecar.port
        sid = smoke._api(port, "POST", "/api/sessions", {"project_slug": "default", "workspace": ""})["id"]
        save_messages(sid, [HumanMessage(id="one", content="First question"), AIMessage(id="a", content="First reply"),
                            HumanMessage(id="two", content="Second question"), AIMessage(id="b", content="Second reply")])
        old = {"summary": "Yesterday", "next_steps": ["Review the pending plan"],
               "trigger": "auto", "generated_at": int(time.time()) - 86400 * 2}
        new = {**old, "summary": "Today", "generated_at": int(time.time())}
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 800}, has_touch=True)
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            try:
                fresh = False
                url = f"http://127.0.0.1:{port}/api/sessions/{sid}/recap"

                def reply(route):
                    generate = route.request.method == "POST" and fresh
                    route.fulfill(json={"ok": True, "recap": new if generate else old,
                                        "outcome": "success" if generate else "cached", "cached": not generate})

                page.route(url, reply)
                card = page.get_by_test_id("session-recap-card")
                for visit in range(3):
                    fresh = visit == 2
                    with page.expect_response(lambda response: response.url == url and response.request.method == "POST",
                                              timeout=8000) as result:
                        open_session(page, port, sid)
                    assert result.value.request.post_data_json == {"trigger": "auto"}
                    if visit == 0:
                        card.get_by_text("Yesterday", exact=True).tap()
                        dismiss = card.get_by_role("button", name="Dismiss recap")
                        for button in (dismiss, card.get_by_test_id("recap-step-run"), card.get_by_test_id("recap-step-edit")):
                            expect(button).to_be_in_viewport()
                            assert button.evaluate("el => getComputedStyle(el).opacity === '1' && el.offsetHeight >= 44 && el.offsetWidth >= 44")
                        assert card.evaluate("el => el.scrollWidth <= el.clientWidth")
                        dismiss.tap()
                    if not fresh:
                        expect(card).to_have_count(0)
                    else:
                        expect(card.get_by_text("Today", exact=True)).to_be_visible()
            finally:
                browser.close()
    finally:
        sidecar.stop()
