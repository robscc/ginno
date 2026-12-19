"""Verify the session race against the real isolated runtime and static export."""

import json
import shlex
import time
import urllib.error
import urllib.request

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
        # A WebGL plugin (protocol v2) installed before the dialog opens.
        _install_scene(home, "beacon", WEBGL_SCENE, renderer="webgl")
        yesterday = time.time() - 48 * 3600
        _session_meta_patch("default", sid, {"created": yesterday}, touch=False)
        inactive = _create(port, "Renamed but never run")
        _session_meta_patch("default", inactive, {"created": yesterday}, touch=False)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page = browser.new_page(viewport={"width": 1320, "height": 840}, reduced_motion="reduce")
            # Init scripts run in every frame, the sandboxed one included, where storage is off limits.
            page.add_init_script("try { localStorage.setItem('ginno.language', 'en') } catch {}")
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
            # Check the actual hit targets, including the position of the floating race control.
            item = {
                "id": "cycling", "name": "Cycling", "version": "1.0.0", "renderer": "webgl",
                "maxActors": 18, "minHostApi": 1, "origin": "index", "state": "installable",
                "installed": False, "preview": None, "description": "", "author": "", "license": "",
            }
            page.route("**/api/scenes/gallery*", lambda route: route.fulfill(json={"items": [item]}))
            pause = dialog.get_by_role("button", name="Pause animation")
            box = pause.bounding_box()
            trigger = dialog.get_by_test_id("session-race-gallery")
            trigger.click()
            gallery = page.get_by_test_id("scene-gallery")
            expect(gallery).to_be_visible()
            assert gallery.evaluate("""(el, b) => el.contains(document.elementFromPoint(
                b.x + b.width / 2, b.y + b.height / 2))""", box)
            gallery.get_by_role("button", name="Install", exact=True).first.click(trial=True, timeout=3000)
            gallery.get_by_role("button", name="Close scene gallery").click(timeout=3000)
            expect(trigger).to_be_focused()
            trigger.click()
            page.keyboard.press("Escape")
            expect(gallery).to_have_count(0)
            expect(dialog).to_be_visible()
            dialog.get_by_role("button", name="Pause animation").click()

            # Orbit is the only built-in scene and the default. An installed WebGL plugin
            # renders through the sandbox: the scene owns a WebGL context in its worker and
            # hands back a bitmap, so the host canvas carries real pixels.
            stage = dialog.get_by_test_id("session-race-stage")
            scene = dialog.get_by_role("combobox", name="Animation scene")
            expect(scene.locator("option")).to_have_count(2)
            scene.select_option("beacon")
            expect(stage).to_have_attribute("data-scene", "beacon")
            expect(stage).to_have_attribute("data-source", "external")
            expect(stage).to_have_attribute("data-sandbox-origin", "null", timeout=15_000)
            expect(dialog.get_by_test_id("session-race-rider")).to_have_count(1)
            # The plugin's WebGL frame reaches the host canvas as a bitmap. Wait for it rather
            # than reading once: the dialog may still be settling its size.
            # A null 2D context is polled again instead of thrown: an exception inside the
            # predicate rejects the wait at once (seen twice on the 2-core CI runner), while a
            # context that stays null still fails here at the timeout with a clear message.
            page.wait_for_function("""() => { const c = document.querySelector('[data-testid="session-race-stage"] canvas');
                if (!c || !c.width) return false;
                const g = c.getContext('2d'); if (!g) return false;
                const d = g.getImageData(0, 0, c.width, c.height).data;
                let n = 0; for (let i = 3; i < d.length; i += 4 * 97) if (d[i]) n++; return n > 50; }""",
                timeout=30_000)
            # Still paused from above, so no frame clock runs while the plugin is shown.
            expect(dialog.get_by_role("button", name="Play animation")).to_be_visible()
            scene.select_option("orbit")
            expect(stage).to_have_attribute("data-scene", "orbit")
            expect(stage).to_have_attribute("data-renderer", "webgl", timeout=12_000)
            assert stage.locator("canvas").evaluate("c => !!c.getContext('webgl2') && !c.getContext('2d')")
            expect(marker).to_have_text(number)
            assert page.evaluate("localStorage.getItem('ginno-today-race-scene')") == '"orbit"'
            stage.get_by_role("button", name="Inspect ship").click()
            expect(stage).to_have_attribute("data-view", "ship")
            expect(marker).to_be_hidden()
            expect(stage.get_by_text("Kestrel", exact=False)).to_be_visible()
            stage.get_by_role("button", name="Back to orbit").click()
            expect(stage).to_have_attribute("data-view", "orbit")
            expect(marker).to_be_visible()
            expect(marker).to_have_text(number)
            # Still paused after the switch, so the control on offer is "play".
            expect(dialog.get_by_role("button", name="Play animation")).to_be_visible()
            before = marker.evaluate("button => button.style.left")
            dialog.get_by_role("button", name="Play animation").click()
            page.wait_for_function("""before => document.querySelector('[data-testid="session-race-rider"]').style.left !== before""", arg=before)
            expect(marker).to_have_text(number)
            dialog.get_by_role("button", name="Pause animation").click()
            assert page.evaluate("localStorage.getItem('ginno-today-race-scene')") == '"orbit"'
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


def test_packaged_race_without_webgl_keeps_the_session_list_usable(tmp_path):
    """Without WebGL the built-in orbit scene says so instead of failing, and every session action still works."""
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright
    runtime = smoke._spawn_isolated(tmp_path)
    try:
        runtime.wait_health()
        port = runtime.port
        base = f"http://127.0.0.1:{port}"
        sid = _create(port, "Offline without WebGL")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--disable-webgl", "--disable-webgl2"])
            page = browser.new_page(viewport={"width": 390, "height": 760}, reduced_motion="reduce")
            page.add_init_script("try { localStorage.setItem('ginno.language', 'en') } catch {}")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)
            cover = page.get_by_test_id("session-race-cover")
            expect(cover).to_be_visible()
            cover.click()
            dialog = page.get_by_test_id("session-race-dialog")
            stage = dialog.get_by_test_id("session-race-stage")
            expect(stage).to_have_attribute("data-renderer", "unavailable", timeout=12_000)
            expect(stage.get_by_text("Orbit requires WebGL 2.", exact=False)).to_be_visible()
            # The numbered markers exist for the list but are not shown over a missing scene.
            expect(dialog.get_by_test_id("session-race-rider")).to_be_hidden()
            row = dialog.get_by_test_id("session-race-row").filter(has_text="Offline without WebGL")
            expect(row).to_be_visible()
            row.click()
            expect(row).to_have_attribute("aria-pressed", "true")
            dialog.get_by_role("button", name="Open session", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(page.get_by_role("heading", name="Offline without WebGL")).to_be_visible()
            assert sid and not errors, errors
            browser.close()
    finally:
        runtime.stop()
DOTS_SCENE = """const COLORS = { running: "#1fa5b0", waiting: "#d0921c", failed: "#d64550", finished: "#5b7fd6", idle: "#8a8fa3" };
export default function createScene() {
  let ctx, place, width = 0, height = 0, actors = [];
  return {
    mount(context) { ctx = context.ctx; place = context.place; },
    resize(w, h) { width = w; height = h; },
    update(next) { actors = next; },
    render() {
      ctx.fillStyle = "#18223c";
      ctx.fillRect(0, 0, width, height);
      actors.forEach((actor, index) => {
        const x = 40 + index * 50, y = height / 2;
        ctx.beginPath();
        ctx.arc(x, y, 9, 0, Math.PI * 2);
        ctx.fillStyle = COLORS[actor.state];
        ctx.fill();
        place(actor.id, x, y);
      });
    },
    destroy() { actors = []; ctx = place = null; },
  };
}
"""
# Protocol v2: the scene gets an offscreen canvas and owns its WebGL 2 context.
WEBGL_SCENE = """export default function createScene() {
  let canvas, gl, actors = [], place = () => {};
  return {
    mount(context) { canvas = context.canvas; place = context.place; gl = canvas.getContext("webgl2"); },
    resize() {},
    update(next) { actors = next; },
    render() {
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clearColor(0.09, 0.32, 0.55, 1);
      gl.clear(gl.COLOR_BUFFER_BIT);
      actors.forEach((actor, index) => place(actor.id, 60 + index * 40, canvas.height / 3));
    },
    destroy() { gl.getExtension("WEBGL_lose_context")?.loseContext(); },
  };
}
"""
HANG_SCENE = ("export default () => ({ mount() {}, resize() {}, update() {}, "
              "render() { while (true) {} }, destroy() {} })")


def _install_scene(home, scene_id: str, code: str, **patch) -> None:
    manifest = {
        "apiVersion": 1, "id": scene_id, "name": f"Scene {scene_id}", "version": "1.0.0",
        "renderer": "canvas2d", "entry": "scene.mjs", "maxActors": 12,
    }
    manifest.update(patch)
    directory = home / "scenes" / scene_id
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "scene.mjs").write_text(code, encoding="utf-8")


def test_packaged_webgl_cover_draws_the_remembered_scene_before_opening(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    _install_scene(tmp_path, "beacon", WEBGL_SCENE, renderer="webgl")
    runtime = smoke._spawn_isolated(tmp_path)
    try:
        runtime.wait_health()
        for index in range(5):
            _create(runtime.port, f"Cover {index}")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page = browser.new_page(reduced_motion="reduce")
            page.add_init_script("if (self === top) localStorage.setItem('ginno-today-race-scene', JSON.stringify('beacon'))")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{runtime.port}")
            cover = page.get_by_test_id("session-race-cover")
            expect(cover).to_have_attribute("data-scene", "beacon")
            canvas = cover.locator("canvas")
            expect(canvas).to_have_attribute("data-preview", "ready", timeout=25_000)
            # Sample the plugin's clearColor, which differs from the host's generic dot grid.
            pixel = canvas.evaluate("c => [...c.getContext('2d').getImageData(1, 1, 1, 1).data]")
            assert pixel == pytest.approx([23, 82, 140, 255], abs=1)
            expect(page.get_by_test_id("scene-snapshot")).to_have_count(0)
            expect(cover.get_by_role("button")).to_have_count(0)
            cover.click()
            stage = page.get_by_test_id("session-race-stage")
            expect(stage).to_have_attribute("data-scene", "beacon")
            expect(stage).to_have_attribute("data-sandbox-origin", "null")
            page.keyboard.press("Escape")
            expect(stage).to_have_count(0)
            expect(canvas).to_have_attribute("data-preview", "ready")
            assert not errors, errors
            browser.close()
    finally:
        runtime.stop()


def _refused_probe_count(home) -> int:
    """Requests a browser in the sandboxed frame would make: they carry ``Origin: null``, which the sidecar's
    origin guard refuses, and refusals stay in the access log. This is the server-side proof that the
    sandbox sent nothing — the frame's own "blocked" report only means it could not read a response."""
    path = home / "logs" / "sidecar.log"
    if not path.exists():
        return 0
    # The app's own same-origin health polls carry no Origin and return 200; only a browser request
    # from an opaque origin (the sandboxed frame or its worker) is refused with 403.
    return sum('GET /api/health HTTP/1.1" 403' in line for line in path.read_text().splitlines())


def test_packaged_race_runs_an_external_scene_in_its_sandbox(tmp_path):
    """A scene under $GINNO_HOME/scenes renders through the sandbox and nothing it does reaches the sidecar
    (asserted from the server's own log); a scene that never answers is dropped for the built-in track and
    the dialog stays usable. The runtime refuses broken or symlinked scenes before the webview hears of them."""
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    runtime = smoke._spawn_isolated(tmp_path)
    try:
        runtime.wait_health()
        port = runtime.port
        base = f"http://127.0.0.1:{port}"
        sid = _create(port, "Sandboxed scene")
        _install_scene(tmp_path, "dots", DOTS_SCENE)
        _install_scene(tmp_path, "hang", HANG_SCENE)
        _install_scene(tmp_path, "future", DOTS_SCENE, apiVersion=2)
        (tmp_path / "scenes" / "linked").symlink_to(tmp_path / "scenes" / "dots", target_is_directory=True)
        assert [scene["id"] for scene in smoke._api(port, "GET", "/api/scenes")["scenes"]] == ["dots", "hang"]
        for refused_id in ("future", "linked", "orbit", ".."):
            with pytest.raises(urllib.error.HTTPError) as refused:
                smoke._api(port, "GET", f"/api/scenes/{refused_id}/code")
            assert refused.value.code in (404, 422)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--disable-webgl"])
            page = browser.new_page(viewport={"width": 1320, "height": 840}, reduced_motion="reduce")
            # Init scripts run in every frame, the sandboxed one included, where storage is off limits.
            page.add_init_script("try { localStorage.setItem('ginno.language', 'en') } catch {}")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)
            cover = page.get_by_test_id("session-race-cover")
            expect(cover).to_be_visible()
            cover.click()
            dialog = page.get_by_test_id("session-race-dialog")
            scene = dialog.get_by_role("combobox", name="Animation scene")
            stage = dialog.get_by_test_id("session-race-stage")
            # The built-in orbit scene plus the two installable external scenes; nothing else leaked through.
            expect(scene.locator("option")).to_have_count(3)
            expect(scene.locator("option", has_text="Scene dots")).to_have_attribute("data-source", "external")

            probes_before = _refused_probe_count(tmp_path)
            scene.select_option("dots")
            expect(stage).to_have_attribute("data-scene", "dots")
            expect(stage).to_have_attribute("data-source", "external")
            # What the sandbox says about itself (diagnostic, not proof): opaque origin, no host bridge,
            # and its own fetch could not complete.
            expect(stage).to_have_attribute("data-sandbox-origin", "null", timeout=15_000)
            expect(stage).to_have_attribute("data-sandbox-tauri", "false")
            expect(stage).to_have_attribute("data-sandbox-net", "blocked")
            marker = dialog.get_by_test_id("session-race-rider")
            expect(marker).to_have_count(1)
            page.wait_for_function("document.querySelector('[data-testid=\"session-race-rider\"]').style.left !== ''")
            # The sandbox's picture reached the host canvas, not only the coordinates.
            painted = stage.locator("canvas").evaluate(
                """c => { const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                    let n = 0; for (let i = 3; i < d.length; i += 4 * 97) if (d[i]) n++; return n; }""")
            assert painted > 50, painted
            page.wait_for_timeout(500)
            probes_after = _refused_probe_count(tmp_path)
            assert probes_after == probes_before, "the sandboxed scene reached the sidecar"
            # Control 1: the same URL is reachable from the app page itself, so "nothing arrived" is not
            # because the address is dead.
            assert page.evaluate("fetch('/api/health').then(r => r.status)") == 200
            # Control 2: a null-origin request is both refused and visible in this log, so the count above
            # would have caught one. The test client can set Origin; a browser page cannot forge it.
            request = urllib.request.Request(f"{base}/api/health", headers={"Origin": "null"})
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(request, timeout=10)
            assert refused.value.code == 403
            deadline = time.time() + 10
            while _refused_probe_count(tmp_path) <= probes_after and time.time() < deadline:
                time.sleep(0.2)
            assert _refused_probe_count(tmp_path) == probes_after + 1, "refusals are not in the access log"

            marker.click()
            expect(dialog.get_by_test_id("session-race-row")).to_have_attribute("aria-pressed", "true")
            dialog.get_by_role("button", name="Open session", exact=True).click()
            expect(dialog).to_have_count(0)
            expect(page.get_by_text("Sandboxed scene", exact=True).first).to_be_visible()

            page.get_by_text("New session", exact=True).click()
            cover.click()
            # The choice was remembered across the dialog.
            expect(scene).to_have_value("dots")
            scene.select_option("hang")
            expect(dialog.get_by_test_id("session-race-scene-failed")).to_be_visible(timeout=15_000)
            expect(stage).to_have_attribute("data-scene", "orbit")
            # Dropped, not fatal: the same dialog goes on to run another external scene.
            scene.select_option("dots")
            expect(stage).to_have_attribute("data-scene", "dots")
            expect(dialog.get_by_test_id("session-race-scene-failed")).to_have_count(0)
            assert sid and not errors, errors
            browser.close()
    finally:
        runtime.stop()
