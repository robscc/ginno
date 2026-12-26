"""Chromium → exported Web → sidecar: creating a delegation from a one-line handoff.

Covers (feat/delegated-create-ux):
- prepare_delegated_chat's result reaches the chat as a lightweight confirmation card, and
  the first message is confirmed without re-filling the form;
- the primary action is visible without scrolling at 1440×900 and 390×844 (elementFromPoint);
- the create form's draft survives Esc / reload and is kept per session;
- full delegation marks the deadline as required and refuses to submit without it;
- nothing is sent to the shim until the owner confirms.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e
BASE = "/api/delegated-chat"
BINDING = "demo:chat-01"
HISTORY = "Existing private chat answer"
OPENING = "Hello, can we confirm Friday's review?"
USER_ASK = "帮我找王宁约周五评审，时间只在他 14:00–17:00 里挑。"
PREPARE_RESULT_PREFIX = "代聊委托"


class HandoffModel:
    """Owner turn: first reply calls prepare_delegated_chat, then answers with plain text.
    Delegated opener: returns OPENING (same shape as test_packaged_ui_delegated_chat)."""

    def __init__(self):
        self.calls = []
        self.automatic = False
        self.tool_call_id = "call-prepare-1"

    def reply(self, body):
        last = body["messages"][-1]
        try:
            data = json.loads(last["content"])
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict) and "new_observations" in data:
            return {"content": json.dumps({"reason": "Await the next reply"})}
        if isinstance(data, dict) and "incoming" in data:
            if data["opening"]:
                return {"content": json.dumps({"action": "reply", "text": OPENING})}
            if any(row["text"] == "Friday works" for row in data["incoming"]):
                return {"content": json.dumps({"action": "reply", "text": "Thanks, confirmed!"})}
            return {"content": json.dumps({"action": "wait"})}
        # owner turn
        self.calls.append(body["messages"])
        if last.get("role") == "user" and USER_ASK in str(last["content"]):
            return {"content": None, "tool_calls": [{"id": self.tool_call_id, "type": "function", "function": {
                "name": "prepare_delegated_chat",
                "arguments": json.dumps({"contact": "王宁", "goal": "约周五评审", "scope": "只在他 14:00–17:00 里挑时间",
                                         **({"full_auto": True, "expires_at": (datetime.now().astimezone()
                                             + timedelta(hours=5)).isoformat()} if self.automatic else {})}),
            }}]}
        if last.get("role") == "tool":
            return {"content": "已为你准备好首句，请在卡片上确认。"}
        return {"content": HISTORY}


def model_handler(model):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            message = model.reply(body)
            metadata = {"id": "local-model", "model": body["model"], "created": 1}
            finish = "tool_calls" if "tool_calls" in message else "stop"
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for delta, done in (({"role": "assistant", **message}, None), ({}, finish)):
                    frame = {**metadata, "object": "chat.completion.chunk",
                             "choices": [{"index": 0, "delta": delta, "finish_reason": done}]}
                    self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                frame = {**metadata, "object": "chat.completion", "choices": [{"index": 0,
                          "message": {"role": "assistant", **message}, "finish_reason": finish}]}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(frame).encode())

    return Handler


@pytest.fixture
def handoff_app(tmp_path, monkeypatch, request):
    harness._require_runtime()
    from playwright.sync_api import sync_playwright

    # indirect param: shim outcome（"full_auto" 让 mock shim 自报 auto_start_cursor 等能力）
    options = getattr(request, "param", "accepted")
    outcome, language = options if isinstance(options, tuple) else (options, "en")

    model = HandoffModel()
    model_server = ThreadingHTTPServer(("127.0.0.1", 0), model_handler(model))
    thread = threading.Thread(target=model_server.serve_forever, daemon=True)
    thread.start()
    settings = harness._settings()
    settings["language"] = language
    settings["providers"]["custom"].update(base_url=f"http://127.0.0.1:{model_server.server_port}/v1", timeout_s=30)
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    ginno_home = tmp_path / "ginno"
    desktop_home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    for directory in (ginno_home, desktop_home, workspace):
        directory.mkdir()
    shim_db = tmp_path / "shim.sqlite3"
    (ginno_home / "delegated-chat-shims.json").write_text(json.dumps({"instances": [{
        "instance_id": "mock", "command": sys.executable,
        "args": [str(Path(__file__).with_name("_delegated_chat_shim.py")), str(shim_db), outcome],
    }]}), encoding="utf-8")
    try:
        sidecar = harness._spawn_isolated(ginno_home, fake_llm=False, extra_env={
            "HOME": str(desktop_home), "NO_PROXY": "127.0.0.1,localhost",
        })
        port = sidecar.port
        try:
            sidecar.wait_health()
            sid = harness._api(port, "POST", "/api/sessions", {
                "project_slug": "default", "workspace": str(workspace), "title": "Handoff conversation",
            })["id"]
            import httpx

            with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                uploaded = client.post("/api/files", data={"session_id": sid},
                                       files={"file": ("agenda.txt", b"review=16:00", "text/plain")})
                uploaded.raise_for_status()
                agenda = uploaded.json()["file"]["path"]
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.add_init_script(f"localStorage.setItem('ginno.language', {json.dumps(language)})")
                capture_socket(page)
                yield SimpleNamespace(page=page, port=port, sid=sid, model=model, db=shim_db, workspace=workspace, agenda=agenda)
                browser.close()
        finally:
            harness._stop(sidecar)
    finally:
        model_server.shutdown()
        model_server.server_close()
        thread.join()


def _submits(app):
    import sqlite3

    with sqlite3.connect(app.db, timeout=3) as db:
        return db.execute("SELECT send_key,binding_ref,text FROM submits ORDER BY seq").fetchall()


def _mandates(app, sid=None):
    query = urlencode({"project_slug": "default", "session_id": sid or app.sid})
    return harness._api(app.port, "GET", f"{BASE}?{query}")["mandates"]


def _wait_mandate(app, predicate, sid=None, timeout=20):
    deadline = time.monotonic() + timeout
    last = []
    while time.monotonic() < deadline:
        last = _mandates(app, sid)
        if any(predicate(row) for row in last):
            return next(row for row in last if predicate(row))
        time.sleep(0.05)
    pytest.fail(f"delegation did not reach the requested state: {last}")


def _hit(page, locator):
    """elementFromPoint at the element's center must be the element itself (or a descendant)."""
    locator.scroll_into_view_if_needed()
    box = locator.bounding_box()
    assert box, "element has no box"
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    return page.evaluate("""([x, y]) => {
        const el = document.elementFromPoint(x, y);
        return el ? el.outerHTML.slice(0, 200) : null;
    }""", [x, y]), locator


def _panel(page):
    return page.get_by_role("complementary", name="Delegate a chat", exact=True)


def _open_creation(page):
    page.locator("[data-session-topbar]").get_by_role("button", name="Delegated chats").click()
    page.get_by_role("complementary", name="Delegated chats", exact=True).get_by_role("button", name="Delegate a chat", exact=True).click()
    panel = _panel(page)
    panel.wait_for(state="visible")
    return panel


def _form_metrics(page, panel):
    return page.evaluate("""([panelSel]) => {
        const panel = document.querySelector(panelSel);
        const body = panel.querySelector('.overflow-y-auto');
        const form = panel.querySelector('[data-testid="delegated-create-form"]');
        const submit = panel.querySelector('[data-testid="create-submit"]');
        const r = submit.getBoundingClientRect();
        const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return {
            clientHeight: body.clientHeight, scrollHeight: body.scrollHeight,
            formHeight: form.getBoundingClientRect().height,
            submitTop: r.top, submitBottom: r.bottom, submitVisibleWithoutScroll: !!hit && submit.contains(hit),
        };
    }""", ["#delegated-chat-panel"])


@pytest.mark.parametrize("handoff_app", ["full_auto"], indirect=True)
def test_authorize_automatic_from_session_card(handoff_app):
    from playwright.sync_api import expect

    app = handoff_app
    app.model.automatic = True
    page = app.page
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    composer = page.locator("textarea").first
    composer.fill(USER_ASK + "全自动跟进五小时")
    composer.press("Enter")
    card = page.get_by_test_id("delegated-prepare-card")
    expect(card.get_by_test_id("prepare-authorization")).to_contain_text("Deadline", timeout=20000)
    expect(card).to_contain_text("王宁")
    expect(card).to_contain_text(OPENING)
    expect(card).to_contain_text("只在他 14:00–17:00 里挑时间")
    assert _submits(app) == []
    with page.expect_response(lambda r: r.url.endswith("/actions")) as response:
        card.get_by_role("button", name="Authorize and start").click()
    assert response.value.request.post_data_json["action"] == "authorize_automatic"
    assert response.value.ok, response.value.text()
    _wait_mandate(app, lambda row: row["started"] and row["automatic_authorized"] and row["phase"] == "waiting"
                  and not row["feedback"]["pending"] and not row["feedback"]["failed"])
    assert [row[2] for row in _submits(app)] == [OPENING]
    expect(card).to_have_count(0)


def test_handoff_card_confirms_first_message_without_refilling_and_sends_nothing_before(handoff_app):
    from playwright.sync_api import expect

    app = handoff_app
    page = app.page
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    composer = page.locator("textarea").first
    composer.fill(USER_ASK)
    composer.press("Enter")
    card = page.get_by_role("region", name="Quick handoff · chat with 王宁")
    expect(card).to_be_visible(timeout=20_000)
    expect(page.get_by_text("已为你准备好首句，请在卡片上确认。", exact=True)).to_be_visible(timeout=20_000)
    mandate = _wait_mandate(app, lambda row: row["phase"] == "ready")
    assert mandate["goal"] == "约周五评审" and mandate["scope"] == "只在他 14:00–17:00 里挑时间"
    assert mandate["mode"] == "review" and not mandate["started"]
    # four default items + first draft, from the tool result — no form involved
    # 四项默认内容：dt 标签 + 对应 dd 正文（dd 里是混合文本节点，用 has_text 断言）
    items = card.locator("dl > div")
    expect(items).to_have_count(4)
    expect(items.nth(0)).to_contain_text("Talking to")
    expect(items.nth(0)).to_contain_text("王宁")
    expect(items.nth(1)).to_contain_text("About")
    expect(items.nth(1)).to_contain_text("约周五评审")
    expect(items.nth(2)).to_contain_text("What Ginno may decide")
    expect(items.nth(2)).to_contain_text("只在他 14:00–17:00 里挑时间")
    expect(items.nth(3)).to_contain_text("First message")
    expect(card.get_by_test_id("prepare-first-message")).to_have_text(OPENING)
    expect(card.locator('[data-mode-boundary="boundaryReview"]')).to_contain_text("Every message comes to me first")
    assert _submits(app) == []
    # 未授权零外发：草稿只在本地，确认前 shim 没收到任何 send
    with page.expect_response(lambda r: r.url.endswith("/actions") and r.request.post_data_json["action"] == "start") as started:
        card.get_by_test_id("prepare-start").click()
    assert started.value.ok, started.value.text()
    final = _wait_mandate(app, lambda row: row["phase"] == "waiting")
    assert [row[2] for row in _submits(app)] == [OPENING]
    assert any(e["kind"] == "outgoing" and e["text"] == OPENING for e in final["events"])
    # 卡片随启动收起（不再是未启动状态）
    expect(card).to_have_count(0, timeout=10_000)
    # A later approval also stays in the owner session. Only the mock shim sees it.
    import sqlite3

    with sqlite3.connect(app.db) as db:
        db.execute("INSERT INTO events(event_id,name,data) VALUES (?, 'message', ?)",
                   ("peer:1", json.dumps({"author": "peer", "text": "Friday works"})))
    review = page.get_by_test_id("delegated-review-card")
    expect(review).to_contain_text("Thanks, confirmed!", timeout=20000)
    expect(review).to_contain_text("王宁")
    assert [row[2] for row in _submits(app)] == [OPENING]
    review.get_by_role("button", name="Approve this exact draft").click()
    _wait_mandate(app, lambda row: row["phase"] == "waiting")
    assert [row[2] for row in _submits(app)] == [OPENING, "Thanks, confirmed!"]
    expect(review).to_have_count(0)


@pytest.mark.parametrize("viewport", [(1440, 900), (390, 844)])
def test_create_form_primary_action_visible_without_scrolling(handoff_app, viewport):
    from playwright.sync_api import expect

    app = handoff_app
    page = app.page
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    panel = _open_creation(page)
    expect(panel.get_by_label("Contact and sending account")).to_be_attached()
    submit = panel.get_by_test_id("create-submit")
    expect(submit).to_be_attached()
    # 让主按钮确实在视口里（不靠 scroll_into_view 自救）：先滚到顶再命中
    page.evaluate("document.querySelector('#delegated-chat-panel .overflow-y-auto').scrollTop = 0")
    metrics = _form_metrics(page, panel)
    assert metrics["submitVisibleWithoutScroll"], metrics
    assert metrics["submitBottom"] <= viewport[1], metrics
    print(f"VIEWPORT {viewport[0]}x{viewport[1]} clientHeight={metrics['clientHeight']} scrollHeight={metrics['scrollHeight']} "
          f"formHeight={metrics['formHeight']} submitTop={metrics['submitTop']:.0f} submitBottom={metrics['submitBottom']:.0f}")
    # elementFromPoint 命中的必须是提交按钮本身（不是遮罩 / 别的元素）
    hit_ok = page.evaluate("""() => {
        const b = document.querySelector('[data-testid="create-submit"]');
        const r = b.getBoundingClientRect();
        const el = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return el === b || b.contains(el);
    }""")
    assert hit_ok, _hit(page, submit)[0]


def test_create_form_draft_survives_esc_reload_and_is_per_session(handoff_app):
    from playwright.sync_api import expect

    app = handoff_app
    page = app.page
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    panel = _open_creation(page)
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm Friday's review")
    panel.get_by_label("What Ginno may discuss or promise").fill("Friday 14:00–17:00 only")
    panel.get_by_label("Sending mode").select_option("auto")
    panel.get_by_test_id("more-settings").locator("summary").click()
    panel.get_by_label("File path").fill(str(app.agenda))
    panel.get_by_role("button", name="Add path").click()
    expect(panel.get_by_role("button", name=f"Remove {app.agenda}")).to_be_visible()
    # Esc closes the panel. 「添加路径」点击后按钮因路径清空而 disabled，焦点落回 body
    # （既有行为，DelegatedPanel 的 Esc 监听在 aside 上）；按目标里的真实路径——焦点在表单字段上按 Esc。
    panel.get_by_label("Goal and completion criteria").focus()
    page.keyboard.press("Escape")
    expect(panel).to_have_count(0)
    panel = _open_creation(page)
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("Confirm Friday's review")
    expect(panel.get_by_label("What Ginno may discuss or promise")).to_have_value("Friday 14:00–17:00 only")
    expect(panel.get_by_label("Sending mode")).to_have_value("auto")
    expect(panel.get_by_label("Contact and sending account").locator("option:checked")).to_have_text("王宁 · 演示账号 · mock")
    expect(panel.get_by_test_id("more-settings")).to_have_attribute("open", "")
    expect(panel.get_by_role("button", name=f"Remove {app.agenda}")).to_be_visible()
    expect(panel.locator('[data-mode-boundary="boundaryAuto"]')).to_contain_text("Ginno may confirm Friday 14:00–17:00 only directly")
    # reload keeps it
    page.reload()
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    panel = _open_creation(page)
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("Confirm Friday's review")
    expect(panel.get_by_label("Sending mode")).to_have_value("auto")
    # a second session has its own (empty) draft
    other = harness._api(app.port, "POST", "/api/sessions", {"project_slug": "default", "workspace": str(app.workspace), "title": "Second"})["id"]
    open_session(page, app.port, other)
    wait_for_session_socket(page, other, require_turn_state=True)
    panel = _open_creation(page)
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("")
    expect(panel.get_by_label("Sending mode")).to_have_value("review")
    panel.get_by_label("Goal and completion criteria").fill("Other goal")
    page.keyboard.press("Escape")
    # back to the first session
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    panel = _open_creation(page)
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("Confirm Friday's review")
    expect(panel.get_by_label("Sending mode")).to_have_value("auto")
    # submit → draft cleared
    panel.get_by_test_id("more-settings").locator("summary").click()  # close so Esc/primary is reachable
    with page.expect_response(lambda r: r.url.endswith(BASE) and r.request.method == "POST") as created:
        panel.get_by_test_id("create-submit").click()
    assert created.value.ok, created.value.text()
    assert created.value.json()["mode"] == "auto"
    expect(page.get_by_role("complementary", name="Chat with 王宁")).to_be_visible()
    page.keyboard.press("Escape")
    panel = _open_creation(page)
    expect(panel.get_by_label("Goal and completion criteria")).to_have_value("")
    expect(panel.get_by_label("Sending mode")).to_have_value("review")
    assert _submits(app) == []


@pytest.mark.parametrize("handoff_app", ["full_auto"], indirect=True)
def test_full_delegation_marks_deadline_required_and_blocks_submit(handoff_app):
    from playwright.sync_api import expect

    app = handoff_app
    page = app.page
    open_session(page, app.port, app.sid)
    wait_for_session_socket(page, app.sid, require_turn_state=True)
    panel = _open_creation(page)
    deadline_label = panel.locator("label", has_text="Deadline (local time)")
    expect(deadline_label).to_contain_text("optional")
    panel.get_by_label("Contact and sending account").select_option(label="王宁 · 演示账号 · mock")
    panel.get_by_label("Goal and completion criteria").fill("Confirm the review time")
    panel.get_by_label("What Ginno may discuss or promise").fill("Scheduling only")
    # 模式下拉为人话；full_auto 渠道同时要求逐条确认，所以这里只有两种（既有语义：requires_confirmation 隐藏 auto）
    select = panel.get_by_label("Sending mode")
    assert select.locator("option").all_text_contents() == ["Draft for me", "Full delegation"]
    select.select_option("full_auto")
    expect(deadline_label).to_contain_text("required for full delegation")
    expect(deadline_label).not_to_contain_text("optional")
    expect(panel.get_by_test_id("deadline")).to_have_attribute("aria-required", "true")
    expect(panel.locator('[data-mode-boundary="boundaryFullAuto"]')).to_contain_text("Ginno may initiate and confirm Scheduling only")
    posts = []
    page.on("request", lambda request: posts.append(request) if request.url.endswith(BASE) and request.method == "POST" else None)
    panel.get_by_test_id("create-submit").click()
    expect(panel.get_by_role("alert")).to_contain_text("Full delegation needs an authorization deadline")
    expect(panel.get_by_test_id("deadline")).to_be_focused()
    assert [p for p in posts] == []
    # 填上截止后可提交
    panel.get_by_test_id("deadline").fill((datetime.now() + timedelta(hours=5)).isoformat(timespec="minutes"))
    with page.expect_response(lambda r: r.url.endswith(BASE) and r.request.method == "POST") as created:
        panel.get_by_test_id("create-submit").click()
    assert created.value.ok, created.value.text()
    assert created.value.json()["mode"] == "full_auto"
    assert _submits(app) == []  # 授权并启动是下一步，仍未外发
