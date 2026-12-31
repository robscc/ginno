"""Exercise real Ginno front end + local sessions with only the native IPC mocked."""

from playwright.sync_api import sync_playwright


def verify_layout(address, session, other_session, request_reveal):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, chromium_sandbox=True)
        page = browser.new_page(viewport={"width": 1360, "height": 820}, locale="en-US")
        page.set_default_timeout(5000)
        page.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(address)
                else route.abort()
            ),
        )
        page.add_init_script(
            """
            localStorage.setItem('ginno-last-session', 'TEST_SESSION');
            window.calls = [];
            const urls = {};const ownership = {}; window.testOwnership=ownership;
            window.__TAURI_INTERNALS__ = {invoke: async (cmd, args) => {
              if (cmd !== 'cef_view') return null;
              const req=args.request;
              window.calls.push(req);
              if(req.action==='navigate')urls[req.tab]=req.url;
              if(req.action==='take'||req.action==='give')ownership[req.tab]=req.action==='give';
              return {id:req.tab,title:'Local '+req.tab,epoch:101,url:urls[req.tab]||'https://example.com/',agent:!!ownership[req.tab]};
            }};
        """.replace("TEST_SESSION", session)
        )
        page.goto(address, wait_until="domcontentloaded")
        page.wait_for_selector("[data-cef-lab]")
        draft = page.locator("textarea").first
        draft.fill("Ginno local draft")

        def expect(action):
            page.wait_for_function(f"window.calls.at(-1)?.action === '{action}'")
            assert draft.input_value() == "Ginno local draft"
            if action == "layout":
                page.wait_for_function("""() => {
                  const r = window.calls.at(-1)?.rect;
                  const b = document.querySelector('[data-cef-lab]')?.getBoundingClientRect();
                  return b && r && r[4] === innerWidth && r[5] === innerHeight &&
                    Math.abs(r[0]-b.left)<1 && Math.abs(r[1]-b.top)<1 &&
                    r[0]+r[2] <= innerWidth && r[1]+r[3] <= innerHeight;
                }""")

        def button(name):
            return page.get_by_role("button", name=name, exact=True)

        def check_new_tab_gap(number):
            geometry = button("New tab").evaluate("""plus => {
              const end = plus.previousElementSibling.lastElementChild.getBoundingClientRect();
              const b = plus.getBoundingClientRect();
              return {gap: b.left-end.right, x: b.left, hit:
                plus.contains(document.elementFromPoint(b.left+b.width/2, b.top+b.height/2))};
            }""")
            assert abs(geometry["gap"] - 4) < 1 and geometry["hit"], (number, geometry)

        def check_strip(action=None):
            strip = page.locator("[data-browser-strip]")
            assert not page.locator("#right-panel-content [data-panel-header]").count()
            assert (
                not page.locator("#right-panel-content")
                .get_by_text("Built-in browser", exact=True)
                .count()
            )
            control = strip.locator("[data-browser-action]")
            if action is None:
                assert control.count() == 0
            else:
                assert (
                    control.count() == 1
                    and control.get_attribute("data-browser-action") == action
                )
            geometry = strip.evaluate("""el => {
              const parent = document.querySelector('#right-panel-content').getBoundingClientRect();
              const [tabs, plus, control] = [...el.children].map(o => o.getBoundingClientRect());
              const field = el.nextElementSibling.getBoundingClientRect();
              const c = el.lastElementChild;
              const end = control || plus;
              return {top:el.getBoundingClientRect().top-parent.top,
                clipped:el.scrollWidth>el.clientWidth || c.scrollWidth>c.clientWidth,
                gap:plus.left-tabs.right, right:parent.right-end.right,
                sameRow:Math.abs(tabs.top+tabs.height/2-end.top-end.height/2)<1,
                separate:(!control || control.left>=plus.right) && field.top>=end.bottom,
                hit:c.contains(document.elementFromPoint(end.left+end.width/2,end.top+end.height/2))};
            }""")
            assert abs(geometry["top"]) < 1 and not geometry["clipped"], geometry
            assert (
                abs(geometry["gap"] - 4) < 1
                and 0 <= geometry["right"]
                and (not action or geometry["right"] <= 12)
            ), geometry
            assert geometry["sameRow"] and geometry["separate"] and geometry["hit"], (
                geometry
            )

        def tab_style(item):
            return item.evaluate("""async button => {
              const tab = button.parentElement;
              // Resolve transitions before comparing the painted state.
              getComputedStyle(tab).backgroundColor;
              await Promise.allSettled(tab.getAnimations({subtree:true}).map(a=>a.finished));
              const s=getComputedStyle(tab);
              return [s.backgroundColor, s.boxShadow, getComputedStyle(button).backgroundColor];
            }""")

        expect("layout")
        check_strip()

        def settings():
            button("Session actions").click()
            button("Browser access").click()
            return page.get_by_role("combobox", name="Browser for this chat")

        choice = settings()
        choice.wait_for()
        assert choice.input_value() == "auto"
        reveal = page.get_by_role(
            "checkbox", name="Open the browser pane when requested"
        )
        assert reveal.is_checked()
        reveal.click()
        page.get_by_text("Saved for this chat.", exact=True).wait_for()
        choice.select_option("extension")
        page.get_by_text("The selected browser is unavailable.", exact=False).wait_for()
        assert not button("Let agent control").count()
        assert not button("Return control").count()
        page.locator("[data-browser-access]").get_by_role(
            "button", name="Close", exact=True
        ).click()
        choice = settings()
        assert choice.input_value() == "extension"
        choice.select_option("embedded")
        reveal.wait_for()
        assert not reveal.is_checked()
        background = page.get_by_role(
            "checkbox", name="Allow background operation on the visible tab"
        )
        share = page.get_by_role(
            "checkbox", name="Share this chat’s sign-in state with new tabs"
        )

        def toggle(box):
            old = box.is_checked()
            with page.expect_response(
                lambda response: (
                    response.url.endswith("/browser-preferences")
                    and response.request.post_data is not None
                )
            ) as saved:
                box.click()
            assert saved.value.status == 200
            page.wait_for_function(
                "document.querySelector('[data-browser-access] fieldset:not(:disabled)') !== null"
            )
            assert box.is_checked() != old

        assert not background.is_checked() and share.is_checked()
        toggle(background)
        page.get_by_text("With automatic control enabled", exact=False).wait_for()
        toggle(share)
        toggle(reveal)
        page.locator("[data-browser-access]").get_by_role(
            "button", name="Close", exact=True
        ).click()
        assert draft.input_value() == "Ginno local draft"
        print("session browser selection and preferences PASS", flush=True)
        check_new_tab_gap(1)
        button("New tab").click()
        page.wait_for_function(
            "calls.at(-1).tab === 2 && calls.at(-1).action === 'layout' && calls.at(-1).shareLogin === false"
        )
        first, second = button("Local 1"), button("Local 2")
        check_new_tab_gap(2)
        for classes in ("light pixel-desktop", "", "light"):
            page.evaluate(
                """classes => {
              const root=document.documentElement;
              root.classList.toggle('light',classes.includes('light'));
              root.classList.toggle('pixel-desktop',classes.includes('pixel-desktop'));
            }""",
                classes,
            )
            button("New tab").hover()
            idle, active = tab_style(first), tab_style(second)
            assert idle[0] != active[0] and idle[1] != active[1], (
                classes,
                idle,
                active,
            )
            first.hover()
            hover = tab_style(first)
            assert hover[0] not in (idle[0], active[0]), (classes, hover)
            assert tab_style(second) == active
            second.hover()
            assert tab_style(second)[0] != active[0]
            close = button("Close Local 2")
            normal = tab_style(close)
            close.hover()
            assert tab_style(close)[2] != normal[2]
            check_new_tab_gap(2)
            check_strip()
        first.click()
        page.wait_for_function(
            "calls.at(-1).tab === 1 && calls.at(-1).action === 'layout'"
        )
        second.click()
        page.wait_for_function(
            "calls.at(-1).tab === 2 && calls.at(-1).action === 'layout'"
        )
        field = page.get_by_role("textbox", name="Enter an HTTPS address")
        field.fill("example.com/path")
        field.press("Enter")
        page.wait_for_function(
            "calls.some(r=>r.action==='navigate' && r.url==='https://example.com/path' && r.tab===2)"
        )
        check_strip()
        assert page.evaluate("!calls.some(c => c.action === 'give')")
        # The real shell reports ownership on the next layout after a chat grant.
        page.evaluate("window.testOwnership[2] = true")
        button("Take over").wait_for()
        check_strip("take")
        button("Take over").click()
        button("Take over").wait_for(state="detached")
        check_strip()
        assert page.evaluate(
            "calls.filter(c => c.action === 'take' && c.tab === 2).length === 1"
        )
        print("idle toolbar and active takeover PASS", flush=True)
        button("Close Local 2").click()
        page.wait_for_function(
            "calls.some(r=>r.action==='close'&&r.tab===2) && calls.at(-1).tab===1"
        )
        check_new_tab_gap(1)
        button("Maximize details panel").click()
        page.wait_for_function("calls.at(-1)?.rect?.[2] > 600")
        button("Restore details panel size").click()
        page.wait_for_function("calls.at(-1)?.rect?.[2] < 500")
        expect("layout")
        page.get_by_role("tab", name="Artifacts", exact=True).click()
        expect("hide")
        panel = page.locator('aside[data-workspace-pane="details"]')
        if not panel.is_visible():
            button("Toggle details panel").click()
        panel.wait_for()
        tab = page.get_by_role("tab", name="Browser", exact=True)
        if tab.count():
            tab.click()
        else:
            button("More panels").click()
            button("Browser").click()
        expect("layout")
        button("Collapse panel").click()
        expect("hide")
        # A connector request must never take the user to another session.
        request_reveal(other_session)
        page.wait_for_timeout(250)
        assert not panel.is_visible()
        grants_before = page.evaluate("calls.filter(r => r.action==='give').length")
        request_reveal(session)
        expect("layout")
        assert (
            page.evaluate("calls.filter(r => r.action==='give').length")
            == grants_before
        )
        print("session-scoped reveal without control PASS", flush=True)
        page.set_viewport_size({"width": 1000, "height": 700})
        expect("hide")
        button("Toggle details panel").click()
        expect("layout")
        check_strip()
        page.keyboard.press("Escape")
        expect("hide")
        page.set_viewport_size({"width": 1360, "height": 820})
        expect("layout")
        for number in range(3, 7):
            button("New tab").click()
            button(f"Local {number}").wait_for()
            check_new_tab_gap(number)
        check_strip()
        assert button("Local 6").evaluate("""item => {
          const strip = item.parentElement.parentElement;
          return strip.scrollLeft > 0 && strip.scrollWidth > strip.clientWidth;
        }""")
        assert draft.input_value() == "Ginno local draft"
        # All sessions share the native renderer cap. A chat must be able to
        # release its last slot without creating a replacement behind the UI.
        for number in range(7, 14):
            button("New tab").click()
            button(f"Local {number}").wait_for()
        button("New tab").click()
        page.get_by_text("Up to 12 tabs", exact=False).wait_for()
        for number in [*range(13, 2, -1), 1]:
            button(f"Close Local {number}").click()
            button(f"Local {number}").wait_for(state="detached")
        assert not page.locator("[data-cef-lab]").count()
        assert not page.evaluate("calls.some(r => r.tab === 0)")
        button("New tab").click()
        button("Local 14").wait_for()
        expect("layout")
        print("last tab released and reopened PASS", flush=True)
        browser.close()
        print("CEF lab web layout and draft PASS")
