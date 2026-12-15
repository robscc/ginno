"""Codex-only composer button, keyboard menu, and persisted response speed."""

import re

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e
ASTRA = "codex/gpt-6.2-astra"
PLAIN = "ordinary-model"


def test_codex_speed_button_and_separate_model_settings(tmp_path, monkeypatch):
    harness._require_runtime()
    settings = harness._settings()
    settings["providers"]["custom"].update(
        model=ASTRA, default_model=ASTRA, models=[ASTRA, PLAIN],
        model_tags={ASTRA: {"tag": "codex", "max_effort": "ultra"}},
    )
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", '[{"content":"Test reply"}]')
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        with sync_playwright() as playwright:
            browser, page = harness._new_page(playwright)
            try:
                capture_socket(page)
                page.goto(f"http://127.0.0.1:{port}/")
                speed = page.get_by_role("button", name="Response speed", exact=True)
                expect(speed).to_be_visible()
                expect(speed).to_have_text("Auto")
                expect(speed).to_have_attribute("aria-haspopup", "menu")
                speed.hover()
                expect(page.get_by_role("tooltip", name="Response speed · Auto")).to_be_visible()
                speed.press("Enter")
                items = page.get_by_role("menu", name="Response speed")
                expect(items.get_by_role("menuitemradio", name=re.compile("^Auto"))).to_be_focused()
                page.keyboard.press("End")
                expect(items.get_by_role("menuitemradio", name=re.compile("^Ultrafast"))).to_be_focused()
                page.keyboard.press("Enter")
                expect(speed).to_have_attribute("data-service-tier", "ultrafast")
                expect(speed).to_be_focused()

                sender = page.locator("textarea:visible")
                sender.fill("First turn from home")
                with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/sessions")) as created:
                    sender.press("Enter")
                assert created.value.request.post_data_json["service_tier"] == "ultrafast"
                session = created.value.json()
                assert session["service_tier"] == "ultrafast"
                sid = session["id"]
                wait_for_session_socket(page, sid)
                expect(page.get_by_text("Test reply", exact=True)).to_be_visible()

                other = browser.new_context().new_page()
                other.add_init_script("localStorage.setItem('ginno.language', 'en')")
                capture_socket(other)
                open_session(other, port, sid)
                wait_for_session_socket(other, sid)
                other_speed = other.get_by_test_id("service-tier-button")
                expect(other_speed).to_have_attribute("data-service-tier", "ultrafast")
                patches = []

                def record(request):
                    if request.method == "PATCH" and request.url.endswith(f"/api/sessions/{sid}"):
                        patches.append(request.post_data_json)

                page.on("request", record)
                pending = []
                session_url = f"**/api/sessions/{sid}"

                def hold_speed_patch(route):
                    if route.request.method == "PATCH" and "service_tier" in route.request.post_data_json:
                        pending.append(route)
                    else:
                        route.continue_()

                page.route(session_url, hold_speed_patch)
                speed.click()
                with page.expect_request(lambda request: request.method == "PATCH" and request.url.endswith(f"/api/sessions/{sid}")):
                    items.get_by_role("menuitemradio", name=re.compile("^Fast")).click()
                assert len(pending) == 1
                sender.fill("Queued during speed save")
                sender.press("Enter")
                expect(page.get_by_text("Saving model settings…", exact=True)).to_be_visible()
                expect(sender).to_have_value("Queued during speed save")
                pending[0].continue_()
                expect(page.get_by_text("Queued during speed save", exact=True)).to_have_count(1)
                expect(sender).to_have_value("")
                page.unroute(session_url, hold_speed_patch)
                expect(speed).to_have_attribute("data-service-tier", "priority")
                expect(other_speed).to_have_attribute("data-service-tier", "priority")
                assert patches == [{"service_tier": "priority", "expected_provider": "custom", "expected_model": ASTRA}]

                chip = page.locator('button[title*="Switch this session"]').first
                chip.click()
                page.get_by_role("button", name=f"Thinking for {ASTRA}", exact=True).click()
                page.locator('[data-thinking-effort="ultra"]').click()
                expect(page.get_by_test_id("thinking-button")).to_have_attribute("data-thinking", "ultra")
                expect(other.get_by_test_id("thinking-button")).to_have_attribute("data-thinking", "ultra")
                expect(speed).to_have_attribute("data-service-tier", "priority")
                saved = harness._api(port, "GET", f"/api/sessions/{sid}")
                assert (saved["thinking_effort"], saved["service_tier"]) == ("ultra", "priority")

                page.set_viewport_size({"width": 390, "height": 760})
                speed.click()
                box = items.bounding_box()
                assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
                page.keyboard.press("Escape")
                expect(speed).to_be_focused()
                # Continue with the keyboard at this width. A floating notice
                # can cover the pointer target while the menu remains usable.
                chip.press("Enter")
                page.get_by_role("button", name=PLAIN, exact=True).press("Enter")
                expect(chip).to_contain_text(PLAIN)
                expect(speed).to_have_count(0)
                expect(other_speed).to_have_count(0)
                assert harness._api(port, "GET", f"/api/sessions/{sid}")["service_tier"] == "follow"
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
