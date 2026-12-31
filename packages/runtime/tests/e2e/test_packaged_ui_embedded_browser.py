"""Check the actual desktop export, with only native IPC stubbed in Playwright.

Use GINNO_TEST_BROWSER_APP=/path/to/Ginno.app. Normal web-only CI artifacts
have no native browser tab. The native actions run in the CEF regression host.
"""

import json
import os
from pathlib import Path
import socket
import subprocess
from threading import Thread

import pytest
from test_packaged_ui_playwright import _settings, _wait_health

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("accept", [False, True, "automatic", "toolbar"])
@pytest.mark.parametrize("width", [1360, 1000])
def test_packaged_browser_from_session_actions(tmp_path, accept, width):
    bundle = os.environ.get("GINNO_TEST_BROWSER_APP")
    if not bundle:
        pytest.skip("requires the desktop package built with GINNO_CEF=1")
    from playwright.sync_api import expect, sync_playwright

    runtime = Path(bundle).resolve() / "Contents/Resources/resources/runtime/ginno-runtime"
    assert runtime.is_file()
    home = tmp_path / "home"
    home.mkdir()
    settings = {
        **_settings(),
        "bypass_permissions": False,
        "permissions": {
            "allow": ["use_skill", "browser_tabs_context", "browser_handoff"],
            "ask": [],
            "deny": [],
        },
        "browser": {"enabled": True, "fallback_profile_mode": "off"},
    }
    (home / "settings.json").write_text(json.dumps(settings))
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    base = f"http://127.0.0.1:{port}/"
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(tmp_path),
        GINNO_HOME=str(home),
        GINNO_FAKE_LLM="1",
        GINNO_FAKE_LLM_SCRIPTS=json.dumps(
            [
                {"tool_calls": [{"name": "use_skill", "args": {"name": "browser"}}]},
                {"tool_calls": [{"name": "browser_tabs_context", "args": {}}]},
                *(
                    [
                        {"tool_calls": [{"name": "browser_handoff", "args": {"tabId": 1}}]},
                        {"tool_calls": [{"name": "browser_tabs_context", "args": {}}]},
                    ]
                    if (width == 1360 and accept != "automatic") or accept == "toolbar"
                    else []
                ),
                {"content": "Browser check finished"},
            ]
        ),
        GINNO_RUNTIME_PORT=str(port),
        GINNO_EMBEDDED_CHANNEL="stdin-v1",
    )
    parent, child = socket.socketpair()
    with (
        parent,
        child,
        subprocess.Popen(
            [str(runtime)],
            cwd=tmp_path,
            env=env,
            stdin=child,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        ) as proc,
    ):
        child.close()
        # The fake native endpoint owns only this fixture's in-memory blank tab.
        grants = []
        pending_returns = []
        acquisition_flags = []
        observed = []

        def give_tab(value):
            # Emulate the macOS private channel, never pass the receipt via DOM.
            if pending_returns:
                value.update(
                    continuous=True,
                    controlRequest=pending_returns.pop(),
                    controlEpoch=value["epoch"],
                    title="Signed in",
                    home=False,
                    url="https://docs.example.org/home",
                )
            grants.append(value)

        def serve():
            with parent.makefile("rb") as stream:
                for line in stream:
                    payload = json.loads(line)
                    if "acquire" in payload:
                        acquisition_flags.append(
                            (payload["background"], payload["backgroundStart"])
                        )
                        grants.append(
                            {
                                "id": 1,
                                "epoch": 2,
                                "title": "Test",
                                "url": "https://example.org/",
                                "agent": True,
                                "continuous": True,
                                "controlEpoch": 2,
                                "controlRequest": payload["acquire"]["request"],
                            }
                        )
                        tab = "acquired"
                    elif payload.get("method") == "handoff":
                        pending_returns.append(payload["resumeId"])
                        grants.append(None)
                        tab = {"ok": True}
                    else:
                        tab = grants[-1] if grants else None
                        if len(grants) == 3 and tab:
                            observed.append(tab["epoch"])
                    parent.sendall(
                        json.dumps({"id": payload["id"], "ok": bool(tab), "result": tab}).encode()
                        + b"\n"
                    )

        Thread(target=serve, daemon=True).start()
        try:
            _wait_health(port)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, chromium_sandbox=True)
                # Deliberately disagree with the explicit English setting on one
                # platform, then switch to automatic in a second local window.
                system = "zh-CN" if width == 1360 else "en-US"
                context = browser.new_context(
                    viewport={"width": 1360, "height": 820}, locale=system
                )
                page = context.new_page()
                page.set_default_timeout(10000)
                page.route(
                    "**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort()
                )
                response = page.request.post(
                    base + "api/sessions",
                    data={
                        "project_slug": "default",
                        "workspace": str(home),
                        "title": "Desktop browser",
                    },
                )
                assert response.ok, response.status
                sid = response.json()["id"]
                assert len(sid) == 32 and sid.isalnum()
                page.expose_function("fixtureTab", give_tab)
                page.expose_function("fixtureReleased", lambda: bool(grants and grants[-1] is None))
                page.add_init_script(
                    """
                    localStorage.setItem('ginno-last-session','TEST_SID');
                    window.calls = [];
                    window.__TAURI_INTERNALS__ = {invoke: async (cmd, args) => {
                      if (cmd !== 'cef_view') return null;
                      const req = args.request;
                      calls.push(req);
                      if (req.action === 'layout' && await window.fixtureReleased()) {
                        window.testTab = {id:req.tab,epoch:3,url:'about:blank',home:true,agent:false};
                      }
                      if (req.action === 'give') {
                        window.testTab = {id:req.tab,epoch:req.epoch+1,home:true,url:'about:blank',title:'Test',
                          agent:true,continuous:!!req.indicator.request,controlEpoch:req.epoch+1,controlRequest:req.indicator.request};
                        await window.fixtureTab(window.testTab);
                      }
                      return window.testTab || {id:req.tab, title:'Test', url:'about:blank', epoch:1, home:true};
                    }};
                """.replace("TEST_SID", sid)
                )
                # The landing composer is mounted before last-session restoration.
                # Wait for this chat's history so the draft belongs to the chat.
                with page.expect_response(lambda r: f"/sessions/{sid}/history" in r.url):
                    page.goto(base, wait_until="domcontentloaded")
                draft = page.locator("textarea").first
                draft.fill("keep desktop draft")
                page.wait_for_function(
                    "id => sessionStorage.getItem('ginno.unsent.v1:' + id) === 'keep desktop draft'",
                    arg=sid,
                )

                def button(label):
                    return page.get_by_role("button", name=label, exact=True)

                button("Session actions").click()
                button("Browser access").click()
                choice = page.get_by_role("combobox", name="Browser for this chat")
                expect(choice).to_have_value("auto")
                expect(choice.locator("option:checked")).to_contain_text("Built-in browser")
                expect(draft).to_have_value("keep desktop draft")
                assert not page.evaluate("window.calls.length")
                automatic = page.get_by_role(
                    "checkbox", name="Automatically control the built-in browser in this chat"
                )
                expect(automatic).not_to_be_checked()
                background = page.get_by_role(
                    "checkbox", name="Allow background operation on the visible tab"
                )
                expect(background).not_to_be_checked()
                if accept == "automatic":
                    automatic.click()
                    expect(automatic).to_be_checked()
                    expect(automatic).to_be_enabled()
                    if width == 1000:
                        background.click()
                        expect(background).to_be_checked()
                        expect(background).to_be_enabled()
                        expect(
                            page.get_by_text("With automatic control enabled", exact=False)
                        ).to_be_visible()
                        assert page.locator("[data-browser-access] fieldset").evaluate(
                            "el=>el.scrollWidth<=el.clientWidth"
                        )
                button("Open built-in browser").click()
                page.wait_for_function("calls.some(c => c.action === 'layout')")
                expect(page.get_by_role("textbox", name="Enter an HTTPS address")).to_be_visible()
                assert page.evaluate("calls.find(c => c.action === 'layout').locale") == "en"
                if accept is False:
                    mirror = page.context.new_page()
                    mirror.goto(base + "api/health")
                    mark = page.evaluate("calls.length")
                    for setting, effective in [
                        ("zh-CN", "zh-CN"),
                        ("en", "en"),
                        ("auto", "zh-CN" if system == "zh-CN" else "en"),
                        ("en", "en"),
                    ]:
                        before = page.evaluate("calls.length")
                        mirror.evaluate("v => localStorage.setItem('ginno.language', v)", setting)
                        page.wait_for_function(
                            """([index,lang]) =>
                          document.documentElement.lang===lang &&
                          calls.slice(index).some(c=>c.action==='layout'&&c.locale===lang)""",
                            arg=[before, effective],
                        )
                    assert page.evaluate(
                        "i=>calls.slice(i).every(c=>c.action==='layout' && c.tab===1)", mark
                    )
                    mirror.close()
                expect(button("Let agent control")).to_have_count(0)
                strip = page.locator("[data-browser-strip]")
                expect(strip).to_be_visible()
                expect(strip.get_by_role("button", name="New tab", exact=True)).to_be_visible()
                expect(strip.locator("[data-browser-action]")).to_have_count(0)
                expect(page.locator("#right-panel-content [data-panel-header]")).to_have_count(0)
                expect(draft).to_have_value("keep desktop draft")
                assert page.evaluate(
                    "calls.every(c => c.session === 'SID' && c.action !== 'give')".replace(
                        "SID", sid
                    )
                )
                button("Collapse panel").click()
                page.wait_for_function("calls.at(-1).action === 'hide'")
                page.set_viewport_size({"width": width, "height": 700})
                # Only this disposable test page receives a scripted question.
                decisions = []
                page.on(
                    "request",
                    lambda r: (
                        decisions.append(r.post_data_json)
                        if r.url.endswith("/cua-access/decide")
                        else None
                    ),
                )
                draft.fill("Inspect the simulated tab")
                draft.press("Enter")
                card = page.locator("[data-browser-takeover]")
                if accept == "automatic":
                    expect(
                        page.get_by_text("Browser check finished", exact=True).first
                    ).to_be_visible(timeout=16000)
                    expect(card).to_have_count(0)
                    assert not decisions and len(grants) == 1
                    assert acquisition_flags == [(width == 1000, width == 1000)]
                    assert page.evaluate("calls.every(c => c.action !== 'give')")
                    button("Collapse panel").click()
                    button("Session actions").click()
                    button("Browser access").click()
                    expect(automatic).to_be_checked()
                    automatic.click()
                    expect(automatic).not_to_be_checked()
                    browser.close()
                    return
                expect(card).to_be_visible(timeout=16000)
                expect(card).to_contain_text("Let the agent take control of the browser?")
                assert not grants and not decisions
                assert card.evaluate("el => el.scrollWidth <= el.clientWidth")
                if accept:
                    button("Allow control").click()
                    if width == 1360 or accept == "toolbar":
                        done = button("Done, return this tab")
                        expect(done).to_be_enabled(timeout=12000)
                        page.wait_for_function("window.testTab?.epoch === 3")
                        back = strip.get_by_role("button", name="Return control", exact=True)
                        if accept == "toolbar":
                            if width == 1000 and not strip.is_visible():
                                button("Toggle details panel").click()
                            expect(back).to_be_enabled()
                            expect(back).to_be_visible()
                            assert strip.evaluate("el => el.scrollWidth <= el.clientWidth")
                            back.click()
                        else:
                            expect(back).to_be_enabled()
                            done.click()
                        expect(back).to_have_count(0)
                    expect(
                        page.get_by_text("Browser check finished", exact=True).first
                    ).to_be_visible(timeout=15000)
                    assert (
                        len(grants) == (3 if width == 1360 or accept == "toolbar" else 1)
                        and grants[0]["controlRequest"] == decisions[0]["request_id"]
                    )
                    if width == 1360 or accept == "toolbar":
                        assert not pending_returns and len(observed) >= 3
                        assert grants[-1]["controlRequest"] != grants[0]["controlRequest"]
                else:
                    button("Decline and stop").click()
                    assert not grants
                expect(card).to_have_count(0)
                assert [d["decision"] for d in decisions] == ["takeover" if accept else "cancel"]
                browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.parametrize("shared_strip", [False, True], ids=["restore", "shared-strip"])
def test_browser_tabs_after_desktop_restart(tmp_path, shared_strip):
    """Restart both the package's backend and a persistent Playwright shell.

    Only CEF rendering is a fixture. No page or tab preference is seeded for
    any of the restarts. The real macOS restart is covered by --restore-test.
    """
    from contextlib import contextmanager

    bundle = os.environ.get("GINNO_TEST_BROWSER_APP")
    if not bundle:
        pytest.skip("requires the desktop package built with GINNO_CEF=1")
    from playwright.sync_api import expect, sync_playwright

    runtime = Path(bundle).resolve() / "Contents/Resources/resources/runtime/ginno-runtime"
    home = tmp_path / "runtime"
    home.mkdir()
    (home / "settings.json").write_text(
        json.dumps(
            {
                **_settings(),
                "bypass_permissions": False,
                "browser": {"enabled": True, "fallback_profile_mode": "off"},
            }
        )
    )
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    base = f"http://127.0.0.1:{port}/"
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(tmp_path),
        GINNO_HOME=str(home),
        GINNO_FAKE_LLM="1",
        GINNO_RUNTIME_PORT=str(port),
        GINNO_EMBEDDED_CHANNEL="stdin-v1",
    )

    @contextmanager
    def boot(first=False):
        parent, child = socket.socketpair()
        with (
            parent,
            child,
            subprocess.Popen(
                [str(runtime)],
                cwd=tmp_path,
                env=env,
                stdin=child,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            ) as proc,
        ):
            child.close()
            try:
                _wait_health(port)
                with sync_playwright() as pw:
                    context = pw.chromium.launch_persistent_context(
                        tmp_path / "shell",
                        headless=True,
                        chromium_sandbox=True,
                        locale="en-US",
                        viewport={"width": 1480, "height": 820},
                    )
                    try:
                        page = context.pages[0]
                        page.set_default_timeout(12500)
                        page.route(
                            "**/*",
                            lambda r: (
                                r.continue_() if r.request.url.startswith(base) else r.abort()
                            ),
                        )
                        if first:
                            response = page.request.post(
                                base + "api/sessions",
                                data={
                                    "project_slug": "default",
                                    "workspace": str(home),
                                    "title": "Workspace restore",
                                },
                            )
                            assert response.ok
                            session = response.json()["id"]
                            assert session.isalnum() and len(session) == 32
                            page.add_init_script(
                                f"localStorage.setItem('ginno-last-session','{session}');"
                            )
                        page.add_init_script("""
                            window.calls=[];
                            const pages=new Map();
                            window.__TAURI_INTERNALS__={invoke:async(cmd,{request:r}={})=>{
                              if(cmd!=='cef_view')return null;
                              calls.push(r);
                              if(r.action==='close'){pages.delete(r.tab);return {}};
                              if(r.action==='hide')return {};
                              if(!pages.has(r.tab) || r.action==='navigate') pages.set(r.tab,r.url||'about:blank');
                              const url=pages.get(r.tab);
                              return {id:r.tab,epoch:100+r.tab,url,home:url==='about:blank',title:new URL(url).pathname.slice(1)};
                            }};
                        """)
                        page.goto(base, wait_until="domcontentloaded")
                        page.get_by_role("button", name="Session actions", exact=True).wait_for()
                        yield page
                    finally:
                        context.close()
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def button(page, text):
        return page.get_by_role("button", name=text, exact=True)

    def address(page):
        return page.get_by_role("textbox", name="Enter an HTTPS address")

    if shared_strip:
        with boot(first=True) as page:
            button(page, "Session actions").click()
            button(page, "Browser access").click()
            button(page, "Open built-in browser").click()
            page.wait_for_function("calls.some(c => c.action === 'layout')")
            first = page.evaluate("calls.find(c=>c.action==='layout').session")
            address(page).fill("https://docs.example.org/alpha")
            address(page).press("Enter")
            expect(button(page, "alpha")).to_be_visible()
            draft = page.locator("[data-chat-composer] textarea").first
            strip = page.locator("[data-browser-strip]")
            owner = page.locator(f'[data-browser-owner="{first}"]')
            expect(owner.locator("span").last).to_be_visible()
            draft.fill("draft in first chat")
            other = page.request.post(base + "api/sessions", data={
                "project_slug": "default", "workspace": str(home), "title": "Review orders",
            }).json()["id"]
            page.evaluate("sid => window.__ginnoOpenSession(sid)", other)
            page.wait_for_function("sid => calls.some(c=>c.action==='layout' && c.session===sid)", arg=other)
            strip.evaluate("el => el.style.width = '280px'")
            expect(owner.locator("span").last).to_be_hidden()
            expect(owner.locator("span").first).to_be_visible()
            owner.hover()
            expect(owner).to_have_attribute("title", f"Go to chat · Workspace restore (#{first[:6]})")
            expect(page.locator(f'[data-browser-owner="{other}"]')).to_have_count(1)
            assert strip.evaluate("""el => new Set([...el.querySelectorAll('[data-browser-owner]')]
                .map(b=>getComputedStyle(b.firstElementChild).backgroundColor)).size""") == 2
            draft.fill("draft in second chat")
            button(page, "alpha").click()
            page.wait_for_function("sid => calls.at(-1).action==='preview' && calls.at(-1).session===sid", arg=first)
            expect(draft).to_have_value("draft in second chat")
            expect(page.locator("[data-browser-action]")).to_have_count(0)
            button(page, "New tab").click()
            expect(page.locator(f'[data-browser-owner="{other}"]')).to_have_count(2)
            owner.press("Enter")
            expect(draft).to_have_value("draft in first chat")
            expect(draft).to_be_focused()
            expect(address(page)).to_have_value("https://docs.example.org/alpha")
            page.wait_for_function("sid => calls.at(-1).action==='layout' && calls.at(-1).session===sid", arg=first)
            # Fill the strip with three chats and seven tabs, including two
            # identically titled pages. Owner buttons must still be unambiguous.
            button(page, "New tab").click()
            third = page.request.post(base + "api/sessions", data={
                "project_slug": "default", "workspace": str(home), "title": "Monthly reports",
            }).json()["id"]
            page.evaluate("sid => window.__ginnoOpenSession(sid)", third)
            page.wait_for_function("sid => calls.at(-1).session===sid && calls.at(-1).action==='layout'", arg=third)
            address(page).fill("https://reports.example.org/alpha")
            address(page).press("Enter")
            expect(button(page, "alpha")).to_have_count(2)
            for _ in range(2):
                button(page, "New tab").click()
            expect(strip.locator("[data-browser-owner]")).to_have_count(7)
            assert strip.evaluate("""el => {
                const rail = el.firstElementChild;
                return rail.scrollWidth > rail.clientWidth && rail.scrollLeft > 0;
            }""")
            owner.first.click()
            expect(draft).to_have_value("draft in first chat")
            expect(address(page)).to_have_value("https://docs.example.org/alpha")
            page.locator(f'[data-browser-owner="{third}"]').first.click()
            expect(address(page)).to_have_value("https://reports.example.org/alpha")
            expect(draft).to_have_value("")
            assert page.evaluate("sid => calls.filter(c=>c.tab===1).every(c=>c.session===sid)", first)
            assert not page.evaluate("calls.some(c=>c.action==='give')")
        return

    with boot(first=True) as page:
        button(page, "Session actions").click()
        button(page, "Browser access").click()
        button(page, "Open built-in browser").click()
        for num, name in enumerate(("alpha", "closed", "beta", "gamma")):
            if num:
                button(page, "New tab").click()
            expect(page.locator("[data-browser-action]")).to_have_count(0)
            page.wait_for_function(
                "n => calls.some(c => c.action === 'layout' && c.tab === n)", arg=num + 1
            )
            address(page).fill("https://docs.example.org/" + name)
            address(page).press("Enter")
            expect(button(page, name)).to_be_visible()
        button(page, "Close closed").click()
        expect(button(page, "closed")).to_have_count(0)
        button(page, "beta").click()
        expect(address(page)).to_have_value("https://docs.example.org/beta")
        expect(button(page, "beta")).to_have_attribute("aria-pressed", "true")

    with boot() as page:
        expect(address(page)).to_have_value("https://docs.example.org/beta")
        expect(button(page, "beta")).to_have_attribute("aria-pressed", "true")
        expect(page.locator("[data-browser-strip] div button[aria-pressed]")).to_have_text(
            ["alpha", "beta", "gamma"]
        )
        assert page.evaluate("calls.filter(c=>c.url).map(c=>c.url)") == [
            "https://docs.example.org/beta"
        ]
        assert page.evaluate("calls.every(c=>!['navigate','give'].includes(c.action))")
        button(page, "Close gamma").click()
        expect(button(page, "gamma")).to_have_count(0)
        button(page, "alpha").click()
        expect(address(page)).to_have_value("https://docs.example.org/alpha")
        page.wait_for_function(
            "calls.some(c=>c.action==='layout'&&c.url==='https://docs.example.org/alpha')"
        )
        button(page, "Collapse panel").click()
        page.wait_for_function("calls.at(-1)?.action==='hide'")

    with boot() as page:
        expect(page.locator("[data-browser-strip]")).to_have_count(0)
        button(page, "Toggle details panel").click()
        expect(address(page)).to_have_value("https://docs.example.org/alpha")
        expect(page.locator("[data-browser-strip] div button[aria-pressed]")).to_have_text(
            ["alpha", "beta"]
        )
        for name in ("beta", "alpha"):
            button(page, "Close " + name).click()
            expect(button(page, name)).to_have_count(0)
        assert not page.evaluate(
            "Object.keys(localStorage).some(k=>k.startsWith('ginno-browser-tabs:v1:'))"
        )

    with boot() as page:
        expect(page.locator("[data-browser-strip]")).to_have_count(0)
        assert not page.evaluate("calls.some(c=>c.url)")
