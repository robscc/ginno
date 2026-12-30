"""Packaged-UI e2e: frontend session resource manager (07A–07F).

Drives the REAL exported web app in an isolated Chromium against an isolated
source/packaged sidecar. Session history is fulfilled at the network boundary
with synthetic rows so 100 switches stay fast and never touch real data.

Covers:
* 100 heavy session switches: open session sockets sleep, pinned sockets stay
  open, JS heap stays bounded after GC (LRU 8 / 32MiB budget);
* pinned sessions pre-warm at startup before being clicked;
* cold session switch restores the reading anchor after local eviction.
"""

from __future__ import annotations

import json
import re
import time

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

_ROWS = 60
_HEAVY = "H" * 50_000


def _freeze_sidebar(page, sessions, fail_probe=False):
    # The stale snapshot includes a validator for both GET and HEAD. Exercise a
    # failing sidebar separately, without mistaking its retry for a reply retry.
    def respond(route):
        headers = {"X-Session-Index": "frozen"}
        if route.request.method == "HEAD":
            route.fulfill(status=503 if fail_probe else 200, headers=headers)
        else:
            route.fulfill(json=sessions, headers=headers)

    page.route("**/api/sessions?project_slug=*", respond)


def _messages(sid: str) -> list[dict]:
    rows = []
    for i in range(_ROWS):
        rows.append({
            "id": f"{sid}-m{i}",
            "role": "user" if i % 2 == 0 else "assistant",
            "blocks": [{"kind": "text", "text": f"Heavy {sid[-3:]} marker {i} {_HEAVY}"}],
        })
    return rows


def _history_payload(sid: str, target: str | None) -> dict:
    rows = _messages(sid)
    ids = {row["id"] for row in rows}
    return {
        "ok": True,
        "messages": rows,
        "page": {
            "mode": "replace", "tail": None, "before": None, "coverage": None,
            "revision": "rev1", "notice": None,
            "target": {"id": target, "block": None} if target in ids else None,
        },
    }


def _wait_until(page, predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        # Pump Playwright events while waiting for WebSocket callbacks.
        page.wait_for_timeout(50)
    raise AssertionError(message)


# 100 × 60 × 50k characters across real DOM switches, plus cold anchor
# restoration and GC. Give slow CI CPUs headroom without changing assertions
# or the per-action deadlines. Keep the default for all other recovery tests.
@pytest.mark.timeout(420)
def test_packaged_ui_session_resources_switches_and_anchor(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    sidecar = smoke._spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        sessions = []
        for i in range(100):
            title = f"Heavy {i:03d}"
            created = smoke._api(port, "POST", "/api/sessions", {
                "project_slug": "default", "workspace": str(tmp_path), "title": title,
            })
            sessions.append({"id": created["id"], "title": title})
        pinned = [sessions[98], sessions[99]]
        for item in pinned:
            smoke._api(port, "PATCH", f"/api/sessions/{item['id']}", {"pinned": True})

        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                print(f"Chromium {browser.version} port={port}", flush=True)
                page.add_init_script(f"localStorage.setItem('ginno-last-session', {json.dumps(sessions[0]['id'])})")

                def history_route(route):
                    url = route.request.url
                    match = re.search(r"/api/sessions/([^/?]+)/history", url)
                    sid = match.group(1) if match else ""
                    if "index=true" in url:
                        route.fulfill(status=200, content_type="application/json",
                                      body=json.dumps({"ok": True, "revision": "rev1", "messages": []}))
                        return
                    target_match = re.search(r"[?&]target=([^&]+)", url)
                    target = target_match.group(1) if target_match else None
                    payload = _history_payload(sid, target=target)
                    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

                page.route("**/api/sessions/*/history*", history_route)

                sockets: list[dict] = []

                def on_ws(ws):
                    entry = {"url": ws.url, "closed": False}
                    sockets.append(entry)
                    ws.on("close", lambda _ws=None: entry.__setitem__("closed", True))

                page.on("websocket", on_ws)
                page.on("pageerror", lambda err: print("PAGEERROR:", err))
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                expect(page.get_by_role("button", name="Connection status: Connected")).to_be_visible(timeout=20_000)
                page.locator('button[title^="Heavy 099"]').first.wait_for(state="visible", timeout=20_000)
                more = page.get_by_role("button", name=re.compile(r"Show \d+ more"))
                if more.count():
                    more.first.click()
                page.locator('button[title^="Heavy 000"]').first.wait_for(state="visible", timeout=10_000)
                page.clock.install()

                # Pinned sessions pre-warm at startup without being clicked.
                def session_socket(sid: str):
                    return [e for e in sockets if f"/api/ws/sessions/{sid}" in e["url"]]

                _wait_until(page, lambda: all(any(not e["closed"] for e in session_socket(p["id"])) for p in pinned),
                            10, "pinned sessions were not pre-warmed at startup")

                cdp = page.context.new_cdp_session(page)
                cdp.send("HeapProfiler.enable")
                cdp.send("HeapProfiler.collectGarbage")
                baseline = cdp.send("Runtime.getHeapUsage")["usedSize"]

                # 100 continuous switches across heavy synthetic histories.
                started = time.monotonic()
                for index, item in enumerate(sessions, 1):
                    button = page.locator(f'button[title^="{item["title"]}"]').first
                    button.click()
                    page.locator(f'button[title^="{item["title"]}"][aria-current="page"]').wait_for(
                        state="visible", timeout=15_000)
                    page.locator(f'[data-msg-id="{item["id"]}-m{_ROWS - 1}"]').first.wait_for(state="visible")
                    page.clock.run_for(20)
                    if index % 25 == 0:
                        print(f"{index} switches in {time.monotonic() - started:.1f}s", flush=True)
                cdp.send("HeapProfiler.collectGarbage")
                after_switches = cdp.send("Runtime.getHeapUsage")["usedSize"]

                print("100 DOM switches, GC bytes", baseline, after_switches, flush=True)
                # Idle ordinary sockets sleep after 60s; pinned + active stay open.
                snap0 = page.evaluate("(() => { const s = window.__ginnoResources.snapshot(); return {count:s.count,total:s.totalBytes,ordinary:s.ordinary.length,asleep:s.asleep.length,pinned:s.pinned.length}; })()")
                print("resources before", snap0, "open", sum(1 for e in sockets if "/api/ws/sessions/" in e["url"] and not e["closed"]))
                for _ in range(7):
                    page.clock.run_for(10_000)
                    page.wait_for_timeout(30)
                snap1 = page.evaluate("(() => { const s = window.__ginnoResources.snapshot(); return {count:s.count,total:s.totalBytes,ordinary:s.ordinary.length,asleep:s.asleep.length,pinned:s.pinned.length}; })()")
                assert snap1["ordinary"] <= 8 and snap1["total"] <= 32 * 1024 * 1024
                print("resources after", snap1, "open", sum(1 for e in sockets if "/api/ws/sessions/" in e["url"] and not e["closed"]))
                _wait_until(page,
                    lambda: sum(1 for e in sockets
                                if "/api/ws/sessions/" in e["url"] and not e["closed"]) <= 3,
                    15, "ordinary idle session sockets did not sleep after 60s",
                )
                open_sids = {e["url"].rsplit("/", 1)[-1].split("?")[0] for e in sockets
                             if "/api/ws/sessions/" in e["url"] and not e["closed"]}
                cdp.send("HeapProfiler.collectGarbage")
                print("after idle GC bytes", cdp.send("Runtime.getHeapUsage")["usedSize"], "open", len(open_sids), flush=True)
                for pin in pinned:
                    assert len(session_socket(pin["id"])) == 1
                assert pinned[0]["id"] in open_sids and pinned[1]["id"] in open_sids
                assert sessions[99]["id"] in open_sids

                # Cold anchor restore: scroll inside Heavy 000, leave through
                # enough sessions to evict it from the ordinary LRU, come back.
                page.locator(f'button[title^="{sessions[0]["title"]}"]').first.click()
                page.locator('[data-chat-scroll]').wait_for(state="visible", timeout=15_000)
                row_id = f"{sessions[0]['id']}-m10"
                row = page.locator(f'[data-msg-id="{row_id}"]')
                row.wait_for(state="visible", timeout=15_000)
                scroll = page.locator('[data-chat-scroll]')
                page.locator(f'[data-msg-id="{sessions[0]["id"]}-m0"]').first.wait_for(state="visible")
                scroll.hover()
                page.mouse.wheel(0, -500)
                page.wait_for_function("() => {const el=document.querySelector('[data-chat-scroll]'); return el.scrollHeight-el.scrollTop-el.clientHeight>100}")
                row.evaluate("el => el.scrollIntoView({block: 'start'})")
                page.wait_for_function("id => JSON.parse(sessionStorage.getItem('ginno.reading.v1:'+id))?.messageId?.endsWith('-m10')", arg=sessions[0]["id"], timeout=5000)
                saved_top = page.locator('[data-chat-scroll]').evaluate("el => el.scrollTop")
                generation = page.evaluate("id => window.__ginnoResources.snapshot().generations[id]", sessions[0]["id"])
                assert saved_top > 100

                for item in sessions[1:12]:
                    page.locator(f'button[title^="{item["title"]}"]').first.click()
                    page.locator(f'button[title^="{item["title"]}"][aria-current="page"]').wait_for(
                        state="visible", timeout=15_000)
                    page.locator(f'[data-msg-id="{item["id"]}-m{_ROWS - 1}"]').first.wait_for(state="visible")
                    page.clock.run_for(20)
                page.locator(f'button[title^="{sessions[0]["title"]}"]').first.click()
                page.locator(f'button[title^="{sessions[0]["title"]}"][aria-current="page"]').wait_for(
                    state="visible", timeout=15_000)
                page.clock.run_for(100)
                _wait_until(page, lambda: row.count() > 0 and row.is_visible(), 10,
                            "cold session did not restore the anchored row")
                assert page.evaluate("id => window.__ginnoResources.snapshot().generations[id]", sessions[0]["id"]) > generation
                expect(row).to_be_in_viewport(timeout=10_000)
                page.wait_for_function("el => Math.abs(el.scrollTop - %d) < 120" % saved_top, arg=scroll.element_handle(), timeout=10_000)
                restored = page.locator('[data-chat-scroll]').evaluate("""el => {
                    const row = el.querySelector('[data-msg-id="' + arguments[0] + '"]');
                    return row ? row.getBoundingClientRect().top - el.getBoundingClientRect().top : null;
                }""".replace("arguments[0]", json.dumps(row_id)))
                assert restored is not None and abs(restored) < 120, f"anchor offset drifted: {restored}"
                final_top = page.locator('[data-chat-scroll]').evaluate("el => el.scrollTop")
                print("anchor px", saved_top, final_top, restored, flush=True)
                assert abs(final_top - saved_top) < 120
                assert final_top > 100

                # Heap stayed bounded after 100 switches + GC.
                assert after_switches - baseline < 120 * 1024 * 1024, (
                    f"heap grew {after_switches - baseline} bytes")
            finally:
                browser.close()
    finally:
        sidecar.stop()


@pytest.mark.parametrize("offline", [False, True], ids=["live", "reconnect"])
def test_packaged_ui_dormant_session_wakes_on_global_activity(tmp_path, offline):
    """A sleeping session is woken by the global activity channel when an
    external turn starts/settles (no per-session socket existed while asleep)."""
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    scripts = tmp_path / "responses.json"
    scripts.write_text(json.dumps([{"content": "external reply after wake"}]), encoding="utf-8")
    sidecar = smoke._spawn_isolated(tmp_path, extra_env={"GINNO_FAKE_LLM_SCRIPTS": str(scripts)})
    port = sidecar.port
    try:
        sidecar.wait_health()
        active = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Active session",
        })
        sleepy = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Sleepy session",
        })

        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                print(f"Chromium {browser.version} port={port}", flush=True)
                page.add_init_script(f"localStorage.setItem('ginno-last-session', {json.dumps(active['id'])})")
                sockets: list[dict] = []

                def on_ws(ws):
                    entry = {"url": ws.url, "closed": False}
                    sockets.append(entry)
                    ws.on("close", lambda _ws=None: entry.__setitem__("closed", True))

                page.on("websocket", on_ws)
                if offline:
                    page.add_init_script("""
                        window.WebSocket = class extends WebSocket {
                          constructor(url, ...args) {
                            super(url, ...args);
                            if (new URL(url).pathname === '/api/ws/activity') window.activityWS = this;
                          }
                        };
                    """)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                expect(page.get_by_role("button", name="Connection status: Connected")).to_be_visible(timeout=20_000)
                page.locator('button[title^="Sleepy session"]').first.wait_for(state="visible", timeout=20_000)
                page.clock.install()

                page.locator('button[title^="Sleepy session"]').first.click()
                page.locator('button[title^="Sleepy session"][aria-current="page"]').wait_for(
                    state="visible", timeout=15_000)
                page.clock.run_for(100)
                page.locator('button[title^="Active session"]').first.click()
                page.locator('button[title^="Active session"][aria-current="page"]').wait_for(
                    state="visible", timeout=15_000)
                page.clock.run_for(100)
                page.wait_for_timeout(100)

                def sleepy_sockets():
                    return [e for e in sockets if f"/api/ws/sessions/{sleepy['id']}" in e["url"]]

                _wait_until(page, lambda: any(not e["closed"] for e in sleepy_sockets()), 5,
                            "sleepy session never opened its socket")
                for _ in range(7):
                    page.clock.run_for(10_000)
                    page.wait_for_timeout(30)
                _wait_until(page, lambda: all(e["closed"] for e in sleepy_sockets()), 10,
                            "sleepy session socket did not sleep")
                before = len(sleepy_sockets())

                # Freeze timers so neither retries nor running polls observe the turn.
                page.clock.pause_at(page.evaluate("new Date(Date.now()+1000).toISOString()"))
                if offline:
                    assert page.evaluate("window.activityWS.readyState") == 1
                    page.evaluate("() => window.activityWS.close()")
                    page.wait_for_function("window.activityWS.readyState === 3", polling=50)

                import asyncio
                import websockets

                async def external_invoke():
                    async with websockets.connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sleepy['id']}") as ws:
                        await ws.send(json.dumps({"type": "invoke", "message": "hello from outside"}))
                        deadline = time.monotonic() + 20
                        while time.monotonic() < deadline:
                            raw = await asyncio.wait_for(ws.recv(), timeout=10)
                            if json.loads(raw).get("event") == "message.end":
                                return
                        raise AssertionError("external turn never ended")

                import threading

                errors: list[BaseException] = []

                def _run_external():
                    try:
                        asyncio.run(external_invoke())
                    except BaseException as exc:  # noqa: BLE001
                        errors.append(exc)

                worker = threading.Thread(target=_run_external, daemon=True)
                worker.start()
                worker.join(30)
                assert not worker.is_alive() and not errors, f"external invoke failed: {errors}"

                if offline:
                    assert page.evaluate("window.activityWS.readyState") == 3
                    assert len(sleepy_sockets()) == before
                    page.clock.run_for(2500)
                    page.wait_for_function("window.activityWS.readyState === 1", polling=50)
                    unread = page.locator('button[title^="Sleepy session"] [title="New unread replies — open to read"]')
                    expect(unread.first).to_be_visible(timeout=15_000)
                else:
                    _wait_until(page, lambda: len(sleepy_sockets()) > before and
                                any(not e["closed"] for e in sleepy_sockets()[before:]), 15,
                                "dormant session was not woken by the global activity hint")
                print("offline", offline, "sleepy sockets created", before, len(sleepy_sockets()), flush=True)
                page.clock.resume()
                page.locator('button[title^="Sleepy session"]').first.click()
                page.locator('button[title^="Sleepy session"][aria-current="page"]').wait_for(
                    state="visible", timeout=15_000)
                expect(page.get_by_text("external reply after wake").first).to_be_visible(timeout=15_000)
            finally:
                browser.close()
    finally:
        sidecar.stop()


@pytest.mark.parametrize("gap", [
    "reconnect", "focus", "question", "settled", "end_only", "missing_text",
    "switch", "resume", "initial", "retry", "silent", "silent_retry", "silent_manual", "silent_switch", "silent_online",
    "silent_both",
])
def test_cached_session_recovers_a_missed_turn(tmp_path, gap):
    """A second client runs a turn while this window misses both WS channels."""
    from playwright.sync_api import expect, sync_playwright
    from test_packaged_ui_transcript_event_rows import (
        capture_socket, open_session, reconnect_session_socket, wait_for_session_socket,
    )
    from websockets.sync.client import connect

    smoke._require_runtime()
    reply = "Completed while the window was away"
    script = [{"content": reply}]
    if gap == "question":
        script.insert(0, {"content": "", "tool_calls": [{"name": "ask_user", "args": {
            "question": "Which way?", "options": ["Go north", "Go south"],
        }}]})
    sidecar = smoke._spawn_isolated(tmp_path, extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps(script),
    })
    try:
        sidecar.wait_health()
        port = sidecar.port
        sid = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Resume cached chat",
        })["id"]
        other = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Other chat",
        })["id"]
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                capture_socket(page)
                if gap.startswith("silent") or gap in ("switch", "resume", "initial", "retry"):
                    # Keep the sidebar snapshot stale, as when its request races
                    # completion. Only the history response can reveal the gap.
                    sessions = smoke._api(port, "GET", "/api/sessions")
                    _freeze_sidebar(page, sessions, fail_probe=gap == "silent_both")
                if gap == "initial":
                    # Hold the original empty response until settlement has arrived.
                    page.add_init_script("""
                        const get = window.fetch;
                        window.fetch = async (...args) => {
                          const res = await get(...args);
                          if (!window.releaseHistory && res.url.includes('/history?turns=')) {
                            await new Promise(resolve => { window.releaseHistory = resolve; });
                          }
                          return res;
                        };
                    """)
                if gap.startswith("silent"):
                    page.clock.install()
                page.add_init_script("""
                    window.invokes = 0;
                    window.pongs = 0;
                    window.WebSocket = class extends WebSocket {
                      send(data) {
                        if (typeof data === 'string' && JSON.parse(data).type === 'invoke') window.invokes++;
                        super.send(data);
                      }
                      constructor(...args) {
                        super(...args);
                        this.addEventListener('message', e => {
                          const {event, checkpoint} = JSON.parse(e.data);
                          if (event === 'pong' && checkpoint) { window.pongs++; return; }
                          if (!window.missFrames) return;
                          if (['settled', 'initial', 'retry'].includes(window.missFrames) &&
                              event === 'session.activity.changed') { window.settledSeen = true; return; }
                          if (window.missFrames === 'end_only' && event === 'message.end') return;
                          if (window.missFrames === 'missing_text' && ['turn.start', 'message.end'].includes(event)) return;
                          e.stopImmediatePropagation();
                        });
                      }
                    };
                """)
                with page.expect_response(lambda r: f"/sessions/{sid}/history?" in r.url) as initial:
                    open_session(page, port, sid)
                assert initial.value.json()["messages"] == []
                wait_for_session_socket(page, sid, require_turn_state=True)
                box = page.locator("textarea").first
                box.fill("keep this draft")
                if gap == "initial":
                    page.wait_for_function("!!window.releaseHistory")
                elif gap == "switch":
                    page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
                    wait_for_session_socket(page, other, require_turn_state=True)
                elif gap == "retry":
                    page.route(f"**/api/sessions/{sid}/history?*", lambda route: route.abort(), times=1)
                if gap in ("reconnect", "question"):
                    page.clock.install()
                    page.clock.pause_at(page.evaluate("new Date(Date.now()+1000).toISOString()"))
                    page.evaluate("""sid => Promise.all(window.__transcriptTestSockets.filter(ws =>
                        ws.readyState === WebSocket.OPEN && new URL(ws.url).pathname.endsWith('/' + sid)
                    ).map(ws => new Promise(resolve => {
                        ws.addEventListener('close', () => resolve(true), {once:true}); ws.close();
                    })))""", sid)
                if gap == "silent_manual":
                    page.set_viewport_size({"width": 390, "height": 844})
                    with page.expect_response(lambda res: res.url.endswith("/api/files")) as upload:
                        page.locator('input[type="file"]').first.set_input_files({
                            "name": "unsent-note.txt", "mimeType": "text/plain", "buffer": b"draft attachment",
                        })
                    assert upload.value.ok
                    expect(page.get_by_text("unsent-note.txt", exact=True).first).to_be_visible()
                if gap.startswith("silent"):
                    reads = []
                    page.on("request", lambda req: reads.append(req.url) if f"/{sid}/history?" in req.url else None)
                    failures = {"silent": 0, "silent_retry": 1}.get(gap, 3)
                    if failures:
                        page.route(f"**/api/sessions/{sid}/history?*", lambda route: route.fulfill(status=503), times=failures)
                    page.clock.fast_forward(21_000)
                    page.wait_for_function("window.pongs >= 1", timeout=4000)
                    assert not reads
                page.evaluate("mode => { window.missFrames = mode; }", gap)
                with connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", proxy=None) as ws:
                    ws.send(json.dumps({"type": "invoke", "message": "external request"}))
                    while True:
                        event = json.loads(ws.recv(timeout=10))["event"]
                        assert event != "error"
                        if event == ("user.question" if gap == "question" else "message.end"):
                            break
                if gap.startswith("silent"):
                    page.clock.fast_forward(21_000)
                    if failures == 3:
                        retry = page.get_by_role("button", name="Retry loading reply", exact=True)
                        expect(retry).to_be_visible(timeout=8000)
                        assert len(reads) == 3
                        expect(box).to_have_value("keep this draft")
                        page.clock.fast_forward(21_000)
                        page.wait_for_function("window.pongs >= 3", timeout=4000)
                        assert len(reads) == 3
                        if gap == "silent_both":
                            sidebar_retry = page.get_by_role("button", name="Retry loading sessions", exact=True)
                            expect(sidebar_retry).to_be_visible()
                        if gap == "silent_switch":
                            page.evaluate("window.missFrames = false")
                            page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
                            wait_for_session_socket(page, other, require_turn_state=True)
                            expect(retry).to_have_count(0)
                            page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
                        elif gap == "silent_online":
                            page.evaluate("window.dispatchEvent(new Event('online'))")
                        else:
                            retry.click()
                        expect(retry).to_have_count(0)
                elif gap == "switch":
                    page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
                elif gap == "resume":
                    reads = []
                    page.on("request", lambda req: reads.append(req.url) if f"/{sid}/history?" in req.url else None)
                    page.evaluate("""() => {
                        window.dispatchEvent(new Event('focus'));
                        document.dispatchEvent(new Event('visibilitychange'));
                        window.dispatchEvent(new Event('online'));
                    }""")
                elif gap == "initial":
                    page.wait_for_function("window.settledSeen === true", timeout=6000)
                    page.evaluate("window.releaseHistory()")
                if gap in ("reconnect", "focus", "question"):
                    page.evaluate("window.missFrames = false")
                if gap in ("reconnect", "question"):
                    page.clock.resume()
                    wait_for_session_socket(page, sid, require_turn_state=True)
                elif gap == "focus":
                    page.evaluate("window.dispatchEvent(new Event('focus'))")
                if gap == "question":
                    expect(page.get_by_text("external request", exact=True)).to_be_visible(timeout=6000)
                    # Exercise repeated reconnects while the same tool is parked.
                    for _ in range(4):
                        expect(page.get_by_text("Go north", exact=True)).to_have_count(1)
                        with page.expect_response(lambda r: f"/sessions/{sid}/history?" in r.url) as refreshed:
                            reconnect_session_socket(page, sid)
                        assert refreshed.value.ok
                        expect(page.get_by_text("external request", exact=True)).to_have_count(1)
                        expect(page.locator("[data-question-composer] textarea")).to_have_value("")
                    page.get_by_text("Go north", exact=True).click(timeout=6000)
                expect(page.get_by_text(reply, exact=True)).to_be_visible(timeout=6000)
                expect(page.get_by_text("external request", exact=True)).to_have_count(1)
                expect(box).to_have_value("keep this draft")
                if gap == "resume":
                    assert len(reads) == 1
                if gap.startswith("silent"):
                    expect(page.get_by_text(reply, exact=True)).to_have_count(1)
                    pongs = page.evaluate("window.pongs")
                    page.clock.fast_forward(21_000)
                    page.wait_for_function("n => window.pongs > n", arg=pongs, timeout=4000)
                    if gap == "silent_both":
                        expect(sidebar_retry).to_be_visible()
                        sidebar_retry.click()
                        expect(sidebar_retry).to_have_count(0)
                    assert len(reads) == failures + 1
                    assert page.evaluate("window.invokes") == 0
                    if gap == "silent_manual":
                        expect(page.get_by_text("unsent-note.txt", exact=True).first).to_be_visible()
            finally:
                browser.close()
    finally:
        sidecar.stop()


def test_active_turn_recovers_a_truncated_reply_without_reload(tmp_path):
    """An end notification is not proof that every delta arrived."""
    from playwright.sync_api import expect, sync_playwright
    from test_packaged_ui_transcript_event_rows import open_session

    smoke._require_runtime()
    reply = "Only a prefix was visible. " + ("Recovered from the full saved reply. " * 10) + "Final sentence."
    server = smoke._spawn_isolated(tmp_path, extra_env={
        "GINNO_FAKE_LLM_SCRIPTS": json.dumps([{"content": reply}]),
    })
    try:
        server.wait_health()
        sid = smoke._api(server.port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Partial stream",
        })["id"]
        sessions = smoke._api(server.port, "GET", "/api/sessions")
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                _freeze_sidebar(page, sessions)
                page.add_init_script("""
                    window.WebSocket = class extends WebSocket {
                      constructor(...args) {
                        super(...args);
                        this.addEventListener('message', e => {
                          const frame = JSON.parse(e.data);
                          if (frame.event !== 'token.delta' || !e.isTrusted) return;
                          e.stopImmediatePropagation();
                          if (window.prefixOnly) return;
                          window.prefixOnly = true;
                          this.dispatchEvent(new MessageEvent('message', {data: JSON.stringify({
                            ...frame, content: 'Only a prefix was visible.'
                          })}));
                        });
                      }
                    };
                """)
                open_session(page, server.port, sid)
                box = page.locator('[data-chat-session] [data-chat-composer] textarea')
                box.fill("local request")
                box.press("Enter")
                page.wait_for_function("window.prefixOnly === true", timeout=10000)
                expect(page.get_by_text(reply, exact=True)).to_be_visible(timeout=6000)
                expect(page.get_by_text("local request", exact=True)).to_have_count(1)
                expect(page.locator('[data-message-bubble="assistant"]')).to_have_count(1)
            finally:
                browser.close()
    finally:
        server.stop()
