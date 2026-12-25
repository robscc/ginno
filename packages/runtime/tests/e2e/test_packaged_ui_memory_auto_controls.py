"""全自动记忆的产品化控制面（2026-12-19）—— 打包 UI 验收。

设置 → 智能体 → 记忆（``/settings/agents/memory?agent=dev``）顶部是「全自动记忆」卡：
一个开关（``mem-auto-switch``，role=switch）直接保存策略两字段（capture / write_target），下面如实显示
真实模式与生效限制；变更记录里后台自动保存的行可回源、可撤销；Hindsight 会话可由用户切到原生。

用隔离 sidecar（临时 GINNO_HOME + GINNO_FAKE_LLM=1，绝不碰 8787 与真实数据）。断言全部打在确定性的
服务端状态上（``GET /api/agents/dev`` 的策略、条目数、变更记录），不做视觉或时序类检查；窄屏 / 暗色 /
键盘只验证「可操作 + 主题确实切换」。缺组件 / 缺路由一律**严格失败**（skip 会把回归藏成「没跑」）。
"""

from __future__ import annotations

import json
import time

import pytest
from playwright.sync_api import expect
from test_packaged_ui_memory_p1_panel import _raw, _p1_ready, _wait_idle  # noqa: F401 — 同一套夹具辅助
from test_packaged_ui_transcript_event_rows import app  # noqa: F401

pytestmark = pytest.mark.e2e

AGENT = "/api/agents/dev"
MEM = f"{AGENT}/memories"
P1 = f"{AGENT}/memory"


def _set_knowledge(home, **patch) -> None:
    """直接写隔离 GINNO_HOME 的 settings.json（与 test_memory_capture._set_knowledge 同一做法；总闸只有文件这一个来源）。"""
    path = home / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    settings["knowledge"] = {**(settings.get("knowledge") or {}), **patch}
    path.write_text(json.dumps(settings), encoding="utf-8")


def _policy(port: int) -> dict:
    return _raw(port, "GET", AGENT)[1]["memory_policy"]


def _auto_card(page, port, boundary="记忆边界"):
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
    page.get_by_test_id("agent-memory-panel").get_by_role("button", name=boundary).click()
    panel = page.get_by_test_id("mem-p1-panel")
    panel.wait_for(state="visible", timeout=8_000)
    if panel.get_attribute("data-unavailable") == "true":
        pytest.fail(f"面板报告 runtime 不支持记忆 P1：GET {P1}/status → {_raw(port, 'GET', f'{P1}/status')[0]}")
    card = panel.get_by_test_id("mem-auto-card")
    card.wait_for(state="visible", timeout=15_000)
    return panel, card


def _toggle(port: int, on: bool) -> None:
    """把策略放到指定状态（走服务端，不经过 UI），便于每个用例从确定性的起点开始。"""
    _raw(port, "PUT", AGENT, {"memory_policy": {"capture": "auto-save" if on else "auto",
                                                 "write_target": "agent" if on else "review"}})


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_auto_switch_saves_two_fields_and_shows_real_mode(app):  # noqa: F811
    page, port, _sid = app
    if not _p1_ready(port):
        pytest.fail("P1 路由未就绪")
    # 新装：默认全自动（auto-save × agent）
    assert (_policy(port)["capture"], _policy(port)["write_target"]) == ("auto-save", "agent")
    panel, card = _auto_card(page, port)
    _wait_idle(page)
    switch = card.get_by_test_id("mem-auto-switch")
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(card).to_have_attribute("data-mode", "auto-save")
    expect(card.get_by_test_id("mem-auto-effective")).to_have_attribute("data-mismatch", "false")
    expect(card.get_by_test_id("mem-auto-effective-mode")).to_have_text("自动保存")
    expect(card.get_by_test_id("mem-auto-enable")).to_have_count(0)
    expect(card.get_by_test_id("mem-auto-blocked")).to_have_count(0)
    # 生效限制写清楚：个人会话 / 全局开关 / 样本池阈值 / Hindsight 边界
    for tid in ("mem-auto-limit-personal", "mem-auto-limit-global", "mem-auto-limit-pool", "mem-auto-limit-hindsight", "mem-auto-manual-note"):
        expect(card.get_by_test_id(tid)).to_be_visible()
    assert "Hindsight" in card.get_by_test_id("mem-auto-limit-hindsight").inner_text()

    # 关：一次点击 → 一次 PUT 两字段（其余策略键不动）→ 开关 = 服务端已保存的值
    before = _policy(port)
    puts: list[tuple[str, str]] = []
    page.on("request", lambda r: puts.append((r.method, r.url)) if r.method == "PUT" and r.url.endswith(AGENT) else None)
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "false", timeout=8_000)
    expect(card.get_by_test_id("mem-auto-enable")).to_be_visible()
    after = _policy(port)
    assert (after["capture"], after["write_target"]) == ("auto", "review")
    assert {k: v for k, v in after.items() if k not in ("capture", "write_target")} == {
        k: v for k, v in before.items() if k not in ("capture", "write_target")}
    assert puts == [("PUT", f"http://127.0.0.1:{port}{AGENT}")], puts
    # 关着时真实模式照实显示：先审后存（不是「全自动」），且不弹「开了没生效」
    expect(card.get_by_test_id("mem-auto-effective-mode")).to_have_text("先审后存")
    expect(card.get_by_test_id("mem-auto-blocked")).to_have_count(0)
    # 上方「记忆边界」里的两个下拉同步成服务端策略（同一个来源）
    expect(page.get_by_test_id("mem-capture")).to_have_value("auto")
    expect(page.get_by_test_id("mem-write-target")).to_have_value("review")

    # 一键启用：同样的一次 PUT，回到 auto-save × agent
    puts.clear()
    card.get_by_test_id("mem-auto-enable").click()
    expect(switch).to_have_attribute("aria-checked", "true", timeout=8_000)
    assert (_policy(port)["capture"], _policy(port)["write_target"]) == ("auto-save", "agent")
    assert len(puts) == 1, puts
    expect(page.get_by_test_id("mem-capture")).to_have_value("auto-save")
    expect(page.get_by_test_id("mem-write-target")).to_have_value("agent")


@pytest.mark.parametrize("app", ["en"], indirect=True)
def test_auto_switch_reports_when_enabled_but_not_effective(app, tmp_path):  # noqa: F811
    """老用户：全局采集总闸关着 → 开关开着也不保存；面板如实说明（开关 ≠ 实际）。"""
    page, port, _sid = app
    _toggle(port, True)
    _set_knowledge(tmp_path, capture=False)

    _panel, card = _auto_card(page, port, "Memory boundaries")
    _wait_idle(page)
    expect(card.get_by_test_id("mem-auto-switch")).to_have_attribute("aria-checked", "true")
    expect(card.get_by_test_id("mem-auto-effective")).to_have_attribute("data-mismatch", "true")
    expect(card.get_by_test_id("mem-auto-blocked")).to_contain_text("global memory switch is off")
    assert _raw(port, "GET", f"{P1}/status")[1]["status"]["policy"]["capture_mode"] == "off"
    _toggle(port, False)


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_auto_saved_change_row_has_origin_counts_sources_and_undo(app, tmp_path):  # noqa: F811
    page, port, sid = app
    # 夹具：一条自动落库的条目 + 一条 auto_saved 变更记录 + 撤销所需的侧车（p1_core.automate_turns 落库时的三件套），
    # 直接按契约落盘（与真实 automate_turns 写出的形状一致：一条记录 = 一个条目、trigger=automatic）
    entry = _raw(port, "POST", MEM, {"text": "DEV-AUTO-用户希望周报用表格"})[1]["entry"]
    p1 = tmp_path / "agents" / "dev" / ".memory" / "p1"
    p1.mkdir(parents=True, exist_ok=True)
    (p1 / "entries.json").write_text(json.dumps({entry["id"]: {"kind": "preference", "state": "effective", "origin": "automatic",
                                                                 "run_id": "run_auto", "sources": [
                                                                     {"session_id": sid, "turn_id": "DEV-U1", "message_id": "DEV-U1",
                                                                      "role": "user", "excerpt": "DEV-以后周报都用表格"}]}}, ensure_ascii=False),
                                     encoding="utf-8")
    (p1 / "changes.jsonl").write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in [
        {"id": "chg_seed", "agent_id": "dev", "at": time.time(), "action": "auto_saved", "entry_id": entry["id"], "proposal_id": None,
         "session_id": sid, "detail": "automatic idle saved 1 pending 0", "request_id": "auto:run_auto", "trigger": "automatic",
         "run_id": "run_auto", "entry_ids": [entry["id"]], "saved_count": 1, "pending_count": 0, "undo_of": None},
    ]), encoding="utf-8")
    (p1 / "auto-saved.json").write_text(json.dumps({"chg_seed": {
        "entry_id": entry["id"], "proposal_id": None, "kind": "save", "text": entry["text"], "prev_text": "",
        "revision": entry["revision"], "trigger": "automatic", "run_id": "run_auto", "at": time.time(), "undone": False,
    }}, ensure_ascii=False), encoding="utf-8")

    panel, _card = _auto_card(page, port)
    page.get_by_role("button", name="变更记录", exact=True).click()
    row = panel.locator('[data-testid="mem-changes"] [data-action="auto_saved"]')
    row.wait_for(state="visible", timeout=15_000)
    expect(row).to_have_attribute("data-change-id", "chg_seed")
    expect(row).to_have_attribute("data-trigger", "automatic")
    expect(row).to_have_attribute("data-run-id", "run_auto")
    expect(row.get_by_test_id("mem-change-origin")).to_have_text("后台自动")
    expect(row.get_by_test_id("mem-change-auto-counts")).to_have_attribute("data-saved", "1")
    expect(row.get_by_test_id("mem-change-auto-counts")).to_contain_text("后台自动保存的记忆")
    assert "周报" not in row.inner_text()                              # 记录不带记忆正文
    # 回源：展开来源 → 用户原话 + 跳转按钮（定位参数带会话 id / 消息 id）
    row.get_by_test_id("mem-change-sources-toggle").click()
    src = row.get_by_test_id("mem-source")
    expect(src).to_have_attribute("data-session-id", sid)
    expect(src).to_have_attribute("data-message-id", "DEV-U1")
    expect(src).to_contain_text("DEV-以后周报都用表格")

    # 撤销：确认一次 → 条目删除（墓碑）→ 行标「已撤销」+ 撤销记录；同一条不再给撤销按钮
    undo = row.get_by_test_id("mem-change-undo")
    expect(undo).to_be_visible()
    undo.click()
    page.get_by_role("dialog").get_by_role("button", name="撤销").click()
    expect(row.get_by_test_id("mem-change-undone")).to_be_visible(timeout=10_000)
    expect(panel.locator('[data-testid="mem-changes"] [data-action="undo_auto_saved"]')).to_have_count(1)
    expect(row.get_by_test_id("mem-change-undo")).to_have_count(0)
    changes = _raw(port, "GET", f"{P1}/changes")[1]["changes"]
    undone = next(c for c in changes if c["action"] == "undo_auto_saved")
    assert undone["undo_of"] == "chg_seed" and undone["entry_ids"] == [entry["id"]]
    assert all(e["id"] != entry["id"] for e in _raw(port, "GET", MEM + "?limit=200")[1]["entries"])
    expect(panel.get_by_test_id("mem-p1-notice")).to_contain_text("已撤销自动保存：1 条")
    # 再撤销同一条：服务端幂等（reused），不会出现第二条撤销记录，面板也不再给撤销按钮
    again = _raw(port, "POST", f"{P1}/changes/chg_seed/undo", {"request_id": "undo-again"})
    assert again[0] == 200 and again[1]["reused"] is True and again[1]["action"] == "none"
    assert len([c for c in _raw(port, "GET", f"{P1}/changes")[1]["changes"] if c["action"] == "undo_auto_saved"]) == 1


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_hindsight_session_can_be_switched_to_native_by_the_user(app, tmp_path):  # noqa: F811
    page, port, _sid = app
    _toggle(port, False)
    status, hind = _raw(port, "POST", "/api/sessions", {"project_slug": "default", "workspace": str(tmp_path), "agent_id": "dev",
                                                         "title": "DEV-HINDSIGHT-会话", "memory_mode": "hindsight"})
    if status != 200 or "id" not in hind:
        pytest.fail(f"建 Hindsight 会话失败：{status} {hind}")
    hid = hind["id"]
    if _raw(port, "GET", f"/api/sessions/{hid}")[1].get("agent_id") != "dev":
        # 会话默认归属首个智能体；夹具保证是 dev，否则把它绑过去
        status, _ = _raw(port, "PATCH", f"/api/sessions/{hid}", {"agent_id": "dev"})
        assert status == 200, status
    panel, _card = _auto_card(page, port)
    page.get_by_role("button", name="待审核").click()
    row = panel.locator(f'[data-testid="mem-history-session"][data-session-id="{hid}"]')
    row.wait_for(state="visible", timeout=15_000)
    assert "Hindsight" in row.inner_text()                             # 边界说明：项目库，不自动双写
    btn = row.get_by_test_id("mem-hindsight-switch-native")
    expect(btn).to_be_visible()
    expect(row.get_by_test_id("mem-history-check")).to_be_disabled()  # Hindsight 会话不参与原生提炼
    btn.click()
    expect(row.get_by_test_id("mem-hindsight-switched")).to_be_visible(timeout=10_000)
    meta = _raw(port, "GET", f"/api/sessions/{hid}")[1]
    assert meta["memory_mode"] == "native"
    # 切换后历史列表刷新：该会话不再是 Hindsight 阻断行（新会话 0 回合，仍不可勾选属正常）
    expect(row.get_by_test_id("mem-hindsight-switch-native")).to_have_count(0)
    expect(row).not_to_contain_text("Hindsight")
    rows = _raw(port, "GET", f"{P1}/history/sessions")[1]["sessions"]
    assert next(r for r in rows if r["session_id"] == hid)["capture_blocker"] == ""


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_auto_switch_works_with_keyboard_narrow_and_dark(app):  # noqa: F811
    page, port, _sid = app
    _toggle(port, False)
    panel, card = _auto_card(page, port)
    _wait_idle(page)
    # 键盘：Tab 到开关后空格翻转（原生 button，role=switch）
    switch = card.get_by_test_id("mem-auto-switch")
    switch.focus()
    expect(switch).to_be_focused()
    page.keyboard.press("Space")
    expect(switch).to_have_attribute("aria-checked", "true", timeout=8_000)
    assert _policy(port)["capture"] == "auto-save"
    switch.focus()                                                     # 保存期间按钮禁用会丢焦点：重新聚焦再翻回
    page.keyboard.press("Enter")
    expect(switch).to_have_attribute("aria-checked", "false", timeout=8_000)
    assert _policy(port)["write_target"] == "review"

    # 窄屏：开关仍可见可点，卡片不超出视口
    page.set_viewport_size({"width": 360, "height": 800})
    expect(switch).to_be_visible()
    box = card.bounding_box()
    assert box and box["width"] <= 360, box
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true", timeout=8_000)

    # 深浅色：主题确实切换（文字颜色随配色变化，且不是透明）。
    # 前端 watchTheme() 靠 matchMedia 的 change 事件异步套 ``html.light`` class；emulate_media 返回时
    # matchMedia 已翻转但监听器还没跑——同步读色会读到旧的浅色值（light == dark 假失败）。
    # 先等 html 的 color-scheme 真的变了再取色：走真实主题链路，不手改 class。
    hint = card.get_by_test_id("mem-auto-hint")
    root = page.locator("html")
    expect(root).to_have_css("color-scheme", "light")
    light = hint.evaluate("el => getComputedStyle(el).color")
    page.emulate_media(color_scheme="dark")
    expect(root).to_have_css("color-scheme", "dark")
    dark = hint.evaluate("el => getComputedStyle(el).color")
    assert light != dark and "0, 0, 0, 0" not in dark, (light, dark)
    # 切回浅色同样要真的回去（来回都走通才算主题切换正常）
    page.emulate_media(color_scheme="light")
    expect(root).to_have_css("color-scheme", "light")
    assert hint.evaluate("el => getComputedStyle(el).color") == light
    _toggle(port, True)
