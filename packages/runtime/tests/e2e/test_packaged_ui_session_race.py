"""Verify the session race against the real isolated runtime and static export."""

import json
import shlex
import time

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e


def _create(port: int, title: str, workspace: str = "") -> str:
    return smoke._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": workspace, "title": title,
    })["id"]


def test_packaged_race_follows_turn_and_opens_its_session(tmp_path, monkeypatch):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    from ginno_runtime.session_meta import _session_meta_patch

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    gate = workspace / "advance"
    command = f"for i in $(seq 1 250); do test -f {shlex.quote(str(gate))} && break; sleep 0.1; done"
    scripts = [
        {"content": "", "tool_calls": [{"name": "bash", "args": {"command": command}}]},
        {"content": "", "tool_calls": [{"name": "ask_user", "args": {
            "question": "Which route should the rider take?", "options": ["Inner lane", "Outer lane"], "header": "Route",
        }}]},
        {"content": "That route is confirmed."},
    ]
    runtime = smoke._spawn_isolated(home, extra_env={"GINNO_FAKE_LLM_SCRIPTS": json.dumps(scripts)})
    try:
        runtime.wait_health()
        port = runtime.port
        base = f"http://127.0.0.1:{port}"
        sid = _create(port, "Choose a route", str(workspace))
        yesterday = time.time() - 48 * 3600
        _session_meta_patch("default", sid, {"created": yesterday}, touch=False)
        inactive = _create(port, "Renamed but never run")
        _session_meta_patch("default", inactive, {"created": yesterday}, touch=False)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page = browser.new_page(viewport={"width": 1320, "height": 840}, reduced_motion="reduce")
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)
            cover = page.get_by_test_id("session-race-cover")
            expect(cover).to_be_visible()
            expect(page.get_by_test_id("session-race-total")).to_have_text("0 sessions")
            textbox = page.locator("textarea:visible").first
            expect(textbox).to_be_in_viewport()
            page.locator(".nav-item").filter(has_text="Choose a route").first.click()
            textbox.fill("Please choose the route")
            page.get_by_role("button", name="Send", exact=True).click()
            page.wait_for_function("""async ([base, id]) => {
                const work = await fetch(base + '/api/running').then(r => r.json());
                return work.sessions.some(entry => entry.id === id);
            }""", arg=[base, sid])
            page.get_by_text("New session", exact=True).click()
            cover.click()
            dialog = page.get_by_test_id("session-race-dialog")
            expect(dialog).to_be_visible()
            row = dialog.get_by_test_id("session-race-row").filter(has_text="Choose a route")
            marker = dialog.get_by_test_id("session-race-rider").filter(has_text="01")
            expect(row).to_have_attribute("data-state", "running")
            expect(dialog.get_by_test_id("session-race-stage")).to_have_attribute("data-renderer", "webgl", timeout=12_000)
            expect(marker).to_be_visible()
            expect(dialog.get_by_text("Renamed but never run")).to_have_count(0)
            number = marker.inner_text()
            expect(dialog.get_by_role("button", name="Play animation")).to_be_visible()
            before = marker.evaluate("button => button.style.left")
            dialog.get_by_role("button", name="Play animation").click()
            page.wait_for_function("""before => document.querySelector('[data-testid="session-race-rider"]').style.left !== before""", arg=before)
            dialog.get_by_role("button", name="Pause animation").click()

            # Switching the scene keeps the selection, its number and the paused state (set just
            # above), and the orbit scene animates the running session on its own clock.
            stage = dialog.get_by_test_id("session-race-stage")
            scene = dialog.get_by_role("combobox", name="Animation scene")
            scene.select_option("orbit")
            expect(stage).to_have_attribute("data-scene", "orbit")
            expect(stage).to_have_attribute("data-renderer", "2d")
            expect(dialog.get_by_test_id("session-race-rider")).to_have_count(1)
            # Still paused after the switch, so the control on offer is "play".
            expect(dialog.get_by_role("button", name="Play animation")).to_be_visible()
            before = marker.evaluate("button => button.style.left")
            dialog.get_by_role("button", name="Play animation").click()
            page.wait_for_function("""before => document.querySelector('[data-testid="session-race-rider"]').style.left !== before""", arg=before)
            expect(marker).to_have_text(number)
            dialog.get_by_role("button", name="Pause animation").click()
            assert page.evaluate("localStorage.getItem('ginno-today-race-scene')") == '"orbit"'
            scene.select_option("cycling")
            expect(stage).to_have_attribute("data-scene", "cycling")
            expect(stage).to_have_attribute("data-renderer", "webgl", timeout=12_000)
            expect(row).to_have_attribute("data-state", "running")
            expect(dialog.get_by_role("button", name="Play animation")).to_be_visible()

            gate.touch()
            expect(row).to_have_attribute("data-state", "waiting", timeout=12_000)
            expect(marker).to_have_text(number)
            dialog.get_by_role("combobox", name="Filter by session status").select_option("waiting")
            marker.click()
            expect(row).to_have_attribute("aria-pressed", "true")
            dialog.get_by_role("button", name="Open session", exact=True).click()
            expect(dialog).to_have_count(0)
            option = page.get_by_text("Inner lane", exact=True).first
            expect(option).to_be_visible()
            option.click()
            expect(page.get_by_text("That route is confirmed.", exact=True)).to_be_visible()
            page.get_by_text("New session", exact=True).click()
            cover.click()
            expect(row).to_have_attribute("data-state", "finished", timeout=12_000)
            expect(marker).to_have_text(number)
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            expect(cover).to_be_focused()
            assert not errors, errors
            # The cover uses the indexed session list, even while a turn object is live in memory.
            rows = smoke._api(port, "GET", "/api/sessions")
            source = next(entry for entry in rows if entry["id"] == sid)
            assert source["last_run_at"] > yesterday and source["last_finished"] >= source["last_run_at"]
            browser.close()
    finally:
        runtime.stop()


def test_packaged_race_narrow_fallback_opens_the_scheduled_replay(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    from ginno_runtime.schedule_store import record_run
    from ginno_runtime.session_meta import _session_meta_patch

    runtime = smoke._spawn_isolated(tmp_path)
    try:
        runtime.wait_health()
        port = runtime.port
        sid = _create(port, "Nightly build result")
        now = time.time()
        _session_meta_patch("default", sid, {
            "type": "scheduled", "schedule_run_id": "nightly-run", "last_finished": now,
        }, touch=False)
        record_run({"run_id": "nightly-run", "task_id": "nightly-task", "task_name": "Nightly build",
                    "target_type": "prompt", "trigger": "schedule", "status": "ok", "session_id": sid,
                    "started_at": now - 2, "finished_at": now, "summary": "Completed the nightly build."})
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--disable-webgl"])
            page = browser.new_page(viewport={"width": 390, "height": 810}, reduced_motion="reduce")
            page.add_init_script("localStorage.setItem('ginno.language', 'en')")
            page.goto(f"http://127.0.0.1:{port}")
            cover = page.get_by_test_id("session-race-cover")
            expect(cover).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            cover.click()
            dialog = page.get_by_test_id("session-race-dialog")
            expect(dialog.get_by_test_id("session-race-stage")).to_have_attribute("data-renderer", "2d")
            # The status filter reuses the site-wide select arrow: exactly one, not tiled.
            assert dialog.get_by_role("combobox", name="Filter by session status").evaluate(
                "el => getComputedStyle(el).backgroundRepeat") == "no-repeat"
            row = dialog.get_by_test_id("session-race-row").filter(has_text="Nightly build result")
            expect(row).to_have_attribute("data-state", "finished")
            row.click()
            with page.expect_response(lambda response: response.url.endswith("/api/schedule/runs/nightly-run")) as response:
                dialog.get_by_role("button", name="Open run record").click()
            assert response.value.ok and response.value.json()["session_id"] == sid
            expect(dialog).to_have_count(0)
            expect(page.get_by_text("Nightly build", exact=True)).to_be_visible()
            expect(cover).to_have_count(0)
            # Opened from the workspace: the replay owns the pane instead of splitting it.
            bar = page.get_by_text("Nightly build", exact=True)
            bar.scroll_into_view_if_needed()
            assert bar.bounding_box()["y"] < 120, bar.bounding_box()
            browser.close()
    finally:
        runtime.stop()
