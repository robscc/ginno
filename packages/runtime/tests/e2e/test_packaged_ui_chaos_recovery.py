"""Real Chromium recovery across a sidecar restart, lost send or lost terminal frame.

After exporting apps/web, run in packages/runtime with GINNO_E2E_RUNTIME=source
GINNO_E2E_STRICT=1 uv run --no-sync pytest -s tests/e2e/test_packaged_ui_chaos_recovery.py
"""

from __future__ import annotations

import json
import time
from contextlib import ExitStack

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

BEFORE = "chaos-alpha-first"
DRAFT = "chaos-alpha-draft"
OTHER = "chaos-beta-only"
REPLIES = {DRAFT: "alpha resumed", OTHER: "beta answered", BEFORE: "alpha recorded"}

# Register before the app so the terminal frame never reaches its handlers.
# Only native responses on a new socket can satisfy the recovery barrier.
_PROBE = """
window.chaos = {sockets: [], invokes: [], lost: 0};
window.WebSocket = class extends WebSocket {
  constructor(...args) {
    super(...args);
    const path = new URL(this.url).pathname;
    if (!path.startsWith('/api/ws/sessions/')) return;
    this.sid = path.split('/').pop();
    chaos.sockets.push(this);
    this.addEventListener('message', e => {
      if (!e.isTrusted) return;
      const frame = JSON.parse(e.data);
      if (frame.event === 'turn.state') this.probed = true;
      if (frame.event === 'token.delta' && chaos.drop === this.sid) {
        e.stopImmediatePropagation();
        return;
      }
      if (frame.event === 'message.end' && chaos.drop === this.sid) {
        e.stopImmediatePropagation();
        delete chaos.drop;
        chaos.lost++;
        this.close();
      }
    });
  }
  send(data) {
    if (this.sid && typeof data === 'string') {
      const frame = JSON.parse(data);
      if (frame.type === 'invoke' && chaos.dropSend === this.sid) {
        delete chaos.dropSend;
        chaos.unsent = frame.message;
        this.close();
        return;
      }
      if (frame.type === 'invoke') chaos.invokes.push([this.sid, frame.message]);
    }
    return super.send(data);
  }
};
"""


def _connected(page, sid, start=0):
    page.wait_for_function(
        """([sid, start]) => chaos.sockets.slice(start).some(ws =>
        ws.sid === sid && ws.readyState === WebSocket.OPEN && ws.probed)""",
        arg=[sid, start],
    )


def _history(port, sid, prompts):
    expected = [
        (role, text)
        for prompt in prompts
        for role, text in [("user", prompt), ("assistant", REPLIES[prompt])]
    ]
    deadline = time.monotonic() + 10
    while True:
        rows = smoke._api(port, "GET", f"/api/sessions/{sid}/history")["messages"]
        actual = [
            (row["role"], block["text"])
            for row in rows
            for block in row["blocks"]
            if block["kind"] == "text"
        ]
        if actual == expected:
            return
        if time.monotonic() >= deadline:
            assert actual == expected
        time.sleep(0.1)


@pytest.mark.parametrize("fault", ["restart", "lost-end", "lost-send", "lost-read"])
def test_packaged_ui_chaos_recovery(tmp_path, fault):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    ledger = tmp_path / "model.jsonl"
    env = {
        "GINNO_FAKE_LLM_LOG": str(ledger),
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps(
            [{"when": key, "content": reply} for key, reply in REPLIES.items()]
        ),
    }
    with ExitStack() as stack:
        server = stack.enter_context(smoke._spawn_isolated(tmp_path, extra_env=env))
        server.wait_health()
        port = server.port
        a, b = [
            smoke._api(
                port,
                "POST",
                "/api/sessions",
                {
                    "project_slug": "default",
                    "workspace": str(tmp_path),
                    "title": title,
                },
            )["id"]
            for title in ("Alpha", "Beta")
        ]
        pw = stack.enter_context(sync_playwright())
        browser, page = smoke._new_page(pw)
        stack.callback(browser.close)
        page.set_default_timeout(20_000)
        page.add_init_script(_PROBE)
        page.add_init_script(f"localStorage.setItem('ginno-last-session', '{a}')")
        page.goto(server.base + "/")
        document = page.evaluate("performance.timeOrigin")
        _connected(page, a)
        composer = page.locator("textarea:visible")
        transcript = page.locator("[data-msg-id]")

        def visible(prompt):
            for text in (prompt, REPLIES[prompt]):
                match = transcript.filter(has_text=text)
                expect(match).to_have_count(1, timeout=15_000)
                expect(match).to_be_visible()

        def switch(title, sid):
            page.locator(f'button[title^="{title}"]').first.click()
            expect(page.locator(f'button[title^="{title}"][aria-current="page"]')).to_be_visible()
            _connected(page, sid)

        start = page.evaluate("chaos.sockets.length")
        if fault == "lost-end":
            page.evaluate("sid => chaos.drop = sid", a)
        composer.fill(BEFORE)
        composer.press("Enter")
        if fault == "lost-end":
            page.wait_for_function("chaos.lost === 1")
            print("Dropped real message.end", flush=True)
        else:
            visible(BEFORE)
        _history(port, a, [BEFORE])
        if fault in ("lost-send", "lost-read"):
            # Send identical text a second time, but lose it before it reaches the server.
            # The older successful turn cannot acknowledge or erase this local payload.
            start = page.evaluate("chaos.sockets.length")
            history_url = f"**/api/sessions/{a}/history?*"
            if fault == "lost-read":
                page.route(history_url, lambda route: route.fulfill(status=503, body="offline"))
            page.evaluate("sid => chaos.dropSend = sid", a)
            composer.fill(BEFORE)
            composer.press("Enter")
            page.wait_for_function("chaos.unsent !== undefined")
            assert page.evaluate("chaos.unsent") == BEFORE
            _connected(page, a, start)
            retry = page.get_by_role("button", name="Send failed, click to retry")
            if fault == "lost-read":
                failed = transcript.filter(has_text="Delivery unconfirmed")
                expect(failed).to_be_visible(timeout=8000)
                expect(transcript).to_have_count(3)
                expect(retry).to_have_count(0)
                page.unroute(history_url)
            else:
                failed = transcript.filter(has=retry)
            expect(failed).to_have_count(1)
            expect(transcript.filter(has_text=BEFORE)).to_have_count(2)
            _history(port, a, [BEFORE])
            failed.hover()
            failed.get_by_role("button", name="Edit & resend", exact=True).click()
            expect(composer).to_have_value(BEFORE)
            expect(failed).to_have_count(0)
        composer.fill(DRAFT)
        if fault == "restart":
            start = page.evaluate("chaos.sockets.length")
            server.stop()
            assert server.proc.poll() is not None
            print(f"Stopped {server.proc.pid} port={port}", flush=True)
        page.wait_for_function(
            """([sid, start]) => chaos.sockets.slice(0, start).every(ws =>
            ws.sid !== sid || ws.readyState === WebSocket.CLOSED)""",
            arg=[a, start],
        )
        if fault == "restart":
            new = stack.enter_context(smoke._spawn_isolated(tmp_path, port=port, extra_env=env))
            new.wait_health()
            assert new.proc.pid != server.proc.pid
            print(f"Restarted {new.proc.pid} port={new.port}", flush=True)
        _connected(page, a, start)
        print(f"{fault}: replacement socket received turn.state", flush=True)
        visible(BEFORE)
        expect(composer).to_have_value(DRAFT)
        # Send before changing sessions: remounting the chat could mask a stuck turn.
        composer.press("Enter")
        visible(DRAFT)
        expect(composer).to_have_value("")
        _history(port, a, [BEFORE, DRAFT])
        composer.fill("unsent in Alpha")
        switch("Beta", b)
        expect(composer).to_have_value("")
        expect(transcript).to_have_count(0)
        composer.fill(OTHER)
        composer.press("Enter")
        visible(OTHER)
        _history(port, b, [OTHER])
        switch("Alpha", a)
        visible(BEFORE)
        expect(composer).to_have_value("unsent in Alpha")
        visible(DRAFT)
        expect(transcript).to_have_count(4)
        _history(port, a, [BEFORE, DRAFT])
        _history(port, b, [OTHER])
        assert page.evaluate("performance.timeOrigin") == document
        assert page.evaluate("chaos.invokes") == [[a, BEFORE], [a, DRAFT], [b, OTHER]]
        calls = [json.loads(line)["messages"] for line in ledger.read_text().splitlines()]
        assert all(
            BEFORE not in msg["content"] and DRAFT not in msg["content"] for msg in calls[-1]
        )
        assert [call[-1]["content"] for call in calls] == [BEFORE, DRAFT, OTHER]
