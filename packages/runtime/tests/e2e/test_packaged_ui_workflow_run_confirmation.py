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


@pytest.mark.parametrize("width", [390, 1440])
def test_studio_latest_run(tmp_path, width):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    with smoke._spawn_isolated(tmp_path) as sidecar:
        port = sidecar.port
        smoke._wait_health(port)
        fixtures = _latest_run_fixtures(port, tmp_path)
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.set_viewport_size({"width": width, "height": 800})
                _verify_latest_run(page, port, width, expect, *fixtures)
            finally:
                browser.close()


def _latest_run_fixtures(port, tmp_path):
    def create(name, dsl):
        return smoke._api(port, "POST", "/api/workflows", {"name": name, "dsl": dsl})["workflow"]

    question = "Approve the deployment plan?"
    dsl = {
        "entry": "review",
        "nodes": [{"id": "review", "type": "human", "question": question}],
        "edges": [],
        "context": {
            "schema": {"type": "object", "properties": {"label": {"type": "string"}, "flag": {"type": "boolean"}}},
            "initial": {"label": "default", "flag": True},
        },
    }
    review = create("Approval workflow fixture", dsl)
    failure = create("Failure workflow fixture", dsl)
    empty = create("Unrun workflow fixture", dsl)
    inputs = {"label": "original input", "flag": False, "extra": {"ids": [0, 1]}}
    parked = smoke._api(port, "POST", "/api/workflow_runs", {
        "workflow_id": review["id"], "expected_version": 1, "context_override": inputs,
    })["run"]
    parked = smoke._api(port, "POST", f"/api/workflow_runs/{parked['id']}/_await")["run"]
    assert parked["status"] == "paused" and parked["pending_interrupt"]["kind"] == "human"
    dsl["context"]["initial"]["label"] = "v2 default"
    assert smoke._api(port, "PUT", f"/api/workflows/{review['id']}", {"dsl": dsl})["workflow"]["version"] == 2

    # Historical failure record in the real sidecar store. Keep it newer than the
    # approval run to catch accidental fallbacks to the global run list.
    failed = {
        **parked, "id": "failed-studio-fixture", "workflow_id": failure["id"], "name": failure["name"],
        "status": "failed", "pending_interrupt": None, "context_override": None,
        "started": parked["started"] + 1, "error": "Fixture node failed on purpose",
    }
    (tmp_path / "workflow_runs" / f"{failed['id']}.json").write_text(json.dumps(failed), encoding="utf-8")
    return review, parked, failure, failed, empty, question, inputs


def _verify_latest_run(page, port, width, expect, review, parked, failure, failed, empty, question, inputs):
    from datetime import datetime, timezone

    review_path = f"/api/workflow_runs/{parked['id']}"
    writes = []
    page.on("request", lambda req: writes.append(req) if req.method == "POST" and "/api/workflow_runs" in req.url else None)
    page.goto(f"http://127.0.0.1:{port}/workflows#wf={review['id']}&tab=design")
    summary = page.get_by_role("region", name="Latest run")
    approval = summary.get_by_role("button", name="Continue approval")
    expect(summary.get_by_text("Paused", exact=True)).to_be_visible()
    expect(summary.get_by_text("v1", exact=True)).to_be_visible()
    started = datetime.fromtimestamp(parked["started"], tz=timezone.utc)
    displayed = datetime.fromisoformat(summary.locator("time").get_attribute("datetime"))
    assert abs((displayed - started).total_seconds()) < 0.001
    assert summary.evaluate("el => el.scrollWidth === el.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")

    approval.click()
    expect(page).to_have_url(re.compile(f"run={parked['id']}"))
    inspector = page.get_by_role("complementary", name="Inspector", exact=True)
    expect(inspector.get_by_text(question, exact=True)).to_be_visible()
    assert writes == []
    assert smoke._api(port, "GET", review_path)["run"]["status"] == "paused"
    inspector.get_by_placeholder("Reply (optional", exact=False).fill("I approve")
    with page.expect_response(lambda response: response.url.endswith(f"{review_path}/resume")) as response:
        inspector.get_by_role("button", name="Confirm & continue", exact=True).click()
    assert response.value.ok
    assert len(writes) == 1
    assert writes[0].url.endswith(f"{review_path}/resume")
    assert writes[0].post_data_json == {"answer": "I approve"}
    assert smoke._api(port, "POST", f"{review_path}/_await")["run"]["status"] == "done"
    if width < 1280:
        inspector.get_by_role("button", name="Close", exact=True).click()

    # Preview the previous inputs against the new version as soon as the live
    # status updates. Cancel and confirm are checked separately.
    expect(summary.get_by_text("Completed", exact=True)).to_be_visible()
    reuse = summary.get_by_role("button", name="Run with last inputs")
    dialog = page.get_by_role("dialog", name="Review workflow run")
    reuse.click()
    expect(dialog.get_by_text(f"{review['name']} · v2", exact=True)).to_be_visible()
    expect(dialog.get_by_role("textbox", name="label", exact=True)).to_have_value(inputs["label"])
    expect(dialog.get_by_role("combobox", name="flag", exact=True)).to_have_value("false")
    expect(dialog.locator("pre")).to_be_visible()
    assert json.loads(dialog.locator("pre").inner_text()) == inputs
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(dialog).to_have_count(0)
    assert len(writes) == 1
    reuse.click()
    with page.expect_response(lambda response: response.url.endswith("/api/workflow_runs") and response.request.method == "POST") as response:
        dialog.get_by_role("button", name="Confirm and run", exact=True).click()
    assert response.value.ok and len(writes) == 2
    assert writes[-1].post_data_json == {"workflow_id": review["id"], "expected_version": 2, "context_override": inputs}
    assert response.value.json()["run"]["context_override"] == inputs

    def select(workflow):
        if width < 1024:
            page.get_by_role("combobox", name="Workflows", exact=True).select_option(f"workflow:{workflow['id']}")
        else:
            page.get_by_role("button", name=re.compile(workflow["name"])).click()

    # Deliver a stale filtered response after switching to the workflow that
    # never ran. The old status and actions must not cross the workflow boundary.
    failure_url = f"**/api/workflow_runs?workflow_id={failure['id']}"
    delayed = []
    page.route(failure_url, lambda route: delayed.append(route))
    with page.expect_request(failure_url):
        select(failure)
    expect(summary.get_by_text("Loading…", exact=True)).to_be_visible()
    expect(approval).to_have_count(0)
    expect(reuse).to_have_count(0)
    select(empty)
    expect(summary.get_by_text("No runs yet", exact=True)).to_be_visible()
    delayed[0].fulfill(json=[failed])
    expect(summary.get_by_text("No runs yet", exact=True)).to_be_visible()
    expect(summary.get_by_role("button")).to_have_count(0)
    page.unroute(failure_url)
    select(failure)
    expect(summary.get_by_text("Failed", exact=True)).to_be_visible()
    summary.get_by_role("button", name="View failure").click()
    expect(page).to_have_url(re.compile(f"run={failed['id']}"))
    expect(page.get_by_text(failed["error"], exact=True)).to_be_visible()
    expect(reuse).to_have_count(0)
    assert len(writes) == 2


@pytest.mark.parametrize("width", [390, 1440])
def test_studio_empty_library_actions(tmp_path, width):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    with smoke._spawn_isolated(tmp_path) as sidecar:
        port = sidecar.port
        smoke._wait_health(port)
        # Move the auto-seeded workflows out of this isolated test library.
        (tmp_path / "workflows").rename(tmp_path / "seeded-workflow-fixtures")
        (tmp_path / "workflows").mkdir()
        assert smoke._api(port, "GET", "/api/workflows") == []
        title = "Importable Studio session fixture"
        session = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title, "provider": "custom", "model": "m",
        })
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.set_viewport_size({"width": width, "height": 800})
                page.goto(f"http://127.0.0.1:{port}/workflows")
                expect(page.get_by_text("No workflows yet.", exact=True)).to_be_visible()
                import_button = page.get_by_role("button", name="Import from session", exact=True)
                import_button.click()
                picker = page.get_by_role("dialog", name="Import from session", exact=True)
                session_row = picker.get_by_role("button", name=re.compile(title))
                with page.expect_response(lambda resp: resp.url.endswith(f"/api/workflows/summarize-trace/{session['id']}")) as trace:
                    session_row.click()
                assert trace.value.ok
                expect(picker.get_by_text("No message history available for this session", exact=True)).to_be_visible()
                picker.get_by_role("button", name="Close", exact=True).click()
                expect(import_button).to_be_focused()

                page.get_by_role("link", name="New workflow", exact=True).click()
                expect(page).to_have_url(re.compile(r"/settings/agents/workflows/?$"))
                page.get_by_placeholder("name (overrides the name in the DSL)").fill("Created from Studio empty state")
                page.get_by_placeholder("Execution requirement", exact=False).fill("Summarize these notes")
                with page.expect_response(lambda resp: resp.url.endswith("/api/workflows") and resp.request.method == "POST") as response:
                    page.get_by_role("button", name="Create", exact=True).click()
                assert response.value.ok
                (workflow,) = smoke._api(port, "GET", "/api/workflows")
                assert workflow["name"] == "Created from Studio empty state"
            finally:
                browser.close()
