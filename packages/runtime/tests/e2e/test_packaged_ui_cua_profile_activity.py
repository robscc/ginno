"""Exercise the profile binding in an isolated Chromium, without OS input."""
import asyncio
from types import SimpleNamespace

import pytest
from playwright.async_api import async_playwright
from test_packaged_ui_tasks_overview import _require_runtime

from ginno_runtime.browser import activity, profile_activity
from ginno_runtime.browser.relay import RelayRejected

pytestmark = pytest.mark.e2e


@pytest.mark.asyncio
async def test_real_profile_input_invalidates_snapshot(monkeypatch):
    _require_runtime()
    now = [1.0]
    track = activity.Activity("profile", clock=lambda: now[0])
    monkeypatch.setitem(activity.tracks, "profile", track)
    monkeypatch.setattr(activity, "_pending", {})
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content('<input aria-label="sample">')
            await page.locator("input").focus()
            conn = await page.context.new_cdp_session(page)
            await conn.send("Runtime.enable")
            await conn.send("Page.enable")
            target = (await conn.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
            tab = SimpleNamespace(conn=conn, cmd=conn.send, target_id=target, expected_input=None)
            generation = track.reconnect()
            seen = []
            signal = asyncio.Event()

            def receive(params):
                if params["name"] == profile_activity.BINDING:
                    seen.append(params["payload"])
                    profile_activity.receive(tab, 1, generation, params)
                    signal.set()

            conn.on("Runtime.bindingCalled", receive)
            await profile_activity.install(tab, 1, generation)
            assert await page.evaluate("typeof window.__ginnoActivity") == "undefined"
            old = track.watch("synthetic", 1)
            track.finish(old, "browser_read_page", {}, "[ref_1] textbox", False)
            await page.keyboard.press("x")
            await asyncio.wait_for(signal.wait(), 5)
            assert seen == ["keyboard"]
            assert "keyboard" in activity.take("synthetic")
            assert activity.take("synthetic") is None
            with pytest.raises(RelayRejected, match="USER_ACTIVE"):
                activity.recheck(old, "browser_form_input", {"ref": "ref_1", "tabId": 1})
            fresh = track.watch("synthetic", 1)
            track.finish(fresh, "browser_read_page", {}, "[ref_2] textbox", False)
            args = {"ref": "ref_2", "tabId": 1}
            with pytest.raises(RelayRejected, match="USER_ACTIVE"):
                activity.recheck(fresh, "browser_form_input", args)
            now[0] += 1.1
            with pytest.raises(RelayRejected, match="STALE_SNAPSHOT"):
                activity.recheck(fresh, "browser_form_input", {**args, "ref": "ref_1"})
            activity.recheck(fresh, "browser_form_input", args)
        finally:
            await browser.close()
