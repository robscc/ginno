"""One owner-only reminder, through the Chinese observe panel and a live inbox."""

import pytest
from test_packaged_ui_a13_shell_nav import footer_entry
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_delegated_chat import (
    delegated_app, open_delegations, start_session, wait_state,  # noqa: F401
)
from test_packaged_ui_delegated_create import (
    BASE, OPENING, USER_ASK, _submits, _wait_mandate, handoff_app,  # noqa: F401
)
from test_packaged_ui_transcript_event_rows import open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("handoff_app", [("accepted", "zh-CN")], indirect=True)
@pytest.mark.parametrize("size", [(1440, 900), (390, 844)])
def test_owner_reminder_controls(handoff_app, size):  # noqa: F811
    app = handoff_app
    page = app.page
    viewport = {"width": size[0], "height": size[1]}
    page.set_viewport_size(viewport)
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    requests = []
    page.on("request", lambda req: requests.append((req.url, req.post_data_json))
            if req.url.endswith("/actions") and req.method == "POST" else None)
    composer = page.locator("textarea").first
    composer.fill(USER_ASK)
    composer.press("Enter")
    start = page.get_by_test_id("prepare-start")
    expect(start).to_be_visible(timeout=20_000)
    assert not _submits(app)
    start.click()
    mid = _wait_mandate(app, lambda row: row["phase"] == "waiting")["id"]
    original = _submits(app)
    assert [row[2] for row in original] == [OPENING]
    panel = page.locator("#delegated-chat-panel")
    settings = panel.locator("[data-delegated-settings]")
    controls = settings.get_by_role("group", name="无回复提醒")
    amount = controls.get_by_label("等待时长")
    unit = controls.get_by_label("时间单位")
    status = controls.get_by_role("status")
    endpoint = f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions"

    def show():
        page.locator("[data-session-topbar]").get_by_role("button", name="代聊委托").click()
        panel.get_by_role("button", name="王宁").first.click()
        settings.locator(":scope > summary").click()
        expect(controls).to_be_visible()
        assert controls.evaluate("el => el.scrollWidth <= el.clientWidth")

    def click(name):
        controls.get_by_role("button", name=name, exact=True).click()

    show()
    expect(status).to_have_text("未开启")
    unit.select_option("seconds")
    for invalid in ("59", "60.5", "1e3", "2592001", ""):
        amount.fill(invalid)
        expect(controls.get_by_role("button", name="开启提醒")).to_be_disabled()
    assert len(requests) == 1
    amount.fill("61")
    # A 409 is known before the follow-up GET completes. Keep the form
    # locked while reconciling, but never keep telling the user it is saving.
    held = []
    detail = f"**{BASE}/{mid}?*"

    def conflict(route):
        page.route(detail, lambda request: held.append(request), times=1)
        route.fulfill(status=409, json={"detail": "revision changed"})

    page.route(endpoint, conflict, times=1)
    with page.expect_response(lambda response: response.url == endpoint and response.status == 409):
        click("开启提醒")
    expect(controls.get_by_role("alert")).to_be_visible()
    expect(status).to_have_text("未开启")
    expect(amount).to_have_value("61")
    enable = controls.get_by_role("button", name="开启提醒")
    expect(enable).to_be_disabled()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert len(held) == 1
    held[0].continue_()
    expect(enable).to_be_enabled(timeout=15_000)
    enable.dblclick()
    expect(status).to_contain_text("61 秒")
    page.reload()
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    show()
    expect(amount).to_have_value("61")
    expect(unit).to_have_value("seconds")
    unit.select_option("days")
    amount.fill("30")
    click("调整提醒")
    expect(status).to_contain_text("30 天")
    click("取消提醒")
    expect(status).to_have_text("未开启")
    assert _wait_mandate(app, lambda row: row["id"] == mid).get("followup") is None

    with page.expect_popup() as opened:
        page.evaluate("() => { window.open('/delegated-inbox'); }")
    inbox = opened.value
    inbox.set_viewport_size(viewport)
    row = inbox.locator(f'[data-delegated-inbox-row="{mid}"]')
    expect(row).to_have_attribute("data-delegated-bucket", "active")
    unit.select_option("minutes")
    amount.fill("1")
    click("开启提醒")
    expect(status).to_contain_text("1 分钟")
    expect(row).to_have_attribute("data-delegated-inbox-followup", "true", timeout=90_000)
    expect(row).to_have_attribute("data-delegated-bucket", "action")
    expect(row).to_contain_text("对方未回复，该跟进了")
    badge = inbox.locator("[data-delegated-inbox-nav] [data-delegated-inbox-badge]")
    if size[0] == 1440:
        expect(footer_entry(inbox, "/delegated-inbox")).to_be_visible()
        expect(badge).to_have_text("1")
    expect(status).to_contain_text("已提醒")
    fired = _wait_mandate(app, lambda item: item["id"] == mid and item["followup"]["pending"])
    assert fired["followup"]["reminded_at"]
    assert sum(event["kind"] == "followup_reminder" for event in fired["events"]) == 1
    amount.fill("15")
    click("再次设置")
    expect(status).to_contain_text("15 分钟")
    expect(row).to_have_attribute("data-delegated-bucket", "active", timeout=12_000)
    expect(row).not_to_contain_text("对方未回复，该跟进了")
    if size[0] == 1440:
        expect(footer_entry(inbox, "/delegated-inbox")).to_be_visible()
    expect(badge).to_have_count(0)
    click("取消提醒")
    expect(status).to_have_text("未开启")
    assert _wait_mandate(app, lambda item: item["id"] == mid).get("followup") is None
    assert [body["action"] for _, body in requests] == ["start"] + ["set_followup"] * 7
    assert [body["remind_after"] for _, body in requests[1:]] == [61, 61, 2592000, None, 60, 900, None]
    assert len({body["request_id"] for _, body in requests}) == len(requests)
    assert all(url == endpoint and body["session_id"] == app.sid and type(body["expected_revision"]) is int
               for url, body in requests)
    assert _submits(app) == original


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ["mock2"])], indirect=True)
def test_inflight_reminder_stays_with_its_mandate(delegated_app):  # noqa: F811
    app = delegated_app
    page = app.page
    start_session(app)
    host = {"project_slug": "default", "session_id": app.sid}
    ids = []
    for instance in ("mock", "mock2"):
        item = harness._api(app.port, "POST", BASE, {
            **host, "request_id": f"create-{instance}", "instance_id": instance,
            "binding_ref": "demo:chat-01", "goal": f"Review via {instance}",
            "scope": "Only scheduling", "mode": "review",
        })
        ids.append(item["id"])
        wait_state(app, lambda row: row["phase"] == "ready", item["id"])
    open_delegations(page)
    panel = page.locator("#delegated-chat-panel")
    controls = panel.get_by_role("group", name="No-reply reminder")
    back = panel.get_by_role("button", name="Delegation list", exact=True)

    def select(instance):
        panel.get_by_text(f"Review via {instance}", exact=True).click()
        panel.locator("[data-delegated-settings] > summary").click()
        expect(controls).to_be_visible()

    select("mock")
    held = []
    page.route("**/actions", lambda route: held.append(route))
    controls.get_by_label("Wait time").fill("3")
    enable = controls.get_by_role("button", name="Enable reminder")
    enable.dblclick()
    expect(controls.get_by_role("status")).to_contain_text("Saving")
    expect(enable).to_be_disabled()
    back.click()
    select("mock2")
    expect(controls.get_by_label("Wait time")).to_have_value("1")
    expect(enable).to_be_disabled()
    assert len(held) == 1 and held[0].request.url.endswith(f"/{ids[0]}/actions")
    held[0].continue_()
    expect(enable).to_be_enabled()
    expect(controls.get_by_role("status")).to_have_text("Off")
    back.click()
    select("mock")
    expect(controls.get_by_role("status")).to_contain_text("3 days")
    harness._api(app.port, "POST", f"{BASE}/{ids[0]}/actions", {
        **host, "action": "end", "request_id": "remote-end",
    })
    expect(controls).to_have_count(0, timeout=12_000)
    assert len(held) == 1
    assert not _submits(app)
