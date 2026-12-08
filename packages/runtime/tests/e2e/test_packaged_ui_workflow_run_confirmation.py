"""Studio run confirmation against Chromium, exported Web and a real sidecar."""

from __future__ import annotations

import json
import re

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [390, 1440])
def test_studio_run_confirmation(tmp_path, width):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    with smoke._spawn_isolated(tmp_path) as sidecar:
        port = sidecar.port
        smoke._wait_health(port)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.set_viewport_size({"width": width, "height": 800})
                _verify_confirmation(page, port, width, expect)
            finally:
                browser.close()


def _verify_confirmation(page, port, width, expect):
    dsl = {
        "entry": "s1",
        "nodes": [{"id": "s1", "type": "llm", "prompt": "execute {{context.title}}"}],
        "edges": [],
        "context": {
            "schema": {
                "type": "object", "required": ["title", "flag"],
                "properties": {"title": {"type": "string"}, "flag": {"type": "boolean"}, "opts": {"type": "object"}},
            },
            "initial": {"flag": False, "opts": {"source": "default"}, "extra": 0},
        },
    }
    wf = smoke._api(port, "POST", "/api/workflows", {"name": "Run confirmation fixture", "dsl": dsl})["workflow"]
    workflow_url = f"/api/workflows/{wf['id']}"
    runs_url = f"/api/workflow_runs?workflow_id={wf['id']}"
    requests = []

    def record_run_request(request):
        if request.method == "POST" and request.url.endswith("/api/workflow_runs"):
            requests.append(request.post_data_json)

    page.on("request", record_run_request)
    page.goto(f"http://127.0.0.1:{port}/workflows#wf={wf['id']}&tab=design")
    opener = page.get_by_role("button", name="Review and run", exact=True)
    confirm_dialog = page.get_by_role("dialog", name="Review workflow run")
    confirm = confirm_dialog.get_by_role("button", name="Confirm and run")
    title = confirm_dialog.get_by_role("textbox", name="title", exact=True)
    options = confirm_dialog.get_by_role("textbox", name="opts", exact=True)
    effective = confirm_dialog.locator("pre")

    opener.click()
    expect(confirm_dialog.get_by_text("Run confirmation fixture · v1")).to_be_visible()
    assert confirm_dialog.bounding_box()["width"] < width
    assert confirm_dialog.evaluate("el => el.scrollWidth === el.clientWidth")
    expect(confirm_dialog.get_by_text("Required inputs missing: title")).to_be_visible()
    expect(confirm).to_be_disabled()
    assert not requests and smoke._api(port, "GET", runs_url) == []
    title.fill("discarded")
    expect(confirm).to_be_enabled()
    page.keyboard.press("Escape")
    expect(confirm_dialog).to_have_count(0)
    expect(opener).to_be_focused()
    assert not requests and smoke._api(port, "GET", runs_url) == []

    if width < 1280:
        page.get_by_role("button", name="Inspector", exact=True).click()
    page.get_by_role("button", name="Static check only").click()
    expect(page.get_by_text("Static check passed for 1 nodes")).to_be_visible()
    if width < 1280:
        page.get_by_role("button", name="Close", exact=True).click()
    assert not requests and smoke._api(port, "GET", runs_url) == []

    opener.click()
    expect(title).to_have_value("")
    title.fill("approved")
    expect(confirm).to_be_enabled()
    options.fill("{")
    expect(confirm).to_be_disabled()
    expect(confirm_dialog.get_by_role("alert")).to_contain_text("Enter valid JSON")
    assert not requests
    options.fill('{"source":"confirmed"}')
    expect(effective).to_contain_text('"source": "confirmed"')
    expect(confirm).to_be_enabled()
    previewed = {"title": "approved", "flag": False, "opts": {"source": "confirmed"}, "extra": 0}
    assert json.loads(effective.inner_text()) == previewed

    dsl["context"]["initial"]["extra"] = 2
    assert smoke._api(port, "PUT", workflow_url, {"dsl": dsl})["workflow"]["version"] == 2
    confirm.click()
    expect(confirm_dialog.get_by_role("alert")).to_contain_text("The workflow changed")
    expect(confirm).to_be_disabled()
    assert requests == [{"workflow_id": wf["id"], "expected_version": 1, "context_override": previewed}]
    assert smoke._api(port, "GET", runs_url) == []
    confirm_dialog.get_by_role("button", name="Cancel").click()
    expect(page.get_by_text("v2", exact=True).and_(page.locator(":visible")).first).to_be_visible()

    opener.click()
    expect(confirm_dialog.get_by_text("Run confirmation fixture · v2")).to_be_visible()
    title.fill("approved")
    options.fill('{"source":"confirmed"}')
    expect(effective).to_contain_text('"extra": 2')
    expect(confirm).to_be_enabled()
    confirm.click()
    expect(confirm_dialog).to_have_count(0)
    expect(page).to_have_url(re.compile(r"[&#]run="))
    previewed["extra"] = 2
    assert len(requests) == 2
    assert requests[-1] == {"workflow_id": wf["id"], "expected_version": 2, "context_override": previewed}
    (run,) = smoke._api(port, "GET", runs_url)
    assert run["dsl_version"] == 2
    assert run["context_override"] == previewed
    assert f"run={run['id']}" in page.url
