"""Agent13 外壳 QA（P02-03 目标失效 / P03-03 冲突执行 / P03-04 运行中复制 / P03-05 独立另开）。

证据表（证据表-agent13-集成-68条.md）里这四条只有「逻辑 / 静态渲染」证据。这里在 dist
sidecar + 真实 Chromium 上补功能 + 显示留证：

1. P02-03：从研究员打开空草稿，另一窗口（API）归档研究员后首次发送 → 明确提示失效与
   重新选择（应用语言），文本保留，创建 0 次、模型 0 次（GINNO_FAKE_LLM_LOG 计数），
   不回退默认人；重复发送不叠加提示、不产生会话；重新选择后可正常创建。
2. P03-03：页面打开开发助手会话，旧 WS 目标 / 运行中追加指令带冲突身份 → 页面显示原
   角色的拒绝提示（应用语言），草稿保留，无其它角色头像、无空白回答、无残留加载；
   合法消息恰好执行 1 次。
3. P03-04：第 3 轮工具等待返回时复制会话 → 副本新 sid、同 agent_id、同组、只有 2 个完整
   回合、无悬空工具卡；提示注明排除未完成回合；原会话独自完成第 3 轮。
4. P03-05：开发助手草稿含附件 + 挂载目录，从研究员名下新建并发送 → 新 sid 无原附件 /
   挂载、头部为研究员；返回开发助手草稿后附件与目录标签、输入内容完整恢复。

隔离：HOME / GINNO_HOME 同指 tmp（_isolated_sidecar），端口 bind(0)，模型只用假模型。
bundle 未构建 / 无 playwright 时跳过（与同类用例一致）。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

import test_packaged_ui_a13_shell_nav as nav

pytestmark = pytest.mark.e2e

_model_log_seq = 0


def _model_log_calls(path: Path) -> int:
    """GINNO_FAKE_LLM_LOG 的行数 = 模型请求次数（含标题生成等旁路调用）。"""
    if not path.exists():
        return 0
    return len([ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()])


def _wait_until(pred, timeout: float = 20.0, step: float = 0.25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def _sessions(shell) -> list:
    return shell.api("/api/sessions?project_slug=default")


def _user_msgs(shell, sid: str) -> list:
    return [m for m in shell.api(f"/api/sessions/{sid}/history")["messages"] if m.get("role") == "user"]


def _user_texts(shell, sid: str) -> list:
    return ["\n".join(b.get("text", "") for b in m.get("blocks", []) if b.get("kind") == "text")
            for m in _user_msgs(shell, sid)]


def _all_blocks(shell, sid: str) -> list:
    return [b for m in shell.api(f"/api/sessions/{sid}/history")["messages"] for b in m.get("blocks", [])]


def _open_home(page, agent_id: str):
    page.reload(wait_until="load")
    page.locator(f"[data-agent-group-name='{agent_id}']").wait_for(state="visible", timeout=30_000)
    page.locator(f"[data-agent-group-name='{agent_id}']").click()
    page.locator(f"[data-agent-home='{agent_id}']").wait_for(state="visible", timeout=10_000)


def _composer(page):
    return page.locator("textarea:visible").first


def _main_text(page) -> str:
    return page.evaluate("() => (document.querySelector('main') || document.body).innerText")


# ---- P02-03 目标失效 ---------------------------------------------------------------


def test_p02_03_archived_draft_target_is_rejected_keeps_draft_and_offers_reselect(tmp_path):
    nav._require_runtime()
    log = tmp_path / "model-requests.jsonl"
    gen = nav._boot(tmp_path / "p02-03", settings=nav._settings("zh-CN"),
                    env={"GINNO_FAKE_LLM_LOG": str(log)})
    shell = next(gen)
    page = shell.page
    try:
        # 默认人设为写作助手：证明失效时没有悄悄回退到默认人
        assert shell.api("/api/agents/writer/default", {}, "POST")["ok"]
        _open_home(page, "research")
        page.get_by_role("button", name="新对话").click()
        ta = _composer(page)
        ta.wait_for(state="visible", timeout=10_000)
        draft = "失效目标草稿P0203"
        ta.fill(draft)
        # 另一窗口归档研究员
        assert shell.api("/api/agents/research/archive", {}, "POST")["ok"]

        ta.press("Enter")
        banner = page.locator("[data-testid=composer-create-failed]")
        banner.wait_for(state="visible", timeout=10_000)
        text = banner.inner_text()
        assert "已失效" in text and "重新选择" in text, text
        assert _composer(page).input_value() == draft, "失败后草稿文本丢失"
        assert _sessions(shell) == [], "目标失效仍创建了会话"
        assert _model_log_calls(log) == 0, "目标失效仍调用了模型"
        # 原角色未被悄悄替换：选中的仍是研究员，默认人（写作助手）未被选中
        pressed = page.evaluate(
            "() => Object.fromEntries([...document.querySelectorAll('[data-agent-chip]')].map(b => [b.dataset.agentChip, b.getAttribute('aria-pressed')]))")
        assert pressed.get("research") == "true", pressed
        assert pressed.get("writer") != "true", pressed
        assert "写作助手" not in text
        # 发送按钮不可重复触发：创建态指示已退出，再按 Enter 不叠加提示、不建会话
        assert page.locator("[data-testid=composer-creating]").count() == 0
        _composer(page).press("Enter")
        page.wait_for_timeout(1_200)
        assert page.locator("[data-testid=composer-create-failed]").count() == 1
        assert _sessions(shell) == [] and _model_log_calls(log) == 0
        assert page.locator("[data-testid=composer-creating]").count() == 0
        assert nav._overflow(page) <= 1
        nav._shot(page, "P02-03", "zh-CN", "light", "1280x800", "archived-draft")

        # 重新选择入口可用：选开发助手后发送 → 新会话属于开发助手（不是默认人）
        page.locator("[data-agent-chip='dev']").click()
        assert page.locator("[data-agent-chip='dev']").get_attribute("aria-pressed") == "true"
        ta = _composer(page)
        ta.fill("重选后发送P0203")
        ta.press("Enter")
        made = _wait_until(lambda: _sessions(shell), timeout=30)
        assert len(made) == 1 and made[0]["agent_id"] == "dev", made
        assert _wait_until(lambda: _model_log_calls(log) >= 1, timeout=30) >= 1
        assert "重选后发送P0203" in json.dumps(log.read_text(encoding="utf-8"), ensure_ascii=False)
    finally:
        gen.close()


# ---- P03-03 冲突执行路径 -----------------------------------------------------------


def _ws_collect(port: int, sid: str, frames: list[dict], out: list[dict], done: threading.Event):
    """独立 WS 客户端（模拟旧客户端）：逐帧发送，收齐到 message.end / 超时。"""
    from websockets.sync.client import connect

    with connect(f"ws://127.0.0.1:{port}/api/ws/sessions/{sid}", open_timeout=10, max_size=None) as ws:
        for f in frames:
            ws.send(json.dumps(f))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            raw = ws.recv(timeout=max(1.0, deadline - time.monotonic()))
            ev = json.loads(raw)
            out.append(ev)
            # steer 的拒绝不发 message.end（那会让前端误判运行中回合已结束），error 帧即终帧
            if ev.get("event") in ("message.end", "steer.accepted", "error"):
                return
    done.set()


def test_p03_03_conflicting_legacy_target_is_shown_with_original_agent_and_no_side_effects(tmp_path):
    nav._require_runtime()
    scripts = [{"when": "合法消息", "content": "开发助手的合法回答"}]
    log = tmp_path / "model-requests.jsonl"
    gen = nav._boot(tmp_path / "p03-03", settings=nav._settings("zh-CN"),
                    env={"GINNO_FAKE_LLM_LOG": str(log),
                         "GINNO_FAKE_LLM_SCRIPTS": json.dumps(scripts, ensure_ascii=False)})
    shell = next(gen)
    page, port = shell.page, shell.port
    try:
        src = shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                          "title": "冲突路径源", "agent_id": "dev"})
        sid = src["id"]
        page.reload(wait_until="load")
        page.get_by_text("冲突路径源", exact=True).first.wait_for(state="visible", timeout=30_000)
        page.get_by_text("冲突路径源", exact=True).first.click()
        ta = _composer(page)
        ta.wait_for(state="visible", timeout=10_000)
        # 绑定身份只读展示：开发助手
        bound = page.locator("[data-testid=session-agent-icon]")
        bound.wait_for(state="visible", timeout=10_000)
        assert "开发助手" in bound.get_attribute("aria-label")
        draft = "未发送的草稿P0303"
        ta.fill(draft)

        # 旧 WS 目标：冲突身份 invoke
        out: list[dict] = []
        t = threading.Thread(target=_ws_collect, args=(port, sid, [
            {"type": "invoke", "message": "交给研究员", "turn_id": "conflict-1", "agent_id": "research"}], out, threading.Event()))
        t.start(); t.join(35)
        errs = [e for e in out if e.get("event") == "error"]
        assert errs and errs[0]["code"] == "SESSION_AGENT_LOCKED", out
        assert errs[0]["i18n_key"] == "stream.session_agent_locked"
        assert "turn.start" not in [e.get("event") for e in out]

        # 页面（旁观连接）不被波及：仍只读展示原角色、草稿保留、无其它角色头像 / 空白
        # 回答 / 残留加载；拒绝文案在发起方收到的 error 帧里（应用语言 key + 原角色）。
        assert errs[0]["params"]["bound"] == "dev" and errs[0]["params"]["requested"] == "research", errs[0]
        assert "'dev'" in errs[0]["message"] and "research" in errs[0]["message"], errs[0]["message"]
        page.wait_for_timeout(800)
        assert "开发助手" in page.locator("[data-testid=session-agent-icon]").get_attribute("aria-label")
        assert _composer(page).input_value() == draft, "冲突后草稿丢失"
        main = _main_text(page)
        assert "交给研究员" not in main, "冲突消息出现在转录里"
        assert page.get_by_role("button", name="停止", exact=True).count() == 0, "残留加载（停止按钮仍在）"
        assert _user_msgs(shell, sid) == [], "冲突消息被写入历史"
        assert not [m for m in shell.api(f"/api/sessions/{sid}/history")["messages"] if m.get("role") == "assistant"], "生成了空白回答"
        assert _model_log_calls(log) == 0, "冲突消息调用了模型"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P03-03", "zh-CN", "light", "1280x800", "legacy-target-rejected")

        # 运行中追加指令带冲突身份：拒绝、入队 0；合法消息由页面发送且只执行 1 次
        _composer(page).fill("合法消息P0303")
        _composer(page).press("Enter")
        page.get_by_text("开发助手的合法回答", exact=True).first.wait_for(state="visible", timeout=30_000)
        steer_out: list[dict] = []
        _ws_collect(port, sid, [{"type": "steer", "steer_id": "steer-conflict", "message": "换成研究员",
                                 "agent_id": "research"}], steer_out, threading.Event())
        serr = [e for e in steer_out if e.get("event") == "error"]
        assert serr and serr[0]["code"] == "SESSION_AGENT_LOCKED", steer_out
        page.wait_for_timeout(1_500)
        users = _user_msgs(shell, sid)
        assert len(users) == 1 and "合法消息P0303" in json.dumps(users, ensure_ascii=False), users
        assert shell.api(f"/api/sessions/{sid}")["agent_id"] == "dev"
        starts = shell.api(f"/api/sessions/{sid}/history")["messages"]
        answers = [m for m in starts if m.get("role") == "assistant" and "开发助手的合法回答" in json.dumps(m, ensure_ascii=False)]
        assert len(answers) == 1, answers
        assert page.get_by_role("button", name="停止", exact=True).count() == 0
        nav._shot(page, "P03-03", "zh-CN", "light", "1280x800", "legal-after-conflict")
    finally:
        gen.close()


# ---- P03-04 运行中复制 ---------------------------------------------------------------

P0304 = [
    {"when": "第一轮", "content": "第一轮答复"},
    {"when": "第二轮", "content": "第二轮答复"},
    {"when": "第三轮", "content": "", "tool_calls": [{"name": "bash", "args": {"command": "sleep 6", "timeout": 30}}]},
    {"when": "第三轮", "content": "第三轮答复"},
]


def _fork_from_row(page, title: str):
    row = page.get_by_text(title, exact=True).first
    row.hover()
    page.wait_for_timeout(250)
    fan = page.locator("button[aria-label^='会话操作']:visible")
    assert fan.count() == 1, fan.count()
    fan.first.click()
    item = page.get_by_role("menuitem", name="复制会话", exact=True)
    item.wait_for(state="visible", timeout=5_000)
    return item


def test_p03_04_fork_while_tool_pending_copies_only_complete_turns(tmp_path):
    nav._require_runtime()
    gen = nav._boot(tmp_path / "p03-04", settings=nav._settings("zh-CN"),
                    env={"GINNO_FAKE_LLM_SCRIPTS": json.dumps(P0304, ensure_ascii=False)})
    shell = next(gen)
    page = shell.page
    try:
        src = shell.api("/api/sessions", {"project_slug": "default", "workspace": str(tmp_path),
                                          "title": "复制源", "agent_id": "dev"})
        sid = src["id"]
        page.reload(wait_until="load")
        page.get_by_text("复制源", exact=True).first.wait_for(state="visible", timeout=30_000)
        page.get_by_text("复制源", exact=True).first.click()
        ta = _composer(page)
        ta.wait_for(state="visible", timeout=10_000)
        for text, reply in (("第一轮", "第一轮答复"), ("第二轮", "第二轮答复")):
            ta.fill(text)
            ta.press("Enter")
            page.get_by_text(reply, exact=True).first.wait_for(state="visible", timeout=30_000)
        # 第 3 轮：工具（bash sleep）等待返回期间复制
        ta.fill("第三轮")
        ta.press("Enter")
        page.get_by_text("sleep 6", exact=False).first.wait_for(state="visible", timeout=20_000)
        assert page.get_by_role("button", name="停止", exact=True).count() == 1, "第 3 轮未在运行"
        item = _fork_from_row(page, "复制源")
        before = _sessions(shell)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f"/api/sessions/{sid}/fork")) as resp:
            item.click()
        body = resp.value.json()
        assert body.get("ok") and body.get("new_id") and body.get("new_id") != sid, body
        assert body.get("partial") is True, body
        copy_id = body["new_id"]
        # 提示注明排除未完成回合
        notice = page.get_by_text("只包含已完成的回合", exact=False)
        notice.first.wait_for(state="visible", timeout=10_000)
        nav._shot(page, "P03-04", "zh-CN", "light", "1280x800", "forked-partial-notice")

        # 副本：新 sid、原 agent_id、标题可辨认、同组、只有 2 个完整回合、无工具卡
        copy = shell.api(f"/api/sessions/{copy_id}")
        assert copy["agent_id"] == "dev" and copy["id"] != sid
        assert copy["title"].startswith("复制源") and "fork from" in copy["title"], copy["title"]
        # 应用无会话 URL 路由：以副本转录出现为准
        page.get_by_text("第一轮答复", exact=True).first.wait_for(state="visible", timeout=15_000)
        assert shell.api(f"/api/sessions/{sid}")["id"] == sid  # 原会话仍在
        row = page.locator(f"[data-agent-group='dev']").get_by_text(copy["title"], exact=True)
        row.first.wait_for(state="visible", timeout=10_000)
        cusers = _user_msgs(shell, copy_id)
        assert _user_texts(shell, copy_id) == ["第一轮", "第二轮"], cusers
        cblocks = _all_blocks(shell, copy_id)
        assert not [b for b in cblocks if b.get("kind") == "tool"], "副本里有工具消息"
        copy_main = _main_text(page)
        assert "第一轮答复" in copy_main and "第二轮答复" in copy_main
        assert "第三轮" not in copy_main, copy_main[-500:]
        assert page.get_by_role("button", name="停止", exact=True).count() == 0, "副本末尾残留加载"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P03-04", "zh-CN", "light", "1280x800", "copy-opened")

        # 原会话独自完成第 3 轮
        page.get_by_text("复制源", exact=True).first.click()
        page.get_by_text("第三轮答复", exact=True).first.wait_for(state="visible", timeout=60_000)
        assert len(_user_msgs(shell, sid)) == 3
        assert len(_user_msgs(shell, copy_id)) == 2
        assert len(_sessions(shell)) == len(before) + 1
    finally:
        gen.close()


# ---- P03-05 独立另开 ---------------------------------------------------------------


def _open_draft_under(page, agent_id: str, *, reload: bool = True):
    """进入某角色的草稿。reload=False：经侧栏组名切换（草稿槽随人切换，不刷新页面）。"""
    if reload:
        _open_home(page, agent_id)
    else:
        page.locator(f"[data-agent-group-name='{agent_id}']").click()
        page.locator(f"[data-agent-home='{agent_id}']").wait_for(state="visible", timeout=10_000)
    page.get_by_role("button", name="新对话").click()
    ta = _composer(page)
    ta.wait_for(state="visible", timeout=10_000)
    return ta


def _mount_chip(page):
    return page.locator("button[title='本会话挂载的上下文文件夹']")


def test_p03_05_new_under_other_agent_is_independent_and_original_draft_restored(tmp_path):
    nav._require_runtime()
    gen = nav._boot(tmp_path / "p03-05", settings=nav._settings("zh-CN"))
    shell = next(gen)
    page = shell.page
    try:
        assert shell.api("/api/agents/writer/default", {}, "POST")["ok"]
        docs = tmp_path / "目录甲"
        docs.mkdir()
        (docs / "标记.txt").write_text("P0305 目录甲标记", encoding="utf-8")
        folder = shell.api("/api/folders", {"path": str(docs), "access": "ro"})["folder"]

        # 开发助手草稿：文本 + 附件 + 挂载目录甲
        ta = _open_draft_under(page, "dev")
        draft = "开发助手草稿P0305"
        ta.fill(draft)
        page.locator("input[type=file]").first.set_input_files(
            {"name": "草稿附件P0305.txt", "mimeType": "text/plain", "buffer": b"attachment marker"})
        page.get_by_text("草稿附件P0305.txt", exact=False).first.wait_for(state="visible", timeout=10_000)
        _mount_chip(page).click()
        quick_row = page.get_by_text(folder["name"], exact=True).last.locator("xpath=ancestor::div[2]")
        quick_row.get_by_role("button").last.click()  # 目录库快选区的「快速挂载」
        page.locator("div.fixed.inset-0.z-40").first.click()  # 点遮罩收起弹层
        page.wait_for_timeout(300)
        assert page.locator("div.fixed.inset-0.z-40").count() == 0, "挂载弹层未收起，会拦截后续点击"
        chip = _mount_chip(page)
        assert chip.inner_text().strip() == "1", chip.inner_text()

        # 从研究员名下新建：独立草稿——无原附件 / 目录 / 文本
        ta2 = _open_draft_under(page, "research", reload=False)
        assert ta2.input_value() == "", ta2.input_value()
        assert page.get_by_text("草稿附件P0305.txt", exact=False).count() == 0, "新草稿带上了原附件"
        assert _mount_chip(page).inner_text().strip() == "挂载", "新草稿带上了原挂载"
        ta2.fill("研究员新会话P0305")
        ta2.press("Enter")
        made = _wait_until(lambda: _sessions(shell), timeout=30)
        assert len(made) == 1, made
        new = made[0]
        assert new["agent_id"] == "research" and new["title"] != "开发助手草稿P0305", new
        detail = shell.api(f"/api/sessions/{new['id']}")
        assert not detail.get("context_folders") and not detail.get("primary_folder"), detail
        bound = page.locator("[data-testid=session-agent-icon]")
        bound.wait_for(state="visible", timeout=10_000)
        assert "调研助手" in bound.get_attribute("aria-label"), bound.get_attribute("aria-label")
        main = _main_text(page)
        assert "草稿附件P0305.txt" not in main and "目录甲" not in main, main[-500:]
        assert nav._overflow(page) <= 1
        nav._shot(page, "P03-05", "zh-CN", "light", "1280x800", "new-under-research")

        # 返回开发助手：草稿文本、附件、目录标签完整恢复，智能体仍是开发助手
        ta3 = _open_draft_under(page, "dev", reload=False)
        assert ta3.input_value() == draft, ta3.input_value()
        page.get_by_text("草稿附件P0305.txt", exact=False).first.wait_for(state="visible", timeout=10_000)
        assert _mount_chip(page).inner_text().strip() == "1", _mount_chip(page).inner_text()
        assert len(_sessions(shell)) == 1, "返回草稿时多建了会话"
        assert nav._overflow(page) <= 1
        nav._shot(page, "P03-05", "zh-CN", "light", "1280x800", "dev-draft-restored")
    finally:
        gen.close()
