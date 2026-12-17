"""Real Chromium, isolated sidecar, scripted loopback model and three SQLite recipients."""

import json
import re
from uuid import uuid4

import httpx
import pytest
import test_packaged_ui_delegated_chat as chat
from _delegated_recipient_shim import PEERS
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401

pytestmark = pytest.mark.e2e
REFS = list(PEERS)
MARKERS = ["QA-A-only", "QA-B-only", "QA-C-only"]


@pytest.mark.parametrize("delegated_app", [(False, "recipient_boundary"), (True, "recipient_boundary")], indirect=True)
@pytest.mark.parametrize("mode", ["review", "auto"])
def test_each_confirmation_and_model_request_has_one_recipient(delegated_app, mode):  # noqa: F811
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    if page.viewport_size["width"] == 1440:
        page.set_viewport_size({"width": 1440, "height": 900})
    assert (page.viewport_size["width"], page.viewport_size["height"]) in {(390, 844), (1440, 900)}
    chat.start_session(app)
    calls = []

    def reply(body):
        calls.append(body)
        data = json.loads(body["messages"][-1]["content"])
        text = "回应 " + data["incoming"][0]["text"] if data["incoming"] else chat.OPENING
        return {"content": json.dumps({"action": "reply", "text": text})}

    app.model.reply = reply
    host = {"session_id": app.sid, "project_slug": "default"}
    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", trust_env=False) as client:
        create = {**host, "instance_id": "mock", "binding_ref": REFS[0], "mode": mode, "goal": "约周五评审",
                  "scope": "只确认时间", "request_id": str(uuid4()), "contacts": [{"binding_ref": ref} for ref in REFS[1:]]}
        mid = client.post(chat.BASE, json=create).raise_for_status().json()["id"]
        assert client.post(chat.BASE, json={**create, "contacts": create["contacts"][:1]}).status_code == 409
        url = f"{chat.BASE}/{mid}/actions"
        ready = chat.wait_state(app, lambda row: row["phase"] == "ready", mid)
        assert [peer["peer_label"] for peer in ready["contacts"]] == list(PEERS.values())
        base = {**host, "action": "start", "expected_revision": ready["revision"],
                "draft_id": ready["draft"]["id"], "text": chat.OPENING}
        for change, status in [({}, 409), ({"recipient_ref": REFS[1]}, 409),
                               ({"recipient_ref": REFS[0], "contacts": create["contacts"]}, 422)]:
            assert client.post(url, json={**base, **change, "request_id": str(uuid4())}).status_code == status
        page.reload()
        chat.wait_for_session_socket(page, app.sid, require_turn_state=True)
        page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
        panel = page.locator("#delegated-chat-panel")
        panel.get_by_role("button", name=re.compile("王宁")).first.click()
        card = panel.locator("[data-delegated-draft]")
        approvals = []

        def confirm(pos, text, opening=False):
            expect(card).to_be_visible()
            expect(card).to_contain_text(f"收件人 {PEERS[REFS[pos]]}（共 1 人） · 发送账号 本地演示账号")
            expect(card.get_by_text(text, exact=True)).to_be_visible()
            for ref, name in PEERS.items():
                if ref != REFS[pos]:
                    expect(card).not_to_contain_text(name)
            assert len(chat.submits(app)) == len(approvals)
            button = panel.get_by_role("button", name="用这条正文启动" if opening else "批准这版正文", exact=True)
            post, _ = chat.action(app, button, "start" if opening else "approve")
            assert post["draft_id"] and type(post["expected_revision"]) is int
            assert post["recipient_ref"] == REFS[pos] and post["text"] == text and post["request_id"]
            approvals.append(post)
            assert client.post(url, json=post).status_code == 200
            assert client.post(url, json={**post, "recipient_ref": REFS[(pos + 1) % 3]}).status_code == 409

        confirm(0, chat.OPENING, True)
        chat.wait_state(app, lambda row: row["phase"] == "waiting", mid)
        assert [(ref, text) for _, ref, text in chat.submits(app)] == [(REFS[0], chat.OPENING)]
        order = [1, 2, 0]
        # Reproduce the original single private reply before injecting a crossed pair.
        chat._db(app, "INSERT INTO frames(ref,body) VALUES(?,?)", (REFS[1], MARKERS[1]))
        for pos in order:
            if pos == 2:
                chat.wait_state(app, lambda row: row["phase"] == "waiting", mid)
                assert [(ref, body) for _, ref, body in chat.submits(app)] == [
                    (REFS[0], chat.OPENING), (REFS[1], "回应 " + MARKERS[1])]
                chat._db(app, "INSERT INTO frames(ref,body) VALUES(?,?),(?,?)",
                         (REFS[2], MARKERS[2], REFS[0], MARKERS[0]))
            bubble = panel.locator('[data-delegated-bubble="peer"]').filter(has_text=MARKERS[pos])
            expect(bubble).to_be_visible()
            expect(bubble).to_contain_text(PEERS[REFS[pos]])
            if mode == "review":
                confirm(pos, "回应 " + MARKERS[pos])
        final = chat.wait_state(app, lambda row: row["phase"] == "waiting" and
                                sum(event["kind"] == "outgoing" for event in row["events"]) == 4, mid)
        for kind, positions in [("incoming", order), ("outgoing", [0, *order])]:
            assert [event["contact"] for event in final["events"] if event["kind"] == kind] == positions
        assert len({post["request_id"] for post in approvals}) == len(approvals) == (4 if mode == "review" else 1)
        assert sum(event["kind"] == "approval" for event in final["events"]) == len(approvals)
        sent = chat.submits(app)
        assert len({key for key, _, _ in sent}) == len(sent) == 4
        for pos, ref in enumerate(REFS):
            expected = ([chat.OPENING] if pos == 0 else []) + ["回应 " + MARKERS[pos]]
            assert [text for _, target, text in sent if target == ref] == expected
        assert len(calls) == 4
        for body, pos in zip(calls, [None, *order], strict=True):
            request = json.dumps(body)
            assert [i for i, marker in enumerate(MARKERS) if marker in request] == ([] if pos is None else [pos])
