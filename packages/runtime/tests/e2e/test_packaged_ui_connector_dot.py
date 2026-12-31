import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app as app
from test_packaged_ui_transcript_event_rows import open_session

pytestmark = pytest.mark.e2e


def test_sidebar_polls_connector_dot_without_loading_details(app):
    page, port, sid = app
    page.set_viewport_size({"width": 1280, "height": 800})
    lists = []
    page.on("request", lambda req: lists.append(req.url) if req.url.endswith("/api/connectors") else None)
    page.route("**/api/connectors/status/dot", lambda route: route.fulfill(json={"aggregateDot": "warn"}))
    open_session(page, port, sid)
    page.locator('[data-sidebar-entry="more"]').click()
    entry = page.locator('[data-sidebar-entry="connectors"]')
    expect(entry.get_by_title("Some connectors are not connected")).to_be_visible()
    assert not lists
