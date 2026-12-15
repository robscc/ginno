"""One inline effort selection must atomically change model and effort."""

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e
MODEL = "effort-test-model"
CHIP_TITLE_FRAG = "Switch this session"


def _settings():
    settings = smoke._settings()
    settings["providers"]["custom"].update(model=MODEL, default_model=MODEL)
    return settings


def _sessions(port):
    return smoke._api(port, "GET", "/api/sessions?project_slug=default")


def test_packaged_ui_model_effort_single_click_sticks(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    settings = _settings()
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.goto(f"http://127.0.0.1:{port}/")
            composer = page.locator("textarea").first
            composer.fill("hello effort test")
            composer.press("Enter")
            chip = page.locator(f'button[title*="{CHIP_TITLE_FRAG}"]').first
            expect(chip).to_contain_text(MODEL)
            (session,) = _sessions(port)
            path = f"/api/sessions/{session['id']}"
            patches = []

            def record(req):
                if req.method == "PATCH" and req.url.endswith(path):
                    patches.append(req.post_data_json)

            page.on("request", record)
            chip.click()
            arrow = page.locator("[data-model-efforts-toggle]").first
            expect(arrow).to_have_attribute("aria-expanded", "false")
            arrow.click()
            expect(arrow).to_have_attribute("aria-expanded", "true")
            high = page.locator('[data-thinking-effort="high"]')
            expect(high).to_have_attribute("aria-pressed", "false")
            high.click()
            expect(high).to_have_count(0)
            thinking = page.get_by_test_id("thinking-button")
            expect(thinking).to_have_attribute("data-thinking", "high")
            assert smoke._api(port, "GET", path)["thinking_effort"] == "high"
            chip.click()
            if arrow.get_attribute("aria-expanded") != "true":
                arrow.click()
            expect(high).to_have_attribute("aria-pressed", "true")
            expect(thinking).to_have_attribute("data-thinking", "high")
            assert patches == [dict(provider="custom", model=MODEL, thinking_effort="high",
                                    reasoning_mode="standard")]
            browser.close()
    finally:
        smoke._stop(proc, log)


def test_codex_model_effort_is_model_specific_and_persists(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    port = smoke._free_port()
    sol = "codex/gpt-6.2-sol"
    older = "codex/gpt-5.3-codex"
    settings = _settings()
    settings["providers"]["custom"].update(
        models=[MODEL, sol, older],
        model_tags={
            sol: {"tag": "codex", "max_effort": "ultra"},
            older: {"tag": "codex", "max_effort": "xhigh"},
        },
    )
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            composer = page.locator("textarea").first
            composer.fill("hello Codex effort menu")
            composer.press("Enter")
            chip = page.locator(f'button[title*="{CHIP_TITLE_FRAG}"]').first
            expect(chip).to_contain_text(MODEL)
            chip.click()

            def expand(name):
                row = page.locator(f'[data-model-provider-id="custom"] [data-chat-model-id="{name}"]')
                row.locator('[data-model-efforts-toggle]').click()

            maximum = page.locator('[data-thinking-effort="max"]')
            extra_high = page.locator('[data-thinking-effort="xhigh"]')
            ultra = page.locator('[data-thinking-effort="ultra"]')
            expand(older)
            expect(extra_high).to_be_visible()
            expect(maximum).to_have_count(0)
            expect(ultra).to_have_count(0)
            expand(sol)
            expect(maximum).to_be_visible()
            expect(extra_high).to_be_visible()
            expect(ultra).to_be_visible()
            expect(page.locator('[data-thinking-effort="off"]')).to_have_count(0)

            sid = _sessions(port)[0]["id"]
            path = f"/api/sessions/{sid}"
            patches = []

            def is_session_patch(request):
                return request.method == "PATCH" and request.url.endswith(path)

            page.on("request", lambda request: patches.append(request.post_data_json)
                    if is_session_patch(request) else None)
            with page.expect_response(lambda response: is_session_patch(response.request)) as result:
                extra_high.click()
            saved = result.value.json()
            assert saved["session"]["thinking_effort"] == "xhigh"
            expect(page.get_by_test_id("thinking-button")).to_have_attribute("data-thinking", "xhigh")
            page.reload(wait_until="load")
            expect(page.get_by_test_id("thinking-button")).to_have_attribute("data-thinking", "xhigh")
            assert patches == [{"provider": "custom", "model": sol, "thinking_effort": "xhigh", "reasoning_mode": "standard"}]
            assert _sessions(port)[0]["thinking_effort"] == "xhigh"
            browser.close()
    finally:
        smoke._stop(proc, log)
