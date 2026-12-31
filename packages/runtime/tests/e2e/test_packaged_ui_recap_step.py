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
                steps.nth(1).hover()
                second_btn = buttons.nth(1)
                page.wait_for_function(
                    "(el) => getComputedStyle(el).opacity === '1'",
                    arg=second_btn.element_handle(), timeout=5_000,
                )
                second_btn.click()
                expect(toggle).to_have_attribute("aria-expanded", "false")
                expect(transcript.get_by_text(step2, exact=True)).to_be_visible()
            finally:
                browser.close()
    finally:
        sidecar.stop()
