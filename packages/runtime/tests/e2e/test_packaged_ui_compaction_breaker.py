"""The context panel shows that automatic compaction was paused (thrash breaker)."""

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [1440, 560])
@pytest.mark.parametrize("reason,title,detail", [
    ("failed", "Automatic compaction paused",
     "Summarizing failed 3 times in a row. Retrying later; manual compaction still works."),
    ("ineffective", "Automatic compaction paused",
     "Compaction ran 4 times without bringing the context under the limit. Start a new session or compact manually."),
])
def test_paused_compaction_entry_in_context_panel(tmp_path, monkeypatch, width, reason, title, detail):
    harness._require_runtime()
    monkeypatch.setenv("GINNO_HOME", str(tmp_path))
    from ginno_runtime import context_activity

    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Paused compaction fixture",
        })["id"]
        context_activity.record("default", sid, [{
            "id": "compaction-paused:fixture", "kind": "compaction_paused",
            "count": 4 if reason == "ineffective" else 3, "reason": reason}])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": width, "height": 830})
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                capture_socket(page)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)
                page.get_by_test_id("context-activity-button").click()
                panel = page.get_by_role("dialog", name="Context activity")
                expect(panel.get_by_text(title, exact=True)).to_be_visible()
                expect(panel.get_by_text(detail, exact=True)).to_be_visible()
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
