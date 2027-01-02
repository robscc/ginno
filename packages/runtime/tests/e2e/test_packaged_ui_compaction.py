"""Session activity in the sidebar and TopBar against an isolated sidecar."""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import test_packaged_ui_tasks_overview as smoke
from test_packaged_ui_transcript_event_rows import capture_socket, send_frame, wait_for_session_socket

pytestmark = pytest.mark.e2e


@pytest.fixture
def held_summary():
    release = threading.Event()
    summary_requests = []

    class ModelGateway(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            summary = any(
                message["role"] == "system"
                and message["content"].startswith("You are a context summarization agent.")
                for message in request["messages"]
            )
            if summary:
                summary_requests.append(sum(len(message["content"]) for message in request["messages"]))
                if not release.wait(60):
                    self.send_error(504)
                    return
                text = "A summary of the early discussion."
            else:
                prompt = next(message["content"] for message in reversed(request["messages"]) if message["role"] == "user")
                text = "The first answer." if prompt == "First question" else "The second answer."
            common = {"id": "activity-fixture", "created": 1, "model": request["model"]}
            if request.get("stream"):
                chunk = {**common, "object": "chat.completion.chunk"}
                events = [
                    dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]),
                    dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
                ]
                data = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
                content_type = "text/event-stream"
            else:
                data = json.dumps(dict(common, object="chat.completion", choices=[{
                    "index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop",
                }]))
                content_type = "application/json"
            body = data.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelGateway) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", release, summary_requests
        finally:
            release.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("historical", [False, True], ids=["cold", "history"])
def test_compaction_shows_estimate_when_history_is_available(tmp_path, monkeypatch, held_summary, historical):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    model_url, release, summary_requests = held_summary
    settings = smoke._settings()
    settings["context"] = {"compact_keep_turns": 1, "compaction_enabled": False}
    settings["providers"]["custom"].update(base_url=model_url, default_model="m", timeout_s=65)
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    history_path = tmp_path / "compaction_history.jsonl"
    if historical:
        sample = {"d": 20, "n": 2, "input_chars": 1_000}
        history_path.write_text((json.dumps(sample) + "\n") * 2, encoding="utf-8")
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port, fake_llm=False)
    try:
        smoke._wait_health(port)
        first, other = "Activity under compaction", "Unrelated idle conversation"
        sid, _ = [smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title,
            "provider": "custom", "model": "m",
        })["id"] for title in (first, other)]
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.emulate_media(reduced_motion="no-preference")
                capture_socket(page)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                first_row = page.locator(".nav-item").filter(has=page.get_by_text(first, exact=True))
                other_row = page.locator(".nav-item").filter(has=page.get_by_text(other, exact=True))
                top = page.locator(".topbar-session-activity")
                first_row.get_by_text(first, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)
                composer = page.locator("textarea").first
                send = page.get_by_role("button", name="Send", exact=True)
                for request, reply in [("First question", "The first answer."), ("Second question", "The second answer.")]:
                    composer.fill(request)
                    composer.press("Enter")
                    expect(page.get_by_text(reply, exact=True)).to_be_visible(timeout=15_000)
                    expect(page.get_by_title(re.compile(r"^Stop"))).to_have_count(0)

                composer.fill("/compact")
                composer.press("Escape")  # dismiss the slash-command suggestions
                composer.press("Enter")
                transcript_status = page.get_by_role("status").filter(has_text="Summarizing conversation history")
                expect(transcript_status).to_be_visible()
                expect(page.locator("[data-chat-scroll]").get_by_text("/compact", exact=True)).to_be_visible()
                expect(page.get_by_text("(empty reply)", exact=True)).to_have_count(0)
                expect(page.get_by_text("Summarizing conversation history…", exact=True)).to_have_count(1)
                rail = page.locator("[data-compaction-progress]")
                progress = rail.get_by_role("progressbar")
                active_track = rail.locator('[data-compaction-track="active"]')
                if historical:
                    expect(progress).to_have_attribute("aria-valuetext", re.compile(r"Step 1 of 2.*Approx\. \d+%"))
                    expect(progress).to_have_attribute("aria-valuenow", re.compile(r"^[1-9]\d?$"))
                    expect(active_track).to_have_attribute("data-estimated", "true")
                    assert active_track.evaluate("el => getComputedStyle(el, '::after').animationName") == "none"
                else:
                    expect(progress).to_have_attribute("aria-valuetext", "Step 1 of 2. Summarize history")
                    assert progress.get_attribute("aria-valuenow") is None
                    expect(rail).not_to_contain_text(re.compile(r"\d+%|\bs left"))
                    assert active_track.evaluate("el => getComputedStyle(el, '::after').animationName") == "ginno-compaction-glide"
                composer.fill("Draft to use after compaction")
                expect(page.get_by_role("button", name="Queue message", exact=True)).to_be_enabled()
                composer.press("Enter")
                expect(composer).to_have_value("")
                pending = page.get_by_text("Queued to send (1)", exact=True)
                expect(pending).to_be_visible()
                expect(page.locator("[data-chat-scroll]").get_by_text("Draft to use after compaction", exact=True)).to_have_count(0)
                composer.fill("Keep editing while waiting")
                collapse = rail.get_by_role("button", name="Collapse progress")
                collapse.click()
                expect(rail.get_by_role("button", name="Expand progress")).to_have_attribute("aria-expanded", "false")
                expect(active_track).to_be_visible()
                assert smoke._api(port, "GET", "/api/running")["compacting"] == [sid]
                for container in (first_row, top):
                    badge = container.get_by_role("img", name="Compacting conversation")
                    expect(badge).to_have_css("width", "16px")
                    expect(badge.locator(".wheel")).to_have_css("animation-name", "ginno-compaction-wheel")
                expect(other_row.get_by_role("img", name="Compacting conversation")).to_have_count(0)

                # Emulate Reduced Motion while the same real compaction is held.
                page.emulate_media(reduced_motion="reduce")
                expect(top.get_by_role("img", name="Compacting conversation").locator(".wheel")).to_have_css("animation-name", "none")
                assert active_track.evaluate("el => getComputedStyle(el, '::after').animationName") == "none"
                page.evaluate("sid => window.__transcriptTestSockets.find(ws => new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN).close()", sid)
                expect(rail).to_have_attribute("data-stage", "reconnecting")
                expect(progress).to_have_count(0)
                expect(rail).to_have_attribute("data-stage", "summarizing", timeout=12_000)
                if historical:
                    expect(progress).to_have_attribute("aria-valuenow", re.compile(r"^[1-9]\d?$"))
                expect(composer).to_have_value("Keep editing while waiting")
                expect(pending).to_be_visible()

                other_row.get_by_text(other, exact=True).click()
                expect(top.get_by_role("img", name="Idle")).to_be_visible()
                expect(first_row.get_by_role("img", name="Compacting conversation")).to_be_visible()
                expect(rail).to_have_count(0)
                expect(pending).to_have_count(0)
                expect(composer).to_have_value("")

                pin = browser.new_page(viewport={"width": 420, "height": 540}, reduced_motion="reduce")
                pin.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
                capture_socket(pin)
                pin.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
                wait_for_session_socket(pin, sid, require_turn_state=True)
                pin_rail = pin.locator("[data-compaction-progress]")
                expect(pin_rail).to_have_attribute("data-stage", "summarizing")
                if historical:
                    expect(pin_rail.get_by_role("progressbar")).to_have_attribute("aria-valuenow", re.compile(r"^[1-9]\d?$"))
                if historical:
                    # Exercise recovery when the main window misses the broadcast.
                    page.context.set_offline(True)
                    page.evaluate("sid => window.__transcriptTestSockets.find(ws => new URL(ws.url).pathname.endsWith('/' + sid) && ws.readyState === WebSocket.OPEN).close()", sid)
                release.set()
                expect(pin_rail).to_have_count(0)
                expect(pin.get_by_text("Context compacted", exact=False)).to_have_count(0)
                expect(pin.get_by_test_id("context-activity-unread")).to_be_visible()
                pin.get_by_test_id("context-activity-button").click()
                pin_receipt = pin.get_by_test_id("context-activity-panel").locator('[data-compaction-outcome="saved"]')
                expect(pin_receipt).to_contain_text("Context compacted")
                pin.close()
                if historical:
                    page.context.set_offline(False)
                expect(first_row.get_by_role("img", name="Compacting conversation")).to_have_count(0)
                assert smoke._api(port, "GET", "/api/running")["compacting"] == []
                assert len(summary_requests) == 1
                rows = [json.loads(line) for line in history_path.read_text().splitlines()]
                assert len(rows) == (3 if historical else 1)
                assert rows[-1]["input_chars"] == summary_requests[0]
                assert rows[-1]["total_s"] >= rows[-1]["d"] > 0
                first_row.get_by_text(first, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)
                expect(page.get_by_test_id("context-activity-unread")).to_be_visible()
                expect(page.get_by_text("(empty reply)", exact=True)).to_have_count(0)
                expect(page.get_by_text("Context compacted", exact=False)).to_have_count(0)
                ring = page.get_by_test_id("context-activity-button")
                ring.click()
                panel = page.get_by_test_id("context-activity-panel")
                receipt = panel.locator('[data-compaction-outcome="saved"]')
                expect(receipt).to_have_count(1)
                expect(receipt).to_contain_text("History tokens")
                panel.get_by_role("button", name="Close context activity").click()
                expect(transcript_status).to_have_count(0)
                expect(top.get_by_role("img", name="Idle")).to_be_visible()
                expect(composer).to_have_value("Keep editing while waiting")
                expect(pending).to_have_count(0)
                expect(page.locator("[data-chat-scroll]").get_by_text("Draft to use after compaction", exact=True)).to_have_count(1)
                expect(send).to_be_enabled()

                page.reload(wait_until="load")
                first_row.get_by_text(first, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)
                expect(page.get_by_text("(empty reply)", exact=True)).to_have_count(0)
                expect(page.get_by_text("Context compacted", exact=False)).to_have_count(0)
                ring.click()
                expect(receipt).to_have_count(1)
                expect(receipt).to_contain_text("Context compacted")
                expect(page.get_by_test_id("context-activity-unread")).to_have_count(0)
            finally:
                release.set()
                browser.close()
    finally:
        smoke._stop(proc, log)


def test_topbar_waves_while_ask_user_waits(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps([
        {"content": "", "tool_calls": [{"name": "ask_user", "args": {
            "question": "Which format?", "options": ["Markdown", "Plain text"],
        }}]},
        {"content": "Format confirmed."},
    ]))
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        session = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Format conversation",
        })
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.emulate_media(reduced_motion="no-preference")
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                page.get_by_text(session["title"], exact=True).first.click()
                composer = page.locator("textarea").first
                composer.fill("Ask me to choose a format.")
                composer.press("Enter")
                top = page.locator(".topbar-session-activity")
                wait = top.get_by_role("img", name="Waiting for your answer")
                expect(wait.locator("svg")).to_have_css("animation-name", "ginno-waiting-hand-wave")
                expect(top.locator(".running-indicator")).to_have_count(0)
                expect(page.locator(".nav-item").get_by_role("img", name="Waiting for your answer")).to_be_visible()
                assert [entry["id"] for entry in smoke._api(port, "GET", "/api/running")["waiting"]] == [session["id"]]
                page.emulate_media(reduced_motion="reduce")
                expect(wait.locator("svg")).to_have_css("animation-name", "none")
                page.get_by_role("button", name="Markdown", exact=True).click()
                expect(page.get_by_text("Format confirmed.", exact=True)).to_be_visible()
                expect(wait).to_have_count(0)
                expect(top.get_by_role("img", name="Idle")).to_be_visible()
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)


def test_compaction_rail_moves_only_on_frames_and_uses_explicit_outcomes(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    settings = smoke._settings()
    settings["language"] = "zh-CN"
    monkeypatch.setattr(smoke, "_settings", lambda: settings)
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        title = "光轨阶段验证"
        sid = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": title,
        })["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.add_init_script("localStorage.setItem('ginno.language', 'zh-CN')")
                capture_socket(page)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                page.locator(".nav-item").get_by_text(title, exact=True).click()
                wait_for_session_socket(page, sid, require_turn_state=True)
                started = time.time() - 34
                send_frame(page, sid, "context.compacting", stage="summarizing", started_at=started)
                rail = page.locator("[data-compaction-progress]")
                expect(rail).to_have_attribute("data-stage", "summarizing")
                expect(rail.get_by_text(re.compile("已等 "))).to_be_visible()
                expect(rail.get_by_text(re.compile("可以先写草稿，或切换会话"))).to_be_visible()
                expect(rail.locator('[data-compaction-track="complete"]')).to_have_count(0)

                expanded_height = rail.bounding_box()["height"]
                rail.get_by_role("button", name="收起进度").click()
                expand = rail.get_by_role("button", name="展开进度")
                expect(expand).to_be_focused()
                expect(expand).to_have_attribute("aria-expanded", "false")
                expect(rail.get_by_role("status")).to_have_text("正在整理历史对话……")
                expect(rail.get_by_text(re.compile("已等 "))).to_be_visible()
                expect(rail.get_by_text(re.compile("可以先写草稿，或切换会话"))).to_be_hidden()
                expect(rail.get_by_text("整理历史", exact=True)).to_be_hidden()
                collapsed_height = rail.bounding_box()["height"]
                assert collapsed_height <= 32 and collapsed_height < expanded_height / 2

                send_frame(page, sid, "context.compacting", stage="writing", started_at=started)
                expect(rail.get_by_role("progressbar")).to_have_attribute("aria-valuetext", "第 2 步，共 2 步。保存摘要")
                expect(rail.locator('[data-compaction-track="complete"]')).to_have_count(1)
                assert rail.bounding_box()["height"] == collapsed_height
                expand.press("Enter")
                expect(rail.get_by_role("button", name="收起进度")).to_have_attribute("aria-expanded", "true")
                expect(rail.get_by_text("摘要已生成，正在写入这段对话。", exact=True)).to_be_visible()
                send_frame(page, sid, "context.compacting", stage="done", started_at=started - 15)
                expect(rail).to_have_attribute("data-stage", "writing")
                send_frame(page, sid, "context.compacting", stage="done", started_at=started)
                expect(rail).to_have_count(0)
                expect(page.locator("[data-compaction-outcome]")).to_have_count(0)
                summary_started = time.time() - 1_000
                estimate = {"started_at": summary_started, "summary_started_at": summary_started, "estimated_summary_s": 10}
                send_frame(page, sid, "context.compacting", stage="summarizing", **estimate)
                expect(rail.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "94")
                expect(rail.get_by_text("约 94%", exact=True)).to_be_visible()
                send_frame(page, sid, "context.compacting", stage="writing", **estimate)
                expect(rail.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "95")
                send_frame(page, sid, "context.compacting", stage="done", **estimate)
                expect(rail).to_have_count(0)
                for outcome, message in (("failed", "压缩失败：测试夹具"), ("skipped", "本次未保存新摘要。")):
                    send_frame(page, sid, "notice", compaction_outcome=outcome, turn_id=outcome, message=message)
                    send_frame(page, sid, "notice", compaction_outcome=outcome, turn_id=outcome, message=message)
                    expect(page.get_by_test_id("context-activity-unread")).to_be_visible()
                    expect(page.get_by_text(message, exact=True)).to_have_count(0)
                page.get_by_test_id("context-activity-button").click()
                panel = page.get_by_test_id("context-activity-panel")
                for outcome, message in (("failed", "压缩失败：测试夹具"), ("skipped", "本次未保存新摘要。")):
                    result = panel.locator(f'[data-compaction-outcome="{outcome}"]')
                    expect(result).to_have_count(1)
                    expect(result).to_contain_text(message)

                # The pin uses the same progress semantics in a narrower view.
                page.add_init_script(f"localStorage.setItem('ginno-pin-session', '{sid}')")
                page.set_viewport_size({"width": 420, "height": 540})
                page.emulate_media(reduced_motion="reduce", color_scheme="dark")
                page.goto(f"http://127.0.0.1:{port}/pin", wait_until="load")
                wait_for_session_socket(page, sid, require_turn_state=True)
                pin_progress = page.locator("[data-compaction-progress]")
                send_frame(page, sid, "turn.state", running=False, compacting=True,
                           compaction_stage="writing", compaction_started_at=started)
                expect(pin_progress).to_have_attribute("data-stage", "writing")
                expect(pin_progress.get_by_role("progressbar")).to_have_attribute("aria-valuetext", "第 2 步，共 2 步。保存摘要")
                assert pin_progress.locator('[data-compaction-track="active"]').evaluate(
                    "el => getComputedStyle(el, '::after').animationName"
                ) == "none"
                pin_draft = page.locator("textarea").first
                pin_draft.fill("浮窗草稿")
                pin_draft.press("Enter")
                expect(pin_draft).to_have_value("浮窗草稿")
                send_frame(page, sid, "turn.state", running=False, compacting=False)
                expect(pin_progress).to_have_count(0)
                expect(pin_draft).to_have_value("浮窗草稿")
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)
