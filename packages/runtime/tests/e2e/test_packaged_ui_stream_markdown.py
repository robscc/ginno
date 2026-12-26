"""Exercise InnerBlocks through the real transcript with a paused fake reply."""

import json

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


def test_stream_markdown_keeps_code_and_resolves_late_reference(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    code = "const x = 123;\n" * 350
    first = f"[late][ref]\n\n```js\n{code}"
    second = "const end = 1;\n```\n\nTail text"
    last = "\n\n[ref]: https://example.org/docs"
    reply = first + second + last
    scripts = tmp_path / "responses.json"
    scripts.write_text(json.dumps([{"content": reply}]), encoding="utf-8")
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", str(scripts))
    port = smoke._free_port()
    proc, log = smoke._spawn(tmp_path, port)
    try:
        smoke._wait_health(port)
        session = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Stream Markdown",
        })
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            try:
                page.add_init_script(f"localStorage.setItem('ginno-last-session', {json.dumps(session['id'])})")
                pending = []
                held = None

                def pause(ws):
                    server = ws.connect_to_server()

                    def forward(raw):
                        nonlocal held
                        if held is ws:
                            pending.append(raw)
                            return
                        frame = json.loads(raw)
                        if frame.get("event") == "token.delta" and frame.get("content") == reply:
                            held = ws
                            pending.extend(json.dumps({**frame, "content": part}) for part in (second, last))
                            ws.send(json.dumps({**frame, "content": first}))
                        else:
                            ws.send(raw)

                    server.on_message(forward)

                page.route_web_socket("**/api/ws/sessions/**", pause)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                expect(page.get_by_role("button", name="Connection status: Connected")).to_be_visible()
                composer = page.locator("textarea").first
                composer.fill("Show a code sample and a reference")
                composer.press("Enter")
                block = page.locator("pre > code.language-js")
                expect(block.locator(".hljs-keyword")).to_have_count(350)
                assert held is not None
                block.evaluate("node => window.originalCode = node")
                held.send(pending.pop(0))
                expect(page.get_by_text("Tail text", exact=True)).to_be_visible()
                assert block.evaluate("node => node === window.originalCode")
                finished, held = held, None
                for raw in pending:
                    finished.send(raw)
                expect(page.get_by_role("link", name="late", exact=True)).to_have_attribute(
                    "href", "https://example.org/docs",
                )
                expect(block).to_have_text(code + "const end = 1;")
            finally:
                browser.close()
    finally:
        smoke._stop(proc, log)
