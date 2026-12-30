"""Regression coverage for workspace sizing, pane controls and narrow settings."""

import json
from urllib.parse import urlsplit

import pytest
import test_packaged_ui_tasks_overview as harness
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import (
    app as app,
    capture_socket,
    open_session,
    send_frame,
    wait_for_session_socket,
)

pytestmark = pytest.mark.e2e
_SESSIONS = '[data-workspace-pane="sessions"]'
_CHAT = '[data-workspace-pane="chat"]'
_DETAILS = '[data-workspace-pane="details"]'


def _set_width(page, width, height=800):
    page.set_viewport_size({"width": width, "height": height})


def _skin(page, theme="pixel-desktop", **widths):
    prefs = json.dumps({"open": True, "widths": widths})
    page.add_init_script(f"""
        localStorage.setItem('ginno-theme', {json.dumps(theme)});
        if (!localStorage.getItem('ginno-right-panel')) {{
            localStorage.setItem('ginno-right-panel', {json.dumps(prefs)});
        }}
    """)


@pytest.mark.parametrize("theme", ["pixel-desktop", "light"])
def test_saved_code_width_never_covers_chat_controls(app, theme):
    page, port, sid = app
    _set_width(page, 1600)
    _skin(page, theme, artifacts=560, code=720)
    capture_socket(page)
    with page.expect_websocket(lambda socket: urlsplit(socket.url).path.endswith(f"/api/ws/sessions/{sid}")) as opened:
        open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)

    details = page.locator(_DETAILS)
    page.get_by_role("tab", name="Code", exact=True).click()
    expect(details).to_have_css("width", "720px")
    draft = page.locator("[data-chat-composer] textarea")
    draft.fill("Keep this draft when resizing")

    _set_width(page, 1120)
    expect(details).to_have_css("width", "368px")
    assert page.locator(_CHAT).bounding_box()["width"] >= 400
    _set_width(page, 900, 600)
    expect(details).to_be_hidden()
    expect(draft).to_have_value("Keep this draft when resizing")
    page.get_by_role("button", name="Send", exact=True).click(trial=True)

    send_frame(page, sid, "turn.start", turn_id="layout-turn", agent_id="dev")
    with opened.value.expect_event("framesent", lambda raw: json.loads(raw).get("type") == "stop") as sent:
        page.get_by_role("button", name="Stop", exact=True).click()
    assert json.loads(sent.value) == {"type": "stop"}

    _set_width(page, 1600)
    expect(details).to_have_css("width", "720px")
    expect(page.get_by_role("tab", name="Code", exact=True)).to_have_attribute("aria-selected", "true")
    assert page.evaluate("JSON.parse(localStorage.getItem('ginno-right-panel')).widths.code") == 720

    # Hydration in a narrow window must keep the preference as well.
    _set_width(page, 900, 600)
    page.reload()
    expect(page.get_by_role("heading", name="Transcript event rows")).to_be_visible()
    expect(details).to_be_hidden()
    _set_width(page, 1600)
    page.get_by_role("tab", name="Code", exact=True).click()
    expect(details).to_have_css("width", "720px")


def test_long_session_title_and_touch_targets(app, tmp_path):
    page, port, _ = app
    title = "业务数据核对与异常处理 · Invoice import reconciliation and exception report 2026-Q4"
    sid = harness._api(port, "POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(tmp_path), "title": title,
    })["id"]
    _set_width(page, 1280, 820)
    open_session(page, port, sid)
    header = page.locator("[data-session-topbar]")
    expect(header.locator("h1")).to_have_text(title)
    trace = header.get_by_role("button", name=f"Copy session ID #{sid[:8]}", exact=True)
    actions = header.get_by_role("button", name="Session actions")
    expect(trace).to_have_count(0)
    actions.press("Enter")
    expect(trace).to_be_visible()
    assert sid in trace.get_attribute("title")
    trace.press("Escape")
    expect(actions).to_be_focused()
    expect(trace).to_have_count(0)
    expect(header.get_by_test_id("context-activity-button")).to_be_visible()
    box = header.bounding_box()
    assert box and box["width"] >= 560 and box["height"] <= 50, box
    group = page.get_by_role("group", name="Group sessions by")
    project = group.get_by_role("button", name="Projects", exact=True)
    project.focus()
    page.keyboard.press("Space")
    expect(project).to_have_attribute("aria-pressed", "true")
    expect(group.locator('[aria-pressed="true"]')).to_have_count(1)
    assert group.evaluate("el => [...el.querySelectorAll('button')].every(b => b.getBoundingClientRect().height >= 28)")

    touch = page.context.browser.new_page(has_touch=True, viewport={"width": 390, "height": 844})
    try:
        open_session(touch, port, sid)
        bar = touch.locator("[data-session-topbar]")
        expect(bar.locator("h1")).to_have_text(title)
        expect(bar.get_by_test_id("context-activity-button")).to_be_visible()
        buttons = bar.locator("button:visible")
        sizes = buttons.evaluate_all("buttons => buttons.map(el => {const r=el.getBoundingClientRect(); return [r.width,r.height]})")
        assert sizes and all(min(size) >= 44 for size in sizes), sizes
        assert bar.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        launcher = bar.get_by_role("button", name="Open app", exact=True)
        launcher.tap()
        picker = touch.get_by_role("dialog", name="Open app")
        expect(picker.get_by_role("heading", name="Open app")).to_be_focused()
        close = picker.get_by_role("button", name="Close app picker")
        assert min(close.bounding_box()[axis] for axis in ("width", "height")) >= 44
        close.tap()
        expect(picker).to_have_count(0)
        bar.get_by_role("button", name="Session actions", exact=True).tap()
        for label in ("Computer use (experimental)", "Browser access", "Distill to…"):
            action = bar.get_by_role("button", name=label, exact=True)
            action.tap(trial=True)
            assert min(action.bounding_box()[axis] for axis in ("width", "height")) >= 44
    finally:
        touch.close()


def test_chat_width_tracks_the_pane_and_preserves_draft(app):
    from langchain_core.messages import AIMessage, HumanMessage
    from test_packaged_ui_transcript_event_rows import save_messages

    page, port, sid = app
    save_messages(sid, [
        HumanMessage(id="q", content="Show counts"),
        AIMessage(id="a", content="```bash\nmake loc " + "x" * 240 + "\n```\n\n| Files | Lines |\n|---|---|\n| 30 | 120 |"),
    ])
    _set_width(page, 1440)
    _skin(page, "light", artifacts=380)
    open_session(page, port, sid)
    area = page.locator(f'[data-chat-session="{sid}"]')
    col = area.locator('[data-chat-scroll] > div').first
    composer = area.locator('[data-chat-composer]')
    expect(col.locator('pre').first).to_be_visible()
    expect(col.locator('table')).to_be_visible()
    draft = composer.locator('textarea')
    draft.fill('Keep this draft')

    def check_alignment():
        page.wait_for_function("""sid => {
            const pane = document.querySelector(`[data-chat-session="${sid}"]`);
            const column = pane.querySelector('[data-chat-scroll] > div').getBoundingClientRect();
            const input = pane.querySelector('[data-chat-composer]').getBoundingClientRect();
            const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
            const width = Math.min(80 * rem, pane.clientWidth - 3 * rem);
            return Math.abs(column.width - width) < 1 && Math.abs(column.left - input.left) < 1 &&
                Math.abs(column.right - input.right) < 1;
        }""", arg=sid, timeout=5000)
        assert area.evaluate("node => node.scrollWidth <= node.clientWidth")
        expect(draft).to_have_value('Keep this draft')

    focus = page.get_by_role('button', name='Focus on chat')
    focus.click()
    expect(page.locator(_SESSIONS)).to_be_hidden()
    expect(page.locator(_DETAILS)).to_be_hidden()
    for width in (1237, 1440, 1920, 390, 1440):
        _set_width(page, width)
        check_alignment()
    focus.click()
    expect(page.locator(_SESSIONS)).to_be_visible()
    expect(page.locator(_DETAILS)).to_be_visible()
    check_alignment()


def test_app_picker_and_session_actions_share_accessible_controls(app):
    page, port, sid = app
    _set_width(page, 390, 844)
    tool = "mcp_diagrams_show_chart"
    page.route("**/api/mcp/tools-with-ui", lambda route: route.fulfill(json={"tools": {tool: {
        "tool": tool, "server": "diagrams", "resourceUri": "ui://diagram/entry.html",
        "entry": {"title": "Diagram Studio", "name": "show_chart"},
    }}}))
    page.route(f"**/api/sessions/{sid}/usage", lambda route: route.fulfill(json={"ok": True, "usage": {
        "input_tokens": 1000000, "output_tokens": 4801, "cache_read_tokens": 850000, "calls": 431,
    }}))
    page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value: {
        writeText: async value => {if (window.noCopy) throw Error('blocked'); window.lastCopy = value;}
    }})""")
    open_session(page, port, sid)
    launcher = page.get_by_role("button", name="Open app", exact=True)
    launcher.press("Enter")
    dialog = page.get_by_role("dialog", name="Open app")
    search = dialog.get_by_role("searchbox")
    expect(search).to_be_focused()
    expect(dialog.get_by_text("Diagram Studio")).to_be_visible()
    expect(dialog).not_to_contain_text("show_chart()")
    search.fill("show_chart")
    expect(dialog.get_by_text("Diagram Studio")).to_be_visible()
    search.fill("not-found")
    dialog.get_by_role("button", name="Clear filters").click()
    expect(search).to_be_focused()
    page.keyboard.press("Shift+Tab")
    close = dialog.get_by_role("button", name="Close app picker")
    expect(close).to_be_focused()
    box = close.bounding_box()
    assert box["width"] == box["height"] >= 28
    close.press("Enter")
    expect(launcher).to_be_focused()
    more = page.get_by_role("button", name="Session actions", exact=True)
    more.click()
    menu = page.get_by_role("group", name="Session actions", exact=True)
    expect(menu.get_by_text("85%", exact=True)).to_be_visible()
    expect(menu).to_contain_text("850,000")
    assert menu.evaluate("e => e.scrollWidth <= e.clientWidth && e.getBoundingClientRect().left >= 0")
    copy = menu.get_by_role("button", name=f"Copy session ID #{sid[:8]}", exact=True)
    copy.click()
    expect(copy).to_contain_text("copied")
    assert page.evaluate("window.lastCopy") == sid
    page.evaluate("window.noCopy = true")
    copy.click()
    expect(menu.get_by_role("alert")).to_contain_text(sid)
    copy.press("Escape")
    expect(more).to_be_focused()


def test_resize_collapse_focus_and_expand_workspace(app):
    page, port, sid = app
    _set_width(page, 1440)
    _skin(page, artifacts=280, code=720)
    open_session(page, port, sid)
    chat = page.locator(_CHAT)
    sessions = page.locator(_SESSIONS)
    details = page.locator(_DETAILS)
    expect(sessions).to_have_css("width", "288px")
    separator = page.get_by_role("separator", name="Resize session sidebar", exact=False)
    handle = separator.bounding_box()
    x = handle["x"] + handle["width"] / 2
    y = handle["y"] + handle["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 48, y, steps=4)
    page.mouse.up()
    expect(sessions).to_have_css("width", "336px")
    separator.press("ArrowRight")
    expect(sessions).to_have_css("width", "352px")
    page.reload()
    expect(sessions).to_have_css("width", "352px")

    focus = page.get_by_role("button", name="Focus on chat")
    focus.click()
    expect(sessions).to_be_hidden()
    expect(details).to_be_hidden()
    expect(chat).to_be_visible()
    focus.click()
    expect(sessions).to_have_css("width", "352px")
    expect(details).to_have_css("width", "280px")

    sidebar = page.get_by_role("button", name="Toggle session sidebar")
    sidebar.click()
    expect(sessions).to_be_hidden()
    sidebar.click()
    expect(sessions).to_have_css("width", "352px")

    more = details.get_by_role("button", name="More panels")
    more.press("Enter")
    details.get_by_role("button", name="Code", exact=True).click()
    code_tab = details.get_by_role("tab", name="Code", exact=True)
    expect(code_tab).to_have_attribute("aria-selected", "true")
    expect(code_tab).to_be_focused()
    expect(details.get_by_role("button", name="More panels")).to_have_count(0)
    maximize = details.get_by_role("button", name="Maximize details panel")
    maximize.click()
    expect(sessions).to_be_hidden()
    expect(chat).to_be_hidden()
    assert details.bounding_box()["width"] > 1300
    details.get_by_role("button", name="Restore details panel size").click()
    expect(chat).to_be_visible()
    expect(sessions).to_have_css("width", "352px")
    assert details.bounding_box()["width"] < 720  # The wider left preference leaves less space.

    _set_width(page, 900, 600)
    toggle = page.get_by_role("button", name="Toggle details panel")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(details).to_be_visible()
    expect(details.get_by_role("button", name="Collapse panel")).to_be_focused()
    page.keyboard.press("Escape")
    expect(details).to_be_hidden()
    expect(toggle).to_be_focused()


def test_keyboard_leaving_details_drawer_reveals_chat_target(app):
    page, port, sid = app
    _set_width(page, 900, 600)
    open_session(page, port, sid)
    draft = page.locator(f'[data-chat-session="{sid}"] [data-chat-composer] textarea')
    draft.fill("Do not send this draft")
    details = page.locator(_DETAILS)
    page.get_by_role("button", name="Toggle details panel").click()
    expect(details.get_by_role("button", name="Collapse panel")).to_be_focused()
    for _ in range(18):
        page.keyboard.press("Shift+Tab")
        if page.locator(f"{_CHAT} :focus").count():
            break
    active = page.locator(f"{_CHAT} :focus")
    expect(active).to_have_count(1)
    expect(details).to_be_hidden(timeout=1500)
    assert active.evaluate("""node => {
      const r = node.getBoundingClientRect();
      return node.contains(document.elementFromPoint(r.x + r.width/2, r.y + r.height/2));
    }""")
    expect(draft).to_have_value("Do not send this draft")


def test_narrow_details_and_settings_use_the_full_content_width(app):
    page, port, sid = app
    _set_width(page, 390, 720)
    _skin(page, artifacts=560)
    open_session(page, port, sid)
    pane_switcher = page.get_by_role("navigation", name="Workspace panels")
    pane_switcher.get_by_role("button", name="Details").click()
    details = page.locator(_DETAILS)
    expect(details).to_have_css("width", "390px")
    assert details.evaluate("el => el.scrollWidth === el.clientWidth")
    expect(page.get_by_role("separator")).to_have_count(0)
    pane_switcher.get_by_role("button", name="Chat").click()
    expect(page.locator(_CHAT)).to_have_css("width", "390px")

    page.goto(f"http://127.0.0.1:{port}/settings/general")
    expect(page.get_by_role("heading", name="General", exact=True)).to_be_in_viewport()
    page.get_by_text("Light", exact=True).click()
    expect(page.get_by_role("radio", name="Light", exact=True)).to_be_checked()
    page.get_by_text("Pixel desktop", exact=True).click()
    expect(page.get_by_role("radio", name="Pixel desktop", exact=True)).to_be_checked()
    expect(page.get_by_role("link", name="Back to workspace")).to_be_visible()
    groups = page.get_by_role("combobox", name="Settings", exact=True)
    groups.select_option("diagnostics")
    expect(page).to_have_url(f"http://127.0.0.1:{port}/settings/diagnostics")
    expect(groups).to_have_value("diagnostics")
    assert page.locator("main").evaluate("el => el.scrollWidth === el.clientWidth")


def test_activity_counts_fit_in_the_compact_tab_strip(app):
    page, port, sid = app
    _set_width(page, 1440)
    _skin(page, running=280)
    harness._api(port, "POST", "/api/schedule/tasks", {
        "name": "Compact activity badge fixture",
        "target": {"type": "prompt", "prompt": "hi"},
        "schedule": {"kind": "interval", "minutes": 60},
    })
    open_session(page, port, sid)
    details = page.locator(_DETAILS)
    running = details.get_by_role("tab", name="Running", exact=False)
    running.click()
    expect(details).to_have_css("width", "280px")
    badge = running.get_by_text("Scheduled 1", exact=True)
    expect(badge).to_be_visible()
    assert badge.evaluate("el => el.scrollWidth === el.clientWidth")
    expect(details.get_by_role("button", name="More panels")).to_be_visible()
    assert details.locator(":scope > div").first.evaluate("el => el.scrollWidth === el.clientWidth")


def test_empty_chat_restores_tools_and_details_without_losing_draft(app):
    page, port, sid = app
    _set_width(page, 1280, 820)
    open_session(page, port, sid)
    header = page.locator("[data-session-topbar]")
    # The home composer is also present during the route transition.
    draft = page.locator(f'[data-chat-session="{sid}"] [data-chat-composer] textarea')
    draft.fill("Keep this while opening tools")
    expect(draft).to_have_value("Keep this while opening tools")
    details = page.locator(_DETAILS)
    expect(details).to_be_hidden()
    assert page.evaluate("localStorage.getItem('ginno-right-panel')") is None
    expect(page.get_by_role("navigation", name="Session tabs")).to_have_count(0)
    header.get_by_role("button", name="Open app").press("Enter")
    dialog = page.get_by_role("dialog", name="Open app")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    actions = header.get_by_role("button", name="Session actions")
    access = page.get_by_role("button", name="Browser access", exact=True)
    expect(access).to_have_count(0)
    actions.press("Enter")
    expect(header.get_by_role("button", name="Computer use (experimental)")).to_be_visible()
    expect(header.get_by_role("button", name="Distill to…")).to_be_visible()
    access.press("Enter")
    expect(actions).to_have_attribute("aria-expanded", "false")
    heading = page.get_by_role("heading", name="Browser access", exact=True)
    expect(heading).to_be_focused()
    heading.press("Escape")
    expect(actions).to_be_focused()
    expect(draft).to_have_value("Keep this while opening tools")
    toggle = page.get_by_role("button", name="Toggle details panel")
    toggle.press("Enter")
    expect(details).to_have_css("width", "380px")
    for width in (1031, 1032, 1179):
        _set_width(page, width)
        expect(details).to_be_hidden()
        assert page.locator(_CHAT).bounding_box()["width"] >= 560
    toggle.press("Enter")
    expect(details).to_be_visible()
    details.get_by_role("button", name="Collapse panel").press("Escape")
    expect(details).to_be_hidden()
    for width in (1180, 1280):
        _set_width(page, width)
        expect(details).to_be_visible()
        assert page.locator(_CHAT).bounding_box()["width"] >= 560
    expect(draft).to_have_value("Keep this while opening tools")
    page.reload()
    expect(details).to_have_css("width", "380px")
    toggle.click()
    expect(details).to_be_hidden()
    assert page.evaluate("JSON.parse(localStorage.getItem('ginno-right-panel')).open") is False


def test_pending_permission_keeps_computer_stop_visible(app):
    page, port, sid = app
    commands = []

    def computer(route):
        command = route.request.post_data_json["command"]
        commands.append(command)
        if command == "status":
            route.fulfill(json={"stage": "executing", "generation": "fake", "backend": "native"})
        else:
            route.fulfill(json={"stage": "off"})

    page.route("**/api/sessions/*/computer-use", computer)
    _set_width(page, 390, 844)
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    actions = page.get_by_role("button", name="Session actions", exact=True)
    actions.click()
    assert commands == []
    page.get_by_role("button", name="Computer use (experimental)", exact=True).click()
    stop = page.get_by_role("button", name="Stop and revoke", exact=True)
    expect(stop).to_be_visible()
    send_frame(page, sid, "turn.start", turn_id="permission-test", agent_id="dev")
    send_frame(page, sid, "permission.request", tool="layout-permission", args={})
    expect(page.get_by_text("layout-permission", exact=True)).to_be_visible()
    expect(actions).to_have_attribute("aria-expanded", "false")
    expect(stop).to_be_in_viewport()
    stop.click()
    expect(stop).to_have_count(0)
    assert [command for command in commands if command != "status"] == ["stop"]
    expect(page.get_by_text("layout-permission", exact=True)).to_be_visible()


def test_artifacts_follow_content_until_explicit_collapse(app, tmp_path):
    from ginno_runtime import artifacts

    page, port, sid = app
    _set_width(page, 1280, 820)
    source = tmp_path / "layout.md"
    source.write_text("# Layout fixture")
    artifacts.add_artifact("default", "file", source.name, str(source), sid)
    open_session(page, port, sid)
    row = page.locator("[data-artifact-row]").filter(has_text=source.name)
    expect(row).to_be_visible()
    assert page.evaluate("localStorage.getItem('ginno-right-panel')") is None
    page.get_by_role("button", name="Collapse panel", exact=True).click()
    expect(row).to_be_hidden()
    with page.expect_response(lambda response: f"/artifacts?project_slug=default&session_id={sid}" in response.url):
        open_session(page, port, sid)
    expect(page.get_by_role("button", name="Toggle details panel")).to_have_attribute("aria-expanded", "false")
    page.get_by_role("button", name="Expand right panel", exact=True).press("Enter")
    expect(row).to_be_visible()
