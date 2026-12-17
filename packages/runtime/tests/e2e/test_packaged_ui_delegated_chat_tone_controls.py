"""Contact tone controls against packaged runtime, two fake accounts and loopback model."""

import json
import re
import sqlite3

import pytest
import test_packaged_ui_delegated_chat as chat
from test_packaged_ui_delegated_chat import delegated_app  # noqa: F401
from test_packaged_ui_delegated_chat_contact_reset import chinese_app, chinese_settings  # noqa: F401

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("delegated_app", [(False, "accepted", ("second",)), (True, "accepted", ("second",))],
                         indirect=True, ids=["desktop", "mobile"])
def test_contact_tone(chinese_app):  # noqa: F811
    from playwright.sync_api import expect

    app = chinese_app
    page = app.page
    chat.start_session(app)
    panel = page.locator("#delegated-chat-panel")
    selector = panel.get_by_label("联系人与发送账号")
    tone = panel.get_by_label("联系人长期口吻", exact=True)
    save = panel.get_by_role("button", name="保存长期口吻", exact=True)
    clear = panel.get_by_role("button", name="清除长期口吻", exact=True)
    first, second = (f"王宁 · 演示账号 · {key}" for key in ("mock", "second"))
    endpoint = f"{chat.BASE}/voice-prefs"
    writes, creates = [], []

    def record(request):
        if request.method == "PUT" and endpoint in request.url:
            writes.append(request.post_data_json)
        if request.method == "POST" and request.url.endswith(chat.BASE):
            creates.append(request.post_data_json)

    page.on("request", record)

    def open_form():
        page.locator("[data-session-topbar]").get_by_role("button", name=re.compile("代聊委托")).click()
        panel.get_by_role("button", name="委托代聊", exact=True).click()

    open_form()
    selector.select_option(label=first)
    expect(tone).to_be_editable()
    assert tone.evaluate("el => el.getBoundingClientRect().right <= innerWidth")
    tone.fill("甲专属")
    save.press("Enter")
    expect(clear).to_be_enabled()
    tone.fill("未保存的编辑")
    panel.get_by_label("目标与完成条件").fill("甲目标")
    panel.get_by_label("Ginno 可以讨论或承诺的范围").fill("甲授权")
    panel.get_by_label("发送方式").select_option("auto")
    panel.get_by_test_id("more-settings").locator("summary").click()
    panel.get_by_label("文件路径").fill(str(app.agenda))
    panel.get_by_role("button", name="添加路径", exact=True).click()
    page.route(f"**{endpoint}", lambda route: route.fulfill(status=503, json={}), times=1)
    selector.select_option(label=second)
    expect(panel.get_by_text("无法读取长期口吻。", exact=True)).to_be_visible()
    expect(save).to_have_count(0)
    panel.get_by_role("button", name="重新读取", exact=True).click()
    expect(tone).to_have_value("")
    tone.fill("   ")
    expect(save).to_be_disabled()
    tone.fill("乙专属")
    page.route(f"**{endpoint}/*", lambda route: route.fulfill(status=503, json={}), times=1)
    save.click()
    expect(panel.get_by_text("保存失败，请重试。", exact=True)).to_be_visible()
    expect(tone).to_have_value("乙专属")
    save.click()
    expect(clear).to_be_enabled()
    tone.press("Escape")
    expect(panel).to_have_count(0)
    chat.start_session(app)
    open_form()
    expect(tone).to_have_value("乙专属")
    # Deliver a real A response only after the newer B request has completed.
    page.evaluate("""path => {
        const original = window.fetch;
        window.fetch = async (...args) => {
            const result = await original(...args);
            if (result.url.endsWith(path) && !window.releaseTone) {
                await new Promise(resolve => { window.releaseTone = resolve; });
            }
            return result;
        };
    }""", endpoint)
    selector.select_option(label=first)
    page.wait_for_function("() => !!window.releaseTone")
    selector.select_option(label=second)
    expect(tone).to_have_value("乙专属")
    tone.fill("乙未确认")
    page.evaluate("() => window.releaseTone()")
    expect(tone).to_have_value("乙未确认")
    selector.select_option(label=first)
    expect(tone).to_have_value("甲专属")
    clear.click()
    expect(tone).to_have_value("")
    selector.select_option(label=second)
    expect(tone).to_have_value("乙专属")
    prefs = chat.harness._api(app.port, "GET", endpoint)["prefs"]
    assert {k: v["tone_text"] for k, v in prefs.items()} == {f"second:{chat.BINDING}": "乙专属"}
    assert writes == [{"tone_text": text} for text in ("甲专属", "乙专属", "乙专属", "")]
    assert not creates and not app.model.inputs and not chat.submits(app)
    expect(panel.get_by_test_id("create-submit")).to_be_disabled()
    tone.fill("不要提交")
    panel.get_by_label("目标与完成条件").fill("乙目标")
    panel.get_by_label("Ginno 可以讨论或承诺的范围").fill("乙范围")
    panel.get_by_test_id("voice").select_option("warm")
    with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith(chat.BASE)) as created:
        panel.get_by_test_id("create-submit").click()
    chat.wait_state(app, lambda state: state["phase"] == "ready", created.value.json()["id"])
    assert len(creates) == 1 and len(writes) == 4
    body = creates[0]
    assert (body["instance_id"], body["binding_ref"], body["mode"], body["resources"]) == ("second", chat.BINDING, "review", [])
    payload = app.model.inputs[-1]
    assert payload["contact_tone_preference"] == "乙专属"
    assert payload["voice"]["name"] == body["profile"]["name"]
    assert payload["selected_files"] == []
    captured = json.dumps([creates, app.model.inputs], ensure_ascii=False)
    for marker in ("甲专属", "甲授权", "未保存的编辑", "乙未确认", "不要提交", str(app.agenda)):
        assert marker not in captured
    with sqlite3.connect(app.db.with_name("shim-second.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM submits").fetchone() == (0,)
    assert not chat.submits(app)
    print(page.viewport_size, "writes=4 creates=1 submits=0", payload["contact_tone_preference"])
