"""Real packaged transcript replay. Resource handles are synthetic, never real tabs."""
import pytest
import test_packaged_ui_tasks_overview as harness
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app, open_session, save_messages  # noqa: F401

pytestmark = pytest.mark.e2e


def test_packaged_receipts_and_legacy_output(app):  # noqa: F811
    page, port, sid = app
    messages = [HumanMessage(content="Check action outcomes")]
    for i, (code, sent, verified) in enumerate([
        ("REJECTED", False, None), ("DISPATCHED", True, None), ("TIMEOUT", None, None),
        ("VERIFIED", True, True), (None, None, None),
    ]):
        name = "write_file" if i == 3 else "browser_navigate"
        proof = dict(code=code, dispatched=sent, verified=verified)
        messages.extend([
            AIMessage(content="", tool_calls=[dict(id=str(i), name=name, args={"url": f"https://example.test/{i}"})]),
            ToolMessage(content="sent" if code else 'legacy {"code":"VERIFIED","verified":true}',
                        tool_call_id=str(i), artifact={"ginno_action": proof} if code else None),
            AIMessage(content=f"Checkpoint {i}"),
        ])
    save_messages(sid, messages)
    open_session(page, port, sid)
    expect(page.locator("[data-action-evidence]")).to_have_count(4)
    for code in ("REJECTED", "DISPATCHED", "TIMEOUT", "VERIFIED"):
        expect(page.locator(f'[data-action-evidence="{code}"]')).to_have_count(1)
    expect(page.locator('[data-action-evidence="TIMEOUT"]')).to_contain_text("Do not repeat")
    legacy = page.locator("button[data-reveal-record]").filter(has_text="example.test/4")
    expect(legacy).to_be_visible()
    if legacy.get_attribute("aria-expanded") == "false":
        legacy.press("Enter")
    expect(page.get_by_text("legacy {", exact=False).first).to_be_visible()
    expect(page.locator('[data-action-evidence="VERIFIED"]')).to_have_count(1)
    page.set_viewport_size({"width": 390, "height": 780})
    page.evaluate("document.documentElement.classList.add('dark')")
    assert page.locator('[data-action-evidence="TIMEOUT"]').evaluate("el => el.scrollWidth <= el.clientWidth")


@pytest.mark.parametrize("app", ["zh-CN", "en"], indirect=True)
def test_browser_pause_is_not_a_red_failure(app):  # noqa: F811
    page, port, sid = app
    messages = [HumanMessage(content="Browser wait UI")]
    for reason in ("USER_ACTIVE", "CUA_AUTH_REQUIRED", "CUA_DENIED"):
        name = "browser_read_page"
        evidence = dict(code="REJECTED", dispatched=False, verified=None, reason=reason)
        messages.extend([
            AIMessage(content="", tool_calls=[dict(id=reason, name=name, args={"tabId": 17})]),
            ToolMessage(content=f"[blocked:{name}] {reason}", tool_call_id=reason, name=name,
                        artifact={"ginno_action": evidence}, status="error"),
        ])
    save_messages(sid, messages)
    open_session(page, port, sid)
    for width, light in [(1050, True), (390, False)]:
        page.set_viewport_size({"width": width, "height": 780})
        page.evaluate("light => document.documentElement.classList.toggle('light',light)", light)
        for reason in ("USER_ACTIVE", "CUA_AUTH_REQUIRED"):
            row = page.locator(f'[data-tool-row]:has([data-pause="{reason}"])')
            expect(row).to_be_visible()
            expect(row).to_have_attribute("data-operation-state", "waiting")
            expect(row).not_to_contain_text("[blocked:")
            expect(row).not_to_contain_text("✗")
            assert row.evaluate("""el => {
                const edge=getComputedStyle(el,'::before');
                return el.scrollWidth <= el.clientWidth && edge.backgroundImage === 'none'
                    && !el.matches('[class*="-red-"]') && !el.querySelector('[class*="-red-"]');
            }""")
        failed = page.locator('[data-tool-row]:has([data-pause="CUA_DENIED"])')
        expect(failed).to_have_attribute("data-operation-state", "failed")
        expect(failed).to_contain_text("✗")
    pause = page.locator('[data-tool-row]:has([data-pause="USER_ACTIVE"])')
    pause.locator("[data-reveal-record]").press("Enter")
    expect(pause).to_contain_text("[blocked:browser_read_page] USER_ACTIVE")
    expect(pause).to_have_attribute("data-operation-state", "waiting")


def test_packaged_session_resource_recovery(app):  # noqa: F811
    page, port, sid = app
    key = dict(kind="browser_tab", generation="a" * 32, resource_id="extension:7")
    row = dict(**key, session_id=sid, state="held", actions=["release"], reason="")
    posts = []
    reads = []

    def listing(route):
        reads.append(route.request.url)
        route.fulfill(json=[row, {**row, "session_id": "other", "resource_id": "foreign"}])

    def release(route):
        posts.append(route.request.post_data_json)
        if len(posts) == 1:
            route.fulfill(json={**row, "state": "quarantined", "actions": ["retry"], "reason": "未确认标签已关闭"})
        else:
            route.fulfill(json={**row, "state": "released", "actions": []})

    endpoint = f"**/api/sessions/{sid}/resources"
    page.route(endpoint, listing)
    page.route(endpoint + "/release", release)
    open_session(page, port, sid)
    harness._open_running_tab(page)
    panel = page.locator(f'[data-session-resources="{sid}"]')
    expect(panel).to_contain_text("extension:7")
    expect(panel).not_to_contain_text("foreign")
    button = panel.get_by_role("button", name="Close tab", exact=True)
    button.press("Enter")
    page.get_by_role("dialog").press("Escape")
    expect(button).to_be_focused()
    assert not posts
    for state in ("held", "quarantined"):
        panel.locator(f'[data-resource-state="{state}"] button').press("Enter")
        page.get_by_role("dialog").get_by_role("button", name="Close tab", exact=True).click()
        if state == "held":
            expect(panel).to_contain_text("Close not confirmed")
    expect(panel).to_contain_text("Released · extension:7")
    expect(panel.locator("[data-resource-state]")).to_have_count(0)
    assert len(reads) == 1
    assert posts == [{**key, "action": action} for action in ("release", "retry")]


def test_live_impact_timeout_and_scoped_return(app):  # noqa: F811
    from test_packaged_ui_transcript_event_rows import capture_socket, send_frame, wait_for_session_socket

    page, port, sid = app
    capture_socket(page)
    returns = []

    def hand_back(route):
        returns.append(route.request.post_data_json)
        route.fulfill(json={"ok": False})

    page.route("**/api/connectors/chrome-extension/action", hand_back)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "cua-live"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn, id="create", name="browser_tabs_create")
    expect(page.locator("[data-action-impact]")).to_contain_text("activates the new tab")
    send_frame(page, sid, "tool.end", turn_id=turn, id="create", content="verified=true",
               evidence=dict(code="TIMEOUT", dispatched=None, verified=None, foregroundChanged=False))
    timeout = page.locator('[data-action-evidence="TIMEOUT"]')
    expect(timeout).to_contain_text("No foreground change observed")
    expect(timeout).to_contain_text("Do not repeat")
    send_frame(page, sid, "tool.start", turn_id=turn, id="handoff", name="browser_handoff")
    send_frame(page, sid, "tool.args", turn_id=turn, id="handoff", preview="tabId=17")
    card = page.locator('[data-operation-state="waiting"]').filter(has_text="#17").last
    button = card.get_by_role("button")
    expect(button).to_be_enabled()
    button.press("Enter")
    expect(card.get_by_role("alert")).to_contain_text("Return unconfirmed")
    expect(button).to_be_disabled()
    assert returns == [{"action": "browser_return_control", "sessionId": sid, "tabId": 17}]


@pytest.fixture
def browser_script(monkeypatch, request):
    import json

    def call(tool, **args):
        return {"tool_calls": [{"name": tool, "args": args}]}

    # No fallback browser even if the synthetic extension disconnects.
    defaults = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **defaults, "bypass_permissions": not request.param,
        "permissions": {"allow": ["use_skill", "browser_handoff", "browser_form_input"],
                        "ask": ["browser_read_page"], "deny": []},
        "browser": {"enabled": True, "fallback_profile_mode": "off"},
    })
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        call("use_skill", name="browser"),
        call("browser_read_page", tabId=17, snapshot=True), {"content": "Observed once"},
        call("browser_form_input", tabId=17, ref="ref_1", value="synthetic"), {"content": "Paused safely"},
        call("browser_handoff", tabId=17), {"content": "Control returned"},
        call("browser_read_page", tabId=17, since="0" * 32), {"content": "Observed again"},
    ]))
    return request.param


@pytest.mark.parametrize("browser_script", [False, True], indirect=True, ids=["direct", "ask"])
def test_packaged_browser_authority_and_handback(browser_script, app):  # noqa: F811
    import json

    from test_packaged_ui_transcript_event_rows import capture_socket, wait_for_session_socket

    page, port, sid = app
    capture_socket(page)
    changes, returns, incoming, outgoing = [], [], [], []

    def monitor(req):
        if req.url.endswith(("/cua-access/decide", "/cua-access/manage")):
            changes.append((req.headers["x-cua-session"], req.post_data_json))
        if req.url.endswith("/chrome-extension/action"):
            returns.append(req.post_data_json)

    def wire(socket):
        if socket.url.partition("?")[0].endswith("/" + sid):
            socket.on("framereceived", lambda text: incoming.append(json.loads(text)))
            socket.on("framesent", lambda text: outgoing.append(json.loads(text)))

    page.on("request", monitor)
    page.on("websocket", wire)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    page.evaluate('''() => new Promise(resolve => {
      const ws = new WebSocket(`ws://${location.host}/extension`);
      const send = obj => ws.send(JSON.stringify(obj));
      window.calls = [];
      window.signal = kind => send({method:'browserActivity', params:{tabId:17, windowId:3, kind}});
      ws.onopen = () => {
        send({method:'extensionInfo', params:{browserClientId:'synthetic',
          capabilities:['tab-identity','dispatch-check','browser-activity']}});
        resolve();
      };
      ws.onmessage = ({data}) => {
        const {id,method,params} = JSON.parse(data);
        if(method==='tabs/identity') send({id,result:{tabId:17,revision:1,url:'https://example.test:8443/private'}});
        if(method==='tools/invoke') {
          window.calls.push(params.tool);
          send({id,result:{content:[{type:'text',text:'[ref_1] textbox "Synthetic"',truncated:false,pageKey:'sample'}]}});
        }
        if(method==='browserHandoff') window.handoff = params.tabId;
        if(method==='ping') send({method:'pong'});
      };
    })''')
    composer = page.locator("textarea")

    def submit(text, expected=None):
        composer.fill(text)
        composer.press("Enter")
        if expected:
            expect(page.get_by_text(expected, exact=True)).to_be_visible(timeout=20000)

    submit("Inspect synthetic tab")
    panel = page.locator(f'[data-browser-access="{sid}"]')
    expect(panel).to_contain_text("extension:synthetic|https://example.test:8443")
    expect(panel).not_to_contain_text("/private")
    expect(panel).to_contain_text("#17")
    assert sum(e["event"] == "turn.start" for e in incoming) == 1
    assert len([e for e in incoming if e.get("cuaWaitId")]) == 1
    assert page.evaluate("window.calls") == []
    page.set_viewport_size({"width": 390, "height": 780})
    page.evaluate("document.documentElement.classList.add('dark')")
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    panel.get_by_role("button", name="Allow for session").press("Enter")
    expect(panel).to_have_count(0)
    assert len(changes) == 1 and changes[0][0] == sid and changes[0][1]["decision"] == "session"

    def approve_read():
        if not browser_script:
            return
        approval = page.locator('[data-operation-state="waiting"]').filter(has_text="Approve this action only")
        expect(approval).to_have_count(1)
        expect(approval).to_contain_text("extension:synthetic|https://example.test:8443")
        expect(panel).to_have_count(0)
        approval.get_by_role("button", name="Allow", exact=True).press("Enter")

    approve_read()
    expect(page.get_by_text("Observed once", exact=True)).to_be_visible(timeout=15000)
    assert page.evaluate("window.calls") == ["browser_read_page"]
    page.evaluate("window.signal('takeover')")
    submit("Check activity handling", "Paused safely")
    expect(page.locator('[data-pause="USER_ACTIVE"]')).to_have_count(1)
    expect(page.locator('[data-tool-row]:has([data-pause="USER_ACTIVE"])')).to_have_attribute(
        "data-operation-state", "waiting"
    )
    assert page.evaluate("window.calls") == ["browser_read_page"]
    submit("Wait for control")
    page.wait_for_function("window.handoff === 17", timeout=15000)
    page.locator('[data-operation-state="waiting"]').filter(has_text="#17").last.get_by_role("button").press("Enter")
    expect(page.get_by_text("Control returned", exact=True)).to_be_visible(timeout=15000)
    assert returns == [{"action": "browser_return_control", "sessionId": sid, "tabId": 17}]
    assert page.evaluate("window.calls") == ["browser_read_page"]
    submit("Read the page again")
    approve_read()
    expect(page.get_by_text("Observed again", exact=True)).to_be_visible(timeout=15000)
    assert sum(e.get("type") == "permission_response" for e in outgoing) == 2 * int(browser_script)
    assert sum(e.get("event") == "permission.request" for e in incoming) == 1 + 2 * int(browser_script)
    assert page.evaluate("window.calls") == ["browser_read_page"] * 2
    summaries = [e["snapshot"] for e in incoming if e.get("snapshot") and e["event"] == "tool.end"]
    assert [s["mode"] for s in summaries] == ["full", "reset"]
    assert summaries[1]["reason"] == "baseline"
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    page.get_by_role("button", name="Browser access", exact=True).click()
    site = panel.locator("article").filter(has_text="https://example.test:8443")
    revoke = site.get_by_role("button", name="Revoke session access")
    expect(revoke).to_be_enabled()
    with page.expect_response(lambda r: r.url.endswith("/cua-access/manage")) as response:
        revoke.press("Enter")
    assert response.value.ok, response.value.text()
    assert len(response.value.json()["resources"]) == 1, response.value.json()
    expect(site).to_have_count(0)
    for button, state in [("Always allow", "Always allow"), ("Always deny", "Always deny")]:
        panel.get_by_role("button", name=button).press("Enter")
        expect(panel.locator("article p")).to_contain_text(state)
    panel.get_by_role("button", name="Ask again").press("Enter")
    expect(panel.locator("article")).to_have_count(0)
    assert [body["decision"] for owner, body in changes if owner == sid] == ["session", "revoke", "allow", "deny", "ask"]
    assert len(changes) == 5
    assert len({body["generation"] for _, body in changes[1:]}) == 4
    assert page.evaluate("window.calls") == ["browser_read_page"] * 2
    history = harness._api(port, "GET", f"/api/sessions/{sid}/history?turns=40")
    records = [b for row in history["messages"] for b in row["blocks"] if b["kind"] == "tool"]
    assert [b["snapshot"] for b in records if "snapshot" in b] == summaries
    (pause,) = [b for b in records if b["name"] == "browser_form_input"]
    assert pause["failed"] and pause["evidence"]["reason"] == "USER_ACTIVE"
    page.set_viewport_size({"width": 1350, "height": 1200})
    open_session(page, port, sid)
    expect(page.get_by_text("Observed again", exact=True)).to_be_visible()
    expect(page.locator('[data-pause="USER_ACTIVE"]')).to_have_count(1)
    expect(page.locator('[data-tool-row]:has([data-pause="USER_ACTIVE"])')).to_have_attribute(
        "data-operation-state", "waiting"
    )
    for fold in page.locator('[data-process-fold] > button').all():
        if fold.get_attribute("aria-expanded") == "false":
            fold.click()
    for row in page.locator('button[data-reveal-record][title^="browser_read_page"]').all():
        if row.get_attribute("aria-expanded") == "false":
            row.click()
    expect(page.locator('[data-snapshot="reset"]')).to_contain_text("Baseline unavailable")
    expect(page.locator('[data-snapshot="full"]')).to_have_count(1)
    assert len(changes) == 5 and len(returns) == 1


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_zh_pause_and_delta_history(app):  # noqa: F811
    from dataclasses import asdict

    from ginno_runtime.tools import read_snapshot as snap

    page, port, sid = app
    body = "\n".join(f"第{i}行合成日志" for i in range(40))
    _, first = snap._reply(sid, "bg_logs", [17], body, None)
    wire, delta = snap._reply(sid, "bg_logs", [17], body + "\n新行", first.snapshot_id)
    assert delta.mode == "delta" and delta.sent_bytes == len(wire.encode())
    messages = [HumanMessage(content="合成数据")]
    for index, reason in enumerate(["PREPARE_TIMEOUT", "PREPARE_DENIED", "CUA_STALE"]):
        proof = dict(code="REJECTED", dispatched=False, verified=None, reason=reason)
        messages.extend([
            AIMessage(content="", tool_calls=[dict(id=str(index), name="browser_navigate", args={"tabId": 17})]),
            ToolMessage(content="blocked", tool_call_id=str(index), name="browser_navigate",
                        artifact={"ginno_action": proof}, status="error"),
        ])
    for record in (first, delta):
        messages.extend([
            AIMessage(content="", tool_calls=[dict(id=record.mode, name="bg_logs", args={"task_id": "17"})]),
            ToolMessage(content=snap._marker(record), tool_call_id=record.mode, name="bg_logs",
                        artifact={"ginno_snapshot": asdict(record)}),
        ])
    save_messages(sid, messages)
    open_session(page, port, sid)
    for reason, text in (("PREPARE_TIMEOUT", "派发前检查超时"), ("PREPARE_DENIED", "否决"), ("CUA_STALE", "变化")):
        expect(page.locator(f'[data-pause="{reason}"]')).to_contain_text(text)
    expect(page.get_by_text("未观测到前台变化", exact=False)).to_have_count(0)
    expect(page.locator("[data-snapshot]")).to_have_count(0)
    fold = page.locator("[data-process-fold] > button").last
    if fold.get_attribute("aria-expanded") == "false":
        fold.press("Enter")
    page.locator('button[data-reveal-record][title^="bg_logs"]').last.press("Enter")
    expect(page.locator('[data-snapshot="delta"]')).to_contain_text(
        f"全量 {delta.full_bytes} B → 本次 {delta.sent_bytes} B，节省 {delta.full_bytes - delta.sent_bytes} B"
    )
    expect(page.get_by_text("合成日志", exact=False)).to_have_count(0)


def test_connector_opens_active_chat_and_stale_grant_cannot_repeat(app):  # noqa: F811
    page, port, sid = app
    open_session(page, port, sid)
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    expect(page.get_by_role("button", name="Browser access", exact=True)).to_be_visible()
    page.goto(f"http://127.0.0.1:{port}/connectors")
    opener = page.get_by_role("button", name="Manage browser access in current chat")
    expect(opener).to_be_enabled()
    opener.press("Enter")
    panel = page.locator(f'[data-browser-access="{sid}"]')
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("No pending requests")
    endpoint = f"**/api/sessions/{sid}/cua-access/"
    changes = []
    card = dict(session_id=sid, request_id="expired", tool="browser_tabs_context", resources=["profile"],
                missing=["profile"], expires_in=30)
    page.route(endpoint + "list", lambda route: route.fulfill(json={"pending": [card], "resources": []}))

    def stale(route):
        changes.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "expired"})

    page.route(endpoint + "decide", stale)
    panel.get_by_role("button", name="Refresh").click()
    panel.get_by_role("button", name="Always deny").press("Enter")
    expect(panel.get_by_role("alert")).to_contain_text("Status unconfirmed")
    expect(panel.get_by_role("button", name="Always deny")).to_have_count(0)
    assert changes == [{"request_id": "expired", "decision": "deny"}]
    panel.get_by_role("button", name="Close").press("Escape")
    expect(panel).to_have_count(0)
