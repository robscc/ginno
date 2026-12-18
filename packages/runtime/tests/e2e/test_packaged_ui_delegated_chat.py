"""Chromium → exported Web → sidecar → delegated LangGraph and real shim pipes."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e
BASE = "/api/delegated-chat"
BINDING = "demo:chat-01"
HISTORY = "Existing private chat answer"
OPENING = "Hello, can we confirm Friday's review?"
INCOMING = ("客户端几点？", "更正，是服务端。", "还想确认会议室。")
EARLY = "服务端评审 16:00。"
FINAL = "服务端评审周五 16:00 开始，在竹厅。"
FILE_TEXT = "review=16:00; room=竹厅"


class ControlledModel:
    def __init__(self):
        self.inputs = []
        self.owner_inputs = []
        self.at_first_reply = threading.Event()
        self.allow_first_reply = threading.Event()

    def reply(self, body):
        try:
            data = json.loads(body["messages"][-1]["content"])
        except (TypeError, ValueError):
            self.owner_inputs.append(body["messages"])
            user = body["messages"][-1]["content"]
            if isinstance(user, str) and "[delegated-source]" in user:
                link = re.search(r"\[delegated-source\]\(([^)]+)\)", user)
                return {"content": f"建议改约 15:00。 [查看原话]({link[1]})"}
            return {"content": HISTORY}
        if isinstance(data, dict) and "new_observations" in data:
            rows = data["new_observations"]
            peer = next((row for row in rows if row["kind"] == "incoming"), None)
            if peer and peer["text"] == "Could we do 5 pm instead?":
                return {"content": json.dumps({"reason": "Peer proposed a new time", "facts": [{"key": "time", "status": "proposed",
                    "text": "5 pm proposed by the recipient", "refs": [peer["ref"]]}], "actions": [{"kind": "calendar",
                    "start": "2026-12-11T17:00:00+08:00", "end": "2026-12-11T17:30:00+08:00"}]})}
            if any((row.get("observed") or {}).get("availability") == "free" for row in rows):
                return {"content": json.dumps({"reason": "Calendar is free", "question": "Should we agree to 5 pm?"})}
            if data["mandate"]["terminal"]:
                return {"content": json.dumps({"reason": "Time and link were confirmed", "outcome": "achieved"})}
            return {"content": json.dumps({"reason": "Await the next reply"})}
        if not isinstance(data, dict) or "incoming" not in data:
            return {"content": HISTORY}
        self.inputs.append(data)
        incoming = data["incoming"]
        if any(record["text"] == "One more thing: bring an ID" for record in incoming):
            return {"content": json.dumps({"action": "finish", "summary": "Review confirmed. Bring an ID."})}
        if any(record["text"] == "Friday confirmed" for record in incoming):
            return {"content": json.dumps({"action": "finish", "text": "Got it, thanks for confirming!", "summary": "Friday confirmed."})}
        if any(record["text"] == "5 pm confirmed, here is the link" for record in incoming):
            return {"content": json.dumps({"action": "finish", "summary": "5 pm confirmed and meeting link received"})}
        if any(record["text"] == "Could we do 5 pm instead?" for record in incoming):
            if "Accept 5 pm" in data.get("private_guidance", []):
                return {"content": json.dumps({"action": "reply", "text": "5 pm works. Please send the link."})}
            return {"content": json.dumps({"action": "wait"})}
        if data.get("owner_requested_followup"):
            return {"content": json.dumps({"action": "reply", "text": "方便改到 15:00 吗？"})}
        if data["opening"]:
            if data.get("message_count") == 3:
                return {"content": json.dumps({"action": "reply", "parts": ["Quick check", "Friday at 4 pm", "Does that work?"]})}
            text = OPENING
        elif not data["local_reads"]:
            if len(incoming) == 1:
                self.at_first_reply.set()
                if not self.allow_first_reply.wait(25):
                    raise TimeoutError("test did not release the first reply")
            return {"content": None, "tool_calls": [{"id": "read-agenda", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": data["selected_files"][0]}),
            }}]}
        else:
            text = FINAL if len(incoming) == 3 else EARLY
        return {"content": json.dumps({"action": "reply", "text": text,
                                       "evidence": [entry["event_id"] for entry in incoming]
                                       + [entry["id"] for entry in data["local_reads"]]})}


def model_handler(model):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            message = model.reply(body)
            metadata = {"id": "local-model", "model": body["model"], "created": 1}
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta, finish in (({"role": "assistant", **message}, None), ({}, "stop")):
                    frame = {**metadata, "object": "chat.completion.chunk",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                frame = {**metadata, "object": "chat.completion",
                         "choices": [{"index": 0, "message": {"role": "assistant", **message},
                                      "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(frame).encode())

    return Handler


@pytest.fixture
def delegated_app(tmp_path, monkeypatch, request):
    harness._require_runtime()
    from playwright.sync_api import sync_playwright

    mobile, outcome = getattr(request, "param", (False, "accepted"))[:2]
    # Optional third element: ids of extra shim instances (same shim, own sqlite db) so a test
    # can hold two mandates on the "same" binding at once — the binding key is (instance, ref).
    extra_instances = (getattr(request, "param", (False, "accepted", [])) + ((),))[2]
    model = ControlledModel()
    model_server = ThreadingHTTPServer(("127.0.0.1", 0), model_handler(model))
    model_thread = threading.Thread(target=model_server.serve_forever, daemon=True)
    model_thread.start()
    settings = harness._settings()
    settings["providers"]["custom"].update(base_url=f"http://127.0.0.1:{model_server.server_port}/v1", timeout_s=30)
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    ginno_home = tmp_path / "ginno"
    desktop_home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    for directory in (ginno_home, desktop_home, workspace):
        directory.mkdir()
    shim_db = tmp_path / "shim.sqlite3"
    boundary = outcome in ("recipient_boundary", "recipient_status")
    if boundary:
        settings["language"] = "zh-CN"
    script = "_delegated_recipient_shim.py" if boundary else "_delegated_chat_shim.py"
    shim_script = str(Path(__file__).with_name(script))
    (ginno_home / "delegated-chat-shims.json").write_text(json.dumps({"instances": [{
        "instance_id": "mock", "command": sys.executable, "args": [shim_script, str(shim_db), outcome],
    }] + [{
        "instance_id": instance, "command": sys.executable,
        "args": [shim_script, str(tmp_path / f"shim-{instance}.sqlite3"), outcome],
    } for instance in extra_instances]}), encoding="utf-8")
    try:
        sidecar = harness._spawn_isolated(ginno_home, fake_llm=False, extra_env={
            "HOME": str(desktop_home), "NO_PROXY": "127.0.0.1,localhost",
            "GINNO_DELEGATED_FINISH_GRACE_SECONDS": "5",
        })
        port = sidecar.port
        try:
            sidecar.wait_health()
            sid = harness._api(port, "POST", "/api/sessions", {
                "project_slug": "default", "workspace": str(workspace), "title": "Existing review conversation",
            })["id"]
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                uploaded = client.post("/api/files", data={"session_id": sid},
                                       files={"file": ("agenda.txt", FILE_TEXT.encode(), "text/plain")})
                uploaded.raise_for_status()
                agenda = uploaded.json()["file"]["path"]
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 390, "height": 844} if mobile
                                        else {"width": 1440, "height": 960}, has_touch=mobile, is_mobile=mobile)
                language = "zh-CN" if boundary else "en"
                page.add_init_script(f"localStorage.setItem('ginno.language', '{language}')")
                capture_socket(page)
                yield SimpleNamespace(page=page, port=port, sid=sid, model=model, agenda=agenda,
                                      workspace=workspace, db=shim_db)
                browser.close()
        finally:
            model.allow_first_reply.set()
            harness._stop(sidecar)
    finally:
        model_server.shutdown()
        model_server.server_close()
        model_thread.join()


def wait_state(app, test, mandate_id):
    deadline = time.monotonic() + 12
    last = None
    query = urlencode({"project_slug": "default", "session_id": app.sid})
    path = f"{BASE}/{mandate_id}?{query}"
    while time.monotonic() < deadline:
        last = harness._api(app.port, "GET", path)
        if test(last):
            return last
        time.sleep(0.03)
    pytest.fail(f"Delegation did not reach the requested state: {last}")


def _db(app, sql, params=()):
    with sqlite3.connect(app.db, timeout=3) as db:
        return db.execute(sql, params).fetchall()


def submits(app):
    return _db(app, "SELECT send_key,binding_ref,text FROM submits ORDER BY seq")


def incoming(app, index):
    _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
        (f"peer:{index}", json.dumps({"author": "peer", "text": INCOMING[index]})))


def typing(app, active):
    _db(app, "INSERT INTO controls(active) VALUES (?)", (active,))


def start_session(app, with_history=False):
    from playwright.sync_api import expect

    open_session(app.page, app.port, app.sid)
    wait_for_session_socket(app.page, app.sid, require_turn_state=True)
    if with_history:
        composer = app.page.locator("textarea").first
        composer.fill("Private history: do not delegate this text")
        composer.press("Enter")
        expect(app.page.get_by_text(HISTORY, exact=True)).to_be_visible(timeout=12_000)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            history = harness._api(app.port, "GET", f"/api/sessions/{app.sid}/history")
            if HISTORY in json.dumps(history["messages"]):
                break
            time.sleep(0.03)
        else:
            pytest.fail("ordinary chat response was not checkpointed before reload")
        open_session(app.page, app.port, app.sid)
        wait_for_session_socket(app.page, app.sid, require_turn_state=True)
        expect(app.page.get_by_text(HISTORY, exact=True)).to_be_visible(timeout=12_000)


def open_delegations(page):
    from playwright.sync_api import expect

    page.locator("[data-session-topbar]").get_by_role("button", name=re.compile(r"^Delegated chats(?: ·|$)")).click()
    panel = page.get_by_role("complementary", name="Delegated chats", exact=True)
    expect(panel).to_be_visible()
    return panel


def open_creation(page):
    open_delegations(page).get_by_role("button", name="Delegate a chat", exact=True).click()
    return page.get_by_role("complementary", name="Delegate a chat", exact=True)


def more_settings(panel):
    """文件授权 / 回报策略 / 口吻细节收在「More settings」折叠区（feat/delegated-create-ux）。"""
    details = panel.locator("details", has_text="More settings").first
    if details.get_attribute("open") is None:
        details.locator("summary").click()
    return details


def prepare(app, mode, *, with_file=False):
    from playwright.sync_api import expect

    page = app.page
    panel = open_creation(page)
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm review time and room")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    panel.get_by_label("Sending mode").select_option(mode)
    if with_file:
        more_settings(panel)
        panel.get_by_label("File path").fill(str(app.agenda))
        panel.get_by_role("button", name="Add path").click()
    with page.expect_response(lambda response: response.url.endswith(BASE) and response.request.method == "POST") as result:
        panel.get_by_role("button", name="Draft first message").click()
    assert result.value.ok, result.value.text()
    mandate = result.value.json()
    assert (mandate["session_id"], mandate["project_slug"], mandate["binding_ref"], mandate["mode"]) == (
        app.sid, "default", BINDING, mode,
    )
    panel = page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_text(OPENING, exact=True)).to_be_visible(timeout=12_000)
    sending_mode = panel.get_by_label("Sending mode")
    expect(sending_mode).to_be_enabled()
    expect(sending_mode).to_have_value(mode)
    expect(sending_mode.locator('option[value="auto"]')).to_have_count(1)
    return panel, mandate["id"]


def action(app, button, name, *, touch=False):
    with app.page.expect_response(lambda response: response.url.endswith("/actions")
                                  and response.request.post_data_json["action"] == name) as result:
        if touch:
            button.tap()
        else:
            button.click()
    assert result.value.ok, result.value.text()
    return result.value.request.post_data_json, result.value.json()


def test_session_rebind_with_chatty_voice_previews_and_sends_each_edited_message(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    old_owner = {"project_slug": "default", "session_id": app.sid}
    old = harness._api(app.port, "POST", BASE, {
        **old_owner, "request_id": "old", "instance_id": "mock", "binding_ref": BINDING,
        "goal": "Previous scheduling", "scope": "Only scheduling",
    })
    wait_state(app, lambda state: state["phase"] == "ready", old["id"])
    app.sid = harness._api(app.port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(app.workspace), "title": "New review conversation",
    })["id"]
    start_session(app, with_history=False)
    panel = open_creation(app.page)
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm Friday’s review")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    preset = panel.get_by_test_id("voice")
    assert preset.locator("option").all_text_contents()[1:] == [
        "Chatty snippets", "Short and direct", "Warm and polite", "Clear and formal",
    ]
    preset.select_option(label="Chatty snippets")
    panel.get_by_role("button", name="Draft first message").click()
    collision = panel.get_by_role("region", name="This direct chat is already delegated")
    expect(collision).to_be_visible()
    old_path = f"{BASE}/{old['id']}?{urlencode(old_owner)}"
    assert harness._api(app.port, "GET", old_path)["phase"] == "ready"
    collision.get_by_role("button", name="Cancel", exact=True).click()
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("Confirm Friday’s review")
    panel.get_by_role("button", name="Draft first message").click()
    with app.page.expect_response(lambda response: response.url.endswith(BASE) and response.request.method == "POST"
                                  and response.request.post_data_json.get("replace_token")) as accepted:
        collision.get_by_role("button", name="End previous delegation and draft").click()
    assert accepted.value.ok, accepted.value.text()
    new_id = accepted.value.json()["id"]
    assert harness._api(app.port, "GET", old_path)["phase"] == "finished"
    panel = app.page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_role("list", name="Message sequence preview").get_by_role("listitem")).to_have_count(3)
    assert submits(app) == []
    panel.get_by_role("button", name="Edit draft").click()
    panel.get_by_role("textbox", name="Message 3", exact=True).fill("Are you free then?")
    action(app, panel.get_by_role("button", name="Save draft"), "edit")
    posted, _ = action(app, panel.get_by_role("button", name="Send 3 messages and start"), "start")
    expected = ["Quick check", "Friday at 4 pm", "Are you free then?"]
    assert posted["parts"] == expected
    final = wait_state(app, lambda state: state["phase"] == "waiting", new_id)
    assert [row[2] for row in submits(app)] == expected
    assert [event["text"] for event in final["events"] if event["kind"] == "outgoing"] == expected


@pytest.mark.parametrize("mode", ["review", "auto"])
def test_real_browser_batches_and_replays_delegated_chat(delegated_app, mode):
    from playwright.sync_api import expect

    app = delegated_app
    start_session(app, with_history=True)
    panel, mid = prepare(app, mode, with_file=True)
    ready = wait_state(app, lambda s: s["phase"] == "ready", mid)
    assert submits(app) == []
    sent, _ = action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    assert sent["text"] == OPENING and sent["draft_id"] == ready["draft"]["id"]
    wait_state(app, lambda s: s["phase"] == "waiting", mid)
    assert [row[2] for row in submits(app)] == [OPENING]

    typing(app, True)
    incoming(app, 0)
    assert app.model.at_first_reply.wait(12)
    typing(app, True)
    incoming(app, 1)
    wait_state(app, lambda s: any(e.get("external_id") == "peer:1" for e in s["events"]), mid)
    app.model.allow_first_reply.set()
    early = wait_state(app, lambda s: s["draft"] is not None and s["draft"]["text"] == EARLY, mid)
    assert early["wait_reason"] == "typing"
    assert [e["ref_ids"] for e in early["events"] if e["kind"] == "steering"] == [["peer:1"]]
    expect(panel.get_by_text(EARLY, exact=True)).to_be_visible()
    expect(panel.get_by_role("status").filter(has_text="Contact is typing")).to_be_visible()
    if mode == "review":
        first_approval, approved = action(app, panel.get_by_role("button", name="Approve this exact draft"), "approve")
        assert approved["draft"]["approved"] is True
    assert [row[2] for row in submits(app)] == [OPENING]

    incoming(app, 2)
    final = wait_state(app, lambda s: s["draft"] is not None and s["draft"]["text"] == FINAL, mid)
    revoked = [e for e in final["events"] if e["kind"] == "draft_revoked"]
    assert [e["draft_id"] for e in revoked] == [early["draft"]["id"]]
    assert len([e for e in final["events"] if e["kind"] == "append"]) == 1
    assert final["draft"]["id"] != early["draft"]["id"] and not final["draft"]["approved"]
    expect(panel.get_by_text(FINAL, exact=True)).to_be_visible()
    expect(panel.get_by_text(EARLY, exact=True)).to_have_count(0)
    expect(panel.get_by_role("status").filter(has_text="Previous draft invalidated")).to_be_visible()
    [*_, latest] = app.model.inputs
    assert [entry["text"] for entry in latest["incoming"]] == list(INCOMING)
    assert latest["local_reads"][-1]["text"] == FILE_TEXT
    assert "Private history:" not in json.dumps(app.model.inputs) and HISTORY not in json.dumps(app.model.inputs)
    if mode == "review":
        stale = app.page.request.post(f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions",
                                      data={**first_approval, "request_id": "stale-click"})
        assert stale.status == 409
        approved, _ = action(app, panel.get_by_role("button", name="Approve this exact draft"), "approve")
        assert approved["text"] == FINAL and approved["draft_id"] == final["draft"]["id"]
    assert [row[2] for row in submits(app)] == [OPENING]
    typing(app, False)
    delivered = wait_state(app, lambda s: s["phase"] == "waiting" and
                           _db(app, "SELECT MAX(cursor) FROM acks") == [(7,)], mid)
    assert [(binding, text) for _, binding, text in submits(app)] == [(BINDING, OPENING), (BINDING, FINAL)]
    assert len({key for key, _, _ in submits(app)}) == 2
    assert _db(app, "SELECT send_key,binding_ref,text FROM mock_remote ORDER BY remote_id") == submits(app)
    assert [(e["text"], e["status"]) for e in delivered["events"] if e["kind"] == "outgoing"] == [
        (OPENING, "accepted"), (FINAL, "accepted"),
    ]
    assert _db(app, "SELECT MAX(cursor) FROM acks") == [(7,)]
    action(app, panel.get_by_role("button", name="Take over"), "take_over")
    start_session(app)
    open_delegations(app.page).get_by_role("button", name=re.compile("王宁")).click()
    panel = app.page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_text("You took over", exact=True)).to_be_visible()
    external = panel.get_by_role("region", name="External conversation")
    replies = external.locator('[data-delegated-bubble="assistant"]')
    expect(replies).to_have_count(2)
    expect(replies.nth(0).get_by_text(OPENING, exact=True)).to_be_visible()
    expect(replies.nth(0).get_by_text("read_file", exact=True)).to_have_count(0)
    second = replies.nth(1)
    expect(second.get_by_text(FINAL, exact=True)).to_be_visible()
    # Processing records are collapsed until the user opens "Details".
    details = second.get_by_role("button", name="Details", exact=True)
    expect(details).to_have_attribute("aria-expanded", "false")
    expect(second.get_by_text("read_file", exact=True)).to_have_count(0)
    details.click()
    expect(details).to_have_attribute("aria-expanded", "true")
    expect(second.get_by_text("Reply process", exact=True)).to_be_visible()
    expect(second.get_by_text("read_file", exact=True)).to_be_visible()
    second.get_by_text("Tool result", exact=True).click()
    expect(second.get_by_text(FILE_TEXT, exact=True)).to_be_visible()
    expect(second.get_by_text("Send request", exact=True)).to_be_visible()
    if mode == "review":
        expect(second.get_by_text("Message approval", exact=True)).to_be_visible()
    expect(external.locator('[data-delegated-bubble="peer"]')).to_have_count(3)
    panel.get_by_text(re.compile(r"^Local execution \(")).click()
    for label in ("Added to current turn (steering)", "Queued a follow-up turn (append)", "Previous draft invalidated"):
        expect(panel.get_by_text(label, exact=True)).to_be_visible()
    assert len(submits(app)) == 2


@pytest.mark.parametrize("delegated_app", [(True, "unknown")], indirect=True)
def test_mobile_can_verify_unknown_after_end_without_resending(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    app.page.goto(f"http://127.0.0.1:{app.port}/")
    nav = app.page.get_by_role("navigation", name="Workspace panels")
    nav.get_by_role("button", name="Details").tap()
    expect(app.page.get_by_role("button", name="Collapse panel")).to_be_visible()
    nav.get_by_role("button", name="Sessions").tap()
    app.page.get_by_role("button", name=re.compile("Existing review conversation")).tap()
    expect(nav.get_by_role("button", name="Chat")).to_have_attribute("aria-pressed", "true")
    wait_for_session_socket(app.page, app.sid, require_turn_state=True)
    panel, mid = prepare(app, "auto")
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    open_delivery = wait_state(app, lambda s: s["phase"] == "unknown", mid)
    [submit] = submits(app)
    assert open_delivery["pending_delivery"]["send_key"] == submit[0]
    panel.get_by_text("Delegation details and settings", exact=True).click()
    panel.get_by_role("button", name="End delegation").click()
    _, ended = action(app, panel.get_by_role("button", name="Confirm end"), "end")
    assert ended["phase"] == "finished" and ended["pending_delivery"] == open_delivery["pending_delivery"]
    panel.get_by_role("button", name="Close delegated chats").click()
    expect(panel).to_have_count(0)
    start_session(app)
    open_delegations(app.page).get_by_role("region", name="Needs attention").get_by_role("button", name=re.compile("王宁")).click()
    verify = panel.get_by_role("region", name="Verify sending status")
    expect(verify.get_by_text(OPENING, exact=True)).to_be_visible()
    payload, resolved = action(app, verify.get_by_role("button", name="I verified it was sent"),
                               "verify_delivery", touch=True)
    assert payload["expected_revision"] == ended["revision"] and payload["send_key"] == submit[0]
    assert resolved["pending_delivery"] is None and resolved["phase"] == "finished"
    endpoint = f"http://127.0.0.1:{app.port}{BASE}/{mid}/actions"
    replay = app.page.request.post(endpoint, data=payload)
    assert replay.ok and replay.json() == resolved
    assert app.page.request.post(endpoint, data={**payload, "request_id": "old-verification"}).status == 409
    expect(panel.get_by_text("Sent · verified by you", exact=True)).to_be_visible()
    expect(panel.get_by_text("Sent · shim accepted", exact=True)).to_have_count(0)
    assert submits(app) == [submit]
    panel.get_by_role("button", name="Close delegated chats").click()
    _, repeated = prepare(app, "review")
    assert repeated != mid and submits(app) == [submit]


@pytest.mark.parametrize("delegated_app", [(True, "contacts")], indirect=True)
def test_delegated_chat_discovers_recent_and_searches_contacts(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    start_session(app)
    panel = open_creation(app.page)
    draft = panel.get_by_role("button", name="Draft first message")
    expect(draft).to_be_disabled()
    recent_button = panel.get_by_role("button", name="Recent chats")
    reauth = app.db.with_suffix(".reauth")
    reauth.touch()
    with app.page.expect_response(lambda response: response.url.endswith(f"{BASE}/contacts/search")) as denied:
        recent_button.click()
    assert denied.value.status == 401
    expect(panel.get_by_text("This chat account needs reauthorization.", exact=False)).to_be_visible()
    app.db.with_suffix(".cached-recent").touch()
    with app.page.expect_response(lambda response: response.url.endswith(f"{BASE}/contacts/authorize")) as authorized:
        panel.get_by_role("button", name="Reauthorize in browser").click()
    assert authorized.value.ok and authorized.value.request.post_data_json["instance_id"] == "mock"
    assert not reauth.exists()
    recent = panel.get_by_role("button", name=re.compile("陈小雨"))
    expect(recent).to_be_visible()
    expect(panel.get_by_text("Showing the last successful recent chats.", exact=False)).to_be_visible()
    failure = app.db.with_suffix(".contact-bind-error")
    for code, message in (
        ("DWS_NETWORK_UNAVAILABLE", "The chat gateway is unreachable."),
        ("DWS_TIMEOUT", "Chat verification timed out. Try selecting this chat again."),
        ("CONTACT_UNVERIFIED", "This chat could not be matched to a verified recipient."),
    ):
        failure.write_text(code)
        recent.click()
        expect(panel.get_by_role("alert")).to_contain_text(message)
        expect(recent).to_be_enabled()
        expect(draft).to_be_disabled()
    failure.unlink()
    recent.click()
    contact = panel.get_by_label("Contact and sending account")
    expect(contact.locator("option:checked")).to_have_text("陈小雨 · 演示账号 · mock")
    query = panel.get_by_label("Name or employee ID")
    query.fill("王宁")
    query.press("Enter")
    expect(panel.get_by_role("list", name="Matching contacts").get_by_role("button")).to_have_count(2)
    with app.page.expect_response(lambda r: r.url.endswith(f"{BASE}/contacts/bind")) as response:
        panel.get_by_role("button", name=re.compile("王宁.*1002")).click()
    assert response.value.ok and response.value.request.post_data_json["contact_ref"] == "1002"
    expect(contact.locator("option:checked")).to_have_text("王宁 · 演示账号 · mock")
    approval_hint = "This channel requires your approval for each reply."
    expect(panel.get_by_label("Sending mode")).to_be_disabled()
    expect(panel.get_by_text(approval_hint)).to_be_visible()
    panel.get_by_label("Goal and completion criteria").fill("Confirm review time and room")
    panel.get_by_label("What Ginno may discuss or promise").fill("Only scheduling")
    with app.page.expect_response(lambda r: r.url.endswith(BASE) and r.request.method == "POST") as created:
        draft.click()
    assert created.value.ok and created.value.json()["mode"] == "review"
    assert created.value.json()["requires_confirmation"] is True
    conversation = app.page.get_by_role("complementary", name="Chat with 王宁")
    expect(conversation.get_by_label("Sending mode")).to_be_disabled()
    expect(conversation.get_by_label("Sending mode")).to_have_value("review")
    expect(conversation.get_by_label("Sending mode").locator('option[value="auto"]')).to_have_count(0)
    expect(conversation.get_by_text(approval_hint)).to_be_visible()
    expect(conversation.get_by_text(OPENING, exact=True)).to_be_visible(timeout=12_000)
    candidate = conversation.locator('[data-delegated-bubble="candidate"]')
    expect(candidate.get_by_role("button", name="Details", exact=True)).to_be_visible()
    expect(candidate.get_by_text("Reply process", exact=True)).to_have_count(0)
    assert submits(app) == []


def test_session_delegation_quote_and_private_guidance_from_a_separate_window(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    page.set_viewport_size({"width": 1740, "height": 960})
    other = harness._api(app.port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(app.workspace), "title": "An unrelated session",
    })["id"]
    start_session(app)
    panel, mid = prepare(app, "auto", with_file=True)
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda state: state["phase"] == "waiting", mid)
    assert len(submits(app)) == 1
    header = page.locator("[data-session-topbar]")
    toolbar = header.get_by_role("button", name="Delegated chats", exact=True)
    expect(toolbar).to_have_attribute("aria-expanded", "true")
    expect(page.locator("[data-chat-scroll]").get_by_text(OPENING, exact=True)).to_have_count(0)
    composer = page.locator("[data-composer] textarea")
    composer.fill("Can we move the review to 15:00?")
    with page.expect_popup() as event:
        panel.get_by_role("button", name="Open in a separate window").click()
    child = event.value
    independent = child.get_by_role("complementary", name="Chat with 王宁")
    expect(independent.get_by_text(OPENING, exact=True)).to_be_visible()
    expect(independent.get_by_text("Owning session · Existing review conversation")).to_be_visible()
    page.get_by_role("button", name=re.compile("An unrelated session")).click()
    expect(header.get_by_role("heading", name="An unrelated session")).to_be_visible()
    composer.fill("Keep this other draft")
    expect(independent.get_by_role("heading", name="Chat with 王宁")).to_be_visible()
    # Secondary actions (quote, pin) live behind the message menu.
    independent.get_by_role("button", name="Message actions").click()
    independent.get_by_role("menuitem", name="Quote in owning session").click()
    expect(header.get_by_role("heading", name="Existing review conversation")).to_be_visible()
    quotes = page.get_by_role("list", name="Pending delegated quotes")
    expect(quotes.get_by_text(OPENING, exact=True)).to_be_visible()
    expect(composer).to_be_focused()
    expect(composer).to_have_value("Can we move the review to 15:00?")
    assert len(submits(app)) == 1
    composer.press("Enter")
    answer = page.get_by_text("建议改约 15:00。", exact=False)
    expect(answer).to_be_visible(timeout=12_000)
    payload = app.model.owner_inputs[-1]
    assert any("Delegated-chat references explicitly selected" in str(message["content"]) and OPENING in str(message["content"])
               for message in payload[:-1])
    assert OPENING not in payload[-1]["content"] and mid in payload[-1]["content"]
    expect(quotes).to_have_count(0)
    page.get_by_role("link", name="查看原话").click()
    expect(panel.locator('[data-delegated-bubble="assistant"]').first).to_be_focused()
    panel.get_by_role("button", name="Close delegated chats").click()
    reply = answer.locator("xpath=ancestor::div[contains(@class, 'group/delegated-message')][1]")
    reply.hover()
    reply.get_by_role("button", name="Use in delegation").click()
    dialog = page.get_by_role("dialog", name="Use in delegation")
    expect(dialog.get_by_label("Which delegation should use this?")).to_have_value(mid)
    dialog.get_by_role("textbox", name="Private guidance for Ginno").fill("改约周五 15:00，内部复核信息只供 Ginno。")
    applied, _ = action(app, dialog.get_by_role("button", name="Draft with this guidance"), "guide_from_session")
    assert applied["source_message_id"]
    revised = wait_state(app, lambda state: state["phase"] == "review", mid)
    assert revised["mode"] == "auto" and revised["draft"]["text"] == "方便改到 15:00 吗？"
    expect(independent.get_by_text("方便改到 15:00 吗？", exact=True)).to_be_visible()
    assert len(submits(app)) == 1
    action(app, panel.get_by_role("button", name="Approve this exact draft"), "approve")
    wait_state(app, lambda state: state["phase"] == "waiting", mid)
    assert [row[2] for row in submits(app)] == [OPENING, "方便改到 15:00 吗？"]
    panel.get_by_role("button", name="Close delegated chats").click()
    page.evaluate("id => window.__ginnoOpenSession(id)", other)
    expect(header.get_by_role("heading", name="An unrelated session")).to_be_visible()
    expect(composer).to_have_value("Keep this other draft")
    expect(page.locator("[data-chat-scroll]").get_by_text(OPENING)).to_have_count(0)
    expect(quotes).to_have_count(0)

    open_session(page, app.port, other)
    wait_for_session_socket(page, other, require_turn_state=True)
    expect(header.get_by_role("heading", name="An unrelated session")).to_be_visible()
    independent.get_by_role("button", name="Back to owning session").click()
    expect(header.get_by_role("heading", name="Existing review conversation")).to_be_visible()
    expect(panel.get_by_text("方便改到 15:00 吗？", exact=True)).to_be_visible()
    expect(reply.get_by_role("button", name="View chat with 王宁")).to_be_visible()
    expect(independent.get_by_role("heading", name="Chat with 王宁")).to_be_visible()
    assert len(submits(app)) == 2


@pytest.mark.parametrize("delegated_app", [(False, "full_auto")], indirect=True)
def test_automatic_delegation_reassesses_calendar_and_returns_result(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    start_session(app)
    form = open_creation(page)
    form.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    form.get_by_label("Goal and completion criteria").fill("Confirm the review time and meeting link")
    form.get_by_label("What Ginno may discuss or promise").fill("Only scheduling. Ask me for a different time.")
    form.get_by_label("Sending mode").select_option("full_auto")
    form.locator('input[type="datetime-local"]').fill((datetime.now() + timedelta(hours=5)).isoformat(timespec="minutes"))
    more_settings(form)
    form.get_by_role("checkbox", name="Allow a free/busy check for this DingTalk account").check()
    with page.expect_response(lambda response: response.url.endswith(BASE) and response.request.method == "POST") as created:
        form.get_by_role("button", name="Review automatic authorization").click()
    assert created.value.ok, created.value.text()
    mandate_id = created.value.json()["id"]
    panel = page.get_by_role("complementary", name="Chat with 王宁")
    expect(panel.get_by_role("heading", name="Authorize this automatic delegation")).to_be_visible()
    assert submits(app) == []
    action(app, panel.get_by_role("button", name="Authorize and start"), "authorize_automatic")
    wait_state(app, lambda row: row["phase"] == "waiting" and any(event["kind"] == "outgoing" for event in row["events"]), mandate_id)
    assert [row[2] for row in submits(app)] == [OPENING]
    _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
        ("reschedule", json.dumps({"author": "peer", "text": "Could we do 5 pm instead?"})))
    ready = wait_state(app, lambda row: (row["feedback"] or {}).get("question") is not None, mandate_id)
    assert ready["feedback"]["question"]["text"] == "Should we agree to 5 pm?"
    panel.get_by_role("button", name="Return to the session report").click()
    report = page.get_by_role("region", name="Delegation report · 王宁")
    expect(report.get_by_text("Should we agree to 5 pm?", exact=True)).to_be_visible(timeout=12000)
    expect(report.get_by_text("5 pm proposed by the recipient", exact=False)).to_be_visible()
    assert len(submits(app)) == 1
    report.get_by_role("textbox", name="Your decision").fill("Accept 5 pm")
    report.get_by_role("button", name="Send decision for assessment").click()
    wait_state(app, lambda row: any(event["kind"] == "outgoing" and "5 pm works" in event["text"] for event in row["events"]), mandate_id)
    _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
        ("confirmed", json.dumps({"author": "peer", "text": "5 pm confirmed, here is the link"})))
    expect(report.get_by_text("Goal achieved", exact=True)).to_be_visible(timeout=12000)
    expect(report.get_by_text("5 pm confirmed and meeting link received", exact=True)).to_be_visible()
    report.get_by_role("button", name="Source 1 ↗").first.click()
    expect(panel.locator('[data-delegated-source="result"]')).to_be_focused()
    page.reload()
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    expect(report.get_by_text("Goal achieved", exact=True)).to_be_visible(timeout=12000)
    assert len(submits(app)) == 2


def test_review_closing_reply_and_late_message_return_one_result_to_the_session(delegated_app):
    from playwright.sync_api import expect

    app = delegated_app
    page = app.page
    start_session(app)
    panel, mid = prepare(app, "review")
    action(app, panel.get_by_role("button", name="Start with this exact message"), "start")
    wait_state(app, lambda row: row["phase"] == "waiting", mid)

    def peer_message(key, text):
        _db(app, "INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
            (key, json.dumps({"author": "peer", "text": text})))

    peer_message("agreed", "Friday confirmed")
    draft = wait_state(app, lambda row: row["phase"] == "review", mid)
    assert draft["draft"]["reason"] == "finish" and draft["feedback"] is None
    expect(panel.get_by_role("heading", name="Closing reply draft")).to_be_visible()
    expect(panel.get_by_text("Got it, thanks for confirming!", exact=True)).to_be_visible()
    assert [row[2] for row in submits(app)] == [OPENING]
    action(app, panel.get_by_role("button", name="Approve this exact draft"), "approve")
    wait_state(app, lambda row: row["phase"] == "closing", mid)
    expect(panel.get_by_text("Waiting for any final messages", exact=True)).to_be_visible()
    report = page.get_by_role("region", name="Delegation report · 王宁")
    expect(report).to_have_count(0)
    peer_message("late-detail", "One more thing: bring an ID")
    done = wait_state(app, lambda row: row["phase"] == "finished", mid)
    assert done["summary"] == "Review confirmed. Bring an ID."
    assert done["feedback"] is None
    expect(panel.get_by_label("External conversation").get_by_text("One more thing: bring an ID", exact=True)).to_be_visible()
    panel.get_by_role("button", name="Return to the session report").click()
    expect(report.get_by_text("Review confirmed. Bring an ID.", exact=True)).to_be_visible()
    assert [row[2] for row in submits(app)] == [OPENING, "Got it, thanks for confirming!"]
    page.reload()
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    expect(report.get_by_text("Review confirmed. Bring an ID.", exact=True)).to_have_count(1)
