"""Private guidance must never populate a real outgoing action, including on remote phase changes."""

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_delegated_chat import (  # noqa: F401
    action, delegated_app, open_delegations, start_session, submits, wait_state,
)
from test_packaged_ui_delegated_create import (  # noqa: F401
    BASE, BINDING, OPENING, USER_ASK, _wait_mandate, handoff_app,
)
from test_packaged_ui_transcript_event_rows import open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("handoff_app", [("accepted", "zh-CN")], indirect=True)
@pytest.mark.parametrize("size", [(1440, 900), (390, 844)])
def test_private_guidance_and_direct_drafts_never_cross_on_takeover(handoff_app, size):  # noqa: F811
    """Real takeover and resume, including an independent window. Only the mock shim can send."""
    app = handoff_app
    page = app.page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    requests = []
    page.on("request", lambda req: requests.append(req.post_data_json)
            if req.url.endswith("/actions") and req.method == "POST" else None)
    composer = page.locator("textarea").first
    composer.fill(USER_ASK)
    composer.press("Enter")
    start = page.get_by_test_id("prepare-start")
    expect(start).to_be_visible(timeout=20_000)
    assert not submits(app)
    start.dblclick()
    _wait_mandate(app, lambda row: row["phase"] == "waiting")
    assert [req["action"] for req in requests] == ["start"]
    original = submits(app)
    assert [row[2] for row in original] == [OPENING]

    panel = page.locator("#delegated-chat-panel")
    guide = panel.locator('[data-delegated-composer="guide"] textarea')
    direct = panel.locator('[data-delegated-composer="direct"]')
    outgoing = direct.locator("textarea")
    send = direct.locator('button[type="submit"]')
    interject = direct.locator("[data-delegated-interject]")
    take = panel.locator('[data-delegated-takeover="take"]')
    resume = panel.locator('[data-delegated-takeover="resume"]')
    private = "仅供 Ginno 参考，不要透露预算上限"
    public = "周五下午四点可以吗？"

    def show():
        page.locator("[data-session-topbar]").get_by_role("button", name="代聊委托").click()
        panel.get_by_role("button", name="王宁").first.click()

    def reopen(field, expected):
        field.press("Escape")
        expect(panel).to_have_count(0)
        show()
        expect(field).to_have_value(expected)

    show()
    guide.fill(private)
    take.click()
    expect(direct).to_have_attribute("data-delegated-can-send", "true", timeout=12_000)
    assert outgoing.input_value() == ""
    expect(send).to_be_disabled()
    expect(interject).to_be_disabled()
    outgoing.fill(public)
    resume.click()
    expect(guide).to_have_value(private)
    reopen(guide, private)
    take.click()
    expect(outgoing).to_have_value(public)
    reopen(outgoing, public)
    assert submits(app) == original

    other = harness._api(app.port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(app.workspace), "title": "Second",
    })["id"]
    for field, expected, switch, other_field, other_text in [
        (outgoing, public, resume, guide, private), (guide, private, take, outgoing, public),
    ]:
        open_session(page, app.port, other)
        wait_for_session_socket(page, other, require_turn_state=True)
        expect(panel).to_have_count(0)
        open_session(page, app.port, app.sid)
        wait_for_session_socket(page, app.sid, require_turn_state=True)
        show()
        expect(field).to_have_value(expected)
        page.reload()
        wait_for_session_socket(page, app.sid, require_turn_state=True)
        show()
        expect(field).to_have_value(expected)
        switch.click()
        expect(other_field).to_have_value(other_text)

    # Change the phase through another surface while this page still has an unsent note.
    resume.click()
    expect(guide).to_have_value(private)
    with page.expect_popup() as popped:
        panel.get_by_role("button", name="独立窗口").click()
    window = popped.value
    expect(panel).to_have_count(0)
    show()
    expect(guide).to_have_value(private)
    window.locator('[data-delegated-takeover="take"]').click()
    expect(outgoing).to_have_value(public, timeout=12_000)
    window.locator('[data-delegated-takeover="resume"]').click()
    expect(guide).to_have_value(private, timeout=12_000)
    window.close()
    assert submits(app) == original

    take.click()
    expect(outgoing).to_have_value(public)
    with page.expect_response(lambda r: r.url.endswith("/actions") and r.request.post_data_json["action"] == "owner_send") as sent:
        send.click()
    assert sent.value.ok
    expect(outgoing).to_have_value("")
    reopen(outgoing, "")
    expect(interject).to_be_disabled()
    resume.click()
    expect(guide).to_have_value(private)
    submitted = [req for req in requests if req["action"] in ("owner_send", "owner_interject", "guide")]
    assert [(req["action"], req["text"]) for req in submitted] == [("owner_send", public)]
    assert [(row[1], row[2]) for row in submits(app)] == [(BINDING, OPENING), (BINDING, public)]

    take.click()
    outgoing.fill("我来确认时间")
    resume.click()
    expect(guide).to_have_value(private)
    note = panel.locator('[data-delegated-composer="guide"] button[type="submit"]')
    posted, _ = action(app, note, "guide")
    assert posted["text"] == private
    expect(guide).to_have_value("")
    reopen(guide, "")
    guide.fill("这是另一条仅限私下的提示")
    take.click()
    expect(outgoing).to_have_value("我来确认时间")
    posted, _ = action(app, interject, "owner_interject")
    assert posted["text"] == "我来确认时间"
    expect(guide).to_have_value("这是另一条仅限私下的提示")
    take.click()
    expect(outgoing).to_have_value("")
    assert [row[2] for row in submits(app)] == [OPENING, public, "我来确认时间"]


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ["mock2"])], indirect=True)
def test_composer_drafts_are_separate_for_two_mandates_with_the_same_peer_label(delegated_app):  # noqa: F811
    app = delegated_app
    start_session(app)
    # Same session, display name and channel-local binding ref. Only the account and mandate differ.
    for instance in ("mock", "mock2"):
        item = harness._api(app.port, "POST", BASE, {
            "project_slug": "default", "session_id": app.sid, "request_id": f"create-{instance}",
            "instance_id": instance, "binding_ref": "demo:chat-01", "goal": f"Review via {instance}",
            "scope": "Only scheduling", "mode": "review",
        })
        wait_state(app, lambda row: row["phase"] == "ready", item["id"])
    open_delegations(app.page)
    panel = app.page.locator("#delegated-chat-panel")
    guide = panel.locator('[data-delegated-composer="guide"] textarea')
    direct = panel.locator('[data-delegated-composer="direct"] textarea')
    back = panel.get_by_role("button", name="Delegation list", exact=True)
    for instance in ("mock", "mock2"):
        panel.get_by_text(f"Review via {instance}", exact=True).click()
        expect(guide).to_have_value("")
        guide.fill(f"private {instance}")
        action(app, panel.locator('[data-delegated-takeover="take"]'), "take_over")
        expect(direct).to_have_value("")
        direct.fill(f"outgoing {instance}")
        back.click()
    for instance in ("mock", "mock2"):
        panel.get_by_text(f"Review via {instance}", exact=True).click()
        expect(direct).to_have_value(f"outgoing {instance}")
        action(app, panel.locator('[data-delegated-takeover="resume"]'), "resume")
        expect(guide).to_have_value(f"private {instance}")
        back.click()
    assert not submits(app)
