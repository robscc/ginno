"""运行中侧问的打包界面回归（docs/design/side-question-design.md）。

真 Chromium + 源码 runtime + 假模型剧本（按内容路由：主回合 / 侧问各走各的
队列，与调用顺序无关）。宽 1440 / 窄 560 两档，钉住：

* 入口只在主回合运行中出现，回合结束后消失；
* 侧问模式下的 Enter 发侧问、Esc 只退出侧问模式（不停主回合）；
* 侧问卡片渲染问题 / 工具行（写类被拒）/ 答案，且答案不进主对话 transcript；
* 刷新后卡片消失（v1 持久化口径），history 里没有侧问。

假模型剧本：主回合调一次 bash（sleep 给侧问留出窗口）后作答；侧问先试图
write_file + bash（都应被拒），再作答。
"""

import json

import pytest
from playwright.sync_api import expect, sync_playwright

import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import app as app, capture_socket, open_session, send_frame, wait_for_session_socket

pytestmark = pytest.mark.e2e

MAIN_MARK = "MAINJOB"
SIDE_MARK = "BTWQ"
SIDE_ANSWER = "SIDE-ANSWER-42"
MAIN_DONE = "MAIN-DONE-77"

SCRIPTS = [
    {"when": MAIN_MARK, "tool_calls": [{"name": "bash", "args": {"command": "sleep 6; echo MARK"}}]},
    {"when": SIDE_MARK, "tool_calls": [
        {"name": "write_file", "args": {"path": "x.txt", "content": "nope"}},
        {"name": "bash", "args": {"command": "echo nope"}},
    ]},
    {"when": SIDE_MARK, "content": f"The answer is {SIDE_ANSWER}."},
    {"when": MAIN_MARK, "content": f"Main turn finished: {MAIN_DONE}."},
]


@pytest.mark.parametrize("width", [1440, 560])
def test_side_question_entry_card_and_isolation(tmp_path, monkeypatch, width):
    harness._require_runtime()
    monkeypatch.setenv("GINNO_FAKE_LLM_SCRIPTS", json.dumps(SCRIPTS))
    # 让斜杠菜单确实有匹配项，防止首页断言因空技能库假绿。
    skill = tmp_path / "skills" / "btw-demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: btw-demo\ndescription: btw example\n---\nExample")
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        sid = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path), "title": "Side question fixture",
        })["id"]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page(viewport={"width": width, "height": 900})
                page.add_init_script("localStorage.setItem('ginno.language', 'en')")
                sent = []
                page.on("websocket", lambda ws: ws.on("framesent", lambda f: sent.append(json.loads(f))))
                capture_socket(page)
                composer = page.locator("textarea:visible")
                badge = page.get_by_test_id("composer-btw-badge")
                with page.expect_response("**/api/skills?project_slug=default") as skills:
                    page.goto(f"http://127.0.0.1:{port}/")
                assert any(item["name"] == "btw-demo" for item in skills.value.json())
                expect(page.get_by_text("Hand it to your Agent:", exact=False)).to_be_visible(timeout=15000)
                composer.press_sequentially("/bt")
                expect(page.get_by_role("option", name="/btw-demo")).to_be_visible()
                composer.press("w")
                expect(composer).to_have_value("/btw")
                expect(badge).to_have_count(0)
                expect(page.get_by_role("listbox")).to_have_count(0)
                composer.fill("")
                open_session(page, port, sid)
                wait_for_session_socket(page, sid)

                toggle = page.get_by_test_id("composer-btw-toggle")
                # ── 入口：主回合空闲时不可用 ──
                expect(composer).to_be_visible(timeout=15000)
                expect(toggle).to_have_count(0)

                composer.fill("/btw idle")
                expect(composer).to_have_value("/btw idle")
                expect(badge).to_have_count(0)

                # ── 主回合开始 → 入口出现 ──
                composer.fill(f"{MAIN_MARK} start the long job")
                composer.press("Enter")
                expect(toggle).to_be_visible(timeout=15000)
                expect(page.get_by_test_id("btw-dock")).to_have_count(0)

                # ── Esc 在侧问模式只退出模式，不停主回合 ──
                toggle.focus()
                page.keyboard.press("Enter")  # 键盘可达：开侧问模式
                expect(badge).to_be_visible()
                expect(composer).to_have_attribute("data-btw-mode", "1")
                expect(toggle).to_have_attribute("aria-pressed", "true")
                expect(composer).to_be_focused()
                page.keyboard.press("Escape")
                expect(badge).to_have_count(0)
                expect(toggle).to_have_attribute("aria-pressed", "false")
                # 主回合仍在运行：停止按钮还在，transcript 里还没有主回合的终答
                expect(toggle).to_be_visible()
                expect(page.get_by_text(MAIN_DONE, exact=False)).to_have_count(0)

                for literal in (" /btw q", "正文 /btw q", "/btwhatever"):
                    composer.fill(literal)
                    expect(composer).to_have_value(literal)
                    expect(badge).to_have_count(0)
                composer.fill("")
                composer.press_sequentially("/btwhatever")
                expect(composer).to_have_value("/btwhatever")
                expect(badge).to_have_count(0)
                composer.fill("")
                composer.press_sequentially("/btw")
                expect(badge).to_be_visible()
                expect(composer).to_have_value("")
                expect(composer).to_be_focused()
                composer.press_sequentially(" /btw literal")
                expect(composer).to_have_value("/btw literal")
                composer.press("Escape")
                expect(badge).to_have_count(0)
                expect(composer).to_have_value("/btw literal")

                # Chromium 输入法合成期间保留原文，提交后再切换。
                composer.fill("")
                cdp = page.context.new_cdp_session(page)
                cdp.send("Input.imeSetComposition", {"text": "/btw", "selectionStart": 4, "selectionEnd": 4})
                expect(composer).to_have_value("/btw")
                expect(badge).to_have_count(0)
                cdp.send("Input.insertText", {"text": "/btw 中文问题"})
                expect(composer).to_have_value("中文问题")
                expect(badge).to_be_visible()
                composer.press("Escape")
                composer.fill("")

                # 原生粘贴只切模式，Enter 才发送一帧。
                question = f"{SIDE_MARK} what is the side answer?"
                page.context.grant_permissions(["clipboard-read", "clipboard-write"])
                page.evaluate("text => navigator.clipboard.writeText(text)", f"/btw  {question}")
                composer.press("ControlOrMeta+v")
                expect(badge).to_be_visible()
                expect(composer).to_be_focused()
                expect(composer).to_have_value(question)
                assert not [f for f in sent if f.get("type") == "btw"]
                composer.press("Enter")
                card = page.get_by_test_id("btw-card")
                expect(card).to_have_count(1)
                assert [f["message"] for f in sent if f.get("type") == "btw"] == [question]
                expect(card.get_by_test_id("btw-question")).to_have_text(f"{SIDE_MARK} what is the side answer?")
                expect(badge).to_have_count(0)  # 发送后自动退出侧问模式

                # 工具行：写类 / 执行类被拒，侧问仍给出答案
                tools = card.get_by_test_id("btw-tools")
                expect(tools.locator('[data-btw-tool="write_file"]')).to_have_attribute("data-btw-tool-status", "blocked")
                expect(tools.locator('[data-btw-tool="bash"]')).to_have_attribute("data-btw-tool-status", "blocked")
                expect(card.get_by_test_id("btw-answer")).to_contain_text(SIDE_ANSWER, timeout=15000)
                expect(card).to_have_attribute("data-btw-status", "completed", timeout=15000)
                # 侧问进行时主回合未被阻断：没有弹审批、x.txt 没被写
                assert not (tmp_path / "x.txt").exists()

                # ── 主回合照常结束；侧问答案不进主对话 ──
                expect(page.get_by_text(MAIN_DONE, exact=False)).to_be_visible(timeout=30000)
                assert page.get_by_text(SIDE_ANSWER, exact=False).count() == 1
                box = card.bounding_box()
                assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1

                # ── 回合结束 → 入口消失 ──
                expect(toggle).to_have_count(0, timeout=15000)
                history = harness._api(port, "GET", f"/api/sessions/{sid}/history")
                blob = json.dumps(history, ensure_ascii=False)
                assert SIDE_MARK not in blob and SIDE_ANSWER not in blob
                assert MAIN_DONE in blob
                assert [row for row in history["messages"] if row["role"] == "user"].__len__() >= 1
                assert all(SIDE_ANSWER not in json.dumps(row) for row in history["messages"])

                # ── v1 持久化口径：卡片只活在本次界面会话，刷新即消失 ──
                card.get_by_test_id("btw-dismiss").click()
                expect(page.get_by_test_id("btw-card")).to_have_count(0)
            finally:
                browser.close()
    finally:
        harness._stop(proc, log)


@pytest.mark.parametrize("width,height", [(1440, 850), (560, 540)])
def test_long_side_answers_scroll_without_hiding_composer(app, width, height):
    page, port, sid = app
    page.set_viewport_size({"width": width, "height": height})
    capture_socket(page)
    open_session(page, port, sid)
    wait_for_session_socket(page, sid, require_turn_state=True)
    box = page.locator("[data-chat-composer] textarea").first
    box.fill("Draft")
    dock = page.get_by_test_id("btw-dock")
    for i in range(2):
        key = f"side-{i}"
        send_frame(page, sid, "btw.start", btw_id=key, question=f"Question {i}")
        send_frame(page, sid, "btw.delta", btw_id=key, content="Long reply paragraph.\n\n" * 60)
        expect(dock.get_by_test_id("btw-answer")).to_have_count(i + 1)
        expect(dock.get_by_test_id("btw-question").first).to_be_in_viewport()
        expect(box).to_be_in_viewport(ratio=1)
        expect(box).to_be_focused()
        assert dock.evaluate("el => el.scrollHeight > el.clientHeight && el.clientHeight <= innerHeight * 0.4")
        dock.evaluate("el => el.scrollTop = el.scrollHeight")
        assert dock.evaluate("el => el.scrollTop > 0")
        send_frame(page, sid, "btw.end", btw_id=key, status="completed")
        expect(box).to_be_in_viewport(ratio=1)
    page.keyboard.insert_text("!")
    expect(box).to_have_value("Draft!")
