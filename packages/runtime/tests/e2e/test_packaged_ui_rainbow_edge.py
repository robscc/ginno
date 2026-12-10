"""Status indicators for running sessions and blocked goals in the session list."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import app as app
from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

from ginno_runtime.goals import store as goal_store

pytestmark = pytest.mark.e2e

PROMPT = "Check the running session"
ANSWER = "Running session finished."
FOLLOWUP = "Send after the session becomes idle"
FOLLOWUP_ANSWER = "The follow-up was accepted."


@pytest.fixture
def model_gateway():
    harness._require_runtime()
    started = threading.Event()
    release = threading.Event()

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            messages = json.dumps(request["messages"])
            if PROMPT in messages:
                started.set()
                if not release.wait(20):
                    self.send_error(504)
                    return
            answer = FOLLOWUP_ANSWER if FOLLOWUP in messages else ANSWER
            chunk = {"id": "chatcmpl_rainbow", "object": "chat.completion.chunk", "created": 1, "model": request["model"]}
            events = [
                dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None}]),
                dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
            ]
            body = ("".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", started, release
        finally:
            release.set()
            server.shutdown()
            thread.join()


def test_packaged_ui_running_rainbow_edge(tmp_path, monkeypatch, model_gateway):
    from playwright.sync_api import expect, sync_playwright

    base_url, started, release = model_gateway
    settings = harness._settings()
    settings["providers"]["custom"].update(base_url=base_url, default_model="m", timeout_s=30)
    monkeypatch.setattr(harness, "_settings", lambda: settings)
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port, fake_llm=False)
    try:
        harness._wait_health(port)
        title = "Rainbow Edge E2E"
        idle_title = "Idle Edge E2E"
        sessions = [harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": name,
            "provider": "custom", "model": "m",
        }) for name in (title, idle_title)]
        sid = sessions[0]["id"]

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.emulate_media(reduced_motion="no-preference")
                capture_socket(page)
                # Set the shell's poll outside the test window so a stale
                # snapshot can only converge through the WebSocket refresh.
                page.add_init_script("""
                    (() => {
                        const startInterval = window.setInterval.bind(window);
                        window.setInterval = (fn, ms, ...args) =>
                            startInterval(fn, ms === 5000 ? 60000 : ms, ...args);
                    })();
                """)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                rows = page.locator(".nav-item")
                target = rows.filter(has=page.get_by_text(title, exact=True))
                idle = rows.filter(has=page.get_by_text(idle_title, exact=True))
                target.get_by_text(title, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)
                edge = target.locator(".running-rainbow-edge")
                top = page.locator(".topbar-session-activity")
                expect(idle).to_be_visible()
                expect(edge).to_have_count(0)
                composer = page.locator("textarea")
                composer.fill(PROMPT)
                composer.press("Enter")
                assert started.wait(10), "The chat turn never reached its configured model"
                running = harness._api(port, "GET", "/api/running")["sessions"]
                assert {session["id"] for session in running} == {sid}
                expect(edge).to_be_visible(timeout=10_000)
                core = top.get_by_role("img", name="Running").locator(".core")
                expect(core).to_be_visible()
                assert core.evaluate("el => getComputedStyle(el, '::before').animationName") == "ginno-rainbow-spin"
                expect(idle.locator(".running-rainbow-edge")).to_have_count(0)
                assert "linear-gradient" in edge.evaluate("el => getComputedStyle(el).backgroundImage")
                expect(edge).to_have_css("animation-name", "ginno-rainbow-edge")
                expect(edge).to_have_css("width", "3px")

                # Model the race: the read triggered by message.end still
                # reports running. The following refresh must use the runtime.
                stale_snapshot = {"ok": True, "sessions": running, "tasks": [], "count": 1}
                page.route("**/api/running", lambda route: route.fulfill(json=stale_snapshot), times=1)
                release.set()
                expect(page.get_by_text(ANSWER, exact=True)).to_be_visible()
                expect(edge).to_have_count(0, timeout=5_000)
                expect(top.get_by_role("img", name="Idle")).to_be_visible()
                assert harness._api(port, "GET", "/api/running")["sessions"] == []

                composer.fill(FOLLOWUP)
                composer.press("Enter")
                expect(page.get_by_text(FOLLOWUP_ANSWER, exact=True)).to_be_visible()
            finally:
                release.set()
                browser.close()
    finally:
        harness._stop(proc, log)


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_blocked_goal_icon_for_an_unopened_session_and_live_status_change(app, tmp_path):
    from playwright.sync_api import expect

    page, port, sid = app
    other_title = "当前处理的会话"
    other = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": other_title,
    })["id"]
    goal = goal_store.create_goal("default", sid, "核对源报告")
    goal_store.update_status("default", sid, "blocked", blocked_reason="需要补充源报告。")
    goal_path = f"/api/sessions/{sid}/goal"
    page.set_viewport_size({"width": 900, "height": 620})
    capture_socket(page)
    # Disable catch-up polling in the test window. An open session's change
    # must refresh the sidebar through a goal event, even after switching away.
    page.add_init_script("""(() => {
        localStorage.setItem('ginno-theme', 'pixel-desktop');
        const startInterval = window.setInterval.bind(window);
        window.setInterval = (fn, ms, ...args) => startInterval(fn, ms === 5000 ? 60_000 : ms, ...args);
    })();""")
    goal_requests = []
    page.on("request", lambda req: goal_requests.append(req.url) if req.url.endswith(goal_path) else None)
    open_session(page, port, other)
    sidebar = page.locator('[data-workspace-pane="sessions"]')
    blocked = sidebar.locator(".nav-item").filter(has=page.get_by_text("Transcript event rows", exact=True))
    normal = sidebar.locator(".nav-item").filter(has=page.get_by_text(other_title, exact=True))
    icon = blocked.get_by_role("img", name="目标受阻", exact=True)
    blocked.scroll_into_view_if_needed()
    expect(icon).to_be_in_viewport()
    expect(icon).to_have_attribute("title", "目标受阻")
    expect(sidebar.get_by_role("img", name="目标受阻", exact=True)).to_have_count(1)
    assert not goal_requests

    blocked.get_by_text("Transcript event rows", exact=True).click()
    wait_for_session_socket(page, sid, require_turn_state=True)
    expect(page.get_by_test_id("goal-blocked-card")).to_contain_text("需要补充源报告。")
    expect(icon).to_be_visible()
    normal.get_by_text(other_title, exact=True).click()
    expect(page.get_by_role("heading", name=other_title, exact=True)).to_be_visible()
    expect(icon).to_be_visible()

    # Pausing publishes only a goal status event. No turn can wake up and
    # incidentally refresh /api/running before the assertion.
    result = harness._api(port, "PUT", goal_path, {"status": "paused", "expected_goal_id": goal["goal_id"]})
    assert result["goal"]["status"] == "paused"
    expect(icon).to_have_count(0)
    expect(page.get_by_role("heading", name=other_title, exact=True)).to_be_visible()
