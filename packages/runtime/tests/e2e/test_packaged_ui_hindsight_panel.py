"""Hindsight dashboard link, statistics and offline refresh in memory settings."""

import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app  # noqa: F401

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("app", ["en", "zh-CN"], indirect=True)
def test_hindsight_panel(app, request):  # noqa: F811
    page, port, _ = app
    zh = request.node.callspec.params["app"] == "zh-CN"
    launch = "打开 Hindsight 管理界面" if zh else "Open Hindsight dashboard"
    refresh = "刷新 Hindsight 状态" if zh else "Refresh Hindsight status"
    dashboard = "http://127.0.0.1:9990/dashboard"
    results = iter([
        {"state": "connected", "memories": 12, "observations": 8, "last_write": "2026-01-01T12:00:00Z"},
        {"state": "unavailable"},
    ])
    opened = []

    def open_external(route):
        opened.append(route.request.post_data_json)
        route.fulfill(json={"ok": True})

    page.route("**/api/open-external", open_external)
    page.route("**/api/memory/hindsight/status", lambda route: route.fulfill(json={
        **next(results), "bank": "fixture-bank", "dashboard": dashboard,
    }))
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory")
    panel = page.get_by_test_id("hindsight-status")
    expect(panel.get_by_role("status")).to_have_text("已连接" if zh else "Connected", timeout=15000)
    expect(panel.locator("dd")).to_have_count(4)
    assert panel.locator("dd").all_inner_texts()[:3] == ["fixture-bank", "12", "8"]
    expect(panel.locator("dd").last).to_contain_text("2026")
    with page.expect_response("**/api/open-external"):
        panel.get_by_role("button", name=launch).click()
    assert opened == [{"url": dashboard, "local_preview": True}]
    page.set_viewport_size({"width": 390, "height": 780})
    expect(panel.get_by_role("button", name=launch)).to_be_in_viewport(ratio=1)
    panel.get_by_role("button", name=refresh).click()
    expect(panel.get_by_role("status")).to_have_text("服务不可用" if zh else "Service unavailable")
    expect(panel.locator("dd")).to_have_text(["fixture-bank", "—", "—", "—"])
