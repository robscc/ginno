"""设备与同步设置页，对着真实的隔离运行时与静态导出验证。

页面本身不做业务判断（文案 key 由 syncNotice 的纯函数决定，已有单测）；这里钉住
的是只有真页面才会坏的东西：路由能到、分区都渲染、开关可点且状态与运行时一致、
没有 Tailscale 时给出明确提示并禁用依赖它的操作、切换语言后文案跟着变。
"""

import time
import urllib.error

import pytest

import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

URL = "/settings/data/devices"


def _open(browser, base: str, locale: str):
    page = browser.new_page(viewport={"width": 1280, "height": 1000}, reduced_motion="reduce")
    page.add_init_script(f"localStorage.setItem('ginno.language', '{locale}')")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base + URL)
    return page, errors


@pytest.mark.parametrize("with_tailscale", [True, False])
def test_packaged_device_sync_panel_renders_and_follows_the_runtime(tmp_path, monkeypatch, with_tailscale):
    """Both shapes of machine: one on a Tailnet, one with no Tailscale at all
    (a CI runner, a fresh install). The second is forced by naming a binary
    that does not exist."""
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    extra = {} if with_tailscale else {"GINNO_TS_BINARY": "/nonexistent/tailscale"}
    runtime = smoke._spawn_isolated(home, extra_env=extra)
    try:
        runtime.wait_health()
        base = f"http://127.0.0.1:{runtime.port}"
        status = smoke._api(runtime.port, "GET", "/api/sync/status")
        assert status["ok"] and status["home_tag"] and status["listening"] is False
        # /status stays independent of Tailscale; the address probe is its own call.
        assert status["tailscale_ip"] is None
        address = smoke._api(runtime.port, "GET", "/api/sync/address")
        assert address["ok"]
        assert (address["tailscale_ip"] is not None) is with_tailscale, address["tailscale_ip"]
        no_tailscale = not address["tailscale_ip"]

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page, errors = _open(browser, base, "en")

            expect(page.get_by_role("heading", name="Devices & sync", level=2)).to_be_visible()
            for heading in ("This device", "Pair a new device", "Paired devices", "Inbox", "Send a session"):
                expect(page.get_by_role("heading", name=heading)).to_be_visible()
            expect(page.get_by_text("No devices paired yet.", exact=True)).to_be_visible()
            expect(page.get_by_text("No sessions waiting.", exact=True)).to_be_visible()
            expect(page.get_by_text("Device name", exact=True)).to_be_visible()
            expect(page.get_by_text(status["device"]["name"], exact=True).first).to_be_visible()

            listener = page.get_by_role("switch", name="Let other devices connect")
            expect(listener).to_be_visible()
            assert listener.is_checked() is False

            invite = page.get_by_role("button", name="Create invite code", exact=True)
            if no_tailscale:
                # Without a Tailnet address the page says so and nothing that
                # needs it can be clicked.
                expect(page.get_by_role("alert").filter(has_text="No Tailscale address found")).to_be_visible()
                expect(invite).to_be_disabled()
                expect(listener).to_be_disabled()
            else:
                expect(page.get_by_role("alert").filter(has_text="No Tailscale address found")).to_have_count(0)
                expect(invite).to_be_enabled()

            # A switch that needs no network really flips, and the runtime agrees.
            auto = page.get_by_role("switch", name="Accept incoming sessions automatically")
            auto.click()
            expect(auto).to_be_checked()
            page.wait_for_function(
                "base => fetch(base + '/api/sync/status').then(r => r.json()).then(s => s.auto_accept === true)",
                arg=base,
            )
            auto.click()
            expect(auto).not_to_be_checked()

            # Sending needs both a session and a device: with neither, the buttons stay off.
            expect(page.get_by_role("button", name="Send copy", exact=True)).to_be_disabled()
            expect(page.get_by_role("button", name="Send latest progress", exact=True)).to_be_disabled()
            assert errors == [], errors

            zh, _ = _open(browser, base, "zh-CN")
            expect(zh.get_by_role("heading", name="设备与同步", level=2)).to_be_visible()
            expect(zh.get_by_role("switch", name="允许其他设备连接")).to_be_visible()
            browser.close()
    finally:
        runtime.stop()


def test_packaged_readonly_mirror_disables_the_composer_and_says_why(tmp_path, monkeypatch):
    """A read-only copy of a session on another device: the page must not offer
    to send into it, and must say why — the server refuses anyway, but a
    message that only bounces reads as a bug. The source session is untouched."""
    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    runtime = smoke._spawn_isolated(home)
    try:
        runtime.wait_health()
        port = runtime.port
        base = f"http://127.0.0.1:{port}"
        workspace = tmp_path / "ws"
        workspace.mkdir()
        src = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(workspace), "title": "RO source",
        })["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page = browser.new_page(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base)

            # 1. The source is an ordinary conversation: a turn really runs here.
            page.get_by_text("RO source", exact=True).first.click()
            page.locator("[data-chat-composer] textarea").fill("源会话的第一句话")
            page.get_by_role("button", name="Send", exact=True).click()
            page.get_by_text("源会话的第一句话", exact=True).first.wait_for(state="visible", timeout=30000)

            # 2. A mirror of it is imported while the page is open.
            deadline = time.time() + 60
            while True:
                try:
                    payload = smoke._api(port, "POST", "/api/sync/export",
                                         {"session_id": src, "mirror": True})["payload"]
                    break
                except urllib.error.HTTPError as exc:  # turn still committing
                    if exc.code not in (409, 422) or time.time() > deadline:
                        raise
                    time.sleep(0.3)
            mirror = smoke._api(port, "POST", "/api/sync/import", {"payload": payload})["result"]
            mid = mirror["session_id"]
            assert mirror["readonly"] is True
            assert smoke._api(port, "GET", f"/api/sessions/{mid}")["sync_readonly"] is True
            assert "sync_readonly" not in smoke._api(port, "GET", f"/api/sessions/{src}")
            # Tell the two apart in the sidebar (the copy carries the source title).
            smoke._api(port, "PATCH", f"/api/sessions/{src}", {"title": "RO source original"})

            # 3. The copy: no sending, and the reason is on screen.
            page.reload()
            page.get_by_text("RO source", exact=True).first.click()
            hint = page.get_by_test_id("composer-readonly-hint")
            expect(hint).to_be_visible()
            expect(hint).to_contain_text("/fork")
            page.locator("[data-chat-composer] textarea").fill("在镜像上发一句")
            expect(page.get_by_test_id("composer-send-readonly")).to_be_disabled()

            # 4. The source session, in the same app, is unaffected.
            page.get_by_text("RO source original", exact=True).first.click()
            expect(page.get_by_test_id("composer-readonly-hint")).to_have_count(0)
            expect(page.get_by_test_id("composer-send-readonly")).to_have_count(0)
            page.locator("[data-chat-composer] textarea").fill("源会话照常可以发")
            expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()

            # 5. Handed off: typing is allowed again — the holder runs it. The
            #    page says who, and the things that can't be forwarded are off.
            done = smoke._api(port, "POST", "/api/sync/authority", {
                "session_id": src, "writable": False, "epoch": 4, "holder": "linux-box", "holder_id": "d1"})
            assert done["writable"] is False and done["epoch"] == 4
            page.reload()
            page.get_by_text("RO source original", exact=True).first.click()
            handed = page.get_by_test_id("composer-handoff-hint")
            expect(handed).to_be_visible()
            expect(handed).to_contain_text("linux-box")
            expect(page.get_by_test_id("composer-readonly-hint")).to_have_count(0)
            page.locator("[data-chat-composer] textarea").fill("从交出方发一句")
            expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()
            expect(page.get_by_test_id("composer-send-readonly")).to_have_count(0)
            expect(page.get_by_test_id("composer-attach-remote")).to_be_disabled()

            # 6. Taken back: the lock lifts in the same page after a reload.
            back = smoke._api(port, "POST", "/api/sync/authority", {
                "session_id": src, "writable": True, "epoch": 1})
            assert back["writable"] is True and back["epoch"] == 5
            page.reload()
            page.get_by_text("RO source original", exact=True).first.click()
            expect(page.get_by_test_id("composer-readonly-hint")).to_have_count(0)
            page.locator("[data-chat-composer] textarea").fill("接回之后又可以发了")
            expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()
            assert errors == [], errors
            browser.close()
    finally:
        runtime.stop()


def test_packaged_auto_sync_shows_its_state_and_turning_it_off_really_turns_it_off(tmp_path, monkeypatch):
    """The switch's state comes from the runtime. "Off" must reach the index:
    an earlier version patched the key to None, which the index patch drops,
    so the page said off while every turn kept syncing."""
    import os
    import subprocess
    import sys

    smoke._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    home = tmp_path / "home"
    home.mkdir()
    fake_user = tmp_path / "user"
    fake_user.mkdir()
    monkeypatch.setenv("GINNO_HOME", str(home))
    runtime = smoke._spawn_isolated(home)
    try:
        runtime.wait_health()
        port = runtime.port
        workspace = tmp_path / "ws"
        workspace.mkdir()
        src = smoke._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(workspace), "title": "Auto source"})["id"]
        # No device can be paired in an isolated runtime, so the switch is set
        # the way a CLI would set it: a second process writing the same data dir.
        # HOME is isolated too (a stray process must never touch the user's own files).
        code = (
            "from ginno_runtime.session_sync import auto\n"
            f"assert auto.set_auto({src!r}, to_device_id='d-linux', to_device='linux-box', access='mirror')\n"
        )
        env = {**os.environ, "GINNO_HOME": str(home), "HOME": str(fake_user), "GINNO_FAKE_LLM": "1"}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
        assert out.returncode == 0, out.stderr[-1200:]
        row = {s["id"]: s for s in smoke._api(port, "GET", "/api/sync/sessions")["sessions"]}[src]
        assert row["auto_to"] == "linux-box"

        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            page, errors = _open(browser, f"http://127.0.0.1:{port}", "en")
            page.locator("select", has_text="Auto source").select_option(label="Auto source")
            status = page.get_by_test_id("sync-auto-status")
            expect(status).to_be_visible()
            expect(status).to_contain_text("linux-box")
            toggle = page.get_by_test_id("sync-auto-toggle")
            expect(toggle).to_be_visible()
            expect(toggle.get_by_role("checkbox")).to_be_disabled()  # nothing paired to send to

            # Attachments are opt-in and the page says exactly what "attach"
            # means here (uploads only, with limits, no agent output).
            files_toggle = page.get_by_test_id("sync-files-toggle")
            expect(files_toggle).to_be_visible()
            expect(files_toggle).to_contain_text("10 MB")
            expect(files_toggle.get_by_role("checkbox")).to_be_disabled()  # nothing paired to send to

            page.get_by_role("button", name="Turn off automatic sync").click()
            expect(status).to_have_count(0)
            row = {s["id"]: s for s in smoke._api(port, "GET", "/api/sync/sessions")["sessions"]}[src]
            assert row["auto_to"] is None and row["auto_access"] is None  # gone from the runtime, not just the page
            page.reload()
            page.locator("select", has_text="Auto source").select_option(label="Auto source")
            expect(page.get_by_test_id("sync-auto-status")).to_have_count(0)  # and it stays off
            assert errors == [], errors
            browser.close()
    finally:
        runtime.stop()
