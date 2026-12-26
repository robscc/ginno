"""Agent memory P1 panel — 状态 / 提案审核 / 变更记录 / 历史多选提炼 / 自动策略 / 回源（contract v1，panel 组）。

打包 UI 验收：Settings → 记忆 → 深链 ``/settings/agents/memory?agent=dev`` 挂载
``<AgentMemoryPanel>``，其下追加 ``<MemoryP1Panel>``（``[data-testid="mem-p1-panel"]``）。
用隔离 sidecar（临时 GINNO_HOME + GINNO_FAKE_LLM=1，绝不碰 8787 与真实数据），断言打在确定性的
服务端状态上（条目数 / revision / 配置值 / 变更记录 / 事件 detail），不做视觉或时序类检查。

前置（docs/memory-p1/contract.md §8）：P1 路由与面板已由五组实现并合入——缺路由 / 缺组件一律
**严格失败**（不再 skip）：skip 会把回归藏成「没跑」。
侧车夹具直接按契约的数据目录落盘（``agents/dev/.memory/p1/*.json``），不改任何运行时文件。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest
from playwright.sync_api import expect
from test_packaged_ui_transcript_event_rows import app  # noqa: F401

pytestmark = pytest.mark.e2e

MEM = "/api/agents/dev/memories"
P1 = "/api/agents/dev/memory"


def _raw(port: int, method: str, path: str, body=None, headers: dict | None = None):
    """(status, 解析后的 JSON 或原文)——404 / 412 等错误体也要读。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:  # noqa: BLE001
            return e.code, raw


def _p1_ready(port: int) -> bool:
    status, body = _raw(port, "GET", f"{P1}/status")
    return status == 200 and isinstance(body, dict) and body.get("ok") is True


def _panel(page, port, boundary="记忆边界"):
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
    page.get_by_test_id("agent-memory-panel").get_by_role("button", name=boundary).click()
    panel = page.get_by_test_id("mem-p1-panel")
    try:
        panel.wait_for(state="visible", timeout=8_000)
    except Exception:  # noqa: BLE001 — playwright TimeoutError：面板未挂载 = 回归
        pytest.fail("MemoryP1Panel 未挂载到 /settings/agents/memory?agent=<id>（AgentMemoryPanel 应渲染 <MemoryP1Panel>）")
    expect(panel).to_have_attribute("data-agent-id", "dev")
    if panel.get_attribute("data-unavailable") == "true":
        pytest.fail(f"面板报告 runtime 不支持记忆 P1（mem-p1-unavailable）：GET {P1}/status 应为 200，"
                    f"实际 {_raw(port, 'GET', f'{P1}/status')[0]}")
    return panel


def _wait_idle(page):
    """所有分区离开 loading：status 卡出现即视为首轮加载完成。"""
    page.get_by_test_id("mem-capture-mode").wait_for(state="visible", timeout=15_000)


def _seed_p1(tmp_path, *, proposals: list[dict], runs: dict | None = None, changes: list[dict] | None = None) -> None:
    p1 = tmp_path / "agents" / "dev" / ".memory" / "p1"
    p1.mkdir(parents=True, exist_ok=True)
    (p1 / "proposals.json").write_text(json.dumps({p["id"]: p for p in proposals}, ensure_ascii=False), encoding="utf-8")
    if runs is not None:
        (p1 / "runs.json").write_text(json.dumps(runs, ensure_ascii=False), encoding="utf-8")
    if changes is not None:
        (p1 / "changes.jsonl").write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in changes), encoding="utf-8")


def _proposal(pid: str, kind: str, *, text: str, related: list[str] | None = None, base_revision: int = 1,
              trigger: str = "history", sources: list[dict] | None = None) -> dict:
    now = time.time()
    return {
        "id": pid, "agent_id": "dev", "kind": kind, "fact_kind": "preference", "text": text, "status": "pending",
        "trigger": trigger, "confidence": 0.9, "sources": sources or [], "related_entry_ids": related or [],
        "base_revision": base_revision, "created_at": now, "resolved_at": None, "run_id": "run_seed",
    }


def _entries(port: int) -> list[dict]:
    return _raw(port, "GET", MEM + "?limit=200")[1]["entries"]


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_memory_p1_panel_status_review_sources_history_config(app, request, tmp_path):  # noqa: F811
    page, port, _sid = app
    if not _p1_ready(port):
        pytest.fail(f"P1 路由未就绪：GET {P1}/status 返回 {_raw(port, 'GET', f'{P1}/status')[0]}")

    # 夹具：一条既有条目（冲突目标）+ 两条待审提案（new / conflict）+ 一次未 skipped 的 idle 运行 + 一条变更记录
    old = _raw(port, "POST", MEM, {"text": "DEV-OLD-喜欢先列清单再动手"})[1]["entry"]
    old_rev = _raw(port, "GET", MEM)[1]["revision"]
    src = {"session_id": _sid, "turn_id": "DEV-TURN-1", "message_id": "DEV-MSG-1", "role": "user", "excerpt": "DEV-原文片段"}
    _seed_p1(tmp_path,
             proposals=[
                 _proposal("p_new", "new", text="DEV-NEW-偏好 Vitest 先于 e2e", base_revision=old_rev, sources=[src]),
                 _proposal("p_conf", "conflict", text="DEV-CONF-偏好先动手再列清单", related=[old["id"]], base_revision=old_rev),
             ],
             runs={"idle:dev:1": {"run_id": "run_seed", "at": time.time(), "trigger": "idle", "samples": 4,
                                 "proposal_ids": ["p_new", "p_conf"], "skipped": ""}},
             changes=[{"id": "c_seed", "agent_id": "dev", "at": time.time(), "action": "propose", "entry_id": None,
                       "proposal_id": "p_new", "session_id": _sid, "detail": "DEV-CHANGE-SEED", "request_id": None}])

    panel = _panel(page, port)
    _wait_idle(page)

    # 1. 状态卡：实际采集模式有值；计数与服务端对账；上次提炼 data-trigger=idle；变更记录行 data-action
    status_before = _raw(port, "GET", f"{P1}/status")[1]["status"]
    mode = panel.get_by_test_id("mem-capture-mode")
    expect(mode).to_be_visible(timeout=5_000)
    assert mode.get_attribute("data-mode") in {"off", "review", "auto-save"}
    assert mode.get_attribute("data-mode") == status_before["policy"]["capture_mode"]
    status = _raw(port, "GET", f"{P1}/status")[1]["status"]
    counts = panel.get_by_test_id("mem-fact-counts")
    expect(counts).to_have_attribute("data-effective", str(status["counts"]["effective"]))
    expect(counts).to_have_attribute("data-pending", "2")
    expect(panel.get_by_test_id("mem-last-distill")).to_have_attribute("data-trigger", "idle")
    page.get_by_role("button", name="变更记录", exact=True).click()
    expect(panel.get_by_test_id("mem-changes")).to_be_visible()
    expect(panel.get_by_test_id("mem-changes").locator('[data-action="propose"]')).to_have_count(1)
    page.get_by_role("button", name="待审核").click()

    # 2. 提案卡：new 有 accept、conflict 没有 accept（必须人工取代/合并/拒绝）；来源按钮带定位参数
    new_card = panel.locator('[data-testid="mem-proposal"][data-proposal-id="p_new"]')
    expect(new_card).to_have_attribute("data-proposal-id", "p_new")
    conf = panel.locator('[data-testid="mem-proposal"][data-proposal-id="p_conf"]')
    expect(conf).to_have_attribute("data-kind", "conflict")
    expect(conf.get_by_test_id("mem-proposal-accept")).to_have_count(0)
    expect(conf.get_by_test_id("mem-proposal-supersede")).to_be_visible()
    expect(conf.get_by_test_id("mem-proposal-target")).to_have_value(old["id"])
    expect(new_card.get_by_test_id("mem-proposal-text")).to_have_count(0)
    target = new_card.get_by_test_id("mem-proposal-target")
    expect(target).to_have_count(0)
    source = panel.locator('[data-testid="mem-proposal"][data-proposal-id="p_new"] [data-testid="mem-source"]')
    expect(source).to_be_hidden()
    new_card.get_by_test_id("mem-proposal-details").click()
    expect(source).to_be_visible()
    expect(source).to_have_attribute("data-session-id", _sid)
    expect(source).to_have_attribute("data-message-id", "DEV-MSG-1")
    toggle = new_card.get_by_test_id("mem-proposal-toggle-merge")
    toggle.click()
    expect(new_card.get_by_test_id("mem-proposal-merge")).to_be_disabled()
    target.fill(old["id"])
    expect(new_card.get_by_test_id("mem-proposal-merge")).to_be_enabled()
    toggle.click()
    expect(target).to_have_count(0)
    # 3. 接受 new（改写正文）→ 服务端 +1 条、提案卡消失、变更记录 action=accept
    before = {e["id"] for e in _entries(port)}
    new_card.get_by_test_id("mem-proposal-edit").click()
    new_card.get_by_test_id("mem-proposal-text").fill("DEV-ACCEPTED-改写后的偏好")
    new_card.get_by_test_id("mem-proposal-accept").click()
    expect(panel.get_by_test_id("mem-proposal")).to_have_count(1, timeout=10_000)
    deadline = time.time() + 10
    while time.time() < deadline and len(_entries(port)) == len(before):
        time.sleep(0.1)
    added = [e for e in _entries(port) if e["id"] not in before]
    assert len(added) == 1 and added[0]["text"] == "DEV-ACCEPTED-改写后的偏好", added
    expect(panel.get_by_test_id("mem-changes").locator('[data-action="accept"]')).to_have_count(1)
    expect(panel.get_by_test_id("mem-fact-counts")).to_have_attribute("data-pending", "1")

    # 4. 冲突提案 base_revision 落后 → 409 memory_changed：提示版本差异 + 强制勾选；勾选后取代成功，旧条目 state=superseded
    conf = panel.locator('[data-testid="mem-proposal"][data-proposal-id="p_conf"]')
    conf.get_by_test_id("mem-proposal-supersede").click()
    expect(panel.get_by_test_id("mem-proposal-stale")).to_be_visible(timeout=10_000)
    current = _raw(port, "GET", f"{P1}/status")[1]["status"]["revision"]
    assert current > old_rev, "夹具需让 store revision 高于提案 base_revision"
    assert all(e["text"] == "DEV-OLD-喜欢先列清单再动手" for e in _entries(port) if e["id"] == old["id"])
    conf.get_by_test_id("mem-proposal-force").check()
    conf.get_by_test_id("mem-proposal-supersede").click()
    page.get_by_role("dialog").get_by_role("button", name="取代旧条目并新建").click()
    page.get_by_role("button", name="私有记忆").click()
    page.get_by_role("button", name="条目", exact=True).click()
    expect(panel.get_by_test_id("mem-proposal")).to_have_count(0, timeout=10_000)
    meta = page.locator(f'[data-testid="mem-fact-meta"][data-fact-id="{old["id"]}"]')
    expect(meta).to_have_attribute("data-state", "superseded", timeout=10_000)
    assert any(e["text"] == "DEV-CONF-偏好先动手再列清单" for e in _entries(port))
    expect(panel.get_by_test_id("mem-changes").locator('[data-action="supersede"]')).to_have_count(1)

    # 5. 回源：条目行展开来源 → 点 mem-source → ginno:open-session 事件带 {id, messageId}（契约 §6）
    meta = page.locator(f'[data-testid="mem-fact-meta"][data-fact-id="{added[0]["id"]}"]')
    page.evaluate("""() => { window.__ginnoP1Opens = []; window.addEventListener('ginno:open-session',
        (ev) => window.__ginnoP1Opens.push(ev.detail)); }""")
    meta.get_by_test_id("mem-sources-toggle").click()
    btn = meta.locator('[data-testid="mem-source"]').first
    expect(btn).to_have_attribute("data-message-id", "DEV-MSG-1", timeout=10_000)
    btn.click()
    opened = page.evaluate("() => window.__ginnoP1Opens")
    assert opened == [{"id": _sid, "messageId": "DEV-MSG-1"}], opened

    # 回源按设计切回工作区（AppShell 的 ginno:open-session → router.push("/")）：步骤 6 起回到设置页继续。
    # 先给本会话补 1 个有效回合：手动提炼不受 3 回合下限限制（契约红线 7），单回合会话必须可选、可提炼。
    from langchain_core.messages import AIMessage, HumanMessage

    from test_packaged_ui_transcript_event_rows import save_messages

    save_messages(_sid, [HumanMessage(content="以后请一律用 pnpm 管理依赖", id="DEV-U-1"),
                         AIMessage(content="好的，统一用 pnpm。", id="DEV-A-1")])
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
    panel = _panel(page, port)
    _wait_idle(page)
    page.get_by_role("button", name="私有记忆").click()
    page.get_by_role("button", name="条目", exact=True).click()
    # 5b. 取代后的旧条目在重新打开的管理页列表里仍是 superseded（GET /memories 带真实 state，不显示默认生效）
    expect(page.locator(f'[data-testid="mem-fact-meta"][data-fact-id="{old["id"]}"]')).to_have_attribute("data-state", "superseded", timeout=10_000)
    assert next(e for e in _entries(port) if e["id"] == old["id"])["state"] == "superseded"

    # 6. 本人历史多选：行数与服务端一致；阻断行不可选；单回合会话可选；选中数驱动提炼按钮；提炼结果如实报告
    page.get_by_role("button", name="待审核").click()
    history = panel.get_by_test_id("mem-p1-history")
    server_sessions = _raw(port, "GET", f"{P1}/history/sessions?include_archived=true")[1]["sessions"]
    rows = history.get_by_test_id("mem-history-session")
    expect(rows).to_have_count(len(server_sessions), timeout=10_000)
    distill = history.get_by_test_id("mem-history-distill")
    # 归档提炼开关：默认关；打开只影响「开启之后新归档」的会话（契约 §2.3 开关闸）
    config_archive = panel.get_by_test_id("mem-p1-archive-distill")
    expect(config_archive).not_to_be_checked()
    selectable = [s["session_id"] for s in server_sessions if s["capture_blocker"] == "" and (s["turns"] or 0) > 0]
    assert _sid in selectable, server_sessions                      # 单回合 = 可提炼
    me = next(s for s in server_sessions if s["session_id"] == _sid)
    assert me["turns"] == 1
    for s_ in server_sessions:
        row = history.locator(f'[data-testid="mem-history-session"][data-session-id="{s_["session_id"]}"]')
        expect(row).to_have_attribute("data-blocked", "true" if s_["session_id"] not in selectable else "false")
    expect(history.locator(f'[data-testid="mem-history-session"][data-session-id="{_sid}"] [data-testid="mem-history-turns"]')).to_contain_text("1")
    expect(distill).to_be_disabled()
    history.locator(f'[data-testid="mem-history-session"][data-session-id="{_sid}"] [data-testid="mem-history-check"]').check()
    expect(history).to_have_attribute("data-selected", "1")
    expect(distill).to_be_enabled()
    distill.click()
    result = history.get_by_test_id("mem-history-result")
    expect(result).to_be_visible(timeout=60_000)
    # GINNO_FAKE_LLM 的剧本模型给不出抽取 JSON：如实报告「模型不可用」，不报成功、不产生提案
    assert result.get_attribute("data-skipped") in {"", "model_unavailable", "nothing_extracted", "too_few_samples", "distill_in_progress"}
    assert result.get_attribute("data-skipped-sessions") == "0"          # 原生单回合会话不会被跳过
    assert "进入待审" not in (result.inner_text() or "") or result.get_attribute("data-skipped") == ""
    if len(selectable) > 1:
        history.get_by_test_id("mem-history-select-visible").click()
        expect(history.get_by_test_id("mem-history-selected")).to_contain_text(str(min(len(selectable), 20)))

    # 7. 自动策略：开空闲 + 分钟 10 → 保存 → 服务端配置精确更新且 version+1；
    #    另一窗口先改 → 面板再保存 → 412 → 保留草稿、阻止覆盖，手动放弃后回读服务端
    page.get_by_test_id("agent-memory-panel").get_by_role("button", name="记忆边界").click()
    config = panel.get_by_test_id("mem-p1-config")
    save = config.get_by_test_id("mem-p1-config-save")
    expect(save).to_be_disabled()
    config.get_by_test_id("mem-p1-idle-enabled").check()
    config.get_by_test_id("mem-p1-idle-minutes").fill("10")
    expect(save).to_be_enabled()
    v0 = _raw(port, "GET", f"{P1}/config")[1]["config"]["version"]
    save.click()
    expect(panel.get_by_test_id("mem-p1-config-saved")).to_be_visible(timeout=10_000)
    saved = _raw(port, "GET", f"{P1}/config")[1]["config"]
    assert saved["idle_distill"] is True and saved["idle_minutes"] == 10 and saved["version"] == v0 + 1
    assert saved["archive_distill"] is False                      # 未勾选 → 不随保存打开
    config_archive.check()
    assert _raw(port, "GET", f"{P1}/config")[1]["config"]["archive_distill"] is False   # 勾选不等于保存
    save.click()
    expect(panel.get_by_test_id("mem-p1-config-saved")).to_be_visible(timeout=10_000)
    on = _raw(port, "GET", f"{P1}/config")[1]["config"]
    assert on["archive_distill"] is True and on["version"] == v0 + 2
    archived_now = _raw(port, "GET", f"{P1}/history/sessions?include_archived=true")[1]["sessions"]
    done = tmp_path / "agents" / "dev" / ".memory" / "p1" / "archived-done.json"
    marks = json.loads(done.read_text(encoding="utf-8")) if done.exists() else {}
    # 基线：开启之前就已归档的本人会话被标记 pre-enable（不倒扫）；没有已归档会话时标记表为空 / 不存在
    assert all(marks.get(x["session_id"]) == "pre-enable" for x in archived_now if x["archived"]), (marks, archived_now)
    other = _raw(port, "PUT", f"{P1}/config", {"idle_minutes": 45}, {"If-Match": f'"{on["version"]}"'})
    assert other[0] == 200 and other[1]["config"]["idle_minutes"] == 45
    config.get_by_test_id("mem-p1-idle-minutes").fill("20")
    save.click()
    expect(panel.get_by_test_id("mem-p1-config-conflict")).to_be_visible(timeout=10_000)
    assert _raw(port, "GET", f"{P1}/config")[1]["config"]["idle_minutes"] == 45
    expect(config.get_by_test_id("mem-p1-idle-minutes")).to_have_value("20")
    expect(save).to_be_disabled()
    config.get_by_role("button", name="放弃修改").click()
    expect(config.get_by_test_id("mem-p1-idle-minutes")).to_have_value("45")

    # 8. 窄屏 + 深色 + 放大：配置保存按钮完整在视口内且可操作；键盘可切换空闲开关
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 390, "height": 780})
    page.evaluate("() => { document.documentElement.style.fontSize = '20px'; }")
    save.scroll_into_view_if_needed()
    expect(save).to_be_in_viewport(ratio=1)
    toggle = config.get_by_test_id("mem-p1-idle-enabled")
    toggle.focus()
    page.keyboard.press("Space")
    expect(toggle).not_to_be_checked()
    expect(save).to_be_enabled()
    save.click()
    expect(panel.get_by_test_id("mem-p1-config-saved")).to_be_visible(timeout=10_000)
    assert _raw(port, "GET", f"{P1}/config")[1]["config"]["idle_distill"] is False


@pytest.mark.parametrize("app", ["en"], indirect=True)
def test_memory_p1_panel_english(app, request, tmp_path):  # noqa: F811
    page, port, _sid = app
    if not _p1_ready(port):
        pytest.fail(f"P1 路由未就绪：GET {P1}/status 返回 {_raw(port, 'GET', f'{P1}/status')[0]}")
    panel = _panel(page, port, "Memory boundaries")
    _wait_idle(page)
    expect(panel.get_by_role("heading", name="Memory status & distillation")).to_be_visible()
    expect(panel.get_by_text("Effective capture mode", exact=True)).to_be_visible()
    expect(panel.get_by_test_id("mem-p1-config").get_by_role("button", name="Save policy")).to_be_visible()
    page.get_by_role("button", name="Review ·").click()
    expect(panel.get_by_test_id("mem-p1-history").get_by_role("button", name="Select visible")).to_be_visible()


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_memory_p1_panel_cross_agent_race(app, request, tmp_path):  # noqa: F811
    """dev 的响应被扣住不回 → 切到 writer → 再放行 dev 的响应：writer 面板不得出现 dev 的内容。"""
    page, port, _sid = app
    if not _p1_ready(port):
        pytest.fail(f"P1 路由未就绪：GET {P1}/status 返回 {_raw(port, 'GET', f'{P1}/status')[0]}")
    held: list = []

    def hold(route):
        held.append(route)

    dev_status = _raw(port, "GET", f"{P1}/status")[1]
    dev_status["status"]["policy"]["reason"] = "DEV-ONLY-REASON"
    dev_proposals = _raw(port, "GET", f"{P1}/proposals?status=pending")
    if dev_proposals[0] == 200:
        for p_ in dev_proposals[1]["proposals"]:
            p_["text"] = "DEV-ONLY-PROPOSAL"
    page.route(f"**/api/agents/dev/memory/status", hold)
    page.route(f"**/api/agents/dev/memory/proposals*", hold)
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
    page.get_by_test_id("agent-memory-panel").get_by_role("button", name="记忆边界").click()
    page.get_by_test_id("mem-p1-panel").wait_for(state="visible", timeout=8_000)
    # 客户端切换 agent（同一组件实例换 props，不卸载）：Next 14.2 的 pushState 会同步路由状态
    page.evaluate("() => history.pushState({}, '', '/settings/agents/memory?agent=writer')")
    try:
        expect(page.get_by_test_id("mem-p1-panel")).to_have_attribute("data-agent-id", "writer", timeout=8_000)
    except AssertionError:
        for r in held:
            r.abort()
        pytest.fail("页面未随 pushState 切换 agent：SettingsView 应经 useSearchParams 跟随 ?agent= 变化")
    page.get_by_test_id("agent-memory-panel").get_by_role("button", name="记忆边界").click()
    page.get_by_test_id("mem-capture-mode").wait_for(state="visible", timeout=15_000)
    writer_status = _raw(port, "GET", "/api/agents/writer/memory/status")
    writer_counts = page.get_by_test_id("mem-fact-counts").get_attribute("data-effective")
    # 放行被扣住的 dev 响应（带 DEV-ONLY 标记）：迟到的旧智能体数据不得落到 writer 面板上
    for r in held:
        body = dev_proposals[1] if "proposals" in r.request.url else dev_status
        r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    page.wait_for_timeout(800)
    panel = page.get_by_test_id("mem-p1-panel")
    expect(panel).to_have_attribute("data-agent-id", "writer")
    expect(panel.get_by_text("DEV-ONLY-REASON")).to_have_count(0)
    expect(panel.get_by_text("DEV-ONLY-PROPOSAL")).to_have_count(0)
    expect(panel.get_by_test_id("mem-fact-counts")).to_have_attribute("data-effective", str(writer_status[1]["status"]["counts"]["effective"]))
    assert writer_counts == str(writer_status[1]["status"]["counts"]["effective"])
