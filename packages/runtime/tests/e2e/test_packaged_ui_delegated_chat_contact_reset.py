"""Chinese packaged UI → loopback model and two isolated, same-name shim accounts."""

import json
import re
import sqlite3

import httpx
import pytest
import test_packaged_ui_delegated_chat as chat
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401

pytestmark = pytest.mark.e2e


@pytest.fixture(autouse=True)
def chinese_settings(monkeypatch):
    settings = chat.harness._settings()
    monkeypatch.setattr(chat.harness, "_settings", lambda: {**settings, "language": "zh-CN"})


@pytest.fixture
def chinese_app(delegated_app):  # noqa: F811
    app = delegated_app
    mobile = app.page.viewport_size["width"] == 390
    page = app.page.context.browser.new_page(viewport=app.page.viewport_size, has_touch=mobile, is_mobile=mobile)
    app.page.close()
    app.page = page
    chat.capture_socket(page)
    page.add_init_script("localStorage.setItem('ginno.language', 'zh-CN')")
    width = page.viewport_size["width"]
    page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    return app


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ("second",)), (True, "accepted", ("second",))],
                         indirect=True, ids=["desktop", "mobile"])
def test_contact_reset(chinese_app):
    from playwright.sync_api import expect

    app = chinese_app
    page = app.page
    with httpx.Client(base_url=f"http://127.0.0.1:{app.port}", trust_env=False) as client:
        for instance in ("mock", "second"):
            client.put(f"{chat.BASE}/voice-prefs/{instance}:{chat.BINDING}",
                       json={"tone_text": f"tone-{instance}"}).raise_for_status()

    def creating(request):
        return request.method == "POST" and request.url.endswith(chat.BASE)

    bodies = []
    page.on("request", lambda request: bodies.append(request.post_data_json) if creating(request) else None)
    chat.start_session(app)
    panel = page.locator("#delegated-chat-panel")

    def open_form():
        page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
        panel.get_by_role("button", name="委托代聊", exact=True).click()

    open_form()
    selector = panel.get_by_label("联系人与发送账号")
    goal = panel.get_by_label("目标与完成条件")
    scope = panel.get_by_label("Ginno 可以讨论或承诺的范围")
    mode = panel.get_by_label("发送方式")
    submit = panel.get_by_test_id("create-submit")
    path = panel.get_by_label("文件路径")
    first = "王宁 · 演示账号 · mock"
    second = "王宁 · 演示账号 · second"
    selector.select_option(label=first)
    goal.fill("甲专属目标")
    scope.fill("甲专属授权")
    mode.select_option("auto")
    panel.get_by_test_id("more-settings").locator("summary").click()
    path.fill(str(app.agenda))
    panel.get_by_role("button", name="添加路径", exact=True).click()
    expect(submit).to_be_enabled()
    goal.press("Escape")
    expect(panel).to_have_count(0)
    open_form()
    expect(goal).to_have_value("甲专属目标")
    expect(scope).to_have_value("甲专属授权")
    expect(mode).to_have_value("auto")
    resource = panel.get_by_role("button", name=f"移除 {app.agenda}")
    expect(resource).to_be_visible()
    selector.select_option(label=second)

    def expect_reset():
        expect(goal).to_have_value("")
        expect(scope).to_have_value("")
        expect(mode).to_have_value("review")
        expect(resource).to_have_count(0)
        expect(path).to_have_value("")
        expect(submit).to_be_disabled()

    expect_reset()
    selector.select_option(label=first)
    expect_reset()
    path.fill("甲未确认路径")
    panel.get_by_test_id("deadline").fill("2035-01-02T12:00")
    panel.get_by_label("口吻名称").fill("甲私人口吻")
    panel.get_by_label("启用进展回报与执行判断").check()
    panel.get_by_label("允许暂停或提前本会话的工作项").check()
    selector.select_option("")
    selector.select_option(label=second)
    expect_reset()
    goal.press("Escape")
    expect(panel).to_have_count(0)
    chat.start_session(app)
    open_form()
    expect(selector.locator("option:checked")).to_have_text(second)
    expect_reset()
    expect(panel.get_by_label("口吻名称")).to_have_value("")
    expect(panel.get_by_test_id("deadline")).to_have_value("")
    expect(panel.get_by_label("启用进展回报与执行判断")).not_to_be_checked()
    panel.get_by_test_id("delegated-create-form").evaluate("form => form.requestSubmit()")
    goal.fill("乙新目标")
    expect(submit).to_be_disabled()
    scope.fill("乙新范围")
    expect(submit).to_be_enabled()
    assert not bodies and not app.model.inputs
    print(page.viewport_size, "before confirmation", len(bodies), "creates")
    with page.expect_response(lambda response: creating(response.request)) as created:
        submit.click()
    assert created.value.ok
    chat.wait_state(app, lambda state: state["phase"] == "ready", created.value.json()["id"])
    payload = app.model.inputs[-1]
    with sqlite3.connect(app.db.with_name("shim-second.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM submits").fetchone() == (0,)
    assert not chat.submits(app)
    assert len(bodies) == 1
    body = bodies[0]
    assert (body["instance_id"], body["binding_ref"]) == ("second", chat.BINDING)
    assert (body["goal"], body["scope"], body["mode"], body["resources"]) == ("乙新目标", "乙新范围", "review", [])
    assert not {"feedback", "profile", "expires_at", "replace_token"}.intersection(body)
    assert (payload["goal"], payload["scope"]) == ("乙新目标", "乙新范围")
    assert payload["contact_tone_preference"] == "tone-second"
    assert payload["selected_files"] == []
    print(page.viewport_size, body["instance_id"], body["mode"], "resources", body["resources"],
          "selected_files", payload["selected_files"], "tone", payload["contact_tone_preference"], "submits=0")
    captured = json.dumps([body, app.model.inputs], ensure_ascii=False)
    for marker in (str(app.agenda), "甲专属", "甲未确认路径", "甲私人口吻", "tone-mock"):
        assert marker not in captured


@pytest.mark.parametrize("delegated_app", [(False, "contacts")], indirect=True)
def test_search_after_conflict_ignores_late_picker(chinese_app):
    from playwright.sync_api import expect

    app = chinese_app
    page = app.page
    chat.start_session(app)
    page.evaluate("""() => {
        window.__TAURI_INTERNALS__ = {invoke: command => command === 'plugin:dialog|open'
            ? new Promise(resolve => { window.finishPicker = resolve }) : Promise.resolve()};
    }""")
    page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
    panel = page.locator("#delegated-chat-panel")
    panel.get_by_role("button", name="委托代聊", exact=True).click()
    selector = panel.get_by_label("联系人与发送账号")
    query = panel.get_by_label("输入姓名或工号")
    goal = panel.get_by_label("目标与完成条件")
    scope = panel.get_by_label("Ginno 可以讨论或承诺的范围")
    submit = panel.get_by_test_id("create-submit")

    def search(number):
        query.fill(number)
        query.press("Enter")
        panel.get_by_role("button", name=re.compile(f"王宁.*{number}")).click()
        expect(selector).to_be_enabled()

    search("1001")
    expect(selector.locator("option:checked")).to_have_text("王宁 · 演示账号 · mock")
    goal.fill("甲专属目标")
    scope.fill("甲专属授权")
    search("1001")
    expect(goal).to_have_value("甲专属目标")
    conflict = {"code": "BINDING_IN_USE", "same_session": True, "replace_token": "a" * 64}
    page.route(f"**{chat.BASE}", lambda route: route.fulfill(status=409, json={"detail": conflict})
               if route.request.method == "POST" else route.continue_())
    submit.click()
    retry = panel.get_by_role("button", name="结束旧委托并拟写首句")
    expect(retry).to_be_enabled()
    panel.get_by_role("button", name="取消", exact=True).click()
    panel.get_by_test_id("more-settings").locator("summary").click()
    panel.get_by_role("button", name="选择文件…").click()
    page.wait_for_function("typeof window.finishPicker === 'function'")
    # The reference contacts shim returns one ref for every search. Give the second match a distinct ref.
    other = {"instance_id": "mock", "binding_ref": "demo:chat-02", "peer_label": "王宁", "account_label": "演示账号"}
    page.route(f"**{chat.BASE}/contacts/bind", lambda route: route.fulfill(json=other))
    search("1002")
    expect(selector.locator("option:checked")).to_contain_text("demo:chat-02")
    expect(goal).to_have_value("")
    expect(scope).to_have_value("")
    expect(retry).to_have_count(0)
    expect(submit).to_be_disabled()
    selector.select_option(value=json.dumps(["mock", chat.BINDING], separators=(",", ":")))
    page.evaluate("path => window.finishPicker([path])", str(app.agenda))
    goal.fill("重新填写")
    scope.fill("另行授权")
    with page.expect_request(lambda req: req.url.endswith(chat.BASE) and req.method == "POST") as attempted:
        submit.click()
    body = attempted.value.post_data_json
    assert body["goal"] == "重新填写" and body["resources"] == [] and "replace_token" not in body
    assert not chat.submits(app)


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ("second",)), (True, "accepted", ("second",))],
                         indirect=True, ids=["desktop", "mobile"])
def test_legacy_draft_cannot_restore_unverified_authority(chinese_app):
    """v1 could persist a second recipient with the first recipient's grants before Esc."""
    from playwright.sync_api import expect

    app = chinese_app
    page = app.page
    chat.start_session(app)
    key = 'ginno-delegated-create-draft:' + json.dumps(["default", app.sid], separators=(",", ":"))
    old = dict(version=1, selected=json.dumps(["second", chat.BINDING], separators=(",", ":")),
               goal="legacy-private-goal", scope="legacy-private-scope", mode="auto", moreOpen=True,
               deadline="2035-01-01T14:00", resources=[str(app.agenda)], path="", enableFeedback=True,
               feedback=dict(report="all", adjust_plan=True, calendar_read=True),
               profile=dict(name="legacy-private-profile", traits="", samples=""))
    page.evaluate("([k,d]) => localStorage.setItem(k, JSON.stringify({...d, savedAt: Date.now()}))", [key, old])
    requests = []
    page.on("request", lambda r: requests.append(r.post_data_json)
            if r.method == "POST" and r.url.endswith(chat.BASE) else None)
    page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
    panel = page.locator("#delegated-chat-panel")
    panel.get_by_role("button", name="委托代聊", exact=True).click()
    form = panel.get_by_test_id("delegated-create-form")
    expect(form).to_be_visible()
    goal = panel.get_by_label("目标与完成条件")
    scope = panel.get_by_label("Ginno 可以讨论或承诺的范围")
    submit = panel.get_by_test_id("create-submit")
    assert goal.input_value() == scope.input_value() == ""
    expect(panel.get_by_label("发送方式")).to_have_value("review")
    expect(panel.get_by_test_id("deadline")).to_have_value("")
    expect(panel.get_by_label("启用进展回报与执行判断")).not_to_be_checked()
    expect(panel.get_by_label("口吻名称")).to_have_value("")
    expect(panel.get_by_role("button", name=f"移除 {app.agenda}")).to_have_count(0)
    expect(submit).to_be_disabled()
    form.evaluate("el => el.requestSubmit()")
    panel.get_by_label("联系人与发送账号").select_option(label="王宁 · 演示账号 · second")
    goal.fill("重新核对时间")
    expect(submit).to_be_disabled()
    scope.fill("只问时间")
    assert requests == [] and not app.model.inputs
    with page.expect_response(lambda r: r.url.endswith(chat.BASE) and r.request.method == "POST") as created:
        submit.click()
    assert created.value.ok and len(requests) == 1
    chat.wait_state(app, lambda state: state["phase"] == "ready", created.value.json()["id"])
    body = requests[0]
    assert (body["instance_id"], body["mode"], body["resources"]) == ("second", "review", [])
    assert not {"profile", "expires_at", "replace_token", "feedback"}.intersection(body)
    assert app.model.inputs[-1]["selected_files"] == []
    recorded = json.dumps([body, app.model.inputs])
    assert "legacy-private" not in recorded and str(app.agenda) not in recorded
    assert not chat.submits(app)
    with sqlite3.connect(app.db.with_name("shim-second.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM submits").fetchone() == (0,)
