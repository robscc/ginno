"""设备与同步设置页，对着真实的隔离运行时与静态导出验证。

页面本身不做业务判断（文案 key 由 syncNotice 的纯函数决定，已有单测）；这里钉住
的是只有真页面才会坏的东西：路由能到、分区都渲染、开关可点且状态与运行时一致、
没有 Tailscale 时给出明确提示并禁用依赖它的操作、切换语言后文案跟着变。
"""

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
        assert (status["tailscale_ip"] is not None) is with_tailscale, status["tailscale_ip"]
        no_tailscale = not status["tailscale_ip"]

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
