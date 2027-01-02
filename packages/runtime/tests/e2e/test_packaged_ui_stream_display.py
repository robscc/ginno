"""The chat transcript commits bursty live frames without delaying interaction boundaries."""

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import (
    app as app,
    capture_socket,
    open_session,
    send_frame,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e


def test_stop_before_first_token_keeps_only_the_context_update(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    bubble = page.locator("[data-message-bubble=assistant]")
    send_frame(page, sid, "context.updated", changes=[{"section": "skills", "summary": "Skills updated for this session"}])
    update = page.get_by_text("Skills updated for this session", exact=False)
    expect(update).to_be_visible()
    expect(page.locator("[data-chat-scroll]").get_by_text("Skills updated for this session", exact=False)).to_have_count(0)
    send_frame(page, sid, "turn.start", turn_id="silent-1", agent_id="dev")
    expect(bubble).to_be_visible()
    send_frame(page, sid, "turn.stopped", turn_id="silent-1")
    expect(bubble).to_have_count(0)
    expect(page.get_by_test_id("copy-turn-id").filter(has_text="silent-1")).to_have_count(0)
    expect(update).to_be_visible()
    send_frame(page, sid, "turn.start", turn_id="partial2", agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id="partial2", content="Keep this partial reply")
    send_frame(page, sid, "turn.stopped", turn_id="partial2")
    expect(bubble).to_have_count(1)
    expect(bubble).to_contain_text("Keep this partial reply")

    send_frame(page, sid, "turn.start", turn_id="ref-only", agent_id="dev")
    send_frame(page, sid, "ref.emit", turn_id="ref-only", kind="file", name="example-report.md", ref_id="example-report.md")
    send_frame(page, sid, "message.end", turn_id="ref-only")
    expect(page.get_by_text("example-report.md", exact=False).first).to_be_visible()
    expect(page.get_by_text("(empty reply)", exact=True)).to_have_count(0)
    expect(bubble).to_have_count(1)


def test_composer_agent_row_omits_duplicate_actions(app):
    page, port, sid = app
    open_session(page, port, sid)

    # 集成后（agent 方案 P03-01）：个人会话输入区不再有「Ask <角色>」目标按钮，
    # 顶栏显示绑定身份；换人只能在其名下独立新建。
    expect(page.get_by_role("button", name="Ask Dev Agent", exact=True)).to_have_count(0)
    expect(page.get_by_test_id("session-agent-icon")).to_be_visible()
    expect(page.get_by_test_id("composer-bound-agent")).to_have_count(0)
    expect(page.get_by_text("Chatting with Dev Agent", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="+ New Session", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Summarize into workflow", exact=True)).to_have_count(0)
    expect(page.get_by_title("Back to the landing home; the session is created on first send")).to_be_visible()
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    page.get_by_role("button", name="Distill to…", exact=True).click()
    expect(page.get_by_text("Summarize this session into a workflow", exact=True)).to_be_visible()


def test_stream_frames_and_display_boundaries(app, tmp_path):
    page, port, sid = app
    second = harness._api(
        port, "POST", "/api/sessions",
        {"project_slug": "default", "workspace": str(tmp_path), "title": "Second stream display session"},
    )["id"]
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "turn.start", turn_id="display-turn", agent_id="dev")

    send_frame(page, sid, "tool.start", turn_id="display-turn", id="display-tool", name="bash")
    send_frame(page, sid, "tool.args_delta", turn_id="display-turn", id="display-tool", tail="pending argument")
    process = page.locator("[data-process-active]")
    toggle = process.locator(":scope > button")
    preview = process.locator("[data-process-preview]")
    # 直播过程卡：单个工具只显示一行预览，不自动内联展开；点开走弹窗看明细。
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(preview).to_be_visible()
    expect(preview.locator("[data-process-preview-row]")).to_have_count(1)
    assert preview.bounding_box()["height"] <= preview.locator("[data-process-preview-row]").bounding_box()["height"] + 1
    fixed_height = process.bounding_box()["height"]
    toggle.click()
    dialog = process.locator("[data-process-dialog]")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(dialog.get_by_text("· pending argument", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(dialog.get_by_text("· pending argument", exact=True)).to_be_visible()
    send_frame(page, sid, "tool.args", turn_id="display-turn", id="display-tool", preview="final argument")
    expect(dialog.get_by_text("· final argument", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    send_frame(page, sid, "tool.end", turn_id="display-turn", id="display-tool", name="bash", content="ok")
    # 运行 → 结束：直播过程卡的高度不随状态切换变化（气泡不再上下晃动）。
    expect(page.locator("[data-process-fold]")).to_have_count(1)
    assert page.locator("[data-process-fold]").bounding_box()["height"] == fixed_height

    chunks = [f"chunk-{i:02d} " for i in range(50)]
    body = "".join(chunks).strip()
    count = page.evaluate('''([sid, chunks]) => {
        const ws = window.__transcriptTestSockets.find(ws => new URL(ws.url).pathname.endsWith('/' + sid));
        const request = window.requestAnimationFrame;
        const cancel = window.cancelAnimationFrame;
        const held = new Map();
        let id = 0;
        window.requestAnimationFrame = (callback) => { held.set(--id, callback); return id; };
        window.cancelAnimationFrame = (handle) => handle < 0 ? held.delete(handle) : cancel(handle);
        window.__releaseDisplayFrames = () => {
            window.requestAnimationFrame = request;
            window.cancelAnimationFrame = cancel;
            for (const callback of held.values()) callback(performance.now());
        };
        for (const content of chunks) ws.dispatchEvent(new MessageEvent('message', {
            data: JSON.stringify({event: 'token.delta', turn_id: 'display-turn', content}),
        }));
        return held.size;
    }''', [sid, chunks])
    assert count == 1
    expect(page.get_by_text(body, exact=True)).to_have_count(0)
    page.evaluate("window.__releaseDisplayFrames()")
    expect(page.get_by_text(body, exact=True)).to_be_visible()

    # With frame delivery suspended, permission and completion must each
    # publish the preceding text in the same display commit.
    page.evaluate("window.__realDisplayRaf = window.requestAnimationFrame; window.requestAnimationFrame = () => -1")
    send_frame(page, sid, "token.delta", turn_id="display-turn", content="before permission ")
    send_frame(page, sid, "permission.request", tool="display-permission-sentinel", args={})
    expect(page.get_by_text("display-permission-sentinel", exact=True)).to_be_visible()
    expect(page.get_by_text(f"{body} before permission", exact=True)).to_be_visible()
    assert not page.evaluate("CSS.highlights.has('ginno-typing-pending')")
    send_frame(page, sid, "token.delta", turn_id="display-turn", content="before finish")
    send_frame(page, sid, "message.end", turn_id="display-turn", origin="schedule")
    finished = f"{body} before permission before finish"
    expect(page.get_by_text(finished, exact=True)).to_be_visible()

    # Simulate the browser pausing animation frames when the tab is hidden.
    send_frame(page, sid, "turn.start", turn_id="hidden-turn", agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id="hidden-turn", content="visible-to-hidden ")
    page.evaluate('''() => {
        Object.defineProperty(document, 'hidden', {configurable: true, value: true});
        document.dispatchEvent(new Event('visibilitychange'));
    }''')
    expect(page.get_by_text("visible-to-hidden", exact=True)).to_be_visible()
    send_frame(page, sid, "token.delta", turn_id="hidden-turn", content="still streaming")
    expect(page.get_by_text("visible-to-hidden still streaming", exact=True)).to_be_visible()
    assert page.evaluate("[...(CSS.highlights.get('ginno-typing-pending') ?? [])].every(r => r.collapsed)")
    page.evaluate("delete document.hidden")

    # Capture a late frame even after cancel, then return to the old session
    # to confirm the reducer kept the background text in its own store.
    page.evaluate('''sid => {
        const ws = window.__transcriptTestSockets.find(ws => new URL(ws.url).pathname.endsWith('/' + sid));
        window.requestAnimationFrame = (callback) => { window.__lateDisplayFrame = callback; return -1; };
        ws.dispatchEvent(new MessageEvent('message', {data: JSON.stringify({
            event: 'token.delta', turn_id: 'hidden-turn', content: ' old-session-only',
        })}));
        window.requestAnimationFrame = window.__realDisplayRaf;
    }''', sid)
    page.evaluate("window.__ginnoOpenSession", second)
    wait_for_session_socket(page, second, require_turn_state=True)
    send_frame(page, second, "turn.start", turn_id="second-turn", agent_id="dev", text="second-session-only")
    expect(page.get_by_text("second-session-only", exact=True)).to_be_visible()
    page.evaluate("window.__lateDisplayFrame(performance.now())")
    expect(page.get_by_text("old-session-only", exact=False)).to_have_count(0)
    page.evaluate("window.__ginnoOpenSession", sid)
    expect(page.get_by_text("visible-to-hidden still streaming old-session-only", exact=True)).to_be_visible()
    expect(page.get_by_text("second-session-only", exact=True)).to_have_count(0)

    # A real socket close commits the pending text even with frames paused.
    page.evaluate('''sid => {
        window.requestAnimationFrame = () => -1;
        const ws = window.__transcriptTestSockets.find(ws => new URL(ws.url).pathname.endsWith('/' + sid));
        ws.dispatchEvent(new MessageEvent('message', {data: JSON.stringify({
            event: 'token.delta', turn_id: 'hidden-turn', content: ' before disconnect',
        })}));
        ws.close();
    }''', sid)
    expect(page.get_by_text(
        "visible-to-hidden still streaming old-session-only before disconnect", exact=True,
    )).to_be_visible()


def test_chinese_typing_catches_up_without_rebuilding_markdown(app):
    page, port, sid = app
    page.emulate_media(reduced_motion="reduce")
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "turn.start", turn_id="typing-turn", agent_id="dev")
    send_frame(page, sid, "token.delta", content="开头。")
    text = page.locator("[data-chat-scroll] .selectable").filter(has_text="开头。")
    expect(text).to_be_visible()
    # Hold only rAF deliveries. Let React and the browser perform a real paint
    # between steps; the presentation clock advances by exactly 16 ms per step.
    page.evaluate('''() => {
        const nextPaint = window.requestAnimationFrame.bind(window);
        const cancel = window.cancelAnimationFrame.bind(window);
        let time = performance.now();
        let serial = 0;
        const held = new Map();
        Object.defineProperty(performance, 'now', {configurable: true, value: () => time});
        window.requestAnimationFrame = fn => { held.set(--serial, fn); return serial; };
        window.cancelAnimationFrame = id => id < 0 ? held.delete(id) : cancel(id);
        window.stepTyping = async () => {
            time += 16;
            const tasks = [...held.values()];
            held.clear();
            tasks.forEach(fn => fn(time));
            await new Promise(resolve => nextPaint(resolve));
        };
    }''')
    page.emulate_media(reduced_motion="no-preference")
    caret = text.locator(".stream-typing-caret")
    expect(caret).to_be_visible()
    burst = "同一段回复会随着新文字到来逐渐加速。" * 5
    emoji = "👩‍💻"
    send_frame(page, sid, "token.delta", content=f"{emoji}**{burst}**")
    page.evaluate("window.stepTyping()")
    expect(text.locator("strong")).to_have_text(burst)
    result = text.evaluate('''async (root) => {
        const bold = root.querySelector('strong');
        const all = root.textContent;
        const graphemes = new Intl.Segmenter(undefined, {granularity: 'grapheme'});
        const count = value => [...graphemes.segment(value)].length;
        const visible = () => {
            const ink = CSS.highlights.get('ginno-typing-pending');
            const pending = ink ? [...ink].map(range => range.toString()).join('') : '';
            return count(all.slice(0, all.length - pending.length));
        };
        const samples = [visible()];
        for (let i = 1; i <= 50; i++) {
            await window.stepTyping();
            if (i % 3 === 0) samples.push(visible());
        }
        return {samples, total: count(all), end: visible(), sameNode: root.querySelector('strong') === bold};
    }''')
    print("typing glyphs every 48 ms:", result)
    first, second, third = result['samples'][:3]
    assert first == len("开头。") + 1  # the new emoji, following the already visible prefix
    assert third - second > second - first > 0
    assert result['samples'] == sorted(result['samples'])
    assert result['end'] == result['total'] and result['sameNode']
    expect(caret).to_be_visible()
    assert caret.evaluate('el => el.getAttribute("aria-hidden") === "true" && getComputedStyle(el).position === "absolute"')

    send_frame(page, sid, "token.delta", content="新的段落。" * 12)
    page.evaluate("window.stepTyping()")
    page.emulate_media(reduced_motion="reduce")
    expect(caret).to_be_hidden()
    assert page.evaluate("[...CSS.highlights.get('ginno-typing-pending')].every(range => range.collapsed)")
    page.emulate_media(reduced_motion="no-preference")
    send_frame(page, sid, "token.delta", content="正在写入的末尾。" * 12)
    page.evaluate("window.stepTyping()")
    send_frame(page, sid, "turn.stopped", turn_id="typing-turn")
    expect(page.locator(".stream-typing-caret")).to_have_count(0)
    expect(text).to_contain_text("正在写入的末尾。" * 12)
    assert not page.evaluate("CSS.highlights.has('ginno-typing-pending')")


def test_waiting_for_next_round_rotates_until_stream_resumes(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "waiting-phrase-fixture"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn, id="wait-tool", name="bash")
    expect(page.get_by_text("Waiting for the next round", exact=True)).to_have_count(0)
    send_frame(page, sid, "tool.end", turn_id=turn, id="wait-tool", name="bash", content="ok")
    expect(page.get_by_text("Waiting for the next round", exact=True)).to_be_visible()
    wait_phrase = page.get_by_text("Over to the model", exact=True)
    expect(wait_phrase).to_be_visible(timeout=9000)
    send_frame(page, sid, "token.delta", turn_id=turn, content="The next model output")
    expect(page.get_by_text("The next model output", exact=True)).to_be_visible()
    expect(wait_phrase).to_have_count(0)


@pytest.mark.parametrize("reconnect", [False, True], ids=["existing-socket", "reconnect"])
def test_composer_replaces_a_deleted_session_on_next_send(app, tmp_path, reconnect):
    page, port, default_sid = app
    root = tmp_path / "fixture-workspace"
    root.mkdir()
    folder_id = harness._api(port, "POST", "/api/folders", {"path": str(root), "access": "rw"})["folder"]["id"]
    session = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "To be removed in another window",
        "agent_id": "dev", "context_folders": [folder_id], "primary_folder": folder_id,
    })
    sid = session["id"]
    path = f"/api/sessions/{sid}"
    created = []
    page.on("request", lambda req: created.append(req.post_data_json)
            if req.method == "POST" and req.url.endswith("/api/sessions") else None)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    composer = page.locator("textarea").first
    prompt = "Only send this message once in the new conversation"
    composer.fill(prompt)
    with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/files")) as upload:
        page.locator('input[type="file"]').set_input_files({
            "name": "replacement-draft.txt", "mimeType": "text/plain", "buffer": b"Preserve this attachment",
        })
    attached_file = upload.value.json()["file"]
    expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()

    other = page.context.browser.new_page()
    try:
        deleted = other.request.delete(f"http://127.0.0.1:{port}{path}")
        assert deleted.ok and deleted.json()["removed"]
    finally:
        other.close()
    # A foreground refresh can learn about the deletion before the user sends.
    with page.expect_response(lambda res: res.url.endswith("/api/sessions?project_slug=default")):
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    if reconnect:
        page.evaluate('''sid => window.__transcriptTestSockets.find(ws =>
            new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN).close()''', sid)
        expect(page.get_by_text("The conversation was deleted.", exact=True)).to_be_visible(timeout=10000)
    assert created == []
    expect(composer).to_have_value(prompt)

    with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/sessions")) as response:
        composer.press("Enter")
    replacement = response.value.json()
    new_id = replacement["id"]
    assert new_id not in {sid, default_sid}
    assert replacement["context_folders"] == [folder_id]
    assert replacement["primary_folder"] == folder_id
    assert replacement["agent_id"] == session["agent_id"]
    assert replacement["provider"] == session["provider"] and replacement["model"] == session["model"]
    expect(page.locator("[data-chat-scroll]").get_by_text(prompt, exact=True)).to_have_count(1)
    page.wait_for_function('''async ([id, prompt, fileId]) => {
        const result = await fetch(`/api/sessions/${id}/history`);
        const body = await result.json();
        const messages = body.messages ?? [];
        const users = messages.filter(message => message.role === 'user');
        return users.length === 1 && users[0].blocks.some(block => block.text === prompt)
            && users[0].blocks.some(block => block.kind === 'file' && block.fileId === fileId)
            && messages.some(message => message.role === 'assistant');
    }''', arg=[new_id, prompt, attached_file["id"]])
    assert len(created) == 1
    assert page.request.get(f"http://127.0.0.1:{port}{path}").status == 404


def test_reconnect_after_deletion_does_not_replay_a_delivered_message(app):
    page, port, sid = app
    created = []
    page.on("request", lambda req: created.append(req.url)
            if req.method == "POST" and req.url.endswith("/api/sessions") else None)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    # The Runtime will receive the invoke, but the browser loses its receipt.
    page.evaluate('''sid => {
        const ws = window.__transcriptTestSockets.find(socket => new URL(socket.url).pathname.endsWith('/' + sid));
        const handle = ws.onmessage;
        ws.onmessage = event => {
            if (!['turn.start', 'message.end'].includes(JSON.parse(event.data).event)) handle.call(ws, event);
        };
    }''', sid)
    composer = page.locator("textarea").first
    composer.fill("Previously delivered message")
    composer.press("Enter")
    path = f"/api/sessions/{sid}"
    page.wait_for_function('''async path => {
        const body = await (await fetch(`${path}/history`)).json();
        return body.messages?.some(message => message.role === 'assistant');
    }''', arg=path)
    expect(page.get_by_label("Sending", exact=True)).to_be_visible()
    assert harness._api(port, "DELETE", path)["removed"]
    page.evaluate('''sid => window.__transcriptTestSockets.find(ws =>
        new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN).close()''', sid)
    expect(page.get_by_text("The conversation was deleted.", exact=True)).to_be_visible(timeout=10000)
    assert created == []
    assert harness._api(port, "GET", "/api/sessions?project_slug=default") == []

    # A notification or deep link to the old session only tells the user it is gone.
    another_window = page.context.browser.new_page()
    try:
        open_session(another_window, port, sid)
        expect(another_window.get_by_text("The conversation was deleted.", exact=True)).to_be_visible()
        assert harness._api(port, "GET", "/api/sessions?project_slug=default") == []
    finally:
        another_window.close()


def test_failed_replacement_preserves_the_message_for_retry(app):
    page, port, sid = app
    capture_socket(page)
    plans_path = f"/api/sessions/{sid}/plans"
    pending_plans = []
    page.route(f"**{plans_path}", lambda route: pending_plans.append(route))
    with page.expect_request(lambda req: req.url.endswith(plans_path)):
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    assert harness._api(port, "DELETE", f"/api/sessions/{sid}")["removed"]
    # A late plan load for the deleted session must leave the composer usable.
    with page.expect_response(lambda res: res.url.endswith(plans_path) and res.status == 404):
        pending_plans[0].continue_()
    prompt = "Keep my message if the new conversation cannot open"

    def fail_creation(route):
        if route.request.method == "POST":
            route.fulfill(status=503, json={"ok": False, "error": "Fixture unavailable"})
        else:
            route.continue_()

    endpoint = "**/api/sessions"
    page.route(endpoint, fail_creation)
    composer = page.locator("textarea").first
    composer.fill(prompt)
    composer.press("Enter")
    expect(page.get_by_text("Could not open a new conversation", exact=False)).to_be_visible()
    expect(page.get_by_text(prompt, exact=True)).to_have_count(1)
    assert harness._api(port, "GET", "/api/sessions?project_slug=default") == []

    page.unroute(endpoint, fail_creation)
    with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/sessions")) as created:
        page.get_by_role("button", name="Send failed, click to retry").click()
    new_id = created.value.json()["id"]
    page.wait_for_function('''async id => {
        const body = await (await fetch(`/api/sessions/${id}/history`)).json();
        return body.messages?.some(message => message.role === 'assistant');
    }''', arg=new_id)
    expect(page.get_by_text(prompt, exact=True)).to_have_count(1)
    assert [row["id"] for row in harness._api(port, "GET", "/api/sessions?project_slug=default")] == [new_id]
