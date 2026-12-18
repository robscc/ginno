"""Chinese Chromium, local model, two mock accounts, isolated TODO and scheduled task files."""

import json
import re
import sqlite3
from datetime import datetime

import httpx
import pytest
import test_packaged_ui_delegated_chat as chat
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401
from test_packaged_ui_delegated_chat_contact_reset import chinese_app, chinese_settings  # noqa: F401

pytestmark = [pytest.mark.e2e, pytest.mark.parametrize(
    "delegated_app", [(False, "accepted", ("second",)), (True, "accepted", ("second",))],
    indirect=True, ids=["desktop", "mobile"],
)]
DUE = "2098-06-12T15:47"


def records(app):
    home = app.workspace.parent / "ginno"
    todos = home / "todos.json"
    tasks = home / "schedules.json"
    return ({row["id"]: row for row in json.loads(todos.read_text())} if todos.exists() else {},
            {row["id"]: row for row in json.loads(tasks.read_text())["tasks"]} if tasks.exists() else {})


def test_linkage_controls(chinese_app):  # noqa: F811
    from playwright.sync_api import expect

    app = chinese_app
    page = app.page
    chat.start_session(app)
    page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
    panel = page.locator("#delegated-chat-panel")
    selector = panel.get_by_label("联系人与发送账号")
    goal = panel.get_by_label("目标与完成条件")
    scope = panel.get_by_label("Ginno 可以讨论或承诺的范围")
    toggle = panel.get_by_label("仅此委托结束时创建本地待办")
    submit = panel.get_by_test_id("create-submit")
    settings = panel.locator("[data-delegated-settings]")
    item = settings.get_by_label("本地后续事项")
    due = settings.get_by_label("截止时间（可选，本地时间）")
    confirm = settings.get_by_role("button", name="确认结束代聊", exact=True)
    creates, ends = [], []

    def capture(request):
        if request.method == "POST" and request.url.endswith(chat.BASE):
            creates.append(request.post_data_json)
        if request.url.endswith("/actions") and request.post_data_json["action"] == "end":
            ends.append(request.post_data_json)

    page.on("request", capture)

    def click(name):
        panel.get_by_role("button", name=name, exact=True).click()

    def form(instance):
        click("委托代聊")
        selector.select_option(label=f"王宁 · 演示账号 · {instance}")
        details = panel.get_by_test_id("more-settings")
        if details.get_attribute("open") is None:
            details.locator("summary").click()
        expect(toggle).not_to_be_checked()

    def create():
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(chat.BASE)) as response:
            submit.click()
        assert response.value.ok, response.value.text()
        mandate = response.value.json()
        chat.wait_state(app, lambda s: s["phase"] == "ready", mandate["id"])
        expect(panel.locator("[data-delegated-draft]")).to_be_visible(timeout=12000)
        return mandate

    def begin():
        settings.get_by_text("委托信息与设置", exact=True).click()
        click("结束代聊")
        expect(confirm).to_be_visible()

    form("mock")
    toggle.check()
    goal.fill("旧联系人目标")
    scope.fill("旧范围")
    click("委托列表")
    form("mock")
    expect(goal).to_have_value("旧联系人目标")
    toggle.check()
    selector.select_option(label="王宁 · 演示账号 · second")
    expect(toggle).not_to_be_checked()
    expect(goal).to_have_value("")
    goal.fill("默认关闭")
    scope.fill("仅拟稿")
    before = records(app)
    assert not create()["close_linkage"]
    assert not creates[-1].get("close_linkage")
    begin()
    expect(item).to_have_count(0)
    body, result = chat.action(app, confirm, "end")
    assert "follow_ups" not in body and result["close_linkage_result"] is None
    assert records(app) == before

    click("委托列表")
    form("mock")
    goal.fill("核对报价")
    scope.fill("仅核对")
    conflict = {"code": "BINDING_IN_USE", "same_session": True, "replace_token": "a" * 64}
    page.route(f"**{chat.BASE}", lambda route: route.fulfill(status=409, json={"detail": conflict})
               if route.request.method == "POST" else route.continue_())
    retry = panel.get_by_role("button", name="结束旧委托并拟写首句")
    for authorized in (False, True):
        submit.click()
        expect(retry).to_be_enabled()
        assert creates[-1].get("close_linkage", False) is authorized
        toggle.set_checked(not authorized)
        expect(retry).to_have_count(0)
    page.unroute(f"**{chat.BASE}")
    toggle.check()
    first = create()
    assert first["close_linkage"] and len(creates) == 4
    assert len({row["request_id"] for row in creates}) == 4
    assert all("replace_token" not in row for row in creates)
    begin()
    due.fill(DUE)
    expect(confirm).to_be_disabled()
    expect(settings.get_by_role("alert")).to_contain_text("请先填写")
    item.fill("取消的事项")
    due.fill("2000-01-01T12:00")
    expect(confirm).to_be_disabled()
    expect(settings.get_by_role("alert")).to_contain_text("未来")
    settings.get_by_role("button", name="取消", exact=True).click()
    click("结束代聊")
    expect(item).to_have_value("")
    expect(due).to_have_value("")
    item.fill("不得跨委托")
    due.fill(DUE)
    click("委托列表")
    form("second")
    toggle.check()
    goal.fill("归档确认单")
    scope.fill("仅拟稿")
    create()
    begin()
    expect(item).to_have_value("")
    expect(due).to_have_value("")
    assert len(ends) == 1 and records(app) == before
    body, fallback = chat.action(app, confirm, "end")
    assert "follow_ups" not in body and fallback["close_linkage_result"]["skipped_schedule"] == "no_due_time"
    expect(panel.get_by_text("已创建本地待办 · 归档确认单")).to_be_visible()
    expect(panel.get_by_text("未设截止时间，已跳过提醒。")).to_be_visible()
    todos, tasks = records(app)
    assert len(todos) == len(before[0]) + 1 and tasks == before[1]

    click("委托列表")
    panel.get_by_role("button", name=re.compile("核对报价")).click()
    begin()
    expect(item).to_have_value("")
    expect(due).to_have_value("")
    item.fill("  复核本地报价  ")
    due.fill(DUE)
    expect(confirm).to_be_enabled()
    assert settings.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    with page.expect_response(lambda r: r.url.endswith("/actions") and r.request.post_data_json["action"] == "end") as sent:
        confirm.evaluate("b => { b.click(); b.click(); }")
    assert sent.value.ok and len(ends) == 3
    assert ends[-1]["follow_ups"] == [{"title": "复核本地报价", "due": DUE}]
    linked = sent.value.json()["close_linkage_result"]
    expect(panel.get_by_text("已创建本地待办 · 复核本地报价")).to_be_visible()
    expect(panel.get_by_text("已创建本地定时任务 · 2098-06-12 15:47")).to_be_visible()
    after = records(app)
    assert after[0].keys() - todos.keys() == {linked["todo"]["id"]}
    assert after[1].keys() - tasks.keys() == {linked["schedule"]["id"]}
    todo = after[0][linked["todo"]["id"]]
    task = after[1][linked["schedule"]["id"]]
    assert todo["links"]["mandate_id"] == first["id"] and todo["due"] == DUE and todo["title"] == "复核本地报价"
    assert task["schedule"] == {"kind": "once", "at": DUE}
    assert task["next_run_at"] == datetime.fromisoformat(DUE).timestamp()
    with httpx.Client(trust_env=False) as client:
        replay = client.post(sent.value.url, json=ends[-1])
        assert replay.status_code == 200 and replay.json()["close_linkage_result"] == linked
        assert client.post(sent.value.url, json={**ends[-1], "request_id": "another-end"}).status_code == 409
    assert records(app) == after

    # Force a real TODO read failure only inside this fixture's disposable home.
    click("委托列表")
    form("mock")
    toggle.check()
    goal.fill("验证待办不可用")
    scope.fill("仅拟稿")
    create()
    begin()
    path = app.workspace.parent / "ginno" / "todos.json"
    saved = path.rename(path.with_suffix(".saved"))
    path.mkdir()
    try:
        _, failed = chat.action(app, confirm, "end")
        assert failed["phase"] == "finished" and failed["close_linkage_result"] is None
        expect(panel.get_by_text(re.compile("未能确认本地待办"))).to_be_visible()
        expect(panel.get_by_text(re.compile("已创建本地"))).to_have_count(0)
    finally:
        path.rename(path.with_suffix(".blocked"))
        saved.rename(path)
    assert records(app) == after and not chat.submits(app)
    # A saved TODO must not make an unpersisted reminder look successful.
    click("委托列表")
    form("mock")
    toggle.check()
    goal.fill("验证定时任务写入故障")
    scope.fill("仅拟稿")
    create()
    begin()
    item.fill("待办保留，定时任务写入失败")
    due.fill(DUE)
    blocked = app.workspace.parent / "ginno" / "schedules.json.tmp"
    blocked.mkdir()
    _, result = chat.action(app, confirm, "end")
    assert result["phase"] == "finished"
    receipt = result["close_linkage_result"]
    actual_todos, actual_tasks = records(app)
    assert actual_tasks == after[1] and actual_todos.keys() - after[0].keys() == {receipt["todo"]["id"]}
    assert receipt["schedule"] is None and receipt["skipped_schedule"] == "error"
    expect(panel.get_by_text("本地定时任务创建失败。", exact=True)).to_be_visible()
    expect(panel.get_by_text(re.compile("已创建本地定时任务"))).to_have_count(0)
    assert not chat.submits(app)
    with sqlite3.connect(app.db.with_name("shim-second.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM submits").fetchone() == (0,)
    print(page.viewport_size, "baseline", tuple(map(len, before)), "final", tuple(map(len, records(app))), "submits=0")
