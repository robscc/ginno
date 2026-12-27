"""聊天「记住」（记忆 P1 chat 分工，docs/memory-p1/contract.md §4.3/§5/§6/§7）。

独立 packaged UI e2e：隔离 sidecar（临时 GINNO_HOME + GINNO_FAKE_LLM=1，绝不碰 8787
与真实数据）+ 真 Chromium。断言打在确定性结果上：capture 请求体与次数、toast 文案与
条数、内联标记、落点选择的键盘路径、回源高亮；不做像素对比。

依赖（契约 §8 分组，五组已合入）：
- 客户端**始终**是真实的共享客户端 ``@/lib/api/memoryP1``（captureFromMessage / getFactStatus /
  distillHistory）；没有任何 window 级客户端替身，也没有「未合入则 skip」。
- 分两类用例：
  - **前端行为用例**（``install_routes``）：用 Playwright ``page.route`` 只拦截契约路由，按场景返回契约形状的
    CaptureResult / 错误体，断言请求体 / 次数 / toast / 内联标记 / 键盘路径；
  - **真实 API 链路用例**（``test_real_api_*``）：不拦截任何路由，请求打到隔离 sidecar 的真实路由，
    断言策略判定、错误体形状（扁平 ``{code}``）、Hindsight 落点选择与三种模式的提示。
    提炼模型是 GINNO_FAKE_LLM 的剧本模型（返回不了抽取 JSON）→ 真实链路上的写入结果恒为
    「模型不可用、未产生提案」；带模型的落库由 ``tests/unit/test_memory_p1_integration.py`` 覆盖。

不得在 tests/e2e/ 下新建 conftest.py（CLAUDE.md 红线）。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from playwright.sync_api import expect, sync_playwright

import test_packaged_ui_tasks_overview as harness
from test_packaged_ui_transcript_event_rows import save_messages

pytestmark = pytest.mark.e2e

AGENT_ID = "memchat"
AGENT_NAME = "Alfred"
TURN_ID = "turn-mem-1"
USER_TEXT = "我们团队统一用 pnpm 管理依赖，不要用 npm"
ASSISTANT_TEXT = "明白，后续所有 Node 项目我都按 pnpm 来。"

# 文案（中英各一份；按 lang 取）
TEXT = {
    "zh-CN": {
        "saved": f"已保存到 {AGENT_NAME} 的私有记忆",
        "review": "当前策略为先审：已加入待审（1 条）",
        "settings": "去设置",
        "remembered": "已记住",
        "capture_off": "记忆采集已关闭",
        "hindsight_denied": "该智能体未开启 Hindsight 写入",
        "hindsight_sent": "已发送 /remember",
    },
    "en": {
        "saved": f"Saved to the private memory of {AGENT_NAME}",
        "review": "Policy is review-first: added to review (1)",
        "settings": "Open settings",
        "remembered": "Remembered",
        "capture_off": "Memory capture is off",
        "hindsight_denied": "Hindsight writing is off for this agent",
        "hindsight_sent": "Sent /remember",
    },
}

AGENT_OK = {"ok": True, "target": "agent", "entry": {"id": "e1", "text": "x", "revision": 1}, "request_id": None}
REVIEW_FALLBACK = {
    "ok": True, "target": "review", "fallback": True, "request_id": None,
    "proposals": [{
        "id": "p1", "kind": "new", "fact_kind": "preference", "text": "统一用 pnpm", "status": "pending",
        "trigger": "chat", "confidence": 0.9, "sources": [], "related_entry_ids": [], "base_revision": 0,
        "created_at": 0, "resolved_at": None, "run_id": "r1",
    }],
}


def policy(capture_mode: str, *, capture: str, write_target: str, hindsight_write: bool, blocker: str = "") -> dict:
    return {
        "capture_mode": capture_mode, "blocker": blocker, "reason": "",
        "policy": {"capture": capture, "write_target": write_target, "hindsight_write": hindsight_write},
        "global_capture": True, "auto_distill_pool": False, "pool_threshold": 30,
    }


AUTO_SAVE = policy("auto-save", capture="auto-save", write_target="agent", hindsight_write=True)
REVIEW = policy("review", capture="auto-save", write_target="review", hindsight_write=False, blocker="write_target_review")


def wait_until(pred, *, timeout: float = 30, what: str = "条件") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.25)
    raise AssertionError(f"timeout waiting for {what}")


def _raw(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "null")


class ChatEnv:
    def __init__(self, page, port, sid, tmp_path, lang, viewport):  # noqa: D107
        self.page, self.port, self.sid, self.tmp_path = page, port, sid, tmp_path
        self.lang, self.viewport = lang, viewport
        self.t = TEXT[lang]
        self.capture_requests: list[dict] = []
        self.distill_requests: list[dict] = []

    def api(self, method: str, path: str, body: dict | None = None):
        status, data = _raw(self.port, method, path, body)
        assert status < 300, (status, data)
        return data

    def new_session(self, **body) -> str:
        """memory_mode 只能建会话时指定（无 PATCH）：Hindsight / off / 未绑定场景各建各的会话。"""
        base = {"project_slug": "default", "workspace": str(self.tmp_path / "ws"), "title": "Memory chat"}
        if body.pop("agent_id", AGENT_ID):
            base["agent_id"] = AGENT_ID
        r = self.api("POST", "/api/sessions", {**base, **body})
        return r.get("session_id") or r["id"]

    def seed(self, sid: str | None = None, turns: int = 1) -> None:
        msgs: list = []
        for i in range(1, turns + 1):
            tid = TURN_ID if i == 1 else f"turn-mem-{i}"
            msgs += [
                HumanMessage(content=USER_TEXT if i == 1 else f"第 {i} 问：{USER_TEXT}", id=tid),
                AIMessage(content=ASSISTANT_TEXT if i == 1 else f"回复 {i}", id=f"{tid}-ai"),
            ]
        save_messages(sid or self.sid, msgs)

    def open(self, sid: str | None = None) -> None:
        sid = sid or self.sid
        self.page.goto(f"http://127.0.0.1:{self.port}/", wait_until="load")
        self.page.wait_for_function('typeof window.__ginnoOpenSession === "function"')
        self.page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
        self.page.locator(f'[data-msg-id="{TURN_ID}"]').wait_for(state="visible", timeout=20_000)

    def make_unbound(self, sid: str) -> None:
        """服务端建会话必绑 agent（默认人/首位）；未绑定会话只来自旧数据 → 直接改会话索引模拟（sidecar 按 stat 失效缓存）。"""
        path = self.tmp_path / "projects" / "default" / "sessions" / "_index.json"
        items = json.loads(path.read_text(encoding="utf-8"))
        hit = [m for m in items if m.get("id") == sid]
        assert hit, sid
        hit[0]["agent_id"] = None
        path.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")

    def history_text(self) -> str:
        return json.dumps(self.api("GET", f"/api/sessions/{self.sid}/history"), ensure_ascii=False)

    def install_routes(self, *, capture: dict | tuple[int, dict], status: dict | None = None,
                       distill: dict | tuple[int, dict] | None = None) -> None:
        """前端行为用例：只拦截契约路由（客户端仍是真实共享客户端）。
        capture 给成功体或 (状态码, 错误体)；status 给 FactStatus.policy；distill 给「立即分析」的响应。"""
        page = self.page
        pol = status or AUTO_SAVE
        page.unroute("**/api/agents/*/memory/distill")
        if distill is not None:
            def on_distill(route):
                body = json.loads(route.request.post_data or "{}")
                self.distill_requests.append(body)
                if isinstance(distill, tuple):
                    code, payload = distill
                    route.fulfill(status=code, content_type="application/json", body=json.dumps(payload))
                else:
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({**distill, "request_id": body.get("request_id")}))
            page.route("**/api/agents/*/memory/distill", on_distill)
        # 可重复调用（换场景）：先撤旧拦截，保证只有本次的 handler 计数
        page.unroute("**/api/agents/*/memory/capture")
        page.unroute("**/api/agents/*/memory/status*")

        def on_capture(route):
            body = json.loads(route.request.post_data or "{}")
            self.capture_requests.append(body)
            if isinstance(capture, tuple):
                code, payload = capture
                # 两种真实形状轮流给：隔离 sidecar 是扁平 {code}，标准 FastAPI 是 {detail:{code}}（前端都要认）
                flat = len(self.capture_requests) % 2 == 1
                route.fulfill(status=code, content_type="application/json",
                              body=json.dumps(payload if flat else {"detail": payload}))
            else:
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps({**capture, "request_id": body.get("request_id")}))

        page.route("**/api/agents/*/memory/capture", on_capture)
        page.route("**/api/agents/*/memory/status*", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps({"ok": True, "status": {"policy": pol}})))

    def user_button(self, turn_id: str = TURN_ID, role: str = "user"):
        return self.page.locator(f'[data-testid="msg-remember"][data-turn-id="{turn_id}"][data-role="{role}"]')

    def toast(self, text: str):
        """toast 卡片（aria-live=polite）；行内「正在记住」也是 role=status，故不按 role 取"""
        return self.page.locator('[aria-live="polite"]').filter(has_text=text)

    def error_toast(self, text: str):
        """错误 toast（aria-live=assertive）；行内错误文案是 role=alert 但无 aria-live"""
        return self.page.locator('[aria-live="assertive"]').filter(has_text=text)

    def emit_memory_changed(self, **detail) -> None:
        self.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:memory-changed', { detail: d }))", detail)


@pytest.fixture
def chat(tmp_path, request):
    cfg = getattr(request, "param", {}) or {}
    lang, theme, viewport = cfg.get("lang", "zh-CN"), cfg.get("theme", "dark"), cfg.get("viewport", (1280, 800))
    monkeypatch = request.getfixturevalue("monkeypatch")
    settings = harness._settings()
    monkeypatch.setattr(harness, "_settings", lambda: {**settings, "language": lang})
    harness._require_runtime()
    port = harness._free_port()
    proc, log = harness._spawn(tmp_path, port)
    try:
        harness._wait_health(port)
        harness._api(port, "POST", "/api/agents", {
            "id": AGENT_ID, "name": AGENT_NAME, "description": "memory e2e", "system_prompt": "You are Alfred.",
            "color": "violet", "provider": "custom", "model": "m",
        })
        session = harness._api(port, "POST", "/api/sessions", {
            "project_slug": "default", "workspace": str(tmp_path / "ws"), "title": "Memory chat", "agent_id": AGENT_ID,
        })
        sid = session.get("session_id") or session["id"]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
            ctx.add_init_script(f"window.localStorage.setItem('ginno.language', {json.dumps(lang)});"
                                f"window.localStorage.setItem('ginno-theme', {json.dumps(theme)});")
            page = ctx.new_page()
            page.set_default_timeout(15_000)
            yield ChatEnv(page, port, sid, tmp_path, lang, viewport)
            browser.close()
    finally:
        harness._stop(proc, log)


# ── 用例 ──

MATRIX = [
    {"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)},
    {"lang": "zh-CN", "theme": "light", "viewport": (390, 760)},
    {"lang": "en", "theme": "dark", "viewport": (390, 760)},
    {"lang": "en", "theme": "light", "viewport": (1280, 800)},
]


@pytest.mark.parametrize("chat", [MATRIX[0], MATRIX[1]], indirect=True)
def test_message_actions_group_copy_remember_and_turn_id(chat: ChatEnv):
    """两个方向的气泡共用一排操作，复制正文与复制回合标识互不混淆。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK)
    chat.page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async text => { window.lastCopied = text } }
    })""")
    chat.open()
    for role, text in (("user", USER_TEXT), ("assistant", ASSISTANT_TEXT)):
        bar = chat.page.get_by_test_id("message-actions").filter(has=chat.user_button(role=role))
        expect(bar).to_be_visible()
        copy = bar.get_by_test_id("copy-message-content")
        remember = bar.get_by_test_id("msg-remember")
        trace = bar.get_by_test_id("copy-turn-id")
        expect(remember).to_be_enabled()
        expect(trace).to_have_text(f"#{TURN_ID[:8]}")
        boxes = [button.bounding_box() for button in (copy, remember, trace)]
        assert all(boxes)
        assert all(a["x"] + a["width"] <= b["x"] for a, b in zip(boxes, boxes[1:], strict=False))
        centers = [box["y"] + box["height"] / 2 for box in boxes]
        assert max(centers) - min(centers) <= 1
        copy.click()
        assert chat.page.evaluate("window.lastCopied") == text
        trace.click()
        assert chat.page.evaluate("window.lastCopied") == TURN_ID
    assert not chat.capture_requests


@pytest.mark.parametrize("chat", MATRIX, indirect=True)
def test_remember_user_message_direct_save(chat: ChatEnv):
    """原生会话 × auto-save：一次点击 = 一次 capture 请求 + 一条 toast + 一条内联标记；自己的事件回放不重复。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    btn = chat.user_button()
    expect(btn).to_be_enabled()
    expect(btn).to_have_attribute("data-mode", "auto-save")
    btn.focus()
    chat.page.keyboard.press("Enter")  # 键盘路径
    expect(chat.toast(chat.t["saved"])).to_be_visible()
    marker = chat.page.locator(f'[data-testid="msg-remembered"][data-turn-id="{TURN_ID}"]')
    expect(marker).to_have_text(chat.t["remembered"])
    assert len(chat.capture_requests) == 1
    req = chat.capture_requests[0]
    assert req["session_id"] == chat.sid and req["turn_id"] == TURN_ID and req["role"] == "user"
    assert req["request_id"].startswith("rc_")
    assert set(req) == {"session_id", "turn_id", "role", "request_id"}  # 无正文、无摘录
    # 服务端把自己的 capture 事件广播回来：不再加标记、不再弹 toast
    chat.emit_memory_changed(draft=False, action="capture", entry_id="e1", proposal_id=None,
                             session_id=chat.sid, turn_id=TURN_ID, request_id=req["request_id"])
    chat.page.wait_for_timeout(300)
    expect(chat.page.locator('[data-testid="msg-remembered"]')).to_have_count(1)
    expect(chat.toast(chat.t["saved"])).to_have_count(1)
    # 操作条 / toast 不携带消息正文（不泄露内容）
    row = chat.page.locator('[data-testid="msg-remember-row"]').first
    assert "pnpm" not in (row.inner_text() or "")
    assert "pnpm" not in (chat.toast(chat.t["saved"]).inner_text() or "")


@pytest.mark.parametrize("chat", [{"lang": "en", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_remember_assistant_message_uses_turn_of_user_row(chat: ChatEnv):
    """助手行的「记住」：turn_id 回传所属回合的用户行 id（回源契约 §6），role=assistant。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    btn = chat.page.locator('[data-testid="msg-remember"][data-role="assistant"]')
    btn.click()
    expect(chat.toast(chat.t["saved"])).to_be_visible()
    assert len(chat.capture_requests) == 1
    assert chat.capture_requests[0]["turn_id"] == TURN_ID and chat.capture_requests[0]["role"] == "assistant"
    assert "excerpt" not in chat.capture_requests[0] and "native_confirm" not in chat.capture_requests[0]
    # 标记落在该回合的用户行
    expect(chat.page.locator(f'[data-testid="msg-remembered"][data-turn-id="{TURN_ID}"]')).to_have_count(1)


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_remember_review_mode_reports_fallback_and_links_settings(chat: ChatEnv):
    """策略为先审：toast 说明是降级并带「去设置」；点击跳到该智能体的记忆设置页（实际模式提示与切换）。"""
    chat.seed()
    chat.install_routes(capture=REVIEW_FALLBACK, status=REVIEW)
    chat.open()
    expect(chat.user_button()).to_have_attribute("data-mode", "review")
    chat.user_button().click()
    toast = chat.toast(chat.t["review"])
    expect(toast).to_be_visible()
    expect(chat.page.locator("[data-testid=msg-remembered]")).to_have_count(0)
    toast.get_by_role("button", name=chat.t["settings"]).click()
    chat.page.wait_for_url(f"**/settings/agents/memory?agent={AGENT_ID}")
    assert len(chat.capture_requests) == 1


@pytest.mark.parametrize("chat", [{"lang": "en", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_remember_disabled_and_error_states(chat: ChatEnv):
    """阻断与失败：capture_off / excerpt_mismatch 以稳定 key 内联显示；行外选区不作为 excerpt。"""
    chat.seed()
    chat.install_routes(capture=(403, {"code": "capture_off", "message": "off"}))
    chat.open()
    chat.user_button().click()
    status = chat.page.locator('[data-testid="msg-remember-status"]')
    expect(status).to_have_attribute("data-error", "capture_off")
    expect(status).to_contain_text(chat.t["capture_off"])
    expect(chat.error_toast(chat.t["capture_off"])).to_have_count(1)
    assert "pnpm" not in (status.inner_text() or "")
    # 行外选区：选中助手气泡的文本后点用户行的「记住」——选区不在用户行内，不带 excerpt
    chat.page.evaluate("""() => {
      const el = document.querySelector('[data-message-bubble="assistant"]');
      const sel = window.getSelection(); sel.removeAllRanges();
      const range = document.createRange(); range.selectNodeContents(el); sel.addRange(range);
    }""")
    chat.install_routes(capture=(422, {"code": "excerpt_mismatch", "message": "mismatch"}))
    chat.user_button().click()
    expect(chat.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "excerpt_mismatch")
    assert len(chat.capture_requests) == 2 and "excerpt" not in chat.capture_requests[-1]


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_remember_with_in_row_selection_sends_excerpt(chat: ChatEnv):
    """行内选区 → excerpt（服务端 422 时按 excerpt_mismatch 提示）。"""
    chat.seed()
    chat.install_routes(capture=(422, {"code": "excerpt_mismatch", "message": "mismatch"}))
    chat.open()
    chat.page.evaluate("""() => {
      const el = document.querySelector('[data-message-bubble="user"]');
      const sel = window.getSelection(); sel.removeAllRanges();
      const range = document.createRange(); range.selectNodeContents(el); sel.addRange(range);
    }""")
    chat.user_button().click()
    expect(chat.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "excerpt_mismatch")
    assert chat.capture_requests[0]["excerpt"] == USER_TEXT


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_foreign_capture_event_marks_turn_without_toast(chat: ChatEnv):
    """自动变更通知：别的端记住的回合只打内联标记，不弹 toast；别的会话 / 非 capture 动作不标记。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    chat.emit_memory_changed(draft=False, action="capture", entry_id="e9", proposal_id=None,
                             session_id=chat.sid, turn_id=TURN_ID, request_id="other-window")
    expect(chat.page.locator('[data-testid="msg-remembered"]')).to_have_count(1)
    chat.page.wait_for_timeout(300)
    assert chat.capture_requests == []
    expect(chat.toast(chat.t["saved"])).to_have_count(0)
    chat.emit_memory_changed(draft=False, action="capture", session_id="other-session", turn_id="turn-mem-9", request_id="r")
    chat.emit_memory_changed(draft=False, action="propose", session_id=chat.sid, turn_id="turn-mem-9", request_id="r")
    chat.page.wait_for_timeout(200)
    expect(chat.page.locator('[data-testid="msg-remembered"]')).to_have_count(1)


@pytest.mark.parametrize("chat", [
    {"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)},
    {"lang": "en", "theme": "light", "viewport": (390, 760)},
], indirect=True)
def test_hindsight_session_target_choice_keyboard(chat: ChatEnv):
    """Hindsight 会话：先弹落点选择；键盘 Tab→Enter 选 Hindsight 且未授权 → 阻断；Esc 关闭；选原生 → native_confirm。"""
    chat.sid = chat.new_session(memory_mode="hindsight")
    chat.seed()
    chat.install_routes(capture=AGENT_OK, status=policy("auto-save", capture="auto-save", write_target="agent", hindsight_write=False))
    chat.open()
    btn = chat.user_button()
    btn.focus()
    chat.page.keyboard.press("Enter")
    choice = chat.page.locator('[data-testid="mem-target-choice"]')
    expect(choice).to_be_visible()
    expect(chat.page.locator('[data-testid="mem-target-native"]')).to_be_focused()
    box = choice.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= chat.viewport[0] + 1, box  # 窄屏不出视口
    assert chat.capture_requests == []  # 选落点前不发请求
    chat.page.keyboard.press("Tab")  # → Hindsight
    chat.page.keyboard.press("Enter")
    expect(chat.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "hindsight_write_denied")
    assert chat.capture_requests == []
    btn.focus()
    chat.page.keyboard.press("Enter")
    expect(choice).to_be_visible()
    chat.page.keyboard.press("Escape")
    expect(choice).to_have_count(0)
    expect(btn).to_be_focused()
    # 选原生：显式 native_confirm=true
    btn.click()
    chat.page.locator('[data-testid="mem-target-native"]').click()
    expect(chat.toast(chat.t["saved"])).to_be_visible()
    assert len(chat.capture_requests) == 1 and chat.capture_requests[0]["native_confirm"] is True


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_hindsight_target_sends_remember_command(chat: ChatEnv):
    """选 Hindsight（已授权）：走既有发送管线发一次性 `/remember <摘录>`，不直写 Hindsight。"""
    chat.sid = chat.new_session(memory_mode="hindsight")
    chat.seed()
    chat.install_routes(capture=AGENT_OK, status=policy("review", capture="auto", write_target="review", hindsight_write=True))
    chat.open()
    chat.user_button().click()
    chat.page.locator('[data-testid="mem-target-hindsight"]').click()
    expect(chat.toast(chat.t["hindsight_sent"])).to_be_visible()
    assert chat.capture_requests == []
    wait_until(lambda: "/remember " in chat.history_text(), what="/remember 消息落盘")
    assert "/remember " + USER_TEXT in chat.history_text()
    assert "pnpm" not in (chat.toast(chat.t["hindsight_sent"]).inner_text() or "")


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_locate_source_highlights_row_and_falls_back_to_latest(chat: ChatEnv):
    """回源：ginno:open-session{messageId} 高亮具体消息；找不到的消息回落到最新。"""
    chat.seed(turns=5)
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    chat.page.evaluate("""() => {
      window.__focusLatest = 0;
      window.addEventListener('ginno:focus-latest', () => { window.__focusLatest++; });
    }""")
    chat.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:open-session', { detail: d }))",
                       {"id": chat.sid, "messageId": "turn-mem-2-ai"})
    row = chat.page.locator('[data-msg-id="turn-mem-2-ai"]')
    expect(row).to_be_visible()
    wait_until(lambda: "ring-2" in (row.get_attribute("class") or ""), what="回源高亮 ring-2")
    assert chat.page.evaluate("window.__focusLatest") == 0
    chat.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:open-session', { detail: d }))",
                       {"id": chat.sid, "messageId": "ghost-not-exist"})
    wait_until(lambda: chat.page.evaluate("window.__focusLatest") == 1, what="找不到消息回落到最新")
    assert chat.page.locator('[data-testid="msg-remember"]').count() >= 1


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_blocked_sessions(chat: ChatEnv):
    """禁用处理：会话记忆 off → disabled(memory_off)；未绑定 agent → no_agent；均不发请求。"""
    chat.install_routes(capture=AGENT_OK)
    off = chat.new_session(memory_mode="off")
    chat.seed(off)
    chat.open(off)
    expect(chat.user_button()).to_be_disabled()
    expect(chat.user_button()).to_have_attribute("data-blocker", "memory_off")
    legacy = chat.new_session(title="Legacy unbound")
    chat.seed(legacy)
    chat.make_unbound(legacy)
    chat.open(legacy)
    expect(chat.user_button()).to_have_attribute("data-blocker", "no_agent")
    expect(chat.user_button()).to_be_disabled()
    chat.user_button().click(force=True)  # disabled：点击不触发请求
    assert chat.capture_requests == []


@pytest.mark.parametrize("chat", [{"lang": "en", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_real_shared_client(chat: ChatEnv):
    """真实共享客户端：不注入替身，不 skip；按钮可用即证明 captureFromMessage 已接入。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    btn = chat.user_button()
    expect(btn).to_be_attached()
    assert btn.get_attribute("data-blocker") != "unavailable", "captureFromMessage 未接入 @/lib/api/memoryP1"
    btn.click()
    expect(chat.toast(chat.t["saved"])).to_be_visible()
    assert len(chat.capture_requests) == 1
    assert chat.page.evaluate("typeof window.__ginnoRememberClient") == "undefined"


PROPOSAL_NEW = {
    "id": "p1", "kind": "new", "fact_kind": "preference", "text": "统一用 pnpm", "status": "pending", "trigger": "history",
    "confidence": 0.9, "sources": [], "related_entry_ids": [], "base_revision": 0, "created_at": 0, "resolved_at": None, "run_id": "r",
}
DISTILL_OK = {"ok": True, "run_id": "r", "trigger": "history", "samples": 1, "proposals": [PROPOSAL_NEW], "skipped": "", "reused": False}
DISTILL_MODEL_DOWN = {"ok": True, "run_id": "", "trigger": "history", "samples": 1, "proposals": [],
                      "skipped": "model_unavailable", "reused": False}


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_chat_has_both_entries_remember_and_analyze(chat: ChatEnv):
    """聊天同时有两个入口：单条「记住」+ 当前会话「立即分析」（trigger=history、只含本会话）。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK, distill=DISTILL_OK)
    chat.open()
    expect(chat.page.locator('[data-testid="msg-analyze-session"]')).to_be_visible()
    expect(chat.user_button()).to_be_visible()
    chat.page.locator('[data-testid="msg-analyze-session-btn"]').click()
    expect(chat.toast("已分析当前会话：1 条进入待审")).to_be_visible()
    assert len(chat.distill_requests) == 1
    assert chat.distill_requests[0]["trigger"] == "history" and chat.distill_requests[0]["session_ids"] == [chat.sid]
    assert chat.distill_requests[0]["request_id"].startswith("rc_")
    # 自动变更通知（propose）：对应回合打「已加入待审」，不是「已记住」，也不弹 toast
    chat.emit_memory_changed(draft=True, action="propose", proposal_id="p1", session_id=chat.sid, turn_id=TURN_ID, request_id="other")
    pending = chat.page.locator(f'[data-testid="msg-remember-pending"][data-turn-id="{TURN_ID}"]')
    expect(pending).to_have_text("已加入待审")
    expect(chat.page.locator('[data-testid="msg-remembered"]')).to_have_count(0)


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_analyze_failure_is_not_reported_as_success(chat: ChatEnv):
    """提炼失败（模型不可用）不报成功；被策略拒绝时给出原因并带「去设置」。"""
    chat.seed()
    chat.install_routes(capture=AGENT_OK, distill=DISTILL_MODEL_DOWN)
    chat.open()
    chat.page.locator('[data-testid="msg-analyze-session-btn"]').click()
    expect(chat.toast("分析没有完成：模型暂时不可用，请稍后再试")).to_be_visible()
    expect(chat.page.locator('[aria-live="polite"]').filter(has_text="进入待审")).to_have_count(0)
    expect(chat.page.locator('[data-testid="msg-remember-pending"]')).to_have_count(0)
    chat.install_routes(capture=AGENT_OK, distill=(403, {"code": "capture_off", "message": "off"}))
    chat.page.locator('[data-testid="msg-analyze-session-btn"]').click()
    box = chat.page.locator('[aria-live="assertive"]').filter(has_text=chat.t["capture_off"])
    expect(box).to_be_visible()
    expect(box.get_by_role("button", name=chat.t["settings"])).to_be_visible()


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_locate_missing_source_says_so(chat: ChatEnv):
    """回源到已不存在的消息：回落到最新，并明确提示「这不是原始来源」；存在的消息不出该提示。"""
    chat.seed(turns=3)
    chat.install_routes(capture=AGENT_OK)
    chat.open()
    chat.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:open-session', { detail: d }))",
                       {"id": chat.sid, "messageId": "turn-mem-2"})
    expect(chat.page.locator('[data-msg-id="turn-mem-2"]')).to_be_visible()
    notice = chat.page.locator('[aria-live="polite"]').filter(has_text="原始消息已不在历史中")
    expect(notice).to_have_count(0)
    chat.page.evaluate("d => window.dispatchEvent(new CustomEvent('ginno:open-session', { detail: d }))",
                       {"id": chat.sid, "messageId": "compacted-away"})
    expect(notice).to_be_visible()
    assert "不是该记忆的原始来源" in (notice.inner_text() or "")
    wait_until(lambda: "ring-2" in (chat.page.locator(f'[data-msg-id="{TURN_ID}"]').get_attribute("class") or "")
               or chat.page.locator(f'[data-msg-id="{TURN_ID}"]').is_visible(), what="回落到最新消息")


# ── 真实 API 链路（不拦截任何路由；模型为 GINNO_FAKE_LLM 剧本模型）──


def _set_policy(chat: ChatEnv, capture: str, write_target: str) -> None:
    chat.api("PUT", f"/api/agents/{AGENT_ID}", {"memory_policy": {"capture": capture, "write_target": write_target}})


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_real_api_policy_modes_drive_hints_and_switch(chat: ChatEnv):
    """真实 GET /memory/status：三种模式（自动保存 / 自动采集先审 / 仅显式）下按钮提示与可用性随策略切换。"""
    chat.seed()
    chat.open()
    btn = chat.user_button()
    expect(btn).to_have_attribute("data-mode", "auto-save")
    _set_policy(chat, "auto", "review")
    chat.open()
    expect(chat.user_button()).to_have_attribute("data-mode", "review")
    assert "先进待审" in (btn.get_attribute("title") or "")
    _set_policy(chat, "auto-save", "agent")
    chat.open()                                                          # 重开会话 → 重新取策略
    expect(chat.user_button()).to_have_attribute("data-mode", "auto-save", timeout=20_000)
    assert "直接保存" in (chat.user_button().get_attribute("title") or "")
    _set_policy(chat, "off", "review")
    chat.open()
    expect(chat.user_button()).to_have_attribute("data-mode", "off", timeout=20_000)
    assert "采集已关闭" in (chat.user_button().get_attribute("title") or "")
    status = chat.api("GET", f"/api/agents/{AGENT_ID}/memory/status")["status"]
    assert status["policy"]["capture_mode"] == "off" and status["policy"]["blocker"] == "policy_capture_off"
    assert status["hindsight"]["auto_write"] is False
    # 仅显式：点「记住」与「立即分析」都被真实路由拒绝（扁平错误体 {code}），提示带「去设置」
    box = chat.error_toast(chat.t["capture_off"])
    settings = box.get_by_role("button", name=chat.t["settings"])
    chat.user_button().click()
    expect(chat.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "capture_off")
    expect(settings).to_be_visible()
    # 两个操作的错误提示同名，先等第一条退场，避免旧提示让第二次检查误过或匹配两条。
    box.get_by_role("button", name="关闭", exact=True).click()
    expect(box).to_have_count(0)
    with chat.page.expect_response(f"**/api/agents/{AGENT_ID}/memory/distill") as distill:
        chat.page.locator('[data-testid="msg-analyze-session-btn"]').click()
    assert distill.value.status == 403 and distill.value.json()["code"] == "capture_off"
    expect(settings).to_be_visible()
    assert chat.api("GET", f"/api/agents/{AGENT_ID}/memories")["total"] == 0
    _set_policy(chat, "auto", "review")


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_real_api_hindsight_choice_then_native_and_error_shapes(chat: ChatEnv):
    """真实链路：Hindsight 会话先弹落点（409 hindsight_choose_target）；选原生后走真实 capture；
    错误体是扁平 {code}；找不到的回合 404 turn_not_found；没有证据的写入不产生条目。"""
    chat.sid = chat.new_session(memory_mode="hindsight")
    chat.seed()
    chat.open()
    chat.user_button().click()
    expect(chat.page.locator('[data-testid="mem-target-choice"]')).to_be_visible()   # 真实 409 → 前端弹选择
    chat.page.locator('[data-testid="mem-target-native"]').click()
    # 真实 capture：模型是剧本模型 → 提炼不可用 → 先审落点、0 提案（不报成功、不直写）
    expect(chat.page.locator('[data-testid="msg-remember-status"], [aria-live="polite"]').first).to_be_visible(timeout=20_000)
    assert "已保存到" not in chat.page.locator("body").inner_text()
    expect(chat.page.locator('[data-testid="msg-remembered"]')).to_have_count(0)
    assert chat.api("GET", f"/api/agents/{AGENT_ID}/memories")["total"] == 0
    # 真实错误体：扁平 {code, message}，与前端 errorKeyOf 的 body.code 分支一致
    native = chat.new_session(title="Native shapes")
    chat.seed(native)
    status, body = _raw(chat.port, "POST", f"/api/agents/{AGENT_ID}/memory/capture",
                        {"session_id": native, "turn_id": "no-such-turn", "role": "user"})
    assert status == 404 and body["code"] == "turn_not_found", body
    status, body = _raw(chat.port, "POST", f"/api/agents/{AGENT_ID}/memory/capture",
                        {"session_id": chat.sid, "turn_id": TURN_ID, "role": "user"})
    assert status == 409 and body["code"] == "hindsight_choose_target" and body["targets"] == ["native", "hindsight"], body
    status, body = _raw(chat.port, "POST", f"/api/agents/{AGENT_ID}/memory/capture",
                        {"session_id": "not-a-session", "turn_id": TURN_ID, "role": "user"})
    assert status == 404 and body["code"] == "session_not_found", body
    status, body = _raw(chat.port, "POST", f"/api/agents/{AGENT_ID}/memory/distill",
                        {"trigger": "history", "session_ids": [chat.sid]})
    assert status == 200 and body["skipped_session_ids"] == [chat.sid] and body["proposals"] == [], body   # Hindsight 会话不进原生提炼
    # Hindsight 方向：未授权写入 → 前端在发送前拦下
    chat.user_button().click()
    chat.page.locator('[data-testid="mem-target-hindsight"]').click()
    expect(chat.page.locator('[data-testid="msg-remember-status"]')).to_have_attribute("data-error", "hindsight_write_denied")
    assert "/remember" not in chat.history_text()


@pytest.mark.parametrize("chat", [{"lang": "zh-CN", "theme": "dark", "viewport": (1280, 800)}], indirect=True)
def test_real_api_session_memory_off_blocks_both_entries(chat: ChatEnv):
    """会话记忆 off：真实 status/会话元数据让两个入口都禁用，零请求。"""
    off = chat.new_session(memory_mode="off")
    chat.seed(off)
    chat.open(off)
    expect(chat.user_button()).to_have_attribute("data-blocker", "memory_off")
    expect(chat.page.locator('[data-testid="msg-analyze-session-btn"]')).to_be_disabled()
    chat.page.locator('[data-testid="msg-analyze-session-btn"]').click(force=True)
    assert chat.api("GET", f"/api/agents/{AGENT_ID}/memory/changes")["changes"] == []
