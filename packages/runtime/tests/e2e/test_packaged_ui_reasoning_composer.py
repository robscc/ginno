"""Exercise the exported composer, real session API and a loopback Responses stream."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import test_packaged_ui_tasks_overview as smoke
from playwright.sync_api import expect, sync_playwright
from test_packaged_ui_transcript_event_rows import open_session

pytestmark = pytest.mark.e2e
ASTRA = "codex/gpt-6.3-astra"
OLDER = ["codex/gpt-6.2-sol", "codex/gpt-6.2-astra"]
BASE = ["auto", "low", "medium", "high"]


@pytest.fixture
def composer(tmp_path, monkeypatch):
    smoke._require_runtime()
    bodies = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if self.path == "/v1/chat/completions":
                chunk = dict(id="chatcmpl_local", object="chat.completion.chunk", model=ASTRA, created=1)
                events = [dict(chunk, choices=[dict(index=0, delta=delta, finish_reason=reason)])
                          for delta, reason in [({"role": "assistant", "content": "Plain answer"}, None),
                                                ({}, "stop")]]
                self.write_events(events, "data: [DONE]\n\n")
                return
            assert self.path == "/v1/responses"
            response = dict(id="resp_1", object="response", created_at=1, model=ASTRA, output=[])
            deadline = dict(type="reasoning_deadline", id="rd_1", reason="activated",
                            deadline="2030-01-01T00:00:00Z")
            events = [
                dict(type="response.created", response={**response, "status": "in_progress"}),
                dict(type="response.output_item.done", output_index=0, item=deadline),
                dict(type="response.output_text.delta", delta="Local answer", output_index=1,
                     content_index=0, item_id="msg_1", logprobs=[]),
                dict(type="response.completed", response={**response, "status": "completed",
                                                          "output": [deadline]}),
            ]
            self.write_events(events)

        def write_events(self, events, suffix=""):
            data = "".join("data: " + json.dumps(dict(e, sequence_number=i)) + "\n\n"
                           for i, e in enumerate(events)).encode() + suffix.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as gateway:
        worker = threading.Thread(target=gateway.serve_forever, daemon=True)
        worker.start()
        try:
            settings = smoke._settings()
            configs = settings["providers"]
            base = dict(configs["custom"], model=ASTRA, default_model=ASTRA, models=[ASTRA],
                        base_url=f"http://127.0.0.1:{gateway.server_port}/v1")
            configs["custom"] = dict(base, protocol="openai-responses", models=[ASTRA, *OLDER],
                                     model_tags={ASTRA: {"tag": "codex"}, **{
                                         m: {"tag": "codex", "max_effort": "ultra"} for m in OLDER}})
            configs["plain"] = dict(base, name="Compatible")
            configs["disabled"] = dict(base, name="Disabled", thinking_mode="none")
            configs["anthropic"] = dict(base, name="Anthropic", protocol="anthropic")
            monkeypatch.setattr(smoke, "_settings", lambda: settings)
            port = smoke._free_port()
            proc, log = smoke._spawn(tmp_path, port, fake_llm=False)
            try:
                smoke._wait_health(port)
                with sync_playwright() as pw:
                    browser, page = smoke._new_page(pw)
                    try:
                        page.set_default_timeout(6000)
                        page.goto(f"http://127.0.0.1:{port}/")
                        yield page, port, bodies
                    finally:
                        browser.close()
            finally:
                smoke._stop(proc, log)
        finally:
            gateway.shutdown()
            worker.join()


def test_reasoning_composer(composer):
    page, port, bodies = composer
    chip = page.get_by_test_id("model-button")
    thinking = page.get_by_test_id("thinking-button")
    speed = page.get_by_test_id("service-tier-button")
    persistent = page.locator('[data-reasoning-mode="persistent"]')
    menu = page.get_by_role("menu")
    posts, patches = [], []

    def record(req):
        if req.method == "POST" and req.url.endswith("/api/sessions"):
            posts.append(req.post_data_json)
        if req.method == "PATCH" and re.search(r"/api/sessions/[^/]+$", req.url):
            patches.append(req.post_data_json)

    page.on("request", record)

    def select(provider, model=ASTRA):
        chip.press("ArrowDown")
        row = page.locator(f'[data-model-provider-id="{provider}"] [data-chat-model-id="{model}"]')
        row.locator("button").first.press("Enter")
        expect(chip).not_to_have_attribute("aria-disabled", "true")
        expect(chip).to_contain_text(model)

    def levels(expected, available=False):
        thinking.press("ArrowDown")
        expect(menu).to_be_visible()
        assert menu.locator("[data-thinking-effort]").evaluate_all(
            "els => els.map(e => e.dataset.thinkingEffort)") == expected
        expect(persistent).to_have_count(int(available))
        page.keyboard.press("Escape")
        expect(thinking).to_be_focused()

    def accelerate():
        speed.press("Enter")
        expect(menu.get_by_role("menuitemradio")).to_have_count(3)
        page.keyboard.press("End")
        expect(menu.get_by_role("menuitemradio", name=re.compile("^Fast"))).to_be_focused()
        page.keyboard.press("Enter")
        expect(speed).to_have_attribute("data-service-tier", "priority")
        thinking.press("Enter")
        page.keyboard.press("End")
        expect(persistent).to_be_focused()
        page.keyboard.press("Enter")
        expect(thinking).to_have_attribute("data-thinking", "persistent")

    def round_trip(send=False):
        select("plain")
        expect(speed).to_have_count(0)
        expect(thinking).to_have_attribute("data-thinking", "auto")
        levels(BASE)
        if send:
            thinking.press("Enter")
            page.locator('[data-thinking-effort="high"]').press("Enter")
            expect(thinking).to_have_attribute("data-thinking", "high")
            sender.fill("Check the same name on the plain provider")
            sender.press("Enter")
            expect(page.locator("p").filter(has_text="Plain answer")).to_be_visible(timeout=15000)
            (plain,) = [b for b in bodies if b.get("messages") and b.get("tools")]
            assert plain["model"] == ASTRA and plain["reasoning_effort"] == "high"
            assert not {"service_tier", "reasoning", "experimental", "previous_response_id"} & plain.keys()
            assert all(tool["type"] != "clock" for tool in plain["tools"])
        select("custom")
        expect(speed).to_have_attribute("data-service-tier", "follow")
        expect(thinking).to_have_attribute("data-thinking", "high" if send else "auto")

    expect(speed).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 760})
    for button in (chip, thinking, speed):
        box = button.bounding_box()
        assert box and 0 <= box["x"] < box["x"] + box["width"] <= 390
        button.press("ArrowDown")
        popup = page.locator('[id="' + button.get_attribute("aria-controls") + '"]')
        box = popup.bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390 and box["y"] >= 0
        page.keyboard.press("Escape")
        expect(button).to_be_focused()
    levels(BASE + ["xhigh", "max"], True)
    accelerate()
    round_trip()
    for name in OLDER:
        select("custom", name)
        levels(BASE + ["xhigh", "max", "ultra"])
    select("anthropic")
    levels(BASE)
    expect(speed).to_have_count(0)
    select("disabled")
    expect(thinking).to_be_disabled()
    expect(speed).to_have_count(0)
    chip.press("Enter")
    page.locator('[data-model-provider-id="disabled"] [data-model-efforts-toggle]').press("Enter")
    expect(page.locator("[data-thinking-effort]")).to_have_count(0)
    page.keyboard.press("Escape")
    select("custom")
    accelerate()
    assert not posts and not patches
    sender = page.locator("textarea:visible")
    sender.fill("Local reasoning test")
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/sessions")) as created:
        sender.press("Enter")
    session = created.value.json()
    sid = session["id"]
    path = f"/api/sessions/{sid}"
    selection = dict(provider="custom", model=ASTRA, reasoning_mode="persistent", thinking_effort="auto")
    assert len(posts) == 1
    for key, value in dict(selection, service_tier="priority").items():
        assert posts[0][key] == session[key] == value
    expect(page.locator("p").filter(has_text="Local answer")).to_be_visible(timeout=15000)
    # Auto-title requests share the gateway but have no agent tools.
    (body,) = [b for b in bodies if b.get("tools")]
    for auxiliary in bodies:
        if auxiliary is not body:
            assert "service_tier" not in auxiliary and "experimental" not in auxiliary.get("reasoning", {})
    assert body["service_tier"] == "priority"
    assert body["reasoning"] == {"experimental": {"persistent": {"deadline": "24h"}}}
    assert sum(tool["type"] == "clock" for tool in body["tools"]) == 1
    page.reload()
    expect(thinking).to_have_attribute("data-thinking", "persistent")
    expect(speed).to_have_attribute("data-service-tier", "priority")

    def reject(route):
        if route.request.method == "PATCH":
            route.fulfill(status=422, json={"ok": False})
        else:
            route.continue_()

    page.route("**" + path, reject)
    fixed = dict(selection, reasoning_mode="standard", thinking_effort="max")
    for result in ("persistent", "max"):
        thinking.press("Enter")
        page.locator('[data-thinking-effort="max"]').press("Enter")
        if result == "persistent":
            expect(page.get_by_text(re.compile("^Could not change the thinking effort")).first).to_be_visible()
            page.unroute("**" + path, reject)
        expect(thinking).to_have_attribute("data-thinking", result)
        assert smoke._api(port, "GET", path)["reasoning_mode"] == ("standard" if result == "max" else result)
    assert patches == [fixed, fixed]
    thinking.press("Enter")
    persistent.press("Enter")
    expect(thinking).to_have_attribute("data-thinking", "persistent")
    round_trip(send=True)
    standard = dict(selection, reasoning_mode="standard")
    plain = dict(standard, provider="plain")
    assert patches == [fixed, fixed, selection, plain, dict(plain, thinking_effort="high"),
                       dict(standard, thinking_effort="high")]
    page.reload()
    expect(thinking).to_have_attribute("data-thinking", "high")
    expect(speed).to_have_attribute("data-service-tier", "follow")
    saved = smoke._api(port, "GET", path)
    assert (saved["provider"], saved["reasoning_mode"], saved["service_tier"]) == ("custom", "standard", "follow")


def test_legacy_off(composer):
    page, port, _ = composer
    session = smoke._api(port, "POST", "/api/sessions", dict(project_slug="default", workspace="",
                         provider="plain", model=ASTRA, thinking_effort="off"))
    open_session(page, port, session["id"])
    thinking = page.get_by_test_id("thinking-button")
    expect(thinking).to_have_attribute("data-thinking", "off")
    thinking.click()
    expect(page.locator('[data-thinking-effort="off"]')).to_have_attribute("aria-checked", "true")
    expect(page.locator("[data-reasoning-mode]")).to_have_count(0)
    expect(page.get_by_test_id("service-tier-button")).to_have_count(0)
