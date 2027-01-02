"""Background task and plan updates stay visible as independent transcript rows.

Since 2026-11-25 (report fold, design A) a plan note is no longer a full card:
it folds into a 「执行过程」 group as one header line, with its text behind the
toggle. Background task bands are unchanged.
"""

import json
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
import test_packaged_ui_tasks_overview as harness
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from playwright.sync_api import expect, sync_playwright

from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.compaction import _copy_with_new_id
from ginno_runtime.goals import store as goal_store
from ginno_runtime.microcompact import CLEARED_TOOL_OUTPUT

pytestmark = pytest.mark.e2e


@pytest.fixture
def app(tmp_path, monkeypatch, request):
    language = getattr(request, "param", "en")
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {**settings, "language": language})
    harness._require_runtime()
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        session = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Transcript event rows",
        })
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.add_init_script(f"window.localStorage.setItem('ginno.language', '{language}')")
            try:
                yield page, port, session["id"]
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)


def open_session(page, port, sid):
    page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
    page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)


def save_messages(sid, messages):
    from _sidecar import require_test_home

    require_test_home()
    FileCheckpointer("default").put(
        {"configurable": {"thread_id": sid, "project_slug": "default"}},
        {
            "v": 4, "id": str(uuid.uuid4()), "ts": datetime.now(timezone.utc).isoformat(),
            "channel_values": {"messages": messages},
            "channel_versions": {"messages": 1}, "versions_seen": {},
            "updated_channels": ["messages"],
        },
        {"source": "loop", "step": 1, "parents": {}},
        {"messages": 1},
    )


@pytest.mark.parametrize(("app", "missing", "disconnected"), [
    ("en", "The file could not be found at its original location", "Could not connect to the Ginno runtime"),
    ("zh-CN", "原路径找不到文件", "无法连接 Ginno 运行时"),
], indirect=["app"])
def test_file_reference_shows_open_failure_and_can_retry(app, missing, disconnected, tmp_path):
    page, port, sid = app
    path = tmp_path.resolve() / "previously-attached-report.md"
    name = "Preview fixture report.md"
    save_messages(sid, [
        HumanMessage(id="file-reference-request", content="Please attach the report"),
        AIMessage(id="file-reference-response", content="Here is the report.", tool_calls=[{
            "name": "attach_ref", "id": "attach-report", "args": {
                "kind": "file", "name": name, "ref_id": str(path),
            },
        }]),
        ToolMessage(content="Attached", tool_call_id="attach-report"),
    ])
    endpoint = "**/api/files/ensure-registered"
    requests = []
    page.on("request", lambda req: requests.append(req.post_data_json)
            if req.url.endswith("/api/files/ensure-registered") else None)
    open_session(page, port, sid)
    chip = page.get_by_role("button", name=name, exact=True)
    icon = chip.locator('img[src*="/markdown."]')
    expect(icon).to_be_visible()
    icon.evaluate("img => img.decode()")
    assert icon.evaluate("img => img.naturalWidth > 0")
    with page.expect_response(lambda res: res.url.endswith("/api/files/ensure-registered")) as rejected:
        chip.press("Enter")
    assert rejected.value.json()["ok"] is False
    reason = page.get_by_role("alert").filter(has_text=missing)
    expect(reason).to_contain_text(name)
    expect(reason).to_contain_text(str(path))
    expect(chip).to_be_focused()

    page.route(endpoint, lambda route: route.abort("failed"), times=1)
    chip.click()
    expect(page.get_by_role("alert").filter(has_text=disconnected)).to_contain_text(name)
    assert len(requests) == 2

    path.write_text("# Recovered preview content", encoding="utf-8")
    chip.click()
    expect(page.get_by_role("heading", name="Recovered preview content", exact=True)).to_be_visible()
    assert requests == [{"session_id": sid, "path": str(path), "name": name}] * 3


def test_artifact_preview_explains_missing_file_record(app, tmp_path):
    from ginno_runtime.artifacts import add_artifact

    page, port, sid = app
    path = tmp_path / "unregistered-report.md"
    name = "Artifact without a file record"
    artifact = add_artifact("default", "file", name, str(path), sid)
    open_session(page, port, sid)
    row = page.get_by_text(name, exact=True)
    row.click()
    reason = page.get_by_role("alert").filter(has_text="No file record was found for this artifact")
    expect(reason).to_contain_text(name)
    expect(reason).to_contain_text(str(path))

    pattern = f"**/api/artifacts/{artifact['id']}/metadata?project_slug=default&include_schema=false"
    page.route(pattern, lambda route: route.abort("failed"), times=1)
    row.click()
    expect(page.get_by_role("alert").filter(has_text="Could not connect to the Ginno runtime")).to_contain_text(name)

    page.route(pattern, lambda route: route.fulfill(status=500, json={"detail": "fixture error"}), times=1)
    row.click()
    expect(page.get_by_role("alert").filter(has_text="Could not load the file record")).to_contain_text(name)


def test_mid_turn_compaction_notice_stays_out_of_transcript(app):
    page, port, sid = app
    summary_body = "summary-body-sentinel" * 9_000
    save_messages(sid, [
        HumanMessage(id="compact", content=f"[compact] 前段对话已压缩摘要（turn 中自动压缩）：\n{summary_body}"),
        HumanMessage(id="next-user", content="Continue after compaction"),
    ])
    open_session(page, port, sid)

    expect(page.get_by_text("Continue after compaction", exact=True)).to_be_visible(timeout=15_000)
    expect(page.get_by_text("Earlier conversation compacted into a summary")).to_have_count(0)
    expect(page.get_by_text("summary-body-sentinel", exact=False)).to_have_count(0)


@pytest.mark.parametrize("legacy", [False, True], ids=["compacted-with-metadata", "legacy"])
def test_task_and_plan_after_reload(app, legacy):
    page, port, sid = app
    title = "Transcript build receipt"
    log_text = "transcript-build-log-sentinel"
    task = HumanMessage(
        id="task-turn", content=(f'[task finished] "{title}" (t_audit1) exit 0 · ran 1s\n'
                                  f"--- tail ---\n{log_text}\n--- end ---\nFull log: /tmp/build.log"),
        additional_kwargs={"ginno_task_event": {"task": "t_audit1", "kind": "finished", "title": title, "exit": 0}},
    )
    plan = HumanMessage(
        id="plan-turn", content='<ginno_plan_update plan="pl_audit">Plan receipt sentinel</ginno_plan_update>',
        additional_kwargs={"ginno_subagent_result": "plan-pl_audit"},
    )
    if legacy:
        # Existing checkpoints written before the fix already lack additional_kwargs.
        task = HumanMessage(content=task.content, id="keep_legacy_task")
        plan = HumanMessage(content=plan.content, id="keep_legacy_plan")
    else:
        task, plan = _copy_with_new_id(task), _copy_with_new_id(plan)
    save_messages(sid, [task, plan])
    open_session(page, port, sid)

    expect(page.get_by_text(title, exact=True)).to_be_visible(timeout=15_000)
    task = page.locator('[data-task-receipt="bubble"]')
    expect(task).to_have_count(1)
    expect(task).to_contain_text("Completed")
    expect(task).to_contain_text("exit 0")
    fold = page.locator("[data-process-fold] > button")
    expect(fold).to_have_count(1)
    expect(fold).to_contain_text("1 plan updates")
    expect(page.get_by_text("Plan receipt sentinel", exact=True)).not_to_be_visible()
    fold.click()
    expect(page.get_by_text("Plan receipt sentinel", exact=True)).to_be_visible()
    expect(page.get_by_text("Plan status update", exact=True)).to_have_count(0)
    expect(page.get_by_text(log_text, exact=False)).not_to_be_visible()
    if legacy:
        page.locator("details", has_text=log_text).locator("summary").click()
        expect(page.get_by_text(log_text, exact=False)).to_be_visible()


def capture_socket(page):
    page.add_init_script('''
        window.__transcriptTestSockets = [];
        window.__transcriptProbedSockets = new WeakSet();
        const OriginalWebSocket = window.WebSocket;
        window.WebSocket = class extends OriginalWebSocket {
          constructor(...args) {
            super(...args);
            window.__transcriptTestSockets.push(this);
            this.addEventListener('message', event => {
              if (event.isTrusted && JSON.parse(event.data).event === 'turn.state') {
                window.__transcriptProbedSockets.add(this);
              }
            });
          }
        };
    ''')


def wait_for_session_socket(page, sid, *, require_turn_state=False):
    page.wait_for_function('''([sid, requireTurnState]) => window.__transcriptTestSockets.some(ws =>
        new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN &&
        (!requireTurnState || window.__transcriptProbedSockets.has(ws)))''',
        arg=[sid, require_turn_state],
    )


def reconnect_session_socket(page, sid):
    page.evaluate("""sid => window.__transcriptTestSockets.find(ws =>
        ws.readyState === WebSocket.OPEN && new URL(ws.url).pathname.endsWith('/' + sid)
    ).close()""", sid)
    wait_for_session_socket(page, sid, require_turn_state=True)


def send_frames(page, sid, *frames):
    page.evaluate('''([sid, frames]) => {
        const ws = window.__transcriptTestSockets.find(ws =>
            new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN);
        for (const frame of frames) {
            ws.dispatchEvent(new MessageEvent('message', {data: JSON.stringify(frame)}));
        }
    }''', [sid, frames])


def send_frame(page, sid, event, **payload):
    send_frames(page, sid, {"event": event, **payload})


def test_task_reply_stays_before_newer_turn_after_history_refresh(app):
    page, port, sid = app
    original = [HumanMessage(id="first", content="First request"), AIMessage(id="answer", content="Started")]
    save_messages(sid, original)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    expect(scroll.get_by_text("Started", exact=True)).to_be_visible()
    event = {"task": "t_5abced01", "kind": "finished", "title": "Build complete", "exit": 0}
    reply = "Verified the build"
    send_frame(page, sid, "turn.start", turn_id="wake", agent_id="dev", origin="task", task_events=[event])
    send_frame(page, sid, "token.delta", turn_id="wake", content=reply)
    send_frame(page, sid, "message.end", turn_id="wake", text=reply, origin="task")
    expect(scroll.get_by_text(reply, exact=True)).to_be_visible()
    receipt = HumanMessage(id="wake", content="done", additional_kwargs={"ginno_task_event": event})
    trigger = scroll.get_by_test_id("task-event-trigger-t_5abced01")

    def check_order():
        expect(trigger).to_have_count(1)
        answer = scroll.get_by_text(reply, exact=True)
        expect(answer).to_have_count(1)
        assert trigger.bounding_box()["y"] < answer.bounding_box()["y"]

    check_order()
    # A passive refresh may only see a prefix of the already delivered reply.
    # Compaction rewrites row IDs. Both the longer text and the leading receipt
    # must stay in this turn, even with a later question already present.
    for version, text in enumerate(("Verified", reply)):
        later = f"New answer {version}"
        save_messages(sid, [*original, _copy_with_new_id(receipt), AIMessage(id="report", content=text),
                            HumanMessage(id="later", content="Next question"), AIMessage(id="latest", content=later)])
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(scroll.get_by_text(later, exact=True)).to_be_visible(timeout=15_000)
        check_order()
        expect(scroll).to_have_text(re.compile(r"Build complete.*Verified the build.*Next question.*New answer", re.S))
    open_session(page, port, sid)
    expect(scroll.get_by_text("New answer 1", exact=True)).to_be_visible()
    check_order()


@pytest.fixture
def blocked_goal_reason(monkeypatch):
    reason = "The source report is missing. Attach a copy of the report."
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [{"name": "goal_update", "args": {"status": "blocked", "reason": reason}}]},
        {"content": "The goal is waiting for the report."},
    ]))
    return reason


@pytest.mark.parametrize("autonomous", [False, True], ids=["interactive", "autonomous"])
def test_goal_blocked_card_appears_live_and_can_resume(blocked_goal_reason, app, autonomous):
    page, port, sid = app
    page.set_viewport_size({"width": 1440 if autonomous else 390, "height": 720})
    path = f"/api/sessions/{sid}/goal"
    capture_socket(page)
    with page.expect_response(lambda response: response.url.endswith(path)) as initial:
        open_session(page, port, sid)
    assert initial.value.json()["goal"] is None
    wait_for_session_socket(page, sid, require_turn_state=True)

    objective = "Reconcile the source report"
    composer = page.locator("textarea").first
    if autonomous:
        goal = harness._api(port, "PUT", path, {"objective": objective})["goal"]
    else:
        # Seed after the socket connects so only the interactive turn can
        # report this blocker. The page relies on its live WebSocket event.
        goal = goal_store.create_goal("default", sid, objective)
        composer.fill("Check the report again")
        composer.press("Enter")
    reply = page.get_by_text("The goal is waiting for the report.", exact=True)
    expect(reply).to_be_visible()
    if autonomous:
        # Force the live → checkpoint handoff even on fast machines. Matching by
        # the goal turn ID must retire the temporary row, not append a second one.
        history_url = f"/api/sessions/{sid}/history?"
        with page.expect_response(lambda r: history_url in r.url and r.ok, timeout=10_000) as read:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        rows = read.value.json()["messages"]
        answer = next(row for row in rows if row["role"] == "assistant" and any(
            block.get("text") == "The goal is waiting for the report." for block in row["blocks"]
        ))
        expect(page.locator(f'[data-msg-id="{answer["id"]}"]').get_by_text(
            "The goal is waiting for the report.", exact=True,
        )).to_be_visible()
        expect(reply).to_have_count(1)
    saved = harness._api(port, "GET", path)["goal"]
    assert saved["status"] == "blocked"

    card = page.get_by_test_id("goal-blocked-card")
    expect(card).to_have_count(1)
    expect(card.get_by_role("heading", name="Goal blocked")).to_be_in_viewport()
    expect(card).to_contain_text(blocked_goal_reason)
    assert saved["blocked_reason"] == blocked_goal_reason

    composer.fill("I will attach a copy")
    card.get_by_role("button", name="Add details").press("Enter")
    expect(composer).to_be_focused()
    expect(composer).to_have_value("I will attach a copy")

    resume = card.get_by_role("button", name="Resume goal")
    resume_requests = []
    page.on("request", lambda request: resume_requests.append(request.post_data_json)
            if request.method == "PUT" and request.url.endswith(path) else None)
    rejected = []
    page.route(f"**{path}", lambda route: rejected.append(route), times=1)
    resume.press("Enter")
    expect(card.get_by_role("button", name="Resuming…")).to_be_disabled()
    assert len(rejected) == len(resume_requests) == 1
    rejected[0].fulfill(json={"ok": False, "error": "Temporary failure"})
    expect(card.get_by_role("alert").filter(has_text="Temporary failure")).to_be_visible()
    expect(resume).to_be_enabled()

    with page.expect_response(lambda response: response.request.method == "PUT" and response.url.endswith(path)) as resumed:
        resume.press("Enter")
    resumed_goal = resumed.value.json()["goal"]
    assert resumed_goal["status"] == "active"
    assert "blocked_reason" not in resumed_goal
    expect(card).to_have_count(0)
    expect(composer).to_have_value("I will attach a copy")
    assert resume_requests == [{"status": "active", "expected_goal_id": goal["goal_id"]}] * 2


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_goal_blocked_card_restores_legacy_goal_on_open(app):
    page, port, sid = app
    goal_store.create_goal("default", sid, "Review the imported spreadsheet")
    goal_store.update_status("default", sid, "blocked")
    open_session(page, port, sid)
    card = page.get_by_test_id("goal-blocked-card")
    expect(card).to_have_count(1)
    expect(card).to_contain_text("Review the imported spreadsheet")
    expect(card.get_by_role("heading", name="目标受阻")).to_be_visible()
    expect(card).to_contain_text("请查看最近一轮回复，确认继续目标需要哪些信息或操作。")
    expect(card.get_by_role("button", name="继续目标")).to_be_enabled()


@pytest.mark.parametrize("from_chat", [False, True], ids=["sidebar", "command"])
def test_dev_swap_failure_only_appears_in_the_app_panel(app, tmp_path, from_chat):
    page, port, sid = app
    log_line = "Dev-swap fixture compiler output"
    scripts = tmp_path / "swap-fixture" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "dev_swap.sh").write_text(
        'printf \'%s\\n\' \'[devswap-progress] {"run_id":"fixture-swap","stage":"unit","state":"running"}\'\n'
        f"printf '%s\\n' '{log_line}' >&2\nexit 1\n",
        encoding="utf-8",
    )
    save_messages(sid, [
        HumanMessage(id="swap-question", content="Earlier question"),
        AIMessage(id="swap-answer", content="Earlier answer"),
    ])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    expect(transcript.get_by_text("Earlier answer", exact=True)).to_be_visible()
    repo = str(scripts.parent)
    if from_chat:
        composer = page.locator("textarea").first
        composer.fill(f"/dev-swap {repo}")
        composer.press("Escape")
        composer.press("Enter")
    else:
        assert harness._api(port, "POST", "/api/devswap/start", {"repo": repo})["ok"]

    page.wait_for_function('''async () => {
        const { run } = await (await fetch('/api/devswap/progress')).json();
        return run?.run_id === 'fixture-swap' && run.state === 'fail';
    }''')
    expect(transcript.get_by_text(log_line, exact=False)).to_have_count(0)
    expect(transcript.get_by_test_id("devswap-result")).to_have_count(0)
    card = page.get_by_test_id("devswap-card")
    page.get_by_test_id("devswap-Card-root").locator(":scope > div").first.hover()
    card.get_by_role("button", name="logs (last 1 lines)", exact=True).click()
    expect(card.locator("pre")).to_have_text(log_line)

    # Older runtimes also emitted a trailing unstructured notice on session sockets.
    send_frame(page, sid, "notice", message=f"dev-swap failed (exit 1), nothing swapped:\n{log_line}")
    expect(transcript.get_by_text(log_line, exact=False)).to_have_count(0)
    history = harness._api(port, "GET", f"/api/sessions/{sid}/history")
    assert log_line not in json.dumps(history["messages"])

    send_frame(page, sid, "runtime.devswap_progress", run={
        "run_id": "fixture-rollback", "sid": sid, "stage": "finish", "state": "rolled_back",
    })
    expect(page.get_by_test_id("devswap-Card-root")).to_contain_text("Shell finish & verify")
    expect(transcript.get_by_test_id("devswap-result")).to_have_count(0)


def test_external_invoke_appears_live_and_composer_echo_is_deduplicated(app):
    from websockets.sync.client import connect

    page, port, sid = app
    save_messages(sid, [HumanMessage(id="earlier-turn", content="Earlier fixture message")])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    expect(transcript.get_by_text("Earlier fixture message", exact=True)).to_be_visible()
    page.evaluate('''sid => {
        window.__finishedTranscriptTurns = [];
        const ws = window.__transcriptTestSockets.find(socket =>
            new URL(socket.url).pathname.endsWith('/' + sid) && socket.readyState === WebSocket.OPEN);
        ws.addEventListener('message', ({data}) => {
            const frame = JSON.parse(data);
            if (frame.event === 'message.end') window.__finishedTranscriptTurns.push(frame.turn_id);
        });
    }''', sid)

    # The shim sends from a separate connection without using the composer.
    turn = "external-fixture-turn"
    prompt = "Message dispatched by the fixture shim"
    with connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", open_timeout=5) as sender:
        sender.send(json.dumps({"type": "invoke", "message": prompt, "turn_id": turn}))
        live_message = transcript.locator(f'[data-msg-id="{turn}"]')
        expect(live_message.get_by_text(prompt, exact=True)).to_be_visible()
        page.wait_for_function("turn => window.__finishedTranscriptTurns.includes(turn)", arg=turn)
        expect(live_message).to_have_count(1)
        while json.loads(sender.recv(timeout=5))["event"] != "session.activity.changed":
            pass

    composer_text = "Message sent from the desktop composer"
    composer = page.locator("textarea").first
    composer.fill(composer_text)
    composer.press("Enter")
    page.wait_for_function("window.__finishedTranscriptTurns.length >= 2")
    expect(transcript.get_by_text(composer_text, exact=True)).to_have_count(1)
    expect(live_message.get_by_text(prompt, exact=True)).to_be_visible()


@pytest.mark.parametrize(("app", "theme", "labels"), [
    ("en", "light", ("2 actions", "1 succeeded", "1 failed", "Command × 2")),
    ("zh-CN", "dark", ("共 2 项操作", "1 项成功", "1 项失败", "命令 × 2")),
], indirect=["app"])
def test_process_fold_shows_mixed_tool_outcomes_live_and_in_history(app, theme, labels):
    page, port, sid = app
    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)

    turn = "mixed-command-outcomes"
    outputs = {"successful-command": "[exit 0]\nFixture succeeded", "failed-command": "[exit 7]\nFixture failed"}
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    for call in outputs:
        send_frame(page, sid, "tool.start", turn_id=turn, id=call, name="bash")
    fold = page.locator("[data-process-fold]")
    title = fold.locator(":scope > button")
    expect(fold).to_have_attribute("data-operation-state", "running")
    send_frame(page, sid, "tool.end", turn_id=turn, id="failed-command", name="bash", content=outputs["failed-command"])
    expect(title.get_by_text(labels[2], exact=True)).to_be_visible()
    expect(title.get_by_text(labels[1], exact=True)).to_have_count(0)
    expect(fold).to_have_attribute("data-operation-state", "running")
    send_frame(page, sid, "tool.end", turn_id=turn, id="successful-command", name="bash", content=outputs["successful-command"])

    def expect_summary():
        expect(fold).to_have_attribute("data-operation-state", "failed")
        expect(title).to_have_attribute("aria-expanded", "false")
        for label in labels:
            expect(title.get_by_text(label, exact=True)).to_be_visible()

    expect_summary()
    fold.evaluate("el => { el.style.maxWidth = '240px'; }")
    # 固定单行头（2026-12-26 直播气泡稳定化）：窄宽不再换行，标签都在 DOM 里。
    narrow = title.bounding_box()
    assert narrow and narrow["height"] <= 34, narrow
    for label in labels[:3]:
        expect(title.get_by_text(label, exact=True)).to_have_count(1)
    title.press("Enter")
    expect(title).to_have_attribute("aria-expanded", "true")
    expect(fold.locator("button[data-reveal-record]")).to_have_count(2)
    expect(fold.locator('[data-operation-state="failed"] button[data-reveal-record]')).to_have_count(1)

    save_messages(sid, [
        HumanMessage(id="mixed-tool-question", content="Run two commands"),
        AIMessage(id="mixed-tool-reply", content="", tool_calls=[
            {"id": call, "name": "bash", "args": {"command": "fixture " + call}} for call in outputs
        ]),
        *(ToolMessage(tool_call_id=call, content=content) for call, content in outputs.items()),
        AIMessage(id="mixed-tool-summary", content="Both commands have returned."),
    ])
    open_session(page, port, sid)
    expect_summary()



@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_process_fold_combines_code_mode_and_tool_counts(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "mixed-code-mode-and-tools"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    for index, name in enumerate(("use_skill", "bash", "repl", "repl", "repl")):
        metadata = {"executionMode": "code_mode", "codeMode": {
            "runId": f"code-mode-{index}", "revision": 1, "innerCount": index, "detailAvailable": False,
        }} if name == "repl" else {}
        send_frame(page, sid, "tool.end", turn_id=turn, id=f"tool-{index}", name=name, content="Fixture", **metadata)
    summary = page.locator("[data-process-fold] > button")
    expect(summary).to_contain_text("已完成 5 项操作")
    stats = summary.locator("[data-process-stats]")
    expect(stats).to_have_text("使用技能 × 1 · 命令 × 1 · Code Mode × 3")
    page.locator("[data-process-fold]").evaluate("el => { el.style.maxWidth = '240px'; }")
    # 固定单行头：stats 在按钮内右对齐，超宽截断而不是换行撑高。
    assert stats.evaluate("""el => {
        const bounds = el.getBoundingClientRect();
        const button = el.closest('button').getBoundingClientRect();
        return bounds.right <= button.right && button.right - bounds.right <= 12;
    }""")
    assert summary.bounding_box()["height"] <= 34
    summary.press("Enter")
    rows = page.locator("[data-code-mode-run] > button")
    expect(rows).to_have_count(3)
    for row in rows.all():
        expect(row).not_to_contain_text("内置调用")
        expect(row).to_have_attribute("aria-expanded", "false")


@pytest.mark.parametrize("finish", ["done", "reconnect", "live"])
def test_compaction_queues_messages_until_idle(app, finish):
    page, port, sid = app
    sent = []
    page.on("websocket", lambda socket: socket.on("framesent", lambda frame: sent.append(json.loads(frame))))
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    composer = page.locator("[data-chat-composer] textarea")
    queue = page.get_by_role("button", name="Queue message", exact=True)
    if finish == "live":
        page.set_viewport_size({"width": 390, "height": 800})
        send_frame(page, sid, "turn.start", turn_id="original", agent_id="dev")
        send_frame(page, sid, "token.delta", turn_id="original", content="Current reply")
    send_frame(page, sid, "context.compacting", stage="summarizing", started_at=10)
    composer.fill("Take this back")
    composer.press("Enter")
    expect(composer).to_have_value("")
    expect(page.get_by_text("Queued to send (1)", exact=True)).to_be_visible()
    composer.press("ArrowUp")
    expect(composer).to_have_value("Take this back")
    composer.fill("First queued message")
    composer.press("Enter")
    send_frame(page, sid, "context.compacting", stage="writing", started_at=10)
    composer.fill("Second queued message")
    expect(queue).to_be_in_viewport()
    if finish == "live":
        expect(page.get_by_role("button", name="Stop", exact=True)).to_be_in_viewport()
    queue.click()
    expect(page.get_by_text("Queued to send (2)", exact=True)).to_be_visible()
    composer.fill("Unsent draft")
    send_frame(page, sid, "context.compacting", stage="done", started_at=5)
    expect(queue).to_be_visible()
    assert not any(frame.get("type") in ("invoke", "steer", "steer.recall") for frame in sent)
    if finish == "reconnect":
        reconnect_session_socket(page, sid)
    else:
        send_frame(page, sid, "context.compacting", stage="done", started_at=10)
        if finish == "live":
            expect(page.get_by_text("Queued to send (2)", exact=True)).to_be_visible()
            assert not any(frame.get("type") in ("invoke", "steer") for frame in sent)
            send_frame(page, sid, "message.end", turn_id="original")
    transcript = page.locator("[data-chat-scroll]")
    for text in ["First queued message", "Second queued message"]:
        expect(transcript.get_by_text(text, exact=True)).to_be_visible(timeout=12000)
    assert [frame.get("message") for frame in sent if frame.get("type") in ("invoke", "steer")] == [
        "First queued message", "Second queued message",
    ]
    expect(composer).to_have_value("Unsent draft")


def test_compaction_queue_remove_and_stop_restore_draft(app):
    page, port, sid = app
    sent = []
    page.on("websocket", lambda socket: socket.on("framesent", lambda frame: sent.append(json.loads(frame))))
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    composer = page.locator("[data-chat-composer] textarea")
    send_frame(page, sid, "turn.start", turn_id="original", agent_id="dev")
    send_frame(page, sid, "context.compacting", stage="summarizing")
    composer.fill("Drop this one")
    composer.press("Enter")
    composer.fill("Keep this one")
    composer.press("Enter")
    remove = page.get_by_role("button", name="Remove pending message")
    expect(remove).to_have_count(2)
    remove.first.click()
    expect(remove).to_have_count(1)
    composer.fill("Editing")
    send_frame(page, sid, "turn.stopped", turn_id="original")
    send_frame(page, sid, "context.compacting", stage="done")
    expect(composer).to_have_value("Keep this one\nEditing")
    expect(remove).to_have_count(0)
    assert not any(frame.get("type") in ("invoke", "steer", "steer.recall") for frame in sent)


@pytest.mark.parametrize(("app", "method", "loading_label", "error_label", "retry_label", "empty_label"), [
    ("en", "keyboard", "Loading conversation history…", "Could not load conversation history (HTTP 503).",
     "Retry loading history", "Start the conversation"),
    ("zh-CN", "click", "正在加载会话历史…", "无法加载会话历史（HTTP 503）。", "重试加载历史", "开始对话"),
], indirect=["app"], ids=["keyboard-en", "click-zh-CN"])
def test_cold_history_503_can_retry_in_place(app, method, loading_label, error_label, retry_label, empty_label):
    page, port, sid = app
    messages = [
        HumanMessage(id="cold-user-1", content="First saved question"),
        AIMessage(id="cold-assistant-1", content="First saved response"),
        HumanMessage(id="cold-user-2", content="Second saved question"),
        AIMessage(id="cold-assistant-2", content="Second saved response"),
    ]
    expected = {message.id: message.content for message in messages}
    save_messages(sid, messages)
    path = f"/api/sessions/{sid}/history?turns=40"
    oracle = harness._api(port, "GET", path)
    assert [row["id"] for row in oracle["messages"]] == list(expected)
    requests = []
    held = []
    history_path = f"/api/sessions/{sid}/history"
    page.on("request", lambda req: requests.append(req.url) if history_path in req.url else None)
    page.route("**" + path, lambda route: held.append(route), times=1)
    capture_socket(page)
    with page.expect_request(lambda req: req.url.endswith(path)):
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    transcript = page.locator("[data-chat-scroll]")
    empty = transcript.get_by_text(empty_label, exact=False)
    loading = transcript.get_by_role("status").filter(has_text=loading_label)
    loading_before_response = loading.is_visible()
    empty_before_response = empty.is_visible()
    assert len(held) == 1 and len(requests) == 1
    with page.expect_response(lambda res: res.url.endswith(path)) as failed:
        held[0].fulfill(status=503, json={"detail": "Temporary fixture outage"})
    assert failed.value.status == 503

    reason = transcript.get_by_role("alert").filter(has_text=error_label)
    retry = transcript.get_by_role("button", name=retry_label, exact=True)
    # The baseline displays its empty-session prompt before and after the 503.
    # Print the DOM observations before waiting for the new recovery controls.
    if empty_before_response:
        expect(empty).to_be_visible()
        print(json.dumps({"phase": "before-retry", "status": failed.value.status,
                          "saved_rows": len(oracle["messages"]), "empty_visible": empty.is_visible(),
                          "visible_history_rows": transcript.locator("[data-msg-id]").count(),
                          "alerts": reason.count(), "retry_buttons": retry.count()}))
    expect(reason).to_be_visible()
    assert loading_before_response and not empty_before_response
    expect(loading).to_have_count(0)
    expect(empty).to_have_count(0)

    # The socket can still update this session while history is unavailable.
    live_title = "Live receipt during history outage"
    send_frame(page, sid, "steer.absorbed", steer_id="history-live-receipt",
               task={"task": "t_history", "kind": "finished", "title": live_title, "exit": 0})
    live = transcript.get_by_text(live_title, exact=True)
    expect(live).to_be_visible()
    expect(reason).to_be_visible()

    transcript.focus()
    page.keyboard.press("Tab")
    expect(retry).to_be_focused()
    with page.expect_response(lambda res: res.url.endswith(path)) as recovered:
        if method == "keyboard":
            page.keyboard.press("Enter")
        else:
            retry.click()
    assert recovered.value.ok
    assert recovered.value.json() == oracle
    for row_id, text in expected.items():
        expect(transcript.locator(f'[data-msg-id="{row_id}"]').get_by_text(text, exact=True)).to_be_visible()
    expect(live).to_be_visible()
    expect(empty).to_have_count(0)
    expect(reason).to_have_count(0)
    expect(retry).to_have_count(0)
    assert len(requests) == 2
    print(json.dumps({"phase": "recovered", "input": method, "statuses": [503, recovered.value.status],
                      "history_requests": len(requests), "saved_rows": list(expected), "live_retained": True}))


@pytest.mark.parametrize(("failure", "error_label"), [
    ("connection", "Could not connect to the Ginno runtime to load conversation history."),
    ("invalid", "The Ginno runtime returned an invalid conversation history response."),
    ("rejected", "The Ginno runtime returned an invalid conversation history response."),
], ids=["connection", "invalid-envelope", "rejected-envelope"])
def test_cold_history_failure_stays_with_its_session(app, tmp_path, failure, error_label):
    page, port, sid = app
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Empty history control",
    })["id"]
    save_messages(sid, [HumanMessage(id="isolated-user", content="Only in the failed session")])
    path = f"/api/sessions/{sid}/history?turns=40"
    empty_path = f"/api/sessions/{other}/history?turns=40"
    requests = []
    held = []
    page.on("request", lambda req: requests.append(req.url.split(f"127.0.0.1:{port}", 1)[1])
            if req.url.endswith((path, empty_path)) else None)
    page.route("**" + path, lambda route: held.append(route), times=1)
    with page.expect_request(lambda req: req.url.endswith(path)):
        open_session(page, port, sid)
    transcript = page.locator("[data-chat-scroll]")
    loading = transcript.get_by_text("Loading conversation history…", exact=True)
    empty = transcript.get_by_text("Start the conversation", exact=False)
    reason = transcript.get_by_role("alert").filter(has_text=error_label)
    row = transcript.locator('[data-msg-id="isolated-user"]')
    expect(loading).to_be_visible()
    with page.expect_response(lambda res: res.url.endswith(empty_path)) as other_history:
        page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
    assert other_history.value.ok and other_history.value.json()["messages"] == []
    expect(empty).to_be_visible()

    # Re-enter with the original request still held. Only one request may be in flight.
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
    expect(loading).to_be_visible()
    expect(empty).to_have_count(0)
    page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
    expect(empty).to_be_visible()
    assert len(held) == 1
    event = "requestfailed" if failure == "connection" else "requestfinished"
    with page.expect_event(event, predicate=lambda req: req.url.endswith(path)):
        if failure == "connection":
            held[0].abort("failed")
        elif failure == "invalid":
            held[0].fulfill(json={"ok": True, "messages": []})
        else:
            held[0].fulfill(json={**harness._api(port, "GET", path), "ok": False, "messages": []})
    expect(empty).to_be_visible()
    expect(reason).to_have_count(0)
    expect(row).to_have_count(0)
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
    expect(reason).to_be_visible()
    expect(empty).to_have_count(0)
    transcript.get_by_role("button", name="Retry loading history", exact=True).click()
    expect(row.get_by_text("Only in the failed session", exact=True)).to_be_visible()
    page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
    expect(empty).to_be_visible()
    expect(row).to_have_count(0)
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
    expect(row.get_by_text("Only in the failed session", exact=True)).to_be_visible()
    expect(reason).to_have_count(0)
    assert requests == [path, empty_path, path]


def test_cold_history_keeps_one_parked_question_during_socket_replay(app):
    page, port, sid = app
    title = "Choose an option for the history race"
    options = ["First choice", "Second choice"]
    save_messages(sid, [
        HumanMessage(id="race-user", content="History question race"),
        AIMessage(id="race-assistant", content="", tool_calls=[{
            "name": "ask_user", "id": "race-question", "args": {"question": title, "options": options},
        }]),
    ])
    path = f"/api/sessions/{sid}/history?turns=40"
    held = []
    page.route("**" + path, lambda route: held.append(route), times=1)
    capture_socket(page)
    with page.expect_request(lambda req: req.url.endswith(path)):
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "user.question", turn_id="race-user", id="race-question", question=title, options=options)
    transcript = page.locator("[data-chat-scroll]")
    # The answerable card lives in the composer. The transcript owns the
    # waiting marker, which must be adopted by the persisted assistant row.
    question = page.get_by_text(title, exact=True)
    editor = page.locator('[data-question-composer="single"]')
    expect(editor.get_by_text(title, exact=True)).to_be_visible()
    expect(question).to_have_count(1)
    expect(transcript.locator('[data-msg-id="race-assistant"]')).to_have_count(0)
    held[0].continue_()
    marker = "Waiting for your answer below"
    replay = transcript.locator('[data-msg-id="race-assistant"]').get_by_text(marker, exact=True)
    expect(replay).to_be_visible()
    expect(question).to_have_count(1)
    send_frame(page, sid, "user.question", turn_id="race-user", id="race-question", question=title, options=options)
    expect(question).to_have_count(1)
    expect(transcript.get_by_text(marker, exact=True)).to_have_count(1)
    expect(editor.get_by_role("button", name=options[0])).to_be_enabled()


def test_cold_history_adopts_the_subagent_turn_already_streaming(app, tmp_path):
    page, port, _ = app
    from playwright.sync_api import expect

    sid = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Subagent reconnect", "type": "subagent",
    })["id"]
    turn = "12345678-history-race"
    save_messages(sid, [
        HumanMessage(id=turn, content="Subagent task"),
        AIMessage(id="saved-assistant", content="Saved commentary"),
    ])
    path = f"/api/sessions/{sid}/history?turns=40"
    held = []
    page.route("**" + path, lambda route: held.append(route), times=1)
    capture_socket(page)
    with page.expect_request(lambda req: req.url.endswith(path)):
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "tool.start", turn_id=turn, id="live-tool", name="bash")
    send_frame(page, sid, "tool.end", turn_id=turn, id="live-tool", name="bash", content="[exit 0] Streamed tool result")
    transcript = page.locator("[data-chat-scroll]")
    chip = transcript.locator('[data-find-row]').filter(
        has=page.locator('[data-message-bubble="assistant"]')
    ).get_by_role("button", name="#12345678", exact=True)
    expect(chip).to_have_count(1)
    held[0].continue_()
    bubble = transcript.locator('[data-msg-id="saved-assistant"]')
    expect(bubble.get_by_text("Saved commentary", exact=True)).to_be_visible()
    expect(chip).to_have_count(1, timeout=2500)
    send_frame(page, sid, "token.delta", turn_id=turn, content="Later live commentary")
    expect(bubble.get_by_text("Later live commentary", exact=True)).to_be_visible()
    fold = bubble.locator("[data-process-fold] > button[aria-expanded=false]")
    if fold.count():
        fold.click()
    tool = bubble.locator('button[title^="bash —"]')
    expect(tool).to_have_count(1)
    if tool.get_attribute("aria-expanded") == "false":
        tool.click()
    expect(bubble.get_by_text("Streamed tool result", exact=False)).to_be_visible()


def test_mid_turn_reports_interleave_with_tools(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "live-report-order"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn, id="first", name="bash")
    send_frame(page, sid, "subagent.status", parent_session_id=sid, session_id="child-1",
               status="done", result_summary="report body")
    send_frame(page, sid, "tool.end", turn_id=turn, id="first", name="bash", content="ok")
    send_frame(page, sid, "steer.absorbed", turn_id=turn, steer_id="receipt",
               text=('<ginno_subagent_result session="child-1">report body</ginno_subagent_result>'
                     '<ginno_plan_update plan="pl_live">- [done] it_1 task</ginno_plan_update>'))
    send_frame(page, sid, "tool.start", turn_id=turn, id="second", name="bash")
    page.locator("[data-process-live] > button").click()
    detail = page.locator("[data-process-detail]")
    records = detail.locator('[data-tool-row], [data-testid="subagent-result-card"], [data-testid="plan-update-row"]')
    expect(records).to_have_count(4)
    assert records.evaluate_all("els => els.map(el => el.dataset.testid || 'tool')") == [
        "tool", "subagent-result-card", "plan-update-row", "tool",
    ]


def test_independent_event_rows_from_stream(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.locator("[data-chat-scroll]").get_by_text("Start the conversation", exact=False)).to_be_visible()
    send_frame(page, sid, "steer.absorbed", steer_id="bg-fixture",
               task={"task": "t_live", "kind": "finished", "title": "Live background receipt", "exit": 0})
    send_frame(page, sid, "steer.absorbed", steer_id="plan-fixture",
               text='<ginno_plan_update plan="pl_live">Live system plan receipt</ginno_plan_update>')
    send_frame(page, sid, "turn.start", turn_id="turn-fixture", agent_id="dev",
               text='<ginno_plan_update plan="pl_wake">Live wake plan receipt</ginno_plan_update>')

    expect(page.get_by_text("Live background receipt", exact=True)).to_be_visible()
    fold = page.locator("[data-process-fold] > button")
    expect(fold).to_have_count(1)
    expect(fold).to_contain_text("2 plan updates")
    expect(page.get_by_text("Live system plan receipt", exact=True)).not_to_be_visible()
    fold.click()
    expect(page.get_by_text("Live system plan receipt", exact=True)).to_be_visible()
    expect(page.get_by_text("Live wake plan receipt", exact=True)).to_be_visible()
    expect(page.get_by_text("Plan status update", exact=True)).to_have_count(0)


@pytest.mark.parametrize("surface", ["main", "pin"])
def test_worker_assignment_keeps_its_turn_position_live_and_on_reload(app, surface):
    from ginno_runtime.server_shared import steer_messages
    from ginno_runtime.worker_bus.deliver import build_assign_text

    page, port, sid = app
    sender = "Product & QA"
    first_goal = "Verify the in-progress playback test. " + "Keep the original sample and validate seeking. " * 9
    second_goal = "Start a separate verification of download behavior. " + "Record the actual outcome. " * 9
    constraints = "Use only the isolated fixture workspace."
    acceptance = "Report the case IDs and the result."
    mid_task = build_assign_text("source-fixture", sender, first_goal, constraints, acceptance)
    wake_task = build_assign_text("source-fixture", sender, second_goal, constraints, acceptance)
    before = "The playback baseline passed."
    after = "I will verify seeking next."
    wake_reply = "Starting the new download check."
    turn = "assignment-busy-turn"
    next_turn = "assignment-wake-turn"
    steer_id = "worker-fixture-steer"
    user = HumanMessage(id=turn, content="Run the file preview check.")
    save_messages(sid, [user])
    capture_socket(page)
    if surface == "pin":
        page.set_viewport_size({"width": 420, "height": 540})
        page.emulate_media(color_scheme="light", reduced_motion="reduce")
        page.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
        page.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
    else:
        page.set_viewport_size({"width": 900, "height": 650})
        open_session(page, port, sid)
    expect(page.get_by_text(user.content, exact=True)).to_be_visible()
    wait_for_session_socket(page, sid, require_turn_state=True)

    steering = page.locator('[data-worker-assignment="steering"]')
    independent = page.locator('[data-worker-assignment="bubble"]')
    host_selector = ".pin-compact" if surface == "pin" else "[data-find-row]"

    def assert_order(first, second):
        assert first.evaluate("(el, next) => !!(el.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING)",
                              second.element_handle())

    def assert_placement(with_wake=False):
        expect(steering).to_have_count(1)
        host = page.locator(host_selector).filter(has=page.get_by_text(before, exact=True))
        expect(host.locator('[data-worker-assignment="steering"]')).to_have_count(1)
        continuation = host.get_by_text(after, exact=True)
        expect(continuation).to_be_visible()
        assert_order(host.get_by_text(before, exact=True), steering)
        assert_order(steering, continuation)
        expect(independent).to_have_count(int(with_wake))
        if with_wake:
            expect(independent).to_contain_text("Cross-session task")
            reply = page.get_by_text(wake_reply, exact=True)
            expect(reply).to_be_visible()
            expect(host.get_by_text(wake_reply, exact=True)).to_have_count(0)
            assert_order(continuation, independent)
            assert_order(independent, reply)
        expect(page.get_by_text("<ginno_worker_assign", exact=False)).to_have_count(0)

    def assert_disclosure(card, goal):
        button = card.get_by_role("button", name=f"From {sender}", exact=False)
        expect(button).to_have_attribute("aria-expanded", "false")
        expect(button.locator(".line-clamp-2")).to_have_css("-webkit-line-clamp", "2")
        expect(card.get_by_text(constraints, exact=True)).to_be_hidden()
        button.press("Enter")
        expect(button).to_have_attribute("aria-expanded", "true")
        expect(button).to_be_focused()
        expect(card.get_by_text(goal.strip(), exact=True)).to_be_visible()
        expect(card.get_by_text(constraints, exact=True)).to_be_visible()
        expect(card.get_by_text(acceptance, exact=True)).to_be_visible()
        button.press("Space")
        expect(button).to_have_attribute("aria-expanded", "false")
        assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")

    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id=turn, content=before)
    for _ in range(2):
        send_frame(page, sid, "steer.absorbed", turn_id=turn, steer_id=steer_id, text=mid_task, origin="worker")
    send_frame(page, sid, "token.delta", turn_id=turn, content=after)
    assert_placement()
    expect(steering).to_contain_text("Task added to this turn")
    assert_disclosure(steering, first_goal)

    history = [
        user, AIMessage(id="assistant-before", content=before),
        *steer_messages([{"steer_id": steer_id, "text": mid_task, "turn_id": turn, "origin": "worker"}]),
        AIMessage(id="assistant-after", content=after),
    ]
    save_messages(sid, history)
    send_frame(page, sid, "message.end", turn_id=turn)
    send_frame(page, sid, "turn.start", turn_id=next_turn, agent_id="dev", text=wake_task)
    send_frame(page, sid, "token.delta", turn_id=next_turn, content=wake_reply)
    assert_placement(with_wake=True)
    assert_disclosure(independent, second_goal)

    save_messages(sid, [*history, HumanMessage(id=next_turn, content=wake_task),
                        AIMessage(id="assistant-wake", content=wake_reply)])
    if surface == "pin":
        page.reload(wait_until="load")
    else:
        open_session(page, port, sid)
    assert_placement(with_wake=True)
    assert_disclosure(steering, first_goal)
    assert_disclosure(independent, second_goal)


def dismiss_notice(notice):
    notice.hover()
    notice.get_by_role("button", name="Dismiss", exact=True).click(timeout=5_000)
    expect(notice).to_have_count(0)


def test_context_update_is_a_transient_notice_not_a_transcript_row(app):
    page, port, sid = app
    save_messages(sid, [HumanMessage(id="initial", content="Context notice test")])
    capture_socket(page)
    open_session(page, port, sid)
    expect(page.get_by_text("Context notice test", exact=True)).to_be_visible()
    wait_for_session_socket(page, sid, require_turn_state=True)

    send_frame(page, sid, "context.updated", changes=[
        {"section": "files", "summary": "First context change"},
        {"section": "files", "summary": "Second context change"},
    ])
    notice = page.get_by_role("status").filter(has_text="First context change")
    expect(notice).to_contain_text("Second context change")
    expect(page.locator("[data-chat-scroll]").get_by_text("First context change", exact=False)).to_have_count(0)
    dismiss_notice(notice)
    expect(page.get_by_text("First context change", exact=False)).to_have_count(0)


@pytest.mark.parametrize("pin", [False, True], ids=["main", "pin"])
def test_compaction_completion_is_activity_only_live_and_after_reload(app, pin):
    from ginno_runtime.context_activity import record

    page, port, sid = app
    msg = "No compaction notice inside the transcript"
    save_messages(sid, [HumanMessage(id="initial", content=msg)])
    capture_socket(page)
    if pin:
        page.set_viewport_size({"width": 420, "height": 540})
        page.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
        page.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
    else:
        open_session(page, port, sid)
    expect(page.get_by_text(msg, exact=True)).to_be_visible()
    wait_for_session_socket(page, sid, require_turn_state=False)
    assert page.get_by_test_id("context-activity-unread").count() == 0
    entry = {"id": "compaction:compact-1", "kind": "compaction", "count": 639}
    activity = record("default", sid, [entry])
    send_frame(page, sid, "context.compacted", turn_id="compact-1", compacted_messages=639, activity=activity)
    expect(page.get_by_test_id("context-activity-unread")).to_be_visible()
    expect(page.get_by_text("Conversation compacted", exact=False)).to_have_count(0)
    ring = page.get_by_test_id("context-activity-button")
    ring.click()
    entries = page.get_by_test_id("context-activity-entry")
    expect(entries).to_have_count(1)
    expect(entries.get_by_role("heading", name="Conversation compacted", exact=True)).to_be_visible()
    expect(entries).to_contain_text("Replaced 639 older messages with a summary.")
    page.keyboard.press("Escape")
    expect(page.get_by_text("Conversation compacted", exact=False)).to_have_count(0)
    # Older runtime frames replayed without an activity payload share the same ID.
    send_frame(page, sid, "context.compacted", turn_id="compact-1", compacted_messages=639)
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
    page.reload()
    expect(page.get_by_text(msg, exact=True)).to_be_visible()
    expect(page.get_by_text("Conversation compacted", exact=False)).to_have_count(0)
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
    ring.click()
    expect(entries).to_have_count(1)
    expect(entries).to_contain_text("Replaced 639 older messages")


@pytest.mark.parametrize(("app", "pin", "role_title", "mcp_title"), [
    ("zh-CN", False, "可用工具数量变化", "MCP 工具已更新"),
    ("en", True, "Available tool count changed", "MCP tools updated"),
], indirect=["app"])
def test_tool_changes_stay_in_context_activity(app, pin, role_title, mcp_title):
    from ginno_runtime.context_activity import record

    page, port, sid = app
    message = "Tool activity fixture"
    save_messages(sid, [
        HumanMessage(id="legacy-tools", content="[world state update]\n"
            "- 你在当前角色下的可用工具数量变化：24 → 51。\n- MCP 工具已更新：0 → 27 个。"),
        HumanMessage(id="tool-activity-question", content=message),
    ])
    capture_socket(page)
    if pin:
        page.set_viewport_size({"width": 420, "height": 540})
        page.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
        page.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
    else:
        open_session(page, port, sid)
    expect(page.get_by_text(message, exact=True)).to_be_visible()
    wait_for_session_socket(page, sid, require_turn_state=True)

    ring = page.get_by_test_id("context-activity-button")
    panel = page.get_by_test_id("context-activity-panel")
    entries = panel.get_by_test_id("context-activity-entry")
    count_changes = ("24 → 51", "0 → 27", "51 → 154", "0 → 103")
    expect(page.get_by_test_id("context-activity-unread")).to_be_visible()
    for change in count_changes[:2]:
        expect(page.get_by_text(change, exact=False)).to_have_count(0)

    send_frame(page, sid, "context.updated", turn_id="tool-change", activity=[], changes=[
        {"section": "agent", "summary": "Available tool count in your current role changed: 51 → 154."},
        {"section": "mcp", "summary": "MCP tools updated: 0 → 103."},
    ])
    activity = record("default", sid, [
        {"id": "world:tool-change:role_tools", "kind": "role_tools", "previous_count": 51, "count": 154},
        {"id": "world:tool-change:mcp_tools", "kind": "mcp_tools", "previous_count": 0, "count": 103},
    ])
    send_frame(page, sid, "context.updated", turn_id="tool-change", activity=activity, changes=[])
    for change in count_changes[2:]:
        expect(page.get_by_text(change, exact=False)).to_have_count(0)

    ring.click()
    expect(entries).to_have_count(4)
    expect(entries.get_by_role("heading", name=role_title, exact=True)).to_have_count(2)
    expect(entries.get_by_role("heading", name=mcp_title, exact=True)).to_have_count(2)
    for change in count_changes:
        expect(entries.filter(has_text=change)).to_have_count(1)
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)

    page.reload()
    expect(page.get_by_text(message, exact=True)).to_be_visible()
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
    ring.click()
    expect(entries).to_have_count(4)
    for change in count_changes:
        expect(entries.filter(has_text=change)).to_have_count(1)
    if not pin:
        page.keyboard.press("Escape")
        find_in_session(page, "24 → 51")
        expect(page.get_by_text("无命中", exact=True)).to_be_visible()


@pytest.mark.parametrize("from_live", [False, True], ids=["history", "live-to-history"])
def test_activity_is_read_once_after_history_reconciliation(app, from_live):
    page, port, sid = app
    saved = [
        HumanMessage(id="initial", content="Reconcile the transcript"),
        AIMessage(id="tool-request", content="", tool_calls=[{"name": "bash", "args": {}, "id": "call-1"}]),
        ToolMessage(id="tool-result", name="bash", tool_call_id="call-1", content=CLEARED_TOOL_OUTPUT),
        AIMessage(id="reply", content="Saved reply before reconciliation"),
    ]
    save_messages(sid, saved[:1] if from_live else saved)
    capture_socket(page)
    open_session(page, port, sid)
    initial_text = "Reconcile the transcript" if from_live else "Saved reply before reconciliation"
    expect(page.get_by_text(initial_text, exact=True)).to_be_visible()
    wait_for_session_socket(page, sid, require_turn_state=True)
    if from_live:
        save_messages(sid, saved)
        history = harness._api(port, "GET", f"/api/sessions/{sid}/history")
        notice_id = history["context_activity"][0]["id"]
        send_frame(page, sid, "context.microcompacted", cleared_tool_outputs=1, notice_id=notice_id)
    ring = page.get_by_test_id("context-activity-button")
    expect(page.get_by_test_id("context-activity-unread")).to_be_visible()
    ring.click()
    entries = page.get_by_test_id("context-activity-entry")
    expect(entries).to_have_count(1)
    page.keyboard.press("Escape")
    expect(ring).to_be_focused()

    send_frame(page, sid, "turn.start", turn_id="probe-turn", agent_id="dev")
    save_messages(sid, [*saved, HumanMessage(id="new-history", content="Restored by history reconciliation")])
    with page.expect_response(lambda response: f"/api/sessions/{sid}/history?turns=" in response.url) as restored:
        send_frame(page, sid, "turn.state", running=False)
    assert restored.value.ok
    expect(page.get_by_text("Restored by history reconciliation", exact=True)).to_be_visible()
    notice = restored.value.json()["context_activity"][0]
    send_frame(page, sid, "context.microcompacted", cleared_tool_outputs=1, notice_id=notice["id"])
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
    ring.click()
    expect(entries).to_have_count(1)
    page.keyboard.press("Escape")
    page.reload()
    expect(page.get_by_text("Restored by history reconciliation", exact=True)).to_be_visible()
    expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
    ring.click()
    expect(entries).to_have_count(1)


def find_in_session(page, query):
    page.evaluate('window.dispatchEvent(new Event("ginno:find-open"))')
    field = page.locator('input[placeholder*="Find in session"], input[placeholder*="会话内搜索"]')
    expect(field).to_be_focused()
    field.fill(query)
    return field


def expect_active_find(page, text, *, row=None, offset=None, within=None):
    failure = page.evaluate('''async ({text, row, offset, within}) => {
        // Read the page's own CSS highlight registry in its JavaScript realm.
        const until = performance.now() + 5000;
        let observed;
        do {
            observed = [...(CSS.highlights.get('find-hit-active') ?? [])].map(range => {
                const node = range.startContainer.parentElement;
                const bounds = range.getBoundingClientRect();
                return {
                    text: range.toString(), offset: range.startOffset,
                    row: node?.closest('[data-msg-id]')?.dataset.msgId,
                    inside: !within || !!node?.closest(within),
                    visible: bounds.height > 0 && bounds.top >= 0 && bounds.bottom <= window.innerHeight,
                };
            });
            const match = observed[0];
            if (observed.length === 1 && match.text === text && match.visible && match.inside &&
                (!row || match.row === row) && (offset < 0 || match.offset === offset)) return null;
            await new Promise(requestAnimationFrame);
        } while (performance.now() < until);
        return observed;
    }''', {"text": text, "row": row or "", "offset": -1 if offset is None else offset, "within": within or ""})
    assert failure is None, f"Expected one active range {text!r} in row {row!r}, got {failure}"


def test_context_activity_is_separate_from_search_and_transcript(app):
    page, port, sid = app
    save_messages(sid, [HumanMessage(id="initial", content="Find context notice fixture")])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_text("Find context notice fixture", exact=True)).to_be_visible()
    composer = page.locator("textarea").last
    composer.fill("Draft must stay put")
    before = transcript_geometry(page)
    for _ in range(2):
        send_frame(page, sid, "context.microcompacted", turn_id="find-cleanup", cleared_tool_outputs=82)
        send_frame(page, sid, "context.updated", turn_id="context-fixture", changes=[], activity=[
            {"id": "fixture:rules", "kind": "folder_rules", "at": 100},
            {"id": "fixture:memory", "kind": "memory", "at": 100},
        ])
    ring = page.get_by_test_id("context-activity-button")
    expect(ring).to_have_attribute("aria-label", "Context activity, 3 unread updates · Context usage unavailable")
    expect(composer).to_be_focused()
    expect(composer).to_have_value("Draft must stay put")
    assert transcript_geometry(page) == before
    ring.click()
    panel = page.get_by_test_id("context-activity-panel")
    expect(panel.get_by_test_id("context-activity-entry")).to_have_count(3)
    expect(panel.get_by_text("Workspace rules updated", exact=True)).to_be_visible()
    expect(panel.get_by_text("Global memory updated", exact=True)).to_be_visible()
    expect(panel.get_by_text("Cleared 82 older tool outputs", exact=False)).to_be_visible()
    send_frame(page, sid, "context.updated", activity=[{"id": "next:memory", "kind": "memory", "at": 200}])
    expect(panel.get_by_test_id("context-activity-entry")).to_have_count(3)
    panel.get_by_role("button", name="Show 1 new update").click()
    expect(panel.get_by_test_id("context-activity-entry")).to_have_count(4)
    page.keyboard.press("Escape")
    expect(ring).to_be_focused()
    assert transcript_geometry(page) == before
    find_in_session(page, "Cleared 82 older tool outputs")
    expect(page.get_by_text("No hits", exact=True)).to_be_visible()


@pytest.mark.parametrize(("zone", "label"), [
    ("Asia/Shanghai", "Nov 30, 1:59 PM"),
    ("America/Los_Angeles", "Nov 29, 9:59 PM"),
])
def test_context_activity_shows_local_time(app, zone, label):
    page, port, sid = app
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setTimezoneOverride", {"timezoneId": zone})
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    at = datetime(2026, 11, 30, 5, 59, tzinfo=timezone.utc).timestamp()
    send_frame(page, sid, "context.microcompacted", activity=[{
        "id": "local-time-cleanup", "kind": "tool_cleanup", "count": 10, "at": at,
    }])
    ring = page.get_by_test_id("context-activity-button")
    expect(ring.get_by_test_id("context-activity-unread")).to_be_visible()
    ring.click()
    stamp = page.get_by_test_id("context-activity-panel").locator("time")
    expect(stamp).to_have_attribute("datetime", "2026-11-30T05:59:00.000Z")
    expect(stamp).to_have_text(label)


def test_pin_keeps_context_activity_out_of_its_transcript(app):
    from ginno_runtime.context_activity import record

    page, port, sid = app
    page.set_viewport_size({"width": 420, "height": 540})
    page.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
    save_messages(sid, [HumanMessage(id="pin-fixture", content="Pin transcript fixture")])
    record("default", sid, [{"id": "fixture:pin:memory", "kind": "memory"}])
    page.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
    expect(page.get_by_text("Pin transcript fixture", exact=True)).to_be_visible()
    expect(page.get_by_text("Global memory updated", exact=True)).to_have_count(0)
    ring = page.get_by_test_id("context-activity-button")
    ring.click()
    panel = page.get_by_test_id("context-activity-panel")
    expect(panel).to_have_attribute("data-placement", "bottom")
    expect(panel.get_by_text("Global memory updated", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(ring).to_be_focused()
    expect(panel).to_have_count(0)


def transcript_geometry(page):
    return page.evaluate("""() => {
        const t = document.querySelector('[data-chat-scroll]');
        const input = [...document.querySelectorAll('textarea')].at(-1);
        return [t.clientHeight, t.scrollHeight, t.scrollTop, input.getBoundingClientRect().top,
          t.querySelectorAll('[data-msg-id]').length, document.documentElement.scrollHeight];
    }""")


@pytest.mark.parametrize("width", [1320, 600])
def test_command_preview_floats_up_without_resizing_transcript(app, width):
    page, port, sid = app
    page.set_viewport_size({"width": width, "height": 800})
    page.emulate_media(reduced_motion="reduce")
    page.add_init_script("localStorage.setItem('ginno-right-panel', JSON.stringify({open: false}))")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    tid = "t_a1b2c3d4"
    command = "printf '%s\\n' fixture\n" * 65
    requests = []

    def task_details(route):
        requests.append(route.request.url)
        route.fulfill(json={"task_id": tid, "status": "finished", "exit_code": 0,
                            "command": command, "cwd": "/fixture/project"})

    page.route(f"**/api/tasks/{tid}", task_details)
    events = [HumanMessage(id=f"row-{i}", content="Scroll fixture paragraph " + "detail " * 24)
              for i in range(16)]
    events.extend([
        HumanMessage(id="task-turn", content=f'[task finished] "Preview fixture" ({tid}) exit 0 · ran 1s',
                     additional_kwargs={"ginno_task_event": {"task": tid, "kind": "finished",
                                                              "title": "Preview fixture", "exit": 0}}),
        AIMessage(id="reply", content="Check the command preview."),
    ])
    save_messages(sid, events)
    open_session(page, port, sid)
    trigger = page.get_by_test_id(f"task-event-trigger-{tid}")
    expect(trigger).to_be_visible()
    trigger.scroll_into_view_if_needed()
    page.wait_for_function("document.querySelector('[data-chat-scroll]').scrollTop > 0")
    before = transcript_geometry(page)
    trigger.hover(position={"x": 12, "y": 6})
    tip = page.get_by_test_id(f"task-event-cmd-{tid}")
    expect(tip).to_have_attribute("data-placement", "above")
    bounds = tip.bounding_box()
    assert bounds["y"] + bounds["height"] <= trigger.bounding_box()["y"]
    assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
    assert tip.evaluate("node => node.parentElement === document.body")
    expect(tip).to_contain_text("/fixture/project")
    assert transcript_geometry(page) == before
    scroll = tip.get_by_test_id("command-preview-scroll")
    scroll.hover()
    page.mouse.wheel(0, 180)
    page.wait_for_function("document.querySelector('[data-testid=command-preview-scroll]').scrollTop > 0")
    assert transcript_geometry(page) == before
    trigger.click(position={"x": 12, "y": 6})
    expect(tip).to_have_attribute("role", "dialog")
    expect(scroll).to_be_focused()
    assert transcript_geometry(page) == before
    tip.get_by_test_id("bg-task-copy-cmd").click()
    expect(tip.get_by_test_id("bg-task-copy-cmd")).to_have_text("copied")
    assert page.evaluate("navigator.clipboard.readText()") == command
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    expect(tip).to_have_count(0)
    assert transcript_geometry(page) == before
    assert len(requests) == 1


def test_find_relocated_plan_and_report(app):
    page, port, sid = app
    plan = '<ginno_plan_update plan="pl_find">Folded plan search needle</ginno_plan_update>'
    report = ('<ginno_subagent_result session="synthetic-child" goal="Synthetic child">'
              'A result with folded **report** search needle.</ginno_subagent_result>')
    save_messages(sid, [
        HumanMessage(id="before", content="Start synthetic turn"),
        AIMessage(id="report-host", content="Previous response"),
        HumanMessage(content=plan, additional_kwargs={"ginno_subagent_result": "plan-pl_find"}),
        HumanMessage(content=report, additional_kwargs={"ginno_subagent_result": "synthetic-child"}),
        AIMessage(id="next-reply", content="Following response"),
    ])
    open_session(page, port, sid)
    body = page.get_by_text("Previous response", exact=True)
    expect(body).to_be_visible()
    host = page.locator('[data-msg-id="report-host"]')
    group = host.locator('[data-process-fold] > button')
    expect(group).to_have_attribute("aria-expanded", "false")
    field = find_in_session(page, "Folded plan search needle")
    expect(page.get_by_text("1/1", exact=True)).to_be_visible(timeout=5_000)
    expect_active_find(page, "Folded plan search needle", row="report-host", within='[data-testid="plan-update-row"]')
    expect(group).to_have_attribute("aria-expanded", "true")
    group.click()
    field.fill("Plan update")
    expect_active_find(page, "Plan update", row="report-host", within='[data-testid="plan-update-row"]')
    expect(group).to_have_attribute("aria-expanded", "true")
    group.click()
    field.fill("folded report search needle")
    expect_active_find(page, "folded report search needle", row="report-host", within="[data-report-body]")
    expect(group).to_have_attribute("aria-expanded", "true")
    expect(host.locator('[data-testid="subagent-result-card"] > button').first).to_have_attribute("aria-expanded", "true")
    expect(field).to_be_focused()


def test_find_preserves_selected_occurrence_after_unrelated_frames(app):
    page, port, sid = app
    save_messages(sid, [
        HumanMessage(id="one", content="ordinary needle"),
        AIMessage(id="two", content="ordinary needle"),
        HumanMessage(id="repeat", content="repeat needle then repeat needle"),
    ])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_text("repeat needle then repeat needle", exact=True)).to_be_visible()
    field = find_in_session(page, "ordinary needle")
    expect(page.get_by_text("1/2", exact=True)).to_be_visible()
    expect_active_find(page, "ordinary needle", row="one")
    field.press("Enter")
    expect_active_find(page, "ordinary needle", row="two")
    send_frame(page, sid, "turn.start", turn_id="find-unrelated", agent_id="dev")
    send_frame(page, sid, "token.delta", content="Unrelated token output")
    expect(page.get_by_text("Unrelated token output", exact=True)).to_be_visible()
    expect(page.get_by_text("2/2", exact=True)).to_be_visible(timeout=5_000)
    expect_active_find(page, "ordinary needle", row="two")
    field.fill("repeat needle")
    expect(page.get_by_text("1/2", exact=True)).to_be_visible()
    expect_active_find(page, "repeat needle", row="repeat", offset=0)
    field.press("Enter")
    expect(page.get_by_text("2/2", exact=True)).to_be_visible()
    expect_active_find(page, "repeat needle", row="repeat", offset=len("repeat needle then "))
    field.press("Shift+Enter")
    expect_active_find(page, "repeat needle", row="repeat", offset=0)
    field.press("Escape")
    expect(field).to_have_count(0)


def test_find_selected_plan_survives_history_reconciliation(app):
    page, port, sid = app
    initial = HumanMessage(id="start", content="Find against live and replay")
    plans = [
        f'<ginno_plan_update plan="pl_find_{number}">Shared plan needle · entry {number}</ginno_plan_update>'
        for number in (1, 2)
    ]
    save_messages(sid, [initial, AIMessage(id="live-host", content="Initial report host")])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_text("Initial report host", exact=True)).to_be_visible()
    for number, plan in enumerate(plans, start=1):
        send_frame(page, sid, "steer.absorbed", steer_id=f"find-plan-{number}", text=plan)
    expect(page.locator('[data-msg-id="live-host"] [data-process-fold] > button')).to_contain_text("2 plan updates")
    field = find_in_session(page, "Shared plan needle")
    expect(page.get_by_text("1/2", exact=True)).to_be_visible()
    field.press("Enter")
    expect(page.get_by_text("2/2", exact=True)).to_be_visible()
    # The marker is on the plan's text span. Inside the matching span, only
    # occurrence two has the second entry's title.
    second_plan = '[title="Shared plan needle · entry 2"]'
    expect_active_find(page, "Shared plan needle", row="live-host", within=second_plan)

    send_frame(page, sid, "turn.start", turn_id="find-reconcile", agent_id="dev")
    save_messages(sid, [
        initial,
        AIMessage(id="checkpoint-host", content="Reconciled report host"),
        *[HumanMessage(content=plan, additional_kwargs={"ginno_subagent_result": f"plan-pl_find_{number}"})
          for number, plan in enumerate(plans, start=1)],
        AIMessage(id="next-reconcile", content="After the replayed plan updates"),
    ])
    with page.expect_response(lambda response: f"/api/sessions/{sid}/history?turns=" in response.url) as restored:
        send_frame(page, sid, "turn.state", running=False)
    assert restored.value.ok
    expect(page.get_by_text("Reconciled report host", exact=True)).to_be_visible()
    expect(page.get_by_text("2/2", exact=True)).to_be_visible()
    expect_active_find(page, "Shared plan needle", row="checkpoint-host", within=second_plan)
    expect(field).to_be_focused()


def test_bounded_window_keeps_find_navigation_and_live_reading(app):
    page, port, sid = app
    messages = []
    for i in range(640):
        match = " Shared window needle" if i in (0, 320, 639) else ""
        messages.append(HumanMessage(id=f"window-user-{i}", content=f"Window request {i:04d}{match}"))
        if i == 320:
            messages.extend([
                AIMessage(id="window-tool", content="", tool_calls=[
                    {"name": "bash", "args": {"command": "printf fixture"}, "id": "window-giant"},
                ]),
                ToolMessage(id="window-tool-result", name="bash", tool_call_id="window-giant",
                            content="Giant tool output sentinel\n" + "fixture output line\n" * 1500),
            ])
        messages.append(AIMessage(id=f"window-answer-{i}", content=f"Window answer {i:04d}"))
    save_messages(sid, messages)
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": "/tmp", "title": "Second window fixture",
    })["id"]
    save_messages(other, [HumanMessage(id="other-fixture", content="Second window fixture message")])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    rows = scroll.locator("[data-find-row]")
    latest = page.get_by_text("Window answer 0639", exact=True)
    expect(latest).to_be_in_viewport()
    expect(rows).to_have_count(80)
    scroll.evaluate('''el => {
        window.maxTranscriptRows = 0;
        new MutationObserver(() => {
            window.maxTranscriptRows = Math.max(window.maxTranscriptRows, el.querySelectorAll('[data-find-row]').length);
        }).observe(el, {childList: true, subtree: true});
    }''')

    # The tail window can emit a final scroll event after the find reveal has
    # requested an older window and before React commits it. Deliver that
    # ordering explicitly while the tail is still mounted.
    scroll.evaluate('''el => {
        window.staleTailScrolls = 0;
        const onReveal = event => {
            if (!event.detail.rowKey.includes('"window-user-0"')) return;
            window.removeEventListener('ginno:find-reveal-row', onReveal);
            el.scrollTop = el.scrollHeight;
            el.dispatchEvent(new Event('scroll'));
            window.staleTailScrolls++;
        };
        window.addEventListener('ginno:find-reveal-row', onReveal);
    }''')
    field = find_in_session(page, "Shared window needle")
    expect(page.get_by_text("1/3", exact=True)).to_be_visible()
    expect_active_find(page, "Shared window needle", row="window-user-0")
    assert page.evaluate("window.staleTailScrolls") == 1
    assert rows.count() <= 80
    expect(latest).to_have_count(0)
    field.press("Enter")
    expect(page.get_by_text("2/3", exact=True)).to_be_visible()
    expect_active_find(page, "Shared window needle", row="window-user-320")
    giant = scroll.locator('[data-msg-id="window-tool"]')
    fold = giant.get_by_role("button", name="tool · Running command · printf fixture", exact=False)
    expect(fold).to_have_attribute("aria-expanded", "false")
    fold.click()
    expect(fold).to_have_attribute("aria-expanded", "true")
    expect(giant.get_by_text("Giant tool output sentinel", exact=False)).to_be_visible()
    fold.click()
    expect(fold).to_have_attribute("aria-expanded", "false")
    field.press("Enter")
    expect(page.get_by_text("3/3", exact=True)).to_be_visible()
    expect_active_find(page, "Shared window needle", row="window-user-639")
    expect(field).to_be_focused()
    field.press("Escape")

    # Use the app's same-session message-id event, then move over two
    # overlapping ranges and return by keyboard without remounting all history.
    page.evaluate('window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", {detail: "window-user-0"}))')
    first = scroll.locator('[data-msg-id="window-user-0"]')
    expect(first).to_be_in_viewport()
    expect(rows).to_have_count(80)
    for expected_first in (30, 60):
        page.get_by_test_id("load-later").press("Enter")
        expect(rows.first).to_have_attribute("data-msg-id", f"window-user-{expected_first}")
        expect(rows).to_have_count(80)
    page.get_by_test_id("load-earlier").press("Enter")
    expect(rows.first).to_have_attribute("data-msg-id", "window-user-30")
    reader = scroll.locator('[data-msg-id="window-user-60"]')
    expect(rows).to_have_count(80)
    expect(reader).to_be_focused()
    expect(reader).to_be_in_viewport()
    before = reader.bounding_box()["y"]

    send_frame(page, sid, "turn.start", turn_id="window-live", agent_id="dev")
    send_frame(page, sid, "token.delta", content="Full live response with window terminal sentinel")
    send_frame(page, sid, "message.end", turn_id="window-live", text="Full live response with window terminal sentinel")
    expect(reader).to_be_in_viewport()
    assert abs(reader.bounding_box()["y"] - before) <= 3
    expect(first).to_have_count(0)
    expect(latest).to_have_count(0)
    page.get_by_role("button", name="Jump to latest message", exact=True).press("Enter")
    live = page.get_by_text("Full live response with window terminal sentinel", exact=True)
    expect(live).to_be_in_viewport()
    expect(rows).to_have_count(80)
    expect(reader).to_have_count(0)
    expect(scroll).to_be_focused()
    assert page.evaluate("window.maxTranscriptRows") == 80

    page.evaluate('window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", {detail: "window-user-0"}))')
    expect(first).to_be_in_viewport()
    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
    expect(live).to_be_in_viewport()
    expect(first).to_have_count(0)

    # A global search pick in a different session must survive the switch's
    # initial tail pin and asynchronous history.
    page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
    expect(page.get_by_text("Second window fixture message", exact=True)).to_be_in_viewport()
    pick_global_message(page, sid, "window-user-0", "Window request 0000")
    expect(first).to_be_in_viewport()
    expect(rows).to_have_count(80)
    expect(latest).to_have_count(0)


def test_scrolling_down_loads_later_messages_until_latest(app):
    page, port, sid = app
    save_messages(sid, [message for i in range(100) for message in (
        HumanMessage(id=f"scroll-user-{i}", content=f"Scroll request {i}"),
        AIMessage(id=f"scroll-answer-{i}", content=f"Scroll answer {i}"),
    )])
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    rows = scroll.locator("[data-find-row]")
    latest = scroll.get_by_text("Scroll answer 99", exact=True)
    expect(latest).to_be_in_viewport()
    page.evaluate('window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", {detail: "scroll-user-0"}))')
    expect(scroll.get_by_text("Scroll request 0", exact=True)).to_be_in_viewport()
    expect(rows).to_have_count(80)
    expect(latest).to_have_count(0)
    scroll.hover(position={"x": 15, "y": 20})
    later = page.get_by_test_id("load-later")
    for step in range(3):
        expect(later).to_be_visible()
        first = rows.first.get_attribute("data-msg-id")
        overlap = rows.last.get_attribute("data-msg-id")
        scroll.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        expect(later).to_be_in_viewport()
        expect(rows.first).to_have_attribute("data-msg-id", first)
        if step == 0:
            page.mouse.wheel(0, 100)
        else:
            scroll.press("PageDown")
        expect(rows.first).not_to_have_attribute("data-msg-id", first)
        expect(scroll.locator(f'[data-msg-id="{overlap}"]')).to_be_in_viewport()
        expect(rows).to_have_count(80)
        if not later.count():
            break
    expect(later).to_have_count(0)
    page.mouse.wheel(0, 20_000)
    expect(latest).to_be_in_viewport()


def save_long_transcript(sid):
    save_messages(sid, [message for i in range(640) for message in (
        HumanMessage(id=f"reading-user-{i}", content=f"Reading request {i:04d}"),
        AIMessage(id=f"reading-answer-{i}", content=f"Reading answer {i:04d}"),
    )])


def jump_to_old_message(page, scroll):
    anchor_id = "reading-user-70"
    page.evaluate('id => window.dispatchEvent(new CustomEvent("ginno:scroll-to-message", {detail: id}))', anchor_id)
    anchor = scroll.locator(f'[data-msg-id="{anchor_id}"]')
    expect(anchor).to_be_in_viewport()
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    return anchor


def expect_transcript_bottom(page, latest):
    expect(latest).to_be_in_viewport()
    page.wait_for_function('''() => {
        const el = document.querySelector("[data-chat-scroll]");
        return el && el.scrollHeight > el.clientHeight && Math.abs(el.scrollHeight - el.clientHeight - el.scrollTop) <= 2;
    }''', timeout=5_000)


def test_jump_latest_button_stays_centered_as_it_appears(app):
    page, port, sid = app
    save_long_transcript(sid)
    page.emulate_media(reduced_motion="no-preference")
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    expect_transcript_bottom(page, scroll.locator('[data-msg-id="reading-answer-639"]'))
    page.add_style_tag(content="button { animation-play-state: paused !important; }")
    jump_to_old_message(page, scroll)
    button = page.get_by_role("button", name="Jump to latest message", exact=True)
    positions = button.evaluate("""async el => {
        const animation = el.getAnimations()[0];
        const centerOffset = () => {
            const button = el.getBoundingClientRect();
            const pane = el.parentElement.getBoundingClientRect();
            return button.left + button.width / 2 - (pane.left + pane.width / 2);
        };
        if (!animation) return [centerOffset()];
        animation.pause();
        await animation.ready;
        animation.currentTime = animation.effect.getTiming().duration / 2;
        const during = centerOffset();
        animation.cancel();
        return [during, centerOffset()];
    }""")
    assert all(abs(offset) <= 1 for offset in positions), positions


def test_jump_latest_fills_viewport_before_showing_the_tail(app):
    page, port, sid = app
    # Light rows hit the initial 16-row cap and are too short for this pane.
    page.set_viewport_size({"width": 1200, "height": 2260})
    save_long_transcript(sid)
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    expect_transcript_bottom(page, scroll.locator('[data-msg-id="reading-answer-639"]'))
    jump_to_old_message(page, scroll)
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect(latest).to_have_count(0)
    button = page.get_by_role("button", name="Jump to latest message", exact=True)
    # Hold the normal background slices, then release them and check that the
    # same last row stays at the same height while earlier rows are added.
    first = button.evaluate("""async button => {
        const sc = document.querySelector('[data-chat-scroll]');
        const selector = '[data-msg-id="reading-answer-639"]';
        const setTimer = window.setTimeout;
        const clearTimer = window.clearTimeout;
        const timers = new Map();
        let id = 0;
        window.setTimeout = (callback, delay, ...args) => {
            if (delay !== 16) return setTimer(callback, delay, ...args);
            timers.set(--id, () => callback(...args));
            return id;
        };
        window.clearTimeout = (handle) => {
            if (handle < 0) timers.delete(handle);
            else clearTimer(handle);
        };
        window.releaseTranscriptSlices = () => {
            window.setTimeout = setTimer;
            window.clearTimeout = clearTimer;
            for (const resume of timers.values()) resume();
        };
        button.click();
        for (let frame = 0; frame < 12; frame++) {
            await new Promise(requestAnimationFrame);
            const row = sc.querySelector(selector);
            if (row) return {offset: sc.getBoundingClientRect().bottom - row.getBoundingClientRect().bottom,
                             count: sc.querySelectorAll('[data-find-row]').length};
        }
        throw new Error('Latest row did not mount');
    }""")
    page.evaluate("window.releaseTranscriptSlices()")
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    expect_transcript_bottom(page, latest)
    final_offset = latest.evaluate("el => el.closest('[data-chat-scroll]').getBoundingClientRect().bottom - el.getBoundingClientRect().bottom")
    assert first["count"] < 80, first
    assert abs(first["offset"] - final_offset) <= 2, (first, final_offset)


@pytest.mark.parametrize("mode", ["find", "manual"])
def test_sidebar_return_respects_reading_intent(app, tmp_path, mode):
    page, port, sid = app
    save_long_transcript(sid)
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Another conversation",
    })["id"]
    save_messages(other, [HumanMessage(id="other-row", content="Other short message")])
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    if mode == "find":
        field = find_in_session(page, "Reading request 0070")
        expect_active_find(page, "Reading request 0070", row="reading-user-70")
        field.press("Escape")
        expect(scroll.locator('[data-msg-id="reading-user-70"]')).to_be_in_viewport()
        assert page.evaluate("id => !JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.messageId", sid)
    else:
        scroll.hover()
        page.mouse.wheel(0, -1100)
        page.wait_for_function("id => !!JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.messageId", arg=sid)
        expect(latest).not_to_be_in_viewport()
        position = scroll.evaluate("el => el.scrollTop")
    page.get_by_text("Another conversation", exact=True).first.click()
    expect(scroll.get_by_text("Other short message", exact=True)).to_be_in_viewport()
    targets = []
    page.on("request", lambda req: targets.append(req.url) if "/history?" in req.url and "target=" in req.url else None)
    page.get_by_text("Transcript event rows", exact=True).first.click()
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    if mode == "manual":
        page.wait_for_function("y => Math.abs(document.querySelector('[data-chat-scroll]').scrollTop-y) <= 2",
                               arg=position, timeout=5_000)
        expect(latest).not_to_be_in_viewport()
        page.get_by_text("Transcript event rows", exact=True).first.click()
    expect_transcript_bottom(page, latest)
    assert not targets


@pytest.mark.parametrize("change", ["short", "many", "continuation"])
def test_return_to_last_seen_content(app, tmp_path, change):
    page, port, sid = app
    page.set_viewport_size({"width": 900, "height": 600})
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Switch away",
    })["id"]
    save_messages(other, [HumanMessage(id="other-row", content="Other message")])
    prefix = "\n\n".join(f"Original paragraph {i}" for i in range(40))
    rows = [HumanMessage(id="question", content="First request"), AIMessage(id="answer", content=prefix)]
    save_messages(sid, rows)
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    page.wait_for_function("id => JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.lastSeen?.messageId === 'answer'",
                           arg=sid, timeout=8000)
    page.get_by_text("Switch away", exact=True).first.click()
    expect(scroll.get_by_text("Other message", exact=True)).to_be_in_viewport()
    if change == "continuation":
        rows[-1] = AIMessage(id="answer", content=prefix + "\n\n" + "\n\n".join(
            f"Continued paragraph {i}" for i in range(40)))
        first = scroll.get_by_text("Continued paragraph 0", exact=True)
        latest = scroll.get_by_text("Continued paragraph 39", exact=True)
    else:
        count = 1 if change == "short" else 15
        rows += [message for i in range(count) for message in (
            HumanMessage(id=f"new-q-{i}", content=f"New question {i}"),
            AIMessage(id=f"new-a-{i}", content=f"New answer {i}"),
        )]
        first = scroll.get_by_text("New question 0", exact=True)
        latest = scroll.get_by_text(f"New answer {count-1}", exact=True)
    save_messages(sid, rows)
    page.get_by_text("Transcript event rows", exact=True).first.click()
    expect(first).to_be_in_viewport(timeout=8000)
    if change != "short":
        expect(latest).not_to_be_in_viewport()
        expect(scroll.get_by_text("Original paragraph 0", exact=True)).not_to_be_in_viewport()
        if change == "many":
            expect(scroll.locator("[data-reading-divider]")).to_be_in_viewport()
        page.get_by_role("button", name="Jump to latest message", exact=True).click()
    expect_transcript_bottom(page, latest)


def test_visible_tail_owns_seen_receipt(app):
    page, port, sid = app
    save_long_transcript(sid)
    path = f"/api/sessions/{sid}"
    harness._api(port, "POST", path + "/unread")
    receipts = []
    page.on("request", lambda req: receipts.append(req.url) if req.url.endswith(path + "/seen") else None)
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    scroll.hover()
    page.mouse.wheel(0, -1100)
    expect(latest).not_to_be_in_viewport()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_function("id => new Map(JSON.parse(localStorage.getItem('ginno.reading.progress.v1') || '[]')).get(id)?.messageId",
                           arg=sid, timeout=6000)
    assert not receipts
    with page.expect_response(lambda res: res.url.endswith(path + "/seen"), timeout=6000) as seen:
        page.get_by_role("button", name="Jump to latest message", exact=True).click()
        expect_transcript_bottom(page, latest)
    assert seen.value.ok and len(receipts) == 1


def test_reading_progress_survives_restart_and_cold_history_page(app, tmp_path):
    page, port, sid = app
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Second session",
    })["id"]
    save_messages(other, [HumanMessage(id="other-row", content="Other message")])
    saved = [HumanMessage(id="user-before", content="First request"), AIMessage(id="seen-end", content="Last seen")]
    save_messages(sid, saved)
    open_session(page, port, sid)
    page.wait_for_function("id => new Map(JSON.parse(localStorage.getItem('ginno.reading.progress.v1') || '[]')).get(id)?.lastSeen?.messageId === 'seen-end'",
                           arg=sid, timeout=8000)
    page.get_by_text("Second session", exact=True).first.click()
    expect(page.locator("[data-chat-scroll]").get_by_text("Other message", exact=True)).to_be_in_viewport()
    save_messages(sid, saved + [message for i in range(65) for message in (
        HumanMessage(id=f"cold-q-{i}", content=f"Question after closing {i}"),
        AIMessage(id=f"cold-a-{i}", content=f"Answer after closing {i}"),
    )])
    page.evaluate("id => sessionStorage.removeItem('ginno.reading.v1:'+id)", sid)
    page.reload(wait_until="load")
    requests = []
    page.on("request", lambda req: requests.append(req.url) if f"/{sid}/history?" in req.url and "target=" in req.url else None)
    page.get_by_text("Transcript event rows", exact=True).first.click()
    scroll = page.locator("[data-chat-scroll]")
    expect(scroll.locator('[data-msg-id="cold-q-0"]')).to_be_in_viewport(timeout=10000)
    expect(scroll.locator('[data-reading-divider]')).to_be_in_viewport()
    assert len(requests) == 1
    page.get_by_text("Transcript event rows", exact=True).first.click()
    expect_transcript_bottom(page, scroll.locator('[data-msg-id="cold-a-64"]'))


def test_late_tail_refresh_cannot_skip_unseen_messages(app, tmp_path):
    page, port, sid = app
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Second session",
    })["id"]
    save_messages(other, [HumanMessage(id="other-row", content="Other message")])
    initial = [HumanMessage(id="before", content="First"), AIMessage(id="end", content="Seen reply")]
    save_messages(sid, initial)
    open_session(page, port, sid)
    page.wait_for_function("id => JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.lastSeen?.messageId === 'end'",
                           arg=sid, timeout=8000)
    page.get_by_text("Second session", exact=True).first.click()
    scroll = page.locator("[data-chat-scroll]")
    expect(scroll.get_by_text("Other message", exact=True)).to_be_in_viewport()
    save_messages(sid, initial + [HumanMessage(id="next", content="Next question"),
                                  AIMessage(id="new-end", content="\n\n".join(f"Answer {i}" for i in range(60)))])
    held, receipts = [], []
    page.route(f"**/api/sessions/{sid}/history?*", lambda route: held.append(route), times=1)
    page.on("request", lambda req: receipts.append(req.url) if req.url.endswith(f"/{sid}/seen") else None)
    page.get_by_text("Transcript event rows", exact=True).first.click()
    expect(scroll.get_by_text("Seen reply", exact=True)).to_be_in_viewport()
    expect(scroll.get_by_role("status").filter(has_text="Checking")).to_be_visible(timeout=5000)
    assert not receipts
    held[0].continue_()
    expect(scroll.locator('[data-msg-id="next"]')).to_be_in_viewport(timeout=8000)
    expect(scroll.locator('[data-reading-divider]')).to_be_in_viewport()
    expect(scroll.get_by_text("Answer 59", exact=True)).not_to_be_in_viewport()
    assert not receipts


def test_hidden_chat_does_not_confirm_or_skip_stream_continuation(app):
    page, port, sid = app
    save_long_transcript(sid)
    capture_socket(page)
    page.add_init_script("document.hasFocus = () => !window.testBlurred")
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    send_frame(page, sid, "turn.start", turn_id="continued", agent_id="dev")
    prefix = "Seen before leaving."
    send_frame(page, sid, "token.delta", turn_id="continued", content=prefix)
    expect_transcript_bottom(page, scroll.get_by_text(prefix, exact=True))
    page.wait_for_function("id => JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.lastSeen?.turnId === 'continued'",
                           arg=sid, timeout=8000)
    page.evaluate("window.testBlurred = true; window.dispatchEvent(new Event('blur'))")
    receipts = []
    page.on("request", lambda req: receipts.append(req.url) if req.url.endswith(f"/{sid}/seen") else None)
    suffix = "\n\n" + "\n\n".join(f"Added paragraph {i}" for i in range(40))
    send_frames(page, sid,
                {"event": "token.delta", "turn_id": "continued", "content": suffix},
                {"event": "message.end", "turn_id": "continued", "text": prefix + suffix})
    end = scroll.get_by_text("Added paragraph 39", exact=True)
    expect(end).to_be_visible()
    page.evaluate("window.testBlurred = false; window.dispatchEvent(new Event('focus'))")
    expect(scroll.get_by_text("Added paragraph 0", exact=True)).to_be_in_viewport(timeout=6000)
    expect(end).not_to_be_in_viewport()
    assert not receipts
    page.get_by_role("button", name="Jump to latest message", exact=True).click()
    expect_transcript_bottom(page, end)


def test_sidebar_opens_at_latest_after_cold_load_and_return(app, tmp_path):
    page, port, sid = app
    save_long_transcript(sid)
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Other sidebar session",
    })["id"]
    save_messages(other, [HumanMessage(id="other-sidebar-message", content="Other sidebar message")])
    path = f"/api/sessions/{sid}/history"
    requests = []
    held = []
    page.on("request", lambda req: requests.append(req.url) if urlsplit(req.url).path == path else None)
    page.route(f"**{path}?turns=40", lambda route: held.append(route), times=1)
    capture_socket(page)
    with page.expect_request(lambda req: req.url.endswith(f"{path}?turns=40")):
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_role("status").filter(has_text="Loading conversation history")).to_be_visible()
    held[0].continue_()

    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    anchor = jump_to_old_message(page, scroll)
    expect(latest).to_have_count(0)
    request_count = len(requests)
    page.get_by_text("Other sidebar session", exact=True).first.click()
    expect(scroll.get_by_text("Other sidebar message", exact=True)).to_be_in_viewport()
    # A warm return renders from cache while the 120 ms visibility check
    # refreshes the tail. Observe that check explicitly, even on fast runners.
    page.route(f"**{path}?*", lambda route: held.append(route), times=1)
    with page.expect_request(lambda req: urlsplit(req.url).path == path):
        page.get_by_text("Transcript event rows", exact=True).first.click()
    expect_transcript_bottom(page, latest)
    expect(anchor).to_have_count(0)
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    with page.expect_response(lambda res: urlsplit(res.url).path == path) as check:
        held[1].continue_()
    assert check.value.ok
    query = parse_qs(urlsplit(check.value.url).query)
    assert query["turns"] == ["40"] and query["coverage"] == ["reading-user-70"]
    assert query["refresh"][0].startswith("reading-user-600:") and query["revision"][0]
    assert check.value.json()["page"]["mode"] == "refresh"
    expect_transcript_bottom(page, latest)
    expect(anchor).to_have_count(0)
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    assert requests[request_count:] == [check.value.url]

    jump_to_old_message(page, scroll)
    page.get_by_text("Transcript event rows", exact=True).first.click()
    expect_transcript_bottom(page, latest)


def pick_global_message(page, sid, mid, text):
    hit = {"session_id": sid, "session_title": "Search destination", "message_id": mid,
           "role": "human", "snippet": text, "archived": False}
    page.route("**/api/search?*", lambda r: r.fulfill(json={"sessions": [], "messages": [hit]}), times=1)
    page.keyboard.press("Control+k")
    dialog = page.get_by_role("dialog")
    dialog.locator("input").fill(text)
    dialog.get_by_role("button").filter(has_text=text).press("Enter")


@pytest.mark.parametrize("destination", ["latest", "current-message", "other-message"])
def test_open_session_from_settings_scrolls_when_visible(app, tmp_path, destination):
    page, port, sid = app
    save_long_transcript(sid)
    target_sid = sid
    if destination == "other-message":
        target_sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Search destination",
        })["id"]
        save_long_transcript(target_sid)
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    if destination == "latest":
        jump_to_old_message(page, scroll)
    page.locator('aside a[href="/settings/connections/model-api"]').click()
    expect(scroll).to_be_hidden()
    if destination == "latest":
        page.locator("aside").get_by_text("Transcript event rows", exact=True).first.click()
        expect_transcript_bottom(page, latest)
        return

    # A hit already in the hidden DOM and a hit outside a cold session's
    # first history page must both be positioned in the visible workspace.
    index = 620 if destination == "current-message" else 70
    mid = f"reading-user-{index}"
    text = f"Reading request {index:04d}"
    if destination == "current-message":
        expect(scroll.locator(f'[data-msg-id="{mid}"]')).to_have_count(1)
    pick_global_message(page, target_sid, mid, text)
    expect(scroll).to_be_visible()
    expect(scroll.locator(f'[data-msg-id="{mid}"].ring-2')).to_be_in_viewport()


@pytest.mark.parametrize("phase", ["index", "target"])
def test_jump_to_latest_supersedes_delayed_find(app, phase):
    page, port, sid = app
    save_long_transcript(sid)
    open_session(page, port, sid)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    expect(scroll.locator("[data-find-row]")).to_have_count(80)
    scroll.press("Home")
    jump = page.get_by_role("button", name="Jump to latest message", exact=True)
    expect(jump).to_be_visible()
    # Return the real response after the user's click, even if the browser
    # had finished receiving its bytes before cancellation.
    page.evaluate('''({sid, phase}) => {
        const fetch = window.fetch.bind(window);
        const gate = new Promise(release => { window.releaseFindRead = release; });
        window.findTargets = [];
        window.fetch = async (...args) => {
            const url = new URL(args[0] instanceof Request ? args[0].url : args[0], location.href);
            const response = await fetch(...args);
            if (url.pathname !== `/api/sessions/${sid}/history`) return response;
            const target = url.searchParams.get('target');
            if (target) window.findTargets.push(target);
            if (!url.searchParams.has(phase)) return response;
            const body = await response.text();
            window.findReadSignal = args[1]?.signal;
            window.findResponseReady = true;
            await gate;
            window.findResponseReturned = true;
            return new Response(body, {headers: response.headers, status: response.status});
        };
    }''', {"sid": sid, "phase": phase})
    field = find_in_session(page, "Reading request 0070")
    page.wait_for_function("window.findResponseReady")
    jump.press("Enter")
    expect_transcript_bottom(page, latest)
    if phase == "target":
        page.wait_for_function("window.findReadSignal?.aborted === true")
    page.evaluate("window.releaseFindRead()")
    page.wait_for_function("window.findResponseReturned")
    expect(field).to_have_count(0)
    expect_transcript_bottom(page, latest)
    expect(scroll.locator('[data-msg-id="reading-user-70"]')).to_have_count(0)
    assert page.evaluate("window.findTargets") == ([] if phase == "index" else ["reading-user-70"])


@pytest.mark.parametrize("frame_type", ["invoke", "steer"])
def test_sending_query_returns_to_latest_from_older_history(app, frame_type):
    page, port, sid = app
    save_long_transcript(sid)
    capture_socket(page)
    page.add_init_script('''
        const send = WebSocket.prototype.send;
        window.__sentQueries = [];
        WebSocket.prototype.send = function (raw) {
            const frame = JSON.parse(raw);
            if (frame.type === "invoke" || frame.type === "steer") {
                window.__sentQueries.push(frame);
                window.__releaseQuery = () => send.call(this, raw);
                return;
            }
            send.call(this, raw);
        };
    ''')
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)
    if frame_type == "steer":
        send_frame(page, sid, "turn.start", turn_id="reading-live", agent_id="dev")
        anchor = jump_to_old_message(page, scroll)
    else:
        search = find_in_session(page, "Reading request 0070")
        expect_active_find(page, "Reading request 0070", row="reading-user-70")
        anchor = scroll.locator('[data-msg-id="reading-user-70"]')
    expect(latest).to_have_count(0)

    query = "Query sent while looking at old history"
    composer = page.locator("textarea").first
    composer.fill(query)
    expect(anchor).to_be_in_viewport()
    composer.press("Enter")
    expect(composer).to_have_value("")
    frame, = page.evaluate("window.__sentQueries")
    assert frame["type"] == frame_type
    assert query in frame.values()
    tail = scroll.get_by_text(query, exact=True) if frame_type == "invoke" else latest
    expect_transcript_bottom(page, tail)
    expect(anchor).to_have_count(0)
    expect(scroll.locator("[data-find-row]")).to_have_count(80)

    if frame_type == "invoke":
        expect(search).to_have_count(0)
        page.evaluate("window.__releaseQuery()")
        response = scroll.get_by_text(f"你的问题：{query}", exact=True)
        expect_transcript_bottom(page, response)



@pytest.mark.parametrize("width", [390, 1440])
def test_following_latest_survives_consecutive_backend_turns(app, width):
    page, port, sid = app
    save_long_transcript(sid)
    capture_socket(page)
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": width, "height": 720})
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    expect_transcript_bottom(page, scroll.locator('[data-msg-id="reading-answer-639"]'))

    def start(turn, label):
        send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev", origin="task",
                   text=f"{label} request", task_events=[{"task": turn, "kind": "finished", "title": label, "exit": 0}])

    def finish(turn, reply):
        # Commit the complete reply in one paint. Separate browser evaluations
        # can paint the token update early and leave the ending frame no layout change.
        send_frames(
            page, sid,
            {"event": "token.delta", "turn_id": turn, "content": reply},
            {"event": "message.end", "turn_id": turn, "text": reply, "origin": "task"},
        )

    first = "First background task answered"
    start("backend-1", "First background task")
    finish("backend-1", first)
    expect_transcript_bottom(page, scroll.get_by_text(first, exact=True))

    start("backend-2", "Second background task")
    expect_transcript_bottom(page, scroll.get_by_text("Second background task request", exact=True))
    latest = "Second background task answered"
    reply = "\n\n".join([*(f"Output paragraph {n}" for n in range(18)), latest])
    # WKWebView can deliver a pending scroll event after the reply changes the
    # layout, ahead of ResizeObserver. Replay that ordering in Chromium.
    scroll.evaluate('''(el, marker) => {
        const observer = new MutationObserver(() => {
            if (!el.textContent.includes(marker)) return;
            const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
            if (gap < 240) return;
            observer.disconnect();
            window.backendLayoutScrollGap = gap;
            el.dispatchEvent(new Event('scroll'));
        });
        observer.observe(el, {childList: true, characterData: true, subtree: true});
    }''', latest)
    finish("backend-2", reply)
    page.wait_for_function("window.backendLayoutScrollGap >= 240")
    expect_transcript_bottom(page, scroll.get_by_text(latest, exact=True))
    jump = page.get_by_role("button", name="Jump to latest message", exact=True)
    expect(jump).to_have_count(0)

    # Real keyboard input can still leave the tail. Later tasks leave the
    # reader's row in place until they choose to follow the latest again.
    if width == 390:
        scroll.press("Home")
    else:
        scroll.hover(position={"x": 6, "y": 20})
        page.mouse.wheel(0, -20_000)
    page.wait_for_function("document.querySelector('[data-chat-scroll]').scrollTop <= 1")
    expect(jump).to_be_visible()
    reader = scroll.locator("[data-find-row]").first
    expect(reader).to_be_in_viewport()
    row_key = reader.get_attribute("data-find-row")
    before = reader.bounding_box()["y"]
    start("backend-3", "Later background task")
    finish("backend-3", "Later background task answered")
    expect(scroll.get_by_test_id("load-later")).to_be_visible()
    expect(reader).to_have_attribute("data-find-row", row_key)
    assert abs(reader.bounding_box()["y"] - before) <= 2
    assert scroll.evaluate("el => el.scrollTop") <= 1
    jump.press("Enter")
    expect_transcript_bottom(page, scroll.get_by_text("Later background task answered", exact=True))
    expect(scroll).to_be_focused()


def test_following_latest_handles_image_arriving_after_the_stream_frame(app, tmp_path):
    from PIL import Image

    page, port, sid = app
    save_long_transcript(sid)
    image_path = tmp_path / "late-image.png"
    Image.new("RGB", (120, 360), "blue").save(image_path)
    image_url = "**/api/files/late-image-fixture/inline"
    held = []
    page.route(image_url, lambda route: held.append(route), times=1)
    capture_socket(page)
    page.clock.install()
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": 960, "height": 570})
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    scroll = page.locator("[data-chat-scroll]")
    latest = scroll.locator('[data-msg-id="reading-answer-639"]')
    expect_transcript_bottom(page, latest)

    send_frame(page, sid, "turn.start", turn_id="late-image-turn", agent_id="dev")
    with page.expect_request(image_url):
        send_frame(page, sid, "image.emit", file_id="late-image-fixture", name="Late image")
    # Finish the initial pin frames before allowing the image to affect layout.
    page.clock.run_for(300)
    before = scroll.evaluate("el => el.scrollHeight")
    held[0].fulfill(status=200, content_type="image/png", path=str(image_path))
    image = scroll.locator('img[src*="/late-image-fixture/inline"]')
    expect_transcript_bottom(page, image)
    assert image.evaluate("el => el.naturalHeight") == 360
    assert scroll.evaluate("el => el.scrollHeight") >= before + 100


def test_paged_history_defers_tool_details_and_search_index(app):
    page, port, sid = app
    history_path = f"/api/sessions/{sid}/history"
    body = "[exit 0]\n" + "First tool search sentinel\n" + "large past output\n" * 350
    messages = []
    for i in range(640):
        messages.extend([
            HumanMessage(id=f"history-user-{i}", content=f"History question {i}"),
            AIMessage(id=f"history-assistant-{i}", content=f"History answer {i}", tool_calls=[
                {"name": "bash", "args": {"command": f"printf fixture-{i}"}, "id": f"call-{i}"},
            ]),
            ToolMessage(id=f"history-output-{i}", tool_call_id=f"call-{i}",
                        content=body if i == 0 else "[exit 0]\n" + "ordinary output fragment\n" * 250),
        ])
    save_messages(sid, messages)
    requests = []
    indexes = []
    page.on("response", lambda res: indexes.append(res) if res.url.startswith(
        f"http://127.0.0.1:{port}{history_path}?index=true") else None)
    page.on("request", lambda request: requests.append(request.url.split(f"127.0.0.1:{port}")[-1])
            if history_path in request.url else None)
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_text("History answer 639", exact=True)).to_be_in_viewport()
    assert requests == [f"{history_path}?turns=40"]
    for query in ("", "   ", ""):
        field = find_in_session(page, query)
        assert field.input_value() == query
        field.press("Escape")
        expect(field).not_to_be_visible()
    assert requests == [f"{history_path}?turns=40"]
    expect(page.locator('[data-msg-id="history-user-0"]')).to_have_count(0)
    expect(page.locator('[data-msg-id="history-user-580"]')).to_have_count(0)
    page.route(f"**{history_path}?turns=40&before=*", lambda route: route.fulfill(status=503), times=1)
    page.get_by_test_id("load-earlier").click()
    retry_earlier = page.get_by_test_id("load-earlier").filter(has_text="Retry loading earlier messages")
    expect(retry_earlier).to_be_visible()
    expect(page.get_by_text("History answer 639", exact=True)).to_be_attached()
    expect(page.get_by_role("button", name="Retry loading history", exact=True)).to_have_count(0)
    retry_earlier.click()
    expect(page.locator('[data-msg-id="history-user-580"]')).to_be_attached()
    assert len(requests) == 3 and requests[1] == requests[2] and "before=" in requests[1]
    assert all("index=" not in request and "/tools/" not in request for request in requests)

    # Index the saved synthetic checkpoint, then use the actual global search.
    from ginno_runtime.search_index import build_index

    assert build_index(force=True)["indexed"] == 1
    page.keyboard.press("Control+k")
    search = page.get_by_role("dialog", name="Search sessions")
    search.get_by_role("textbox").fill("First tool search sentinel")
    search.get_by_role("button", name="First tool search sentinel", exact=False).click()
    expect(search).to_have_count(0)
    first = page.locator('[data-msg-id="history-assistant-0"]')
    output = first.get_by_text("First tool search sentinel", exact=False)
    expect(output).to_be_visible(timeout=10_000)
    assert sum("/tools/" in request for request in requests) == 1
    assert all("index=" not in request for request in requests)
    first.get_by_role("button", name="Copy tool output", exact=True).click()
    assert page.evaluate("navigator.clipboard.readText()") == body

    field = find_in_session(page, "History question 0")
    expect(page.get_by_text("1/1", exact=True)).to_be_visible()
    expect_active_find(page, "History question 0", row="history-user-0")
    assert requests.count(f"{history_path}?index=true") == 1
    field.fill("First tool search sentinel")
    expect_active_find(page, "First tool search sentinel", row="history-assistant-0")
    assert sum("/tools/" in request for request in requests) == 1
    assert page.locator("[data-chat-scroll] [data-find-row]").count() <= 80

    assert len(indexes) == 1 and "messages" in indexes[0].json()
    revision = indexes[0].json()["revision"]
    field.press("Escape")
    with page.expect_response(lambda res: res.url.endswith(f"?index=true&revision={revision}")) as check:
        field = find_in_session(page, "First tool search sentinel")
    expect_active_find(page, "First tool search sentinel", row="history-assistant-0")
    assert check.value.json() == {"ok": True, "unchanged": True, "revision": revision}
    assert len(indexes) == 2
    print(f"find index, 640 turns: full={len(indexes[0].body())} B validation={len(check.value.body())} B")


def test_find_index_retry_remote_revision_and_fork_isolation(app, tmp_path):
    page, port, _ = app
    remote = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Remote source fixture",
        "remote_peer": "fixture-peer",
    })["id"]
    path = f"/api/sessions/{remote}/history"
    old = [item for i in range(42) for item in (
        HumanMessage(id=f"remote-user-{i}", content=f"Remote request {i}"),
        AIMessage(id=f"remote-answer-{i}", content=f"Remote response {i}"),
    )]
    save_messages(remote, old)
    capture_socket(page)
    open_session(page, port, remote)
    wait_for_session_socket(page, remote, require_turn_state=True)
    expect(page.get_by_text("Remote response 41", exact=True)).to_be_in_viewport()
    page.route(f"**{path}?index=true", lambda route: route.fulfill(status=503), times=1)
    responses = []
    page.on("response", lambda res: responses.append(res) if "/history?index=true" in res.url else None)
    field = find_in_session(page, "Remote response 0")
    retry = page.get_by_role("button", name="Retry loading search")
    expect(retry).to_be_visible()
    with page.expect_response(lambda res: res.url.endswith(f"{path}?index=true") and res.ok) as first:
        retry.click()
    expect_active_find(page, "Remote response 0", row="remote-answer-0")
    revision = first.value.json()["revision"]
    assert [res.status for res in responses] == [503, 200]

    # Remote completion writes its local mirror before sending message.end.
    # A non-orphan message.end leaves the paged revision unchanged until a page is requested.
    rewritten = [old[0], AIMessage(id="remote-answer-0", content="Rewritten remote sentinel"), *old[2:]]
    save_messages(remote, rewritten)
    with page.expect_response(lambda res: res.url.endswith(f"{path}?index=true&revision={revision}")) as changed:
        send_frame(page, remote, "message.end", frame_session=remote, turn_id="remote-user-41")
    assert changed.value.json()["revision"] != revision
    field.fill("Rewritten remote sentinel")
    expect_active_find(page, "Rewritten remote sentinel", row="remote-answer-0")
    assert len(responses) == 3  # The target page also confirms the revision.
    field.press("Escape")
    page.get_by_text("Remote source fixture", exact=True).first.click(button="right")
    with page.expect_response(lambda res: res.url.endswith(f"/api/sessions/{remote}/fork")) as forked:
        page.get_by_role("menuitem", name="Fork", exact=True).click()
    fork = forked.value.json()["new_id"]
    expect(page.get_by_text("Remote response 41", exact=True)).to_be_in_viewport()
    with page.expect_response(lambda res: res.url.endswith(f"/{fork}/history?index=true")) as copied:
        find_in_session(page, "Rewritten remote sentinel")
    expect_active_find(page, "Rewritten remote sentinel")
    assert not any(row["id"] == "remote-answer-0" for row in copied.value.json()["messages"])
    assert [res.status for res in responses] == [503, 200, 200, 200]


def test_find_refreshes_once_when_history_page_revision_changes(app):
    page, port, sid = app
    path = f"/api/sessions/{sid}/history"
    messages = [item for i in range(81) for item in (
        HumanMessage(id=f"rev-user-{i}", content=f"Revision request {i}"),
        AIMessage(id=f"rev-answer-{i}", content=f"Revision answer {i}"),
    )]
    save_messages(sid, messages)
    open_session(page, port, sid)
    expect(page.get_by_text("Revision answer 80", exact=True)).to_be_in_viewport()
    indexes = []
    page.on("request", lambda req: indexes.append(req.url) if f"{path}?index=true" in req.url else None)
    with page.expect_response(lambda res: res.url.endswith(f"{path}?index=true")) as original:
        field = find_in_session(page, "New checkpoint sentinel")
    revision = original.value.json()["revision"]
    expect(page.get_by_text("No hits", exact=True)).to_be_visible()
    messages[1] = AIMessage(id="rev-answer-0", content="New checkpoint sentinel")
    save_messages(sid, messages)
    with page.expect_response(lambda res: res.url.endswith(f"{path}?index=true&revision={revision}")) as updated:
        page.get_by_test_id("load-earlier").click()
    assert updated.value.json()["revision"] != revision
    expect_active_find(page, "New checkpoint sentinel", row="rev-answer-0")
    field.fill("Revision answer 0")
    expect(page.get_by_text("No hits", exact=True)).to_be_visible()
    assert len(indexes) == 2


def test_find_waits_for_cold_history_revision(app):
    page, port, sid = app
    path = f"/api/sessions/{sid}/history"
    save_messages(sid, [HumanMessage(id="cold-index", content="Cold find sentinel")])
    held, indexes = [], []
    page.route(f"**{path}?turns=40", lambda route: held.append(route), times=1)
    page.on("request", lambda req: indexes.append(req.url) if f"{path}?index=true" in req.url else None)
    page.clock.install()
    open_session(page, port, sid)
    expect(page.get_by_text("Loading conversation history…", exact=True)).to_be_visible()
    find_in_session(page, "Cold find sentinel")
    page.clock.run_for(200)  # Advance the query debounce while the history response is held.
    assert len(held) == 1 and indexes == []
    with page.expect_response(lambda res: res.url.endswith(f"{path}?index=true")):
        held[0].continue_()
    expect_active_find(page, "Cold find sentinel", row="cold-index")
    assert len(indexes) == 1


def test_paged_replay_renders_mermaid_image_and_lazy_diff(app, tmp_path):
    from PIL import Image

    from ginno_runtime.files.images import encode_images_marker

    page, port, sid = app
    img = tmp_path / "history-plot.png"
    Image.new("RGB", (16, 16), "blue").save(img)
    save_messages(sid, [
        HumanMessage(id="diagram-question", content="Draw diagram and update example"),
        AIMessage(id="diagram-answer", content="", tool_calls=[
            {"name": "bash", "args": {"command": "draw synthetic example"}, "id": "plot-call"},
            {"name": "edit_file", "args": {"path": "example.txt", "old": "old line\n", "new": "new line\n"},
             "id": "edit-call"},
        ]),
        ToolMessage(content="[exit 0]\n" + encode_images_marker([str(img)]), tool_call_id="plot-call"),
        # Legacy edit_file success, without a structured readback receipt.
        ToolMessage(content="ok", tool_call_id="edit-call"),
        AIMessage(content="```mermaid\ngraph TD\n  A[Start] --> B[Finish]\n```"),
        HumanMessage(id="diagram-followup", content="Continue the conversation"),
        AIMessage(id="diagram-followup-answer", content="Latest answer without an edit"),
    ])
    tool_requests = []
    page.on("request", lambda req: tool_requests.append(req.url) if "/history/tools/" in req.url else None)
    page.route("**/history/tools/*", lambda route: route.fulfill(status=503, body="retry"), times=1)
    open_session(page, port, sid)
    row = page.locator('[data-msg-id="diagram-answer"]')
    expect(row.locator('[role="img"] svg .node')).to_have_count(2, timeout=15_000)
    page.wait_for_function('''() => {
        const img = document.querySelector('[data-msg-id="diagram-answer"] img');
        return img?.naturalWidth === 16;
    }''')
    assert tool_requests == []
    row.locator('[data-process-fold] > button').click()
    edit = row.locator('button[title^="edit_file"]')
    expect(edit).to_contain_text("+1")
    expect(edit).to_contain_text("−1")
    expect(row.locator("[data-action-evidence]")).to_have_count(0)
    edit.click()
    row.get_by_role("button", name="Retry loading tool output").click()
    expect(row.locator(".diff").get_by_text("new line", exact=True)).to_be_visible()
    assert len(tool_requests) == 2 and len(set(tool_requests)) == 1


def test_find_tracks_live_continuation_in_replayed_bubble(app):
    page, port, sid = app
    save_messages(sid, [
        HumanMessage(id="resume-turn", content="Resume the reply"),
        AIMessage(id="resume-answer", content="Persisted half of the reply."),
    ])
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    row = page.locator('[data-msg-id="resume-answer"]')
    expect(row).to_contain_text("Persisted half of the reply.")
    with page.expect_response(lambda res: res.url.endswith(f"/{sid}/history?index=true")) as index:
        field = find_in_session(page, "Persisted half")
    assert index.value.ok
    expect_active_find(page, "Persisted half", row="resume-answer")

    send_frame(page, sid, "token.delta", turn_id="resume-turn", content=" Resumed text sentinel.")
    expect(row).to_contain_text("Resumed text sentinel.")
    field.fill("Resumed text sentinel")
    expect(page.get_by_text("1/1", exact=True)).to_be_visible()
    expect_active_find(page, "Resumed text sentinel", row="resume-answer")


def test_find_matches_visible_markdown_and_skips_hidden_link(app):
    page, port, sid = app
    save_messages(sid, [
        HumanMessage(id="md-turn", content="Present the result"),
        AIMessage(id="md-answer", content=(
            "Displayed **emphasis** phrase.\n\n"
            "[Visible label](https://example.com/hidden-link-sentinel)"
        )),
    ])
    open_session(page, port, sid)
    row = page.locator('[data-msg-id="md-answer"]')
    expect(row).to_contain_text("Displayed emphasis phrase.")
    with page.expect_response(lambda res: res.url.endswith(f"/{sid}/history?index=true")) as index:
        field = find_in_session(page, "Displayed emphasis phrase")
    assert index.value.ok
    expect(page.get_by_text("1/1", exact=True)).to_be_visible()
    expect_active_find(page, "Displayed emphasis phrase", row="md-answer")
    field.fill("Visible label")
    expect_active_find(page, "Visible label", row="md-answer")
    field.fill("hidden-link-sentinel")
    expect(page.get_by_text("No hits", exact=True)).to_be_visible()


def test_shell_handoff_card_transfers_once_and_replays(app):
    page, port, sid = app
    call_id, task_id, turn_id = "handoff-call", "t_0123abcd", "handoff-turn"
    title = "Shell handoff fixture"
    transfers = []
    record = {"id": task_id, "title": title, "command": "make test", "status": "running"}

    def handoff(route):
        if route.request.method == "GET":
            route.fulfill(json={"available": not transfers, "turn_id": turn_id})
        else:
            transfers.append(parse_qs(urlsplit(route.request.url).query)["turn_id"])
            route.fulfill(json={"ok": True, "task_id": task_id})

    page.route(f"**/shell-handoff/{sid}/{call_id}*", handoff)
    page.route(f"**/api/tasks/{task_id}", lambda route: route.fulfill(json=record))
    page.route(f"**/api/tasks/{task_id}/logs?*", lambda route: route.fulfill(json={"lines": [], "total": 0}))
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "turn.start", turn_id=turn_id, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn_id, id=call_id, name="bash")
    # 直播过程卡不自动内联展开：点开卡片走弹窗，运行中命令的「Run in background」在弹窗里。
    toggle = page.locator("[data-process-fold] > button").first
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(page.locator("[data-process-dialog]")).to_be_visible()
    page.get_by_role("button", name="Run in background", exact=True).click(timeout=5000)
    card = page.get_by_test_id(f"bg-task-{task_id}")
    expect(card.get_by_text(title, exact=True)).to_be_visible()
    assert transfers == [[turn_id]]
    send_frame(page, sid, "tool.end", turn_id=turn_id, id=call_id, name="bash",
               content="Running in background", background_task_id=task_id)
    expect(card).to_have_count(1)
    record.update(status="finished", exit_code=0)
    expect(card.get_by_text("EXIT 0", exact=True)).to_be_visible()
    save_messages(sid, [
        HumanMessage(id="handoff-question", content="Run the tests"),
        AIMessage(id="handoff-request", content="", tool_calls=[{"name": "bash", "args": {}, "id": call_id}]),
        ToolMessage(id="handoff-receipt", tool_call_id=call_id, name="bash", content="Running in background",
                    additional_kwargs={"ginno_background_task": task_id}),
        AIMessage(id="handoff-next-step", content="The original response continued."),
    ])
    open_session(page, port, sid)
    expect(card).to_have_count(1)
    expect(card.get_by_text("EXIT 0", exact=True)).to_be_visible()


def test_shell_handoff_runs_one_real_command_and_keeps_original_turn(tmp_path, monkeypatch):
    harness._require_runtime()
    repo = tmp_path / "fixture-repo"
    repo.mkdir()
    (repo / "Makefile").write_text(
        "test:\n"
        "\t@echo started >> launches; echo build-start; while [ ! -f release ]; do sleep 0.05; done; echo build-end\n"
    )
    answer = "The model continued the originating turn."
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [{"name": "bash", "args": {"command": "make test", "timeout": 45}}]},
        {"content": answer},
        {"content": "Received the system result."},
    ]))
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **settings, "language": "en", "code_mode": {"enabled": False}, "bypass_permissions": False,
        "permissions": {"allow": ["bash"], "ask": [], "deny": []},
        "background_tasks": {"shell_handoff_commands": {str(repo.resolve()): ["make test"]}},
    })
    # A repository under GINNO_HOME is always mounted read-only. Keep the
    # writable fixture beside the isolated runtime, as on a normal desktop.
    home = tmp_path / "runtime-home"
    home.mkdir()
    with harness._spawn_isolated(home) as sidecar:
        sidecar.wait_health(timeout_s=25)
        port = sidecar.port
        folder = harness._api(port, "POST", "/api/folders", {"path": str(repo), "access": "rw", "load_rules": False})
        assert folder["folder"]["access"] == "rw" and not folder["folder"]["forced_ro"], folder
        folder_id = folder["folder"]["id"]
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(repo), "title": "Shell handoff live",
            "context_folders": [folder_id], "primary_folder": folder_id,
        })["id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            frames = []
            page.on("websocket", lambda ws: ws.on("framereceived", lambda raw: frames.append(json.loads(raw))))
            capture_socket(page)
            open_session(page, port, sid)
            wait_for_session_socket(page, sid, require_turn_state=True)
            page.locator("[data-chat-composer] textarea").fill("Run the tests")
            page.get_by_role("button", name="Send", exact=True).click()
            # 直播过程卡不自动内联展开：点开卡片走弹窗，运行中命令的「Run in background」在弹窗里。
            toggle = page.locator("[data-process-fold] > button").first
            expect(toggle).to_have_attribute("aria-expanded", "false")
            toggle.click()
            dialog = page.locator("[data-process-dialog]")
            expect(dialog).to_be_visible()
            handoff = dialog.get_by_role("button", name="Run in background", exact=True)
            # ShellHandoffRow 每秒轮询一次 handoff 状态，按钮稍后才出现。
            expect(handoff).to_be_visible(timeout=9000)
            handoff.click(timeout=9000)
            expect(page.get_by_text(answer, exact=True)).to_be_visible()
            start = next(frame for frame in frames if frame.get("event") == "tool.start" and frame.get("name") == "bash")
            result = next(frame for frame in frames if frame.get("event") == "tool.end" and frame.get("id") == start["id"])
            assert result["turn_id"] == start["turn_id"]
            task_id = result["background_task_id"]
            card = page.get_by_test_id(f"bg-task-{task_id}")
            expect(card).to_have_count(1)
            assert harness._api(port, "GET", f"/api/tasks/{task_id}")["status"] == "running"
            (repo / "release").touch()
            expect(card.get_by_text("EXIT 0", exact=True)).to_be_visible(timeout=9000)
            assert (repo / "launches").read_text().splitlines() == ["started"]
            assert "build-end" in harness._api(port, "GET", f"/api/tasks/{task_id}/logs")["lines"]
            browser.close()


@pytest.mark.parametrize("width", [1280, 560])
def test_mid_turn_service_ready_keeps_one_assistant_on_reload(app, width):
    from ginno_runtime.server_shared import steer_messages

    page, port, sid = app
    page.set_viewport_size({"width": width, "height": 820})
    save_messages(sid, [
        HumanMessage(id="turn-ready", content="Start a server"),
        AIMessage(id="a1", content="Starting the server"),
        *steer_messages([{
            "steer_id": "task-ready", "turn_id": "turn-ready", "text": "ready",
            "extra_kwargs": {"ginno_task_event": {"task": "t_ready", "kind": "healthy"}},
        }]),
        AIMessage(id="a2", content="Checking the page"),
    ])
    open_session(page, port, sid)
    bubble = page.locator('[data-message-bubble="assistant"]')
    expect(page.get_by_text("Checking the page", exact=True)).to_be_visible()
    expect(bubble).to_have_count(1)
    expect(bubble).to_contain_text("Starting the server")
    expect(bubble).to_contain_text("Checking the page")


def test_mcp_background_receipt_renders_one_task_card_live_and_on_replay(app):
    page, port, sid = app
    task_id, call_id, turn_id = "t_0123abcd", "mcp-fixture-call", "mcp-fixture-turn"
    name = "mcp__reports__export"
    title = "MCP background report"
    state = {"id": task_id, "source": "mcp", "title": title, "status": "running"}
    calls = []
    endpoint = f"**/api/tasks/{task_id}"

    def stop(route):
        assert route.request.method == "POST"
        calls.append(route.request.method)
        state["cancel_requested"] = True
        route.fulfill(json={"ok": True, "task": state})

    page.route(endpoint, lambda route: route.fulfill(json=state))
    page.route(endpoint + "/logs?*", lambda route: route.fulfill(json={"lines": [], "total": 0}))
    page.route(endpoint + "/stop", stop)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "turn.start", turn_id=turn_id, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn_id, id=call_id, name=name)
    send_frame(page, sid, "tool.end", turn_id=turn_id, id=call_id, content="Still running",
               background_task_id=task_id)
    card = page.get_by_test_id(f"bg-task-{task_id}")
    expect(card.get_by_text(title, exact=True)).to_be_visible()
    card.get_by_role("button", name="Stop").click()
    expect(card.get_by_text("Cancellation requested", exact=True)).to_be_visible()
    assert calls == ["POST"]

    # A cancellation request is not terminal. The completed result may win.
    state.update(status="finished", exit_code=0)
    expect(card.get_by_text("Completed", exact=True)).to_be_visible()
    save_messages(sid, [
        HumanMessage(id="mcp-question", content="Run the report"),
        AIMessage(id="mcp-call", content="", tool_calls=[{"name": name, "args": {}, "id": call_id}]),
        ToolMessage(id="mcp-receipt", tool_call_id=call_id, name=name, content="Still running",
                    additional_kwargs={"ginno_background_task": task_id}),
        AIMessage(id="mcp-next-step", content="The report is running in the background."),
    ])
    open_session(page, port, sid)
    expect(card).to_have_count(1)
    expect(card.get_by_text("Completed", exact=True)).to_be_visible()


def test_unregistered_command_is_registered_only_after_confirmation(app):
    """未登记命令：按钮标「未授权」→ 弹确认 → 登记请求 → 转后台，各一次。"""
    from playwright.sync_api import expect

    page, port, sid = app
    call_id, task_id, turn_id = "authorize-call", "t_0123abce", "authorize-turn"
    repo = "/repo"
    command = "make test"
    authorizations, transfers = [], []
    state = {"authorized": False}

    def handoff(route):
        path, _, query = route.request.url.partition("?")
        if route.request.method == "GET":
            body = {"available": state["authorized"] and not transfers, "turn_id": turn_id}
            if not state["authorized"]:
                body.update(command=command, cwd=repo)
        elif path.endswith("/authorize"):
            authorizations.append((parse_qs(query)["turn_id"], route.request.post_data_json))
            state["authorized"] = True
            route.fulfill(json={"ok": True})
            return
        else:
            transfers.append(parse_qs(query)["turn_id"])
            route.fulfill(json={"ok": True, "task_id": task_id})
            return
        route.fulfill(json=body)

    page.route(f"**/shell-handoff/{sid}/{call_id}**", handoff)
    page.route(f"**/api/tasks/{task_id}", lambda route: route.fulfill(
        json={"id": task_id, "title": command, "command": command, "status": "running"}))
    page.route(f"**/api/tasks/{task_id}/logs?*", lambda route: route.fulfill(json={"lines": [], "total": 0}))
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    send_frame(page, sid, "turn.start", turn_id=turn_id, agent_id="dev")
    send_frame(page, sid, "tool.start", turn_id=turn_id, id=call_id, name="bash")
    # 直播过程卡不自动内联展开：点开卡片走弹窗，运行中命令的交接按钮在弹窗里。
    toggle = page.locator("[data-process-fold] > button").first
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    dialog = page.locator("[data-process-dialog]")
    expect(dialog).to_be_visible()
    offered = dialog.get_by_role("button", name="Run in background (not authorized)", exact=True)
    expect(offered).to_be_visible()
    assert page.get_by_role("button", name="Run in background", exact=True).count() == 0
    assert authorizations == [] and transfers == []
    offered.click()
    confirm = dialog.get_by_role("button", name="Register and run in background", exact=True)
    expect(confirm).to_be_visible()
    expect(page.get_by_text(f"“{command}”", exact=False)).to_be_visible()
    assert authorizations == [] and transfers == []
    confirm.click()
    expect(page.get_by_test_id(f"bg-task-{task_id}")).to_be_visible()
    assert authorizations == [([turn_id], {"command": command})]
    assert transfers == [[turn_id]]


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_turn_totals_live_and_final(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "usage-fixture"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id=turn, content="Usage test")
    # Synthetic calls matching a high-cache turn. The last input is the context size.
    first = {"input_tokens": 446_393, "cache_read_tokens": 445_080, "output_tokens": 500, "reasoning_tokens": 30}
    last = {"input_tokens": 568_077, "cache_read_tokens": 567_908, "output_tokens": 504,
            "reasoning_tokens": 117}
    calls = [first] * 199 + [{**first, "input_tokens": 446_291}, last]
    send_frames(page, sid, *({"event": "usage", "turn_id": turn, "turn": usage} for usage in calls))
    stats = page.get_by_test_id("turn-stats")
    button = stats.get_by_role("button")
    for text in ["↑263k", "↓101k", "⚡201次"]:
        expect(button).to_contain_text(text)
    send_frame(page, sid, "message.end", turn_id=turn, meta={
        "elapsed_s": 4754, "calls": 201, "context_tokens": 568_077, "input_tokens": 89_846_575,
        "cache_read_tokens": 89_583_908, "output_tokens": 100_504, "reasoning_tokens": 6117,
    })
    expect(button).to_contain_text("1h19m14s")
    button.click()
    for text in ["未缓存输入 262,667", "缓存命中 99.71%", "上下文 568,077", "其中推理 6,117"]:
        expect(stats).to_contain_text(text)


def test_document_urls_open_externally_without_file_registration(app):
    page, port, sid = app
    capture_socket(page)
    opened, paths = [], []

    def record(target):
        def intercept(route):
            target.append(route.request.post_data_json)
            route.fulfill(json={"ok": True})
        return intercept

    page.route("**/api/open-external", record(opened))
    page.route("**/api/files/ensure-registered", record(paths))
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "web-ref"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id=turn, content="References")
    for kind in ("doc", "file", "link"):
        url = f"https://docs.example.org/{kind}?view=1#section"
        name = f"Open {kind} reference"
        send_frame(page, sid, "ref.emit", turn_id=turn, kind=kind, name=name, ref_id=url, remote=kind == "file")
        with page.expect_response("**/api/open-external", timeout=5000):
            page.get_by_role("button", name=name, exact=True).click()
        assert opened[-1] == {"url": url}
    assert not paths
    send_frame(page, sid, "ref.emit", turn_id=turn, kind="doc", name="Local note", ref_id="notes.md")
    with page.expect_response("**/api/files/ensure-registered", timeout=5000):
        page.get_by_role("button", name="Local note", exact=True).click()
    assert paths[-1]["path"] == "notes.md"


def test_successful_checkpoint_retry_clears_failed_visual(app):
    page, port, sid = app
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    turn = "retry-success-clears-red"
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id=turn, content="Partial answer")
    send_frame(page, sid, "error", turn_id=turn, message="no chunk for 180s")

    expect(page.get_by_test_id("error-card")).to_be_visible()
    expect(page.get_by_text("Reply interrupted", exact=False)).to_be_visible()

    # 服务端 checkpoint 重试沿用 UI turn id（执行 id 另加 --r 后缀）。
    send_frame(page, sid, "turn.start", turn_id=turn, agent_id="dev")
    send_frame(page, sid, "token.delta", turn_id=turn, content="Final answer")
    send_frame(page, sid, "message.end", turn_id=turn)

    expect(page.get_by_test_id("error-card")).to_have_count(0)
    expect(page.get_by_text("Reply interrupted", exact=False)).to_have_count(0)
    expect(page.get_by_text("Partial answer", exact=True)).to_be_visible()
    expect(page.get_by_text("Final answer", exact=True)).to_be_visible()


@pytest.mark.parametrize("use_real_path", [False, True])
def test_save_messages_requires_isolation(monkeypatch, use_real_path):
    import _sidecar
    from pathlib import Path

    if use_real_path:
        monkeypatch.setenv("GINNO_HOME", str(Path(_sidecar._REAL_HOME) / ".ginno"))
    else:
        monkeypatch.delenv("GINNO_HOME", raising=False)
    monkeypatch.setitem(save_messages.__globals__, "FileCheckpointer", lambda *a: pytest.fail("unsafe seed"))
    with pytest.raises(RuntimeError, match="GINNO_HOME"):
        save_messages("isolation-probe", [])


def test_inline_history_thumbnail_retry_and_original(app):
    import base64
    import io

    from PIL import Image

    page, port, sid = app
    buf = io.BytesIO()
    Image.new("RGB", (1200, 600), "blue").save(buf, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    save_messages(sid, [HumanMessage(id="photo", content=[
        {"type": "text", "text": "Photo question"}, {"type": "image_url", "image_url": {"url": data}},
    ]), AIMessage(id="caption", content="Blue")])
    requests = []
    page.on("request", lambda req: requests.append(req.url) if "/history/images/" in req.url else None)
    page.route("**/history/images/*?edge=640", lambda route: route.abort(), times=1)
    open_session(page, port, sid)
    row = page.locator('[data-msg-id="photo"]')
    row.get_by_role("button", name="Retry", exact=True).click(timeout=15000)
    thumb = row.locator('img[src*="edge=640"]')
    expect(thumb).to_be_visible()
    thumb.evaluate("img => img.decode()")
    assert thumb.evaluate("img => img.naturalWidth") == 640
    assert requests and all("edge=640" in url for url in requests)
    thumb.click()
    original = page.locator('.lightbox-img img')
    expect(original).to_be_visible()
    original.evaluate("img => img.decode()")
    assert original.evaluate("img => img.naturalWidth") == 1200
    assert requests[-1] == requests[0].split("?")[0]
