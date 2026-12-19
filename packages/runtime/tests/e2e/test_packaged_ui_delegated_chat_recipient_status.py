"""Packaged three-person receipt recovery, with two identical display names."""

import json
import re
from uuid import uuid4

import httpx
import pytest
from test_packaged_ui_a13_shell_nav import footer_entry
import test_packaged_ui_delegated_chat as chat
from _delegated_recipient_shim import PEERS
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401

pytestmark = pytest.mark.e2e
REFS = list(PEERS)
BODY = "只给第二位的回复\n周五  15:30 确认吗？"


@pytest.mark.parametrize("delegated_app", [(False, "recipient_status"), (True, "recipient_status")], indirect=True)
@pytest.mark.parametrize("outcome", ["sent", "not_sent"])
def test_verify_exact_recipient(delegated_app, outcome):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    mobile = page.viewport_size["width"] == 390
    if not mobile:
        page.set_viewport_size({"width": 1440, "height": 900})
    chat.start_session(app)

    def reply(body):
        data = json.loads(body["messages"][-1]["content"])
        return {"content": json.dumps({"action": "reply", "text": BODY if data["incoming"] else chat.OPENING})}

    app.model.reply = reply
    host = {"session_id": app.sid, "project_slug": "default"}
    root = f"http://127.0.0.1:{app.port}"
    with httpx.Client(base_url=root, trust_env=False) as client:
        create = {**host, "instance_id": "mock", "binding_ref": REFS[0], "mode": "review", "goal": "约周五评审",
                  "scope": "确认时间", "request_id": str(uuid4()), "contacts": [{"binding_ref": ref} for ref in REFS[1:]]}
        mid = client.post(chat.BASE, json=create).raise_for_status().json()["id"]
        url = f"{chat.BASE}/{mid}/actions"
        chat.wait_state(app, lambda row: row["phase"] == "ready", mid)
        page.reload()
        chat.wait_for_session_socket(page, app.sid, require_turn_state=True)
        page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
        panel = page.locator("#delegated-chat-panel")
        panel.get_by_role("button", name=re.compile("王宁")).first.click()
        card = panel.locator("[data-delegated-draft]")
        chat.action(app, card.get_by_role("button", name="用这条正文启动", exact=True), "start")
        chat.wait_state(app, lambda row: row["phase"] == "waiting", mid)
        chat._db(app, "INSERT INTO frames(ref,body) VALUES(?,?)", (REFS[1], "第二位来信"))
        expect(card).to_contain_text(REFS[1])
        chat.action(app, card.get_by_role("button", name="批准这版正文", exact=True), "approve")
        state = chat.wait_state(app, lambda row: row["phase"] == "unknown", mid)
        pending = state["contacts"][1]["pending_delivery"]
        assert pending["text"] == BODY and state["pending_delivery"] is None and not state["can_owner_send"]
        attempts = chat.submits(app)
        assert [(ref, text) for _, ref, text in attempts] == [(REFS[0], chat.OPENING), (REFS[1], BODY)]
        verify = panel.get_by_role("button", name="我已核实未发送")
        expect(verify).to_be_visible()
        expect(panel.get_by_role("button", name="我已核实发送", exact=True)).to_have_count(1)
        for ref, status in zip(REFS, ("已发送", "待核实", "尚未投递"), strict=True):
            row = panel.locator(f'[data-recipient-status="{ref}"]')
            expect(row).to_contain_text(status)
            expect(row).to_contain_text("赵青" if ref == REFS[2] else f"王宁 · {ref}")
        key = pending["send_key"]
        assert key == attempts[1][0]
        command = {**host, "action": "verify_delivery", "verification": outcome, "send_key": key,
                   "expected_revision": state["revision"], "recipient_ref": REFS[1]}
        if outcome == "not_sent":
            ended = client.post(url, json={**host, "action": "end", "expected_revision": state["revision"],
                                           "request_id": str(uuid4())}).raise_for_status().json()
            assert ended["phase"] == "finished"
            assert client.post(url, json={**command, "request_id": str(uuid4())}).status_code == 409
            command["expected_revision"] = ended["revision"]
        for change in ({"send_key": attempts[0][0]}, {"recipient_ref": REFS[0]}, {"recipient_ref": None}):
            assert client.post(url, json={**command, **change, "request_id": str(uuid4())}).status_code == 409
        page.goto(root, wait_until="load")
        if mobile:
            page.get_by_role("button", name=re.compile("^(会话|Sessions)$")).first.click()
        footer_entry(page, "/delegated-inbox").click()
        page.wait_for_url("**/delegated-inbox")
        row = page.locator(f'[data-delegated-inbox-row="{mid}"]')
        expect(row).to_have_attribute("data-delegated-bucket", "action")
        expect(row.locator("[data-delegated-inbox-peer]")).to_have_text(f"王宁 · {REFS[1]}")
        expect(row.locator(f'[data-recipient-status="{REFS[1]}"]')).to_contain_text("待核实")
        with page.expect_popup() as popup:
            row.locator('[data-delegated-inbox-action="observe"]').click()
        window = popup.value
        window.set_viewport_size(page.viewport_size)
        check = window.locator(f'[data-verify-recipient="{REFS[1]}"]')
        expect(check).to_contain_text(f"王宁 · {REFS[1]}")
        expect(check).to_contain_text("本地演示账号")
        assert check.locator("[data-delivery-body]").text_content() == BODY
        assert check.evaluate("el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth")
        # Hold an opposite verification from a real second window until the first one settles.
        with window.expect_popup() as other:
            window.evaluate("() => { window.open(location.href, '_blank'); }")
        stale = other.value
        held = []
        stale.route(f"**{url}", lambda route: held.append(route))
        opposite = "我已核实未发送" if outcome == "sent" else "我已核实发送"
        with stale.expect_request(lambda req: req.url.endswith(url)):
            stale.get_by_role("button", name=opposite, exact=True).click()
        expect(stale.get_by_role("button", name=opposite, exact=True)).to_be_disabled()
        assert len(held) == 1
        posts = []
        window.on("request", lambda req: posts.append(req.post_data_json) if req.url.endswith(url) else None)
        label = "我已核实发送" if outcome == "sent" else "我已核实未发送"
        with window.expect_response(lambda r: r.url.endswith(url)) as result:
            check.get_by_role("button", name=label, exact=True).press("Enter")
        assert result.value.ok, result.value.text()
        expect(check).to_have_count(0)
        expect(window.locator(f'[data-recipient-status="{REFS[1]}"]')).to_contain_text(label[1:])
        assert len(posts) == 1 and posts[0] == {**command, "request_id": posts[0]["request_id"]}
        assert held[0].request.post_data_json["request_id"] != posts[0]["request_id"]
        with stale.expect_response(lambda r: r.url.endswith(url)) as rejected:
            held[0].continue_()
        assert rejected.value.status == 409
        expect(stale.locator("[data-verify-recipient]")).to_have_count(0)
        resolved = client.get(f"{chat.BASE}/{mid}", params=host).raise_for_status().json()
        assert [(e["contact"], e["status"]) for e in resolved["events"] if e["kind"] == "delivery_verified"] == [(1, outcome)]
        assert chat.submits(app) == attempts
