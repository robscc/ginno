"""Browser coverage for native Code Mode with the real sidecar and a scripted model."""

import json
import re
from urllib.parse import urlparse

import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

pytestmark = pytest.mark.e2e

SETTINGS = "/api/settings/experiments/code-mode"
TARGET = ("runId", "parentToolCallId", "innerCallId", "approvalId")
DONE = "Code Mode fixture finished."
BEFORE = "This is an existing conversation."
AFTER = "The same conversation is using ordinary tools."


def _call(name, **args):
    return {"name": name, "args": args}


def _parents(history):
    return [block for row in history["messages"] for block in row["blocks"] if block["kind"] == "tool"]


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_code_mode_settings_approval_and_lazy_history(tmp_path, tmp_path_factory, monkeypatch, locale):
    harness._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    workspace = tmp_path_factory.mktemp("code-mode-workspace")
    source = workspace / "input.txt"
    report = workspace / "report.txt"
    source.write_text("first\nsecond\n", encoding="utf-8")
    code = "\n".join([
        f'text = tool("read_file", {{"path": {json.dumps(str(source))}}})',
        f'written = tool("write_file", {{"path": {json.dumps(str(report))}, "content": text}})',
        'check = tool("bash", {"command": "printf checked; exit 7", "timeout": 5})',
        '{"written": written["bytes_written"], "exit": check["exit_code"]}',
    ])
    scripts = [
        {"content": BEFORE},
        {"tool_calls": [_call("repl", code=code), _call("repl", code="6 * 7"),
                        _call("repl", code="from concurrent.futures import ThreadPoolExecutor"), _call("read_file", path=str(source))]},
        {"content": DONE},
    ]
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps(scripts))
    defaults = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **defaults, "language": locale, "bypass_permissions": False,
        "permissions": {"allow": ["repl", "read_file", "bash"], "ask": ["write_file"], "deny": []},
    })
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        settings = harness._api(port, "GET", SETTINGS)
        assert settings == {
            "enabled": False, "available": True, "reason": None, "revision": 0, "appliesTo": "next_turn",
        }
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(workspace), "title": "Before Code Mode",
        })["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                context = browser.new_context()
                context.add_init_script(f"localStorage.setItem('ginno.language', {json.dumps(locale)})")
                page = context.new_page()
                capture_socket(page)
                detail_requests = []
                wire = {"incoming": [], "outgoing": []}

                def monitor(socket):
                    socket.on("framereceived", lambda text: wire["incoming"].append(json.loads(text)))
                    socket.on("framesent", lambda text: wire["outgoing"].append(json.loads(text)))

                page.on("websocket", monitor)
                page.on("request", lambda req: detail_requests.append(req.url) if "/code-mode/runs/" in req.url else None)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                composer = page.locator("textarea")
                composer.fill("Start before Code Mode is enabled.")
                composer.press("Enter")
                expect(page.get_by_text(BEFORE, exact=True)).to_be_visible()
                page.goto(f"http://127.0.0.1:{port}/settings/general", wait_until="load")
                section = page.locator("#experimental")
                title = "实验特性" if locale == "zh-CN" else "Experimental features"
                expect(section.get_by_role("heading", name=title)).to_be_visible()
                toggle = section.get_by_role("switch", name="Code Mode")
                expect(toggle).to_be_enabled()
                expect(toggle).not_to_be_checked()
                scope = (
                    "从本地聊天会话的下一条新消息开始生效。当前回合和审批沿用原模式。"
                    if locale == "zh-CN"
                    else "Applies to the next new message in a local chat. Current turns and approvals keep their original mode."
                )
                expect(section.get_by_text(scope, exact=True)).to_be_visible()

                attempted = []

                def fail_patch(route):
                    if route.request.method == "PATCH":
                        attempted.append(route.request.post_data_json)
                        route.fulfill(status=500, json={"detail": "fixture write failure"})
                    else:
                        route.continue_()

                page.route(f"**{SETTINGS}", fail_patch)
                toggle.click()
                failure = "无法保存 Code Mode 设置。" if locale == "zh-CN" else "Could not save the Code Mode preference."
                expect(section.get_by_role("status")).to_have_text(failure)
                expect(toggle).not_to_be_checked()
                assert attempted == [{"enabled": True, "ifRevision": 0}]
                page.unroute(f"**{SETTINGS}", fail_patch)
                with page.expect_response(lambda r: r.url.endswith(SETTINGS) and r.request.method == "PATCH") as patch:
                    toggle.click()
                assert patch.value.ok
                assert patch.value.request.post_data_json == {"enabled": True, "ifRevision": 0}
                expect(toggle).to_be_checked()

                assert harness._api(port, "GET", f"/api/sessions/{sid}")["code_mode_enabled"] is False
                open_session(page, port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                composer = page.locator("textarea")
                composer.fill("Run the isolated Code Mode fixture.")
                composer.press("Enter")
                permission = page.locator("[data-code-mode-approval]")
                expect(permission).to_be_visible(timeout=30_000)
                approval_id = permission.get_attribute("data-code-mode-approval")
                first = next(f for f in wire["incoming"] if f.get("approvalId") == approval_id)
                assert first["tool"] == "write_file"
                assert first["args"]["path"] == str(report)
                assert not report.exists()
                assert detail_requests == []

                # Another tab changes the preference while the real graph is parked.
                settings_page = page.context.new_page()
                settings_page.goto(f"http://127.0.0.1:{port}/settings/general", wait_until="load")
                switch = settings_page.locator("#experimental").get_by_role("switch", name="Code Mode")
                expect(switch).to_be_checked()
                with settings_page.expect_response(lambda r: r.url.endswith(SETTINGS) and r.request.method == "PATCH") as patch:
                    switch.click()
                assert patch.value.ok and patch.value.request.post_data_json == {"enabled": False, "ifRevision": 1}
                expect(switch).not_to_be_checked()
                settings_page.close()

                # Restart the sidecar with the current settings and reload the same conversation.
                stored = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
                monkeypatch.setattr(harness, "_settings", lambda: stored)
                monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
                    {"content": DONE},
                    {"tool_calls": [_call("read_file", path=str(report))]},
                    {"content": AFTER},
                ]))
                harness._stop(proc, log)
                assert proc.poll() is not None
                proc, log = harness._spawn(tmp_path, port)
                harness._wait_health(port)
                open_session(page, port, sid)
                wait_for_session_socket(page, sid, require_turn_state=True)
                expect(permission).to_have_attribute("data-code-mode-approval", approval_id)
                reissued = [f for f in wire["incoming"] if f.get("event") == "permission.request"]
                assert len(reissued) >= 2
                assert all({key: f[key] for key in TARGET} == {key: first[key] for key in TARGET} for f in reissued)
                permission.get_by_role("button", name="允许" if locale == "zh-CN" else "Allow", exact=True).click()
                expect(page.get_by_text(DONE, exact=True)).to_be_visible(timeout=30_000)
                page.wait_for_function("""() => !document.querySelector('[data-code-mode-approval]')""")
                replies = [f for f in wire["outgoing"] if f.get("type") == "permission_response"]
                assert replies == [{"type": "permission_response", "decision": "allow", **{k: first[k] for k in TARGET}}]
                assert report.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")

                # Run headers are sufficient to render counts before any detail request.
                url = f"/api/sessions/{sid}/history"
                page.wait_for_function("""async ({ url, done }) => {
                    const history = await fetch(url).then(r => r.json());
                    return history.messages?.some(m => m.blocks.some(b => b.kind === 'text' && b.text === done));
                }""", arg={"url": url, "done": DONE})
                parents = _parents(harness._api(port, "GET", url))
                assert [b["name"] for b in parents] == ["repl", "repl", "repl", "read_file"]
                native = parents[:3]
                assert [b["codeMode"]["innerCount"] for b in native] == [3, 0, 0]
                assert len({b["id"] for b in parents}) == 4
                assert all("code" not in b["codeMode"] and "innerCalls" not in b["codeMode"] for b in native)
                assert native[2]["failed"]
                assert "executionMode" not in parents[3]
                open_session(page, port, sid)
                expect(page.get_by_text(DONE, exact=True)).to_be_visible()
                fold = page.locator("[data-process-fold] > button")
                expect(fold).to_have_count(1)
                expect(fold).to_contain_text("共 4 项操作" if locale == "zh-CN" else "4 actions")
                stats = fold.locator("[data-process-stats]")
                expect(stats).to_have_text("读取 × 1 · Code Mode × 3" if locale == "zh-CN" else "Read × 1 · Code Mode × 3")
                if fold.get_attribute("aria-expanded") == "false":
                    fold.click()
                cards = page.locator("[data-code-mode-run]")
                expect(cards).to_have_count(3)
                assert detail_requests == []
                run_id = native[0]["codeMode"]["runId"]
                card = page.locator(f'[data-code-mode-run="{run_id}"]')
                summary = card.get_by_role("button", name="Code Mode", exact=False)
                expect(summary).to_contain_text("工具 · Code Mode" if locale == "zh-CN" else "tool · Code Mode")
                expect(summary).not_to_contain_text(re.compile(r"\d+\s*(?:次内置调用|built-in calls?)"))
                expect(summary).to_have_attribute("aria-expanded", "false")
                summary_link = summary.get_attribute("aria-controls")
                assert summary_link
                expect(card.locator(f'[id="{summary_link}"]')).to_be_hidden()
                ordinary = page.locator("[data-process-fold] button[data-reveal-record]").last
                expect(ordinary).not_to_contain_text("Code Mode")
                original_viewport = page.viewport_size
                for width, color in ((1120, "light"), (900, "dark")):
                    page.set_viewport_size({"width": width, "height": 760})
                    page.emulate_media(color_scheme=color)
                    if color == "light":
                        expect(page.locator("html")).to_have_class(re.compile(r"\blight\b"))
                    else:
                        expect(page.locator("html")).not_to_have_class(re.compile(r"\blight\b"))
                    assert summary.bounding_box()["height"] == ordinary.bounding_box()["height"]
                    assert abs(summary.locator("[data-tool-row-label]").bounding_box()["x"]
                               - ordinary.locator("[data-tool-row-label]").bounding_box()["x"]) < 1
                    metrics = stats.evaluate("""el => {
                        const button = el.closest('button').getBoundingClientRect();
                        const stats = el.getBoundingClientRect();
                        return {align: getComputedStyle(el).textAlign, inset: button.right - stats.right,
                            scroll: el.scrollWidth, width: el.clientWidth, button: button.width};
                    }""")
                    assert metrics["align"] == "right", metrics
                    assert 0 <= metrics["inset"] <= 12, metrics
                    assert metrics["scroll"] <= metrics["width"], metrics
                assert original_viewport
                page.set_viewport_size(original_viewport)
                detail_url = f"/api/sessions/{sid}/code-mode/runs/{run_id}"
                with page.expect_response(lambda r: urlparse(r.url).path == detail_url) as detail_response:
                    summary.press("Enter")
                detail = detail_response.value.json()
                assert detail_response.value.ok
                assert detail["parentToolCallId"] == native[0]["id"]
                assert [step["name"] for step in detail["innerCalls"]] == ["read_file", "write_file", "bash"]
                expect(card.locator("[data-code-mode-python]")).to_have_text(code)
                steps = card.locator("[data-code-mode-step]")
                expect(steps).to_have_count(3)
                expect(steps.nth(2)).to_contain_text("退出码 7" if locale == "zh-CN" else "Exit code 7")
                expect(steps.nth(2)).to_contain_text("printf checked; exit 7")
                assert json.loads(card.locator("[data-code-mode-result]").inner_text()) == {"written": 13, "exit": 7}
                summary.click()
                summary.click()
                expect(card.locator("[data-code-mode-python]")).to_be_visible()
                assert [urlparse(path).path for path in detail_requests] == [detail_url]

                pure = cards.nth(1)
                expect(pure.get_by_role("button")).to_contain_text("已完成" if locale == "zh-CN" else "Completed")
                pure.get_by_role("button").press("Space")
                expect(pure.get_by_text("纯 Python 计算" if locale == "zh-CN" else "Pure Python", exact=True)).to_be_visible()
                expect(pure.locator("[data-code-mode-python]")).to_have_text("6 * 7")
                expect(pure.locator("[data-code-mode-result]")).to_have_text("42")
                expect(pure.locator("[data-code-mode-step]")).to_have_count(0)
                error = cards.nth(2)
                expect(error.get_by_role("button")).to_contain_text("失败" if locale == "zh-CN" else "Failed")
                error.get_by_role("button").click()
                expect(error.get_by_text(
                    "未发起内置调用" if locale == "zh-CN" else "No built-in calls started", exact=True,
                )).to_be_visible()
                expect(error.locator("[data-code-mode-python]")).to_have_text("from concurrent.futures import ThreadPoolExecutor")
                expect(error.locator("[data-code-mode-result]")).to_contain_text("ImportError:")
                expect(error.locator("[data-code-mode-result]")).to_contain_text("concurrent.futures")
                # Historical write diff comes from the canonical runtime detail.
                assert detail["innerCalls"][1].get("diff"), "write_file detail is missing its diff"
                expect(steps.nth(1).locator("summary")).to_contain_text("查看差异" if locale == "zh-CN" else "Show diff")
                steps.nth(1).locator("summary").click()
                expect(steps.nth(1)).to_contain_text("first")
                expect(page.get_by_text(BEFORE, exact=True)).to_be_visible()

                # A genuinely new turn uses the disabled graph in the very same session.
                composer = page.locator("textarea")
                composer.fill("Continue after disabling Code Mode.")
                composer.press("Enter")
                expect(page.get_by_text(AFTER, exact=True)).to_be_visible()
                page.wait_for_function("""async ({ url, done }) => {
                    const history = await fetch(url).then(r => r.json());
                    return history.messages?.some(m => m.blocks.some(b => b.kind === 'text' && b.text === done));
                }""", arg={"url": url, "done": AFTER})
                last = _parents(harness._api(port, "GET", url))[-1]
                assert last["name"] == "read_file" and "executionMode" not in last
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)


@pytest.mark.timeout(60)
def test_reconnect_after_expiry_closes_original_tab_approval(tmp_path, monkeypatch):
    from ginno_runtime.code_mode import store
    from playwright.sync_api import expect, sync_playwright

    harness._require_runtime()
    destination = tmp_path / "expired-write.txt"
    code = f'tool("write_file", {{"path":{json.dumps(str(destination))},"content":"fixture"}})'
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"tool_calls": [_call("repl", code=code)]}, {"content": DONE},
    ]))
    defaults = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {
        **defaults, "code_mode": {"enabled": True, "revision": 1}, "bypass_permissions": False,
        "permissions": {"allow": ["repl"], "ask": ["write_file"]},
    })
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Expiry",
        })["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                active, observer = browser.new_page(), browser.new_page()
                capture_socket(active)
                open_session(active, port, sid)
                wait_for_session_socket(active, sid, require_turn_state=True)
                active.locator("textarea").fill("Run the expiry fixture.")
                active.locator("textarea").press("Enter")
                card = active.locator("[data-code-mode-approval]")
                expect(card).to_be_visible()
                approval = card.get_attribute("data-code-mode-approval")
                with store.connection("default", write=True) as db:
                    assert db.execute("UPDATE cm_approval SET expires_at=0 WHERE approval_id=?", (approval,)).rowcount == 1
                open_session(observer, port, sid)
                expect(active.get_by_text(DONE, exact=True)).to_be_visible(timeout=20_000)
                expect(card).to_have_count(0)
                expect(observer.locator("[data-code-mode-approval]")).to_have_count(0)
                assert not destination.exists()
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)
