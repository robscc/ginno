"""Packaged UI with real local status, host rejection and synthetic desktop commands. No real target."""
import platform
import sys

import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app, open_session  # noqa: F401

pytestmark = pytest.mark.e2e


def button(panel, name):
    return panel.get_by_role("button", name=name, exact=True)


def test_connector_real_status(app):  # noqa: F811
    page, port, sid = app
    open_session(page, port, sid)
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    expect(button(page, "Computer use (experimental)")).to_be_visible()
    page.goto(f"http://127.0.0.1:{port}/connectors")
    opener = button(page, "Computer use (experimental) · Current chat")
    expect(opener).to_be_enabled()
    calls = []
    page.on("request", lambda req: calls.append(req.post_data_json)
            if req.url.endswith("/computer-use") else None)
    with page.expect_response(f"**/api/sessions/{sid}/computer-use") as info:
        opener.press("Enter")
    assert info.value.request.post_data_json == {"command": "status"}
    assert info.value.json() == {"stage": "off"}
    panel = page.locator(f'[data-computer-access="{sid}"]')
    expect(panel).to_contain_text("Experiment disabled")
    assert calls == [{"command": "status"}]
    # This standalone test runtime cannot pass the .app path check. No helper or TCC.
    with page.expect_response(f"**/api/sessions/{sid}/computer-use") as check:
        button(panel, "Enable experiment and check availability").press("Enter")
    supported = sys.platform == "darwin" and tuple(map(int, platform.mac_ver()[0].split(".")[:2])) >= (14, 2)
    reason = "UNTRUSTED_PATH" if supported else "UNSUPPORTED"
    assert check.value.json()["code"] == reason
    expect(panel.get_by_role("alert")).to_contain_text(reason)
    expect(panel).not_to_contain_text("System Settings")
    expect(panel).to_contain_text("Experiment disabled")
    panel.locator("h3").press("Escape")
    expect(panel).to_have_count(0)
    assert calls == [{"command": "status"}, {"command": "enable", "backend": "native"}]


@pytest.mark.parametrize("backend", ["native", "dsh"])
def test_explicit_window_scope_once(app, backend):  # noqa: F811
    page, port, sid = app
    calls = []
    replies = []
    state = {"stage": "off"}
    held = []

    def respond(route):
        nonlocal state
        assert route.request.headers["x-cua-session"] == sid
        body = route.request.post_data_json
        if body["command"] == "status":
            return route.fulfill(json=state)
        calls.append(body)
        reply = replies.pop(0)
        if reply is None:
            held.append(route)
            return
        state = reply
        route.fulfill(json=reply)

    page.route("**/api/sessions/*/computer-use", respond)
    open_session(page, port, sid)
    page.get_by_role("button", name="Session actions", exact=True).press("Enter")
    opener = button(page, "Computer use (experimental)")
    opener.press("Enter")
    panel = page.locator(f'[data-computer-access="{sid}"]')
    enable = button(panel, "Enable experiment and check availability")
    page.set_viewport_size({"width": 390, "height": 780})
    page.emulate_media(color_scheme="dark")
    if backend == "dsh":
        panel.get_by_label("DSH", exact=True).check()
    identity = {"backend": backend, "generation": "first"}
    windows = [{"window": "17", "bounds": [0, 0, 400, 300]},
               {"window": "29", "bounds": [10, 20, 800, 500]}]
    candidates = dict(identity, windows=windows, stage="authorize")
    grant = dict(candidates, stage="granted", window="29", operation="scroll_down")
    start = dict(identity, stage="select", windows=[])
    expected = []
    for action in ("deny", "revoke", "run", "stop", "observe"):
        replies.extend([start, candidates])
        enable.press("Enter")
        if backend == "native":
            select = button(panel, "Find TextEdit windows")
            expect(select).to_be_enabled()
            args = {}
            if action == "revoke":
                panel.get_by_text("Choose a process manually", exact=True).press("Enter")
                select = button(panel, "List windows by PID")
                expect(select).to_be_disabled()
                panel.get_by_label("TextEdit PID from Activity Monitor").fill("123")
                args = {"pid": 123}
        else:
            select = button(panel, "Select TextEdit and list windows")
            expect(select).to_be_disabled()
            panel.get_by_role("checkbox").press("Space")
            args = {"allow_launch": True}
        select.press("Enter")
        expected.extend([dict(command="enable", backend=backend), dict(identity, command="select", **args)])
        confirm = button(panel, "Grant once")
        expect(confirm).to_be_disabled()
        expect(panel.get_by_label("Scope", exact=True)).to_have_value("observe")
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        if action == "deny":
            replies.append({"stage": "off"})
            button(panel, "Deny and disable").press("Enter")
            expected.append({"command": "revoke"})
        else:
            panel.get_by_label("Window", exact=True).select_option("29")
            scope = "observe" if action == "observe" else "scroll_down"
            if action != "observe":
                panel.get_by_label("Scope", exact=True).select_option(scope)
            replies.append(dict(grant, operation=scope))
            confirm.press("Enter")
            expected.append(dict(identity, command="authorize", window="29", operation=scope))
            run = button(panel, "Run once now")
            expect(run).to_be_enabled()
            assert calls == expected
            if action == "observe":
                replies.append({"stage": "off"})
                button(panel, "Take over").press("Enter")
                expected.append({"command": "takeover"})
            elif action == "revoke":
                replies.append({"stage": "off"})
                button(panel, "Revoke and disable").press("Enter")
                expected.append({"command": "revoke"})
            else:
                result = dict(stage="closed", evidence=dict(code="VERIFY_UNAVAILABLE", dispatched=True, verified=None))
                replies.append(result if action == "run" else None)
                run.press("Enter")
                expected.append(dict(identity, command="execute"))
                if action == "stop":
                    expect(panel).to_contain_text("Request in progress")
                    replies.append(dict(stage="off", outcome="unknown"))
                    button(panel, "Stop and revoke").press("Enter")
                    expected.append({"command": "stop"})
                    expect(panel).to_contain_text("Outcome unknown")
                    held.pop().fulfill(json=result)
                    expect(panel).to_contain_text("Outcome unknown")
                else:
                    expect(panel.locator('[data-action-evidence="VERIFY_UNAVAILABLE"]')).to_be_visible()
        expect(enable).to_be_enabled()
        expect(panel.locator('[data-action-evidence="VERIFIED"]')).to_have_count(0)
        assert calls == expected


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_zh_preflight_reasons(app):  # noqa: F811
    page, port, sid = app
    code = ""

    def respond(route):
        body = route.request.post_data_json
        if body["command"] == "status":
            return route.fulfill(json={"stage": "off"})
        assert body == dict(command="enable", backend="dsh" if code == "grant" else "native")
        route.fulfill(json=dict(stage="closed", code=code,
                                evidence=dict(code="REJECTED", dispatched=False, verified=None)))

    page.route("**/api/sessions/*/computer-use", respond)
    open_session(page, port, sid)
    page.get_by_role("button", name="会话操作", exact=True).press("Enter")
    button(page, "电脑操作（实验）").press("Enter")
    panel = page.locator(f'[data-computer-access="{sid}"]')
    for code, reason in [("NOT_INSTALLED", "缺少 GinnoAX"), ("UNSUPPORTED", "14.2"),
                         ("UNTRUSTED_PATH", "开发热切换"), ("INVALID_SIGNATURE", "签名无效"),
                         ("SIGNATURE_UNSUPPORTED", "临时签名"), ("AX_DENIED", "辅助功能"),
                         ("grant", "缺少 TextEdit 应用授权")]:
        if code == "grant":
            panel.get_by_label("DSH", exact=True).check()
        button(panel, "开启实验并检查可用性").press("Enter")
        expect(panel.get_by_role("alert")).to_contain_text(reason)
        expect(panel).to_contain_text("实验已关闭")
        if code != "AX_DENIED":
            expect(panel).not_to_contain_text("系统设置")


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_native_execution_reports_one_diagnostic_and_preserves_outcome(app):  # noqa: F811
    """Exercise the closed-state result shown after Run once, without any desktop access."""
    page, port, sid = app
    calls = []
    identity = dict(backend="native", generation="test")
    windows = [dict(window="17", bounds=[0, 0, 800, 500])]
    state = {"stage": "off"}

    def respond(route):
        nonlocal state
        body = route.request.post_data_json
        if body["command"] == "status":
            return route.fulfill(json=state)
        calls.append(body)
        state = replies[body["command"]]
        route.fulfill(json=state)

    page.route("**/api/sessions/*/computer-use", respond)
    page.set_viewport_size({"width": 390, "height": 844})
    open_session(page, port, sid)
    page.get_by_role("button", name="会话操作", exact=True).press("Enter")
    button(page, "电脑操作（实验）").press("Enter")
    panel = page.locator(f'[data-computer-access="{sid}"]')
    enable = button(panel, "开启实验并检查可用性")
    expected = []
    cases = [
        ("FAILED", "未取得具体失败原因", False),
        ("AX_READ", "无法读取或核验", False),
        ("TREE_LIMIT", "窗口控件", False),
        ("IPC_FAILED", "GinnoAX 通信", False),
        ("AX_READ", "无法读取或核验", True),
    ]
    for code, message, readback in cases:
        scope = "scroll_down" if readback else "observe"
        evidence = dict(code="OUTCOME_UNKNOWN" if readback else "REJECTED",
                        dispatched=None if readback else False, verified=None)
        replies = {
            "enable": dict(identity, stage="select", windows=[]),
            "select": dict(identity, stage="authorize", windows=windows),
            "authorize": dict(identity, stage="granted", window="17", windows=windows, operation=scope),
            "execute": dict(stage="closed", result=f"{code} 禁止重放", evidence=evidence),
        }
        enable.press("Enter")
        button(panel, "查找文本编辑窗口").press("Enter")
        panel.get_by_label("窗口", exact=True).select_option("17")
        if readback:
            panel.get_by_label("作用域", exact=True).select_option(scope)
        button(panel, "确认授权一次").press("Enter")
        button(panel, "立即执行一次").press("Enter")
        alert = panel.get_by_role("alert")
        expect(alert).to_contain_text(message)
        expect(alert.locator("code")).to_have_text(code)
        assert panel.inner_text().count(code) == 1
        expect(panel.get_by_role("status")).to_contain_text("结果未知" if readback else "已阻止 · 未派发")
        expect(panel).not_to_contain_text("请检查权限和目标")
        if readback:
            expect(panel).not_to_contain_text("未派发")
        expect(enable).to_be_enabled()
        expect(button(panel, "立即执行一次")).to_have_count(0)
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
        expected.extend([
            dict(command="enable", backend="native"), dict(identity, command="select"),
            dict(identity, command="authorize", window="17", operation=scope), dict(identity, command="execute"),
        ])
        assert calls == expected
