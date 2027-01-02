"""Chromium regression for settings writes, theme changes and section navigation."""

import re
from urllib.parse import urlsplit

import pytest
import test_packaged_ui_tasks_overview as harness

pytestmark = pytest.mark.e2e
_SETTINGS = "/api/settings"
_GENERAL = "/settings/general"


@pytest.fixture
def settings_port(tmp_path, monkeypatch, request):
    harness._require_runtime()
    seed = {
        **harness._settings(),
        "language": request.node.callspec.params.get("lang", "en") if hasattr(request.node, "callspec") else "en",
        "context": {"log_retention_days": 7, "memory_max_chars": 1234},
        "subagent": {"max_concurrent": 5},
        "devswap": {"lastwords": {"mode": "notify"}},
    }
    monkeypatch.setattr(harness, "_settings", lambda: seed)
    port = harness._free_port()
    process, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        yield port
    finally:
        harness._stop(process, log)


@pytest.mark.parametrize("lang,width", [("zh-CN", 390), ("en", 1200)])
def test_subagent_limit_persists_without_clamping(settings_port, lang, width):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, locale=lang)
        page.add_init_script(f"localStorage.setItem('ginno.language', '{lang}')")
        writes = []
        page.on("request", lambda r: writes.append(r.post_data_json)
                if r.method == "PATCH" and urlsplit(r.url).path == _SETTINGS else None)
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}")
        field = page.locator("#subagent-max-concurrent")
        expect(field).to_have_value("5")
        expect(field).to_have_attribute("min", "1")
        expect(field).to_have_attribute("max", "128")
        expect(page.locator("#subagent-max-concurrent-help")).to_contain_text("1–128")
        for value in (16, 17, 128):
            field.fill(str(value))
            with page.expect_response(lambda r: r.request.method == "PATCH" and urlsplit(r.url).path == _SETTINGS) as saved:
                if value == 17:
                    field.blur()
                else:
                    field.press("Enter")
            assert saved.value.ok
            assert harness._api(settings_port, "GET", _SETTINGS)["subagent"]["max_concurrent"] == value
            page.reload()
            expect(field).to_have_value(str(value))
        for bad in ("0", "129", "1.5"):
            field.fill(bad)
            field.press("Enter")
            expect(field).to_have_attribute("aria-invalid", "true")
            expect(page.locator("#subagent-max-concurrent-validation")).to_contain_text("128")
        page.reload()
        expect(field).to_have_value("128")
        assert writes == [{"subagent_max_concurrent": n} for n in (16, 17, 128)]
        browser.close()


@pytest.mark.parametrize("lang,width,label", [
    ("zh-CN", 390, "后台任务并发上限"), ("en", 1200, "Background task concurrency cap"),
])
def test_background_task_limit_below_subagent(settings_port, lang, width, label):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844}, locale=lang)
        page.add_init_script(f"localStorage.setItem('ginno.language', '{lang}')")
        writes = []
        page.on("request", lambda req: writes.append(req.post_data_json)
                if req.method == "PATCH" and urlsplit(req.url).path == _SETTINGS else None)
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}")
        agents = page.locator("#subagent-max-concurrent")
        field = page.get_by_role("spinbutton", name=label, exact=True)
        expect(field).to_have_value("5")
        assert agents.bounding_box()["y"] < field.bounding_box()["y"] < page.locator("#log-retention-days").bounding_box()["y"]
        expect(page.locator("#background-tasks-max-concurrent-help")).to_contain_text("1–128")
        for invalid in ("0", "129", "1.5"):
            field.fill(invalid)
            field.press("Enter")
            expect(field).to_have_attribute("aria-invalid", "true")
        for value in (1, 128):
            field.fill(str(value))
            with page.expect_response(lambda r: r.request.method == "PATCH" and urlsplit(r.url).path == _SETTINGS) as saved:
                field.blur() if value == 1 else field.press("Enter")
            assert saved.value.ok
            page.reload()
            expect(field).to_have_value(str(value))
            expect(agents).to_have_value("5")
            assert field.bounding_box()["x"] + field.bounding_box()["width"] <= width
        assert writes == [{"background_tasks_max_concurrent": n} for n in (1, 128)]
        browser.close()


def test_general_settings_save_only_changes_and_retry_in_place(settings_port):
    from playwright.sync_api import expect, sync_playwright

    writes = []
    held = []
    concurrent = False
    fail_next_recovery = True

    def handle_settings(route):
        nonlocal fail_next_recovery
        if route.request.method == "GET":
            route.continue_()
            return
        data = route.request.post_data_json
        writes.append((route.request.method, data))
        if data == {"restart_recovery": "auto"} and fail_next_recovery:
            fail_next_recovery = False
            route.fulfill(status=500, json={"ok": False, "error": "write_failed"})
        elif concurrent:
            held.append(route)
            if len(held) == 2:
                for pending in held:
                    pending.continue_()
        else:
            route.continue_()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1200, "height": 800}, locale="en-US")
        page.route(f"**{_SETTINGS}", handle_settings)
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}")
        page.get_by_role("link", name="Advanced", exact=True).click()
        logs = page.get_by_role("spinbutton", name="Log retention (days)")
        agents = page.get_by_role("spinbutton", name="Subagent concurrency cap")
        expect(logs).to_have_value("7")
        logs.fill("")
        logs.blur()
        expect(logs).to_have_value("7")
        agents.focus()
        agents.blur()
        assert writes == []

        logs.fill("0")
        logs.press("Enter")
        expect(logs).to_have_attribute("aria-invalid", "true")
        expect(page.locator("#log-retention-days-validation")).to_have_text("Enter an integer from 1 to 90.")
        logs.fill("10")
        logs.press("Enter")
        expect(page.locator("#log-retention-days-status")).to_have_text("Saved")
        logs.focus()
        logs.blur()
        assert writes == [("PATCH", {"log_retention_days": 10})]

        concurrent = True
        agents.fill("8")
        agents.press("Enter")
        logs.fill("14")
        logs.press("Enter")
        expect(page.locator("#subagent-max-concurrent-status")).to_have_text("Saved")
        expect(page.locator("#log-retention-days-status")).to_have_text("Saved")
        concurrent = False
        assert len(held) == 2
        saved = harness._api(settings_port, "GET", _SETTINGS)
        assert saved["context"] == {"log_retention_days": 14, "memory_max_chars": 1234}
        assert saved["subagent"]["max_concurrent"] == 8

        logs.fill("0")
        logs.press("Enter")
        expect(logs).to_have_attribute("aria-invalid", "true")
        cleanup = page.get_by_role("checkbox", name="Clean up runtime logs by age")
        cleanup.uncheck()
        expect(logs).to_be_disabled()
        expect(page.locator("#log-retention-days-status")).to_have_text("Saved")
        assert harness._api(settings_port, "GET", _SETTINGS)["context"]["log_retention_days"] == 0
        cleanup.check()
        expect(page.locator("#log-retention-days-status")).to_have_text("Saved")
        expect(logs).to_have_value("7")
        expect(page.locator("#log-retention-days-validation")).to_be_empty()
        assert harness._api(settings_port, "GET", _SETTINGS)["context"]["log_retention_days"] == 7

        page.get_by_role("button", name="General", exact=True).click()
        recovery = page.get_by_role("combobox", name="Restart recovery")
        expect(recovery).to_be_in_viewport()
        recovery.select_option("auto")
        feedback = page.locator("#restart-recovery-status")
        expect(feedback).to_contain_text("Showing the last confirmed value")
        expect(feedback).to_be_in_viewport()
        expect(recovery).to_have_value("notify")
        assert harness._api(settings_port, "GET", _SETTINGS)["devswap"]["lastwords"]["mode"] == "notify"
        page.get_by_role("button", name="Retry", exact=True).click()
        expect(feedback).to_have_text("Saved")
        expect(recovery).to_have_value("auto")
        assert harness._api(settings_port, "GET", _SETTINGS)["devswap"]["lastwords"]["mode"] == "auto"
        assert sorted(writes[1:3], key=lambda request: sorted(request[1])) == [
            ("PATCH", {"log_retention_days": 14}), ("PATCH", {"subagent_max_concurrent": 8}),
        ]
        assert writes[3:] == [
            ("PATCH", {"log_retention_days": 0}),
            ("PATCH", {"log_retention_days": 7}),
            ("PATCH", {"restart_recovery": "auto"}),
            ("PATCH", {"restart_recovery": "auto"}),
        ]
        page.get_by_role("combobox", name="Language").select_option("zh-CN")
        expect(page.get_by_role("heading", name="通用", exact=True)).to_be_in_viewport()
        expect(page.get_by_role("radio", name="跟随系统")).to_be_checked()
        for label in ("浅色", "深色", "像素桌面"):
            expect(page.get_by_role("radio", name=label, exact=True)).to_have_count(1)
        assert writes[-1] == ("PATCH", {"language": "zh-CN"})
        assert harness._api(settings_port, "GET", _SETTINGS)["language"] == "zh-CN"
        browser.close()


def test_pixel_desktop_theme_persists_and_syncs_workspace(settings_port):
    from playwright.sync_api import expect, sync_playwright

    origin = f"http://127.0.0.1:{settings_port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(color_scheme="dark", locale="en-US")
        settings = context.new_page()
        settings.goto(origin + _GENERAL)
        workspace = context.new_page()
        workspace.goto(origin)
        icon = workspace.locator('[data-workspace-pane="sessions"] .lucide-search').first
        expect(icon).to_be_visible()
        expect(icon).to_have_css("mask-image", "none")

        pixel = settings.get_by_role("radio", name="Pixel desktop", exact=True)
        pixel.press("Space")
        expect(pixel).to_be_checked()
        expect(workspace.locator("html")).to_have_css("color-scheme", "light")
        expect(icon).to_have_css("mask-image", re.compile("data:image/svg"))
        expect(workspace.locator("[data-workspace-brand] img")).to_have_css("content", re.compile("duck.*svg"))
        workspace.get_by_role("button", name="Toggle details panel").click()
        tabs = workspace.locator('[data-workspace-pane="details"] [role="tablist"]')
        last_tab = tabs.get_by_role("tab").last
        expect(last_tab).to_be_in_viewport(ratio=1)
        last_tab.click()
        expect(last_tab).to_have_attribute("aria-selected", "true")
        settings.reload()
        expect(pixel).to_be_checked()
        settings.get_by_role("radio", name="Follow system").press("Space")
        expect(workspace.locator("html")).to_have_css("color-scheme", "dark")
        expect(icon).to_have_css("mask-image", "none")
        expect(workspace.locator("[data-workspace-brand] img")).to_have_css("content", "normal")
        browser.close()


@pytest.mark.parametrize("width,height,monospace", [
    pytest.param(1200, 800, False, id="1200-800"),
    pytest.param(900, 600, False, id="900-600"),
    pytest.param(900, 600, True, id="900-600-monospace"),
])
def test_theme_section_navigation_and_permissions(settings_port, width, height, monospace):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height}, color_scheme="dark", locale="en-US")
        page.add_init_script("""window.__TAURI_INTERNALS__ = {
            invoke: async (command) => command === 'ginno_autostart_is_enabled',
            transformCallback: () => 1,
        };""")
        if monospace:
            page.add_init_script("""localStorage.setItem('ginno-font-prefs', '{"family":"mono","size":"medium"}');""")
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}")
        main_nav = page.get_by_role("button", name="General", exact=True)
        expect(main_nav).to_have_attribute("aria-current", "page")
        expect(page.get_by_role("heading", name="General", exact=True)).to_be_in_viewport()
        language = page.get_by_role("combobox", name="Language")
        recovery = page.get_by_role("combobox", name="Restart recovery")
        expect(language).to_be_in_viewport(ratio=1)
        expect(page.get_by_role("switch", name="Launch at login")).to_be_in_viewport(ratio=1)
        expect(recovery).to_be_in_viewport(ratio=1)
        controls = [language, page.get_by_role("combobox", name="Font", exact=True), recovery]
        columns = [(round(control.bounding_box()["x"]), round(control.bounding_box()["width"])) for control in controls]
        assert len(set(columns)) == 1, columns

        system = page.get_by_role("radio", name="Follow system")
        manual = page.get_by_role("radio", name="Dark", exact=True)
        expect(system).to_be_checked()
        expect(page.get_by_role("radio", name="Light", exact=True)).not_to_be_checked()
        html = page.locator("html")
        page.emulate_media(color_scheme="light")
        expect(html).to_have_class(re.compile(r"\blight\b"))
        assert main_nav.evaluate("""(button) => {
            const rgba = (el, key) => getComputedStyle(el)[key].match(/[\\d.]+/g).map(Number);
            const background = (el) => {
                const [r, g, b, a = 1] = rgba(el, 'backgroundColor');
                if (a === 1) return [r, g, b];
                return background(el.parentElement).map((c, i) => (1 - a) * c + a * [r, g, b][i]);
            };
            const luminance = (rgb) => rgb.map(x => x / 255)
                .map(x => x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4)
                .reduce((sum, x, i) => sum + x * [0.2126, 0.7152, 0.0722][i], 0);
            const a = luminance(rgba(button, 'color'));
            const b = luminance(background(button));
            return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
        }""") >= 4.5
        manual.press("Space")
        expect(manual).to_be_checked()
        expect(html).not_to_have_class(re.compile(r"\blight\b"))
        system.press("Space")
        expect(system).to_be_checked()
        expect(html).to_have_class(re.compile(r"\blight\b"))
        page.emulate_media(color_scheme="dark")
        expect(html).not_to_have_class(re.compile(r"\blight\b"))

        quick_nav = page.get_by_role("navigation", name="Quick navigation")
        sections = [
            ("Appearance & language", "appearance"), ("Launch & recovery", "startup"),
            ("Chat & layout", "conversation"), ("Notifications", "notifications"),
            ("Floating window", "floating"), ("Scenes", "scenes"), ("Advanced", "advanced"),
        ]
        assert [link.casefold() for link in quick_nav.get_by_role("link").all_text_contents()] == [
            name.casefold() for name, _ in sections
        ]
        advanced = page.locator("#advanced")
        expect(advanced.locator("#experimental")).to_have_count(0)
        expect(advanced.locator("#shell-handoff")).to_have_count(1)
        expect(advanced.locator("#tool-labels")).to_have_count(1)
        fixed_top = quick_nav.bounding_box()["y"]
        for name, anchor in sections[1:]:
            link = quick_nav.get_by_role("link", name=name, exact=True)
            link.press("Enter")
            assert urlsplit(page.url).fragment == anchor
            heading = page.locator(f"#{anchor}").get_by_role("heading").first
            expect(heading).to_be_in_viewport(ratio=1)
            expect(link).to_have_attribute("aria-current", "location")
            nav_box = quick_nav.bounding_box()
            assert abs(nav_box["y"] - fixed_top) < 1
            assert heading.bounding_box()["y"] >= nav_box["y"] + nav_box["height"]
            if anchor == "scenes":
                page.route("**/api/scenes/gallery*", lambda route: route.fulfill(json={"items": []}))
                page.get_by_role("button", name="Browse the gallery").click()
                gallery = page.get_by_test_id("scene-gallery")
                expect(gallery).to_be_in_viewport(ratio=1)
                gallery.get_by_role("button", name="Close scene gallery").click(timeout=3000)
                expect(gallery).to_have_count(0)
        main_nav.click()
        assert urlsplit(page.url).fragment == ""
        assert page.get_by_role("heading", name="General", exact=True).evaluate(
            "el => el.closest('.overflow-y-auto').scrollTop"
        ) == 0
        expect(quick_nav.get_by_role("link", name="Appearance & language")).to_have_attribute("aria-current", "location")

        customize = page.get_by_text("Customize right panel", exact=True)
        reset = page.get_by_role("button", name="Restore default layout")
        expect(reset).to_be_hidden()
        customize.click()
        expect(reset).to_be_visible()
        expect(page.get_by_role("link", name="Manage working directories")).to_have_attribute(
            "href", re.compile(r"/settings/knowledge/folders/?$")
        )
        expect(page.get_by_role("checkbox", name=re.compile("Privileged mode", re.IGNORECASE))).to_have_count(0)
        page.get_by_role("button", name="Permissions & Hooks").click()
        privileged = page.get_by_role("checkbox", name=re.compile("Privileged mode", re.IGNORECASE))
        expect(privileged).to_be_in_viewport()
        expect(privileged).to_be_checked()
        privileged.uncheck()
        expect(page.locator("#privileged-mode-status")).to_have_text("Saved")
        assert harness._api(settings_port, "GET", _SETTINGS)["bypass_permissions"] is False
        browser.close()


@pytest.mark.parametrize("path,anchor", [
    ("/settings/notifications", "notifications"),
    ("/settings/floating", "floating"),
    ("/settings/tool-labels", "tool-labels"),
    ("/settings/general#experimental", "advanced"),
])
def test_settings_bookmark_stays_aligned_after_preferences_load(settings_port, path, anchor):
    from playwright.sync_api import expect, sync_playwright

    held = []
    delay_settings = True

    def hold_settings(route):
        if delay_settings and route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        # This case intentionally blocks the language request as well as the
        # preferences. Give the initial navigation the same locale as the fixture.
        page = browser.new_page(viewport={"width": 1200, "height": 800}, locale="en-US")
        page.add_init_script("localStorage.setItem('ginno.language', 'en')")
        page.route(f"**{_SETTINGS}", hold_settings)
        page.goto(f"http://127.0.0.1:{settings_port}{path}")
        page.wait_for_url(f"**{_GENERAL}#{anchor}")
        nav = page.get_by_role("navigation", name="Quick navigation")
        nav.wait_for()
        page.wait_for_function("""() => {
            const panel = document.getElementById('floating').closest('.overflow-y-auto');
            return !!panel.style.scrollPaddingBlockStart;
        }""")
        assert held
        delay_settings = False
        for route in held:
            route.continue_()
        expect(page.get_by_role("combobox", name="Restart recovery")).to_have_value("notify")
        expect(page.locator("#pin-default-mode")).to_have_value("quick")
        title = page.locator(f"#{anchor}-title")
        expect(title).to_be_in_viewport(ratio=1)
        assert title.bounding_box()["y"] >= nav.bounding_box()["y"] + nav.bounding_box()["height"]
        section = "advanced" if anchor == "tool-labels" else anchor
        expect(nav.locator(f'a[href="#{section}"]')).to_have_attribute("aria-current", "location")
        browser.close()


def test_tool_labels_discover_new_tools_and_save_only_overrides(settings_port):
    from playwright.sync_api import expect, sync_playwright

    discovered = ["mcp_fixture_check", "future_tool"]
    harness._api(settings_port, "PATCH", _SETTINGS, {"tool_labels": {"read_file": "My file label"}})

    def catalog(route):
        upstream = route.fetch()
        assert upstream.ok
        route.fulfill(json={"names": sorted(set(upstream.json()["names"] + discovered))})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(locale="en-US")
        page.route(f"**{_SETTINGS}/tool-labels", catalog)
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}#tool-labels")
        panel = page.locator("#tool-labels")
        search = panel.get_by_role("searchbox")
        search.fill("future_tool")
        field = panel.get_by_role("textbox", name="future_tool", exact=True)
        expect(field).to_have_value("future_tool")
        field.fill("My future label|Another label")
        field.press("Enter")
        expect(panel.get_by_role("status")).to_have_text("Saved")
        assert harness._api(settings_port, "GET", _SETTINGS)["tool_labels"] == {
            "read_file": "My file label", "future_tool": "My future label|Another label",
        }

        discovered.append("future_second_tool")
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        search.fill("future_second_tool")
        expect(panel.get_by_role("textbox", name="future_second_tool", exact=True)).to_have_value("future_second_tool")
        search.fill("future_tool")
        panel.get_by_role("button", name="Reset to default").click()
        expect(field).to_have_value("future_tool")
        assert harness._api(settings_port, "GET", _SETTINGS)["tool_labels"] == {"read_file": "My file label"}

        search.fill("mcp_fixture_check")
        expect(panel.get_by_role("textbox", name="mcp_fixture_check", exact=True)).to_have_value("Calling MCP: fixture")
        page.get_by_role("combobox", name="Language").select_option("zh-CN")
        search = panel.get_by_role("searchbox", name="搜索工具名或标签")
        search.fill("repl")
        expect(panel.get_by_role("textbox", name="repl", exact=True)).to_have_value("Code Mode")
        search.fill("web_search")
        expect(panel.get_by_role("textbox", name="web_search", exact=True)).to_have_value("联网搜索中")
        search.fill("read_file")
        expect(panel.get_by_role("textbox", name="read_file", exact=True)).to_have_value("My file label")
        search.fill("manual_only_tool")
        panel.get_by_role("textbox", name="工具名", exact=True).fill("manual_only_tool")
        panel.get_by_role("textbox", name="显示名称（多个用 | 分隔，随机）").fill("Manual label")
        panel.get_by_role("button", name="添加", exact=True).click()
        manual = panel.get_by_role("textbox", name="manual_only_tool", exact=True)
        expect(manual).to_have_value("Manual label")
        panel.get_by_role("button", name="删除", exact=True).click()
        expect(manual).to_have_count(0)
        assert harness._api(settings_port, "GET", _SETTINGS)["tool_labels"] == {"read_file": "My file label"}
        browser.close()


def test_shell_handoff_commands_are_registered_from_settings(settings_port, tmp_path):
    """登记即授权：增→改→删都落到 settings.json；不支持的命令被拒且不写盘。"""
    import json
    from playwright.sync_api import expect, sync_playwright

    repo = tmp_path / "repo"
    repo.mkdir()
    cwd = str(repo.resolve())
    saved = lambda: json.loads((tmp_path / "settings.json").read_text())  # noqa: E731

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1200, "height": 800}, locale="en-US")
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}#shell-handoff")
        panel = page.locator("#shell-handoff")
        expect(panel.get_by_text("No commands registered", exact=False)).to_be_visible()

        def add(directory, command):
            panel.get_by_role("textbox", name="Working directory", exact=True).fill(directory)
            panel.get_by_role("textbox", name="Command to register", exact=True).fill(command)
            panel.get_by_role("button", name="Add", exact=True).click()

        def save(expected_status):
            with page.expect_response(lambda response: (
                urlsplit(response.url).path == "/api/settings/background-tasks/shell-handoff-commands"
                and response.request.method == "PUT"
            )) as response:
                panel.get_by_role("button", name="Save", exact=True).click()
            assert response.value.status == expected_status

        add(cwd, "make test")
        save(200)
        expect(panel.get_by_role("status")).to_have_text("Saved")
        assert saved()["background_tasks"]["shell_handoff_commands"] == {cwd: ["make test"]}

        row = panel.get_by_role("textbox", name="Registered command", exact=True)
        row.fill("cargo test")
        save(200)
        expect(panel.get_by_role("status")).to_have_text("Saved")
        assert saved()["background_tasks"]["shell_handoff_commands"] == {cwd: ["cargo test"]}

        row.fill("make deploy")
        save(422)
        expect(panel.get_by_role("alert").filter(has_text="make deploy")).to_be_visible()
        assert saved()["background_tasks"]["shell_handoff_commands"] == {cwd: ["cargo test"]}

        add("/does/not/exist", "make test")
        save(422)
        expect(panel.get_by_role("alert").filter(has_text="absolute path")).to_be_visible()

        for _ in range(2):
            panel.get_by_role("button", name="Remove", exact=True).first.click()
        save(200)
        expect(panel.get_by_role("status")).to_have_text("Saved")
        expect(panel.get_by_text("No commands registered", exact=False)).to_be_visible()
        assert saved()["background_tasks"]["shell_handoff_commands"] == {}


def test_oversized_tool_output_switch_is_off_by_default_and_persists(settings_port):
    harness._require_runtime()
    from playwright.sync_api import expect, sync_playwright

    name = "Save oversized tool output to disk (experimental)"
    with sync_playwright() as pw:
        page = pw.chromium.launch().new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"http://127.0.0.1:{settings_port}{_GENERAL}#advanced")
        switch = page.get_by_role("switch", name=name)
        expect(switch).not_to_be_checked()
        switch.check()
        expect(page.locator("#general-tool-output-offload-status")).to_have_text("Saved")
        assert harness._api(settings_port, "GET", _SETTINGS)["context"]["tool_output_offload"] == "spill"
        page.reload()
        expect(page.get_by_role("switch", name=name)).to_be_checked()
        page.get_by_role("switch", name=name).uncheck()
        expect(page.locator("#general-tool-output-offload-status")).to_have_text("Saved")
        assert harness._api(settings_port, "GET", _SETTINGS)["context"]["tool_output_offload"] == "off"


def test_language_syncs_open_chat_without_refreshing_access(settings_port, tmp_path):
    from playwright.sync_api import expect, sync_playwright
    from test_packaged_ui_transcript_event_rows import capture_socket, open_session, wait_for_session_socket

    sid = harness._api(settings_port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": "Language test",
    })["id"]
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(locale="en-US")
        settings = context.new_page()
        settings.goto(f"http://127.0.0.1:{settings_port}" + _GENERAL)
        chat = context.new_page()
        writes = []
        access = []

        def record(request):
            if request.method == "PATCH" and urlsplit(request.url).path == _SETTINGS:
                writes.append(request.post_data_json)
            if "/cua-access/" in request.url:
                access.append(request.url)

        context.on("request", record)
        marks = []
        capture_socket(chat)
        open_session(chat, settings_port, sid)
        wait_for_session_socket(chat, sid, require_turn_state=True)
        chat.wait_for_load_state("networkidle")
        chat.get_by_role("button", name="Session actions", exact=True).press("Enter")
        chat.get_by_role("button", name="Browser access", exact=True).click()
        expect(chat.get_by_text("No pending requests.", exact=True)).to_be_visible()
        chat.wait_for_load_state("networkidle")
        # Baseline after the socket, turn state and the first list have all settled.
        before = len(access)
        assert before
        for value, locale, title, notice in [
            ("zh-CN", "zh-CN", "浏览器授权", "当前没有待授权请求。"),
            ("auto", "en", "Browser access", "No pending requests."),
            ("en", "en", "Browser access", "No pending requests."),
        ]:
            settings.locator("#general-language").select_option(value)
            settings.wait_for_function("value => localStorage.getItem('ginno.language') === value", arg=value)
            expect(chat.locator("html")).to_have_attribute("lang", locale)
            expect(chat.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(chat.get_by_text(notice, exact=True)).to_be_visible()
            chat.wait_for_load_state("networkidle")
            marks.append((value, len(access)))
        assert writes == [{"language": v} for v in ("zh-CN", "auto", "en")]
        # Language changes must not turn into extra access requests.
        assert len(access) == before, marks
        browser.close()
