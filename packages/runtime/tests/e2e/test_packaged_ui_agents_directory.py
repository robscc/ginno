"""Packaged-UI e2e：设置 → 智能体目录（agent-product-review v1.3 P04 / P14）。

CLAUDE.md 红线：前端交互改动必须配 packaged UI 用例。本文件覆盖 feat/agent13-settings
的目录双栏与七页签，全部用可确定断言（DOM 角色 / API 回读 / 请求计数），不看像素：

1. P04-01 目录与七页签可达、顺序契约：Overview · Identity & model · Tools & permissions
   · Skills · Memory · Instincts · Sub-agents；详情头有 Start chat。
2. P04-02 键盘排序（Alt+↓）改变列表顺序但默认人不变；更多菜单 设默认后徽标跟随。
3. P14-01/02 子智能体页签：给 researcher 选模型并保存 → API 回读 subagent_models 含
   该项；恢复继承再保存 → 只移除该目标项。保存请求恰好各 1 次（PUT /api/agents/{id}）。
4. P04-03 复制对话框默认三项全不勾；复制后新 id 的 tools_allow = 只读基线，
   无记忆目录，subagent_models 为空。
5. P04-05 归档默认人：确认按钮禁用（未替换默认）；归档非默认人后目录不列、
   勾选 Show archived 出现 Archived 徽标；恢复后重新可选。
6. P10-02 空态：搜索无匹配显示明确空态文案（不显示加载骨架）。

运行：隔离 sidecar（packaged bundle 优先，缺 bundle 走源码）+ Chromium。
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest
import test_packaged_ui_tasks_overview as smoke

pytestmark = pytest.mark.e2e

TAB_ORDER = [
    "Overview",
    "Identity & model",
    "Tools & permissions",
    "Skills",
    "Memory",
    "Instincts",
    "Sub-agents",
]


@pytest.fixture
def agents_page(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        with sync_playwright() as pw:
            browser, page = smoke._new_page(pw)
            page.set_viewport_size({"width": 1280, "height": 800})
            try:
                yield page, port, Path(iso.home)
            finally:
                browser.close()
    finally:
        iso.stop()


def _get(port: int, path: str):
    return smoke._api(port, "GET", path)


def _tab_labels(page) -> list[str]:
    return page.eval_on_selector_all(
        "[data-agent-detail] [role='tab']",
        "els => els.map(e => (e.textContent||'').trim().replace(/\\s*\\(\\d+\\)$/, ''))",
    )


def _row_ids(page) -> list[str]:
    return page.eval_on_selector_all(
        "[role='option']", "els => els.map(e => e.querySelector('[data-agent-label]')?.parentElement?.textContent || '')"
    )


def _click_row(page, agent_id: str) -> None:
    page.click(f"li[data-agent-id='{agent_id}'] [role='option']")


def _more(page, action: str) -> None:
    header = page.locator("[data-agent-detail] header")
    header.get_by_role("button", name="More", exact=True).click()
    header.get_by_role("button", name=action, exact=True).click()


def _identity_tab(page) -> None:
    """身份与模型页签（名称 / 职责 / 提示词字段在这里）。"""
    page.locator("[data-agent-detail] [role='tab']", has_text="Identity").click()
    page.wait_for_selector("[id$='-name']")


def test_directory_tabs_order_and_start_chat(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[data-agent-detail] [role='tab']")
    assert _tab_labels(page) == TAB_ORDER, _tab_labels(page)
    assert page.get_by_role("button", name="Start chat").count() == 1
    rows = page.locator("[role='option']")
    assert rows.count() >= 3  # dev / research / writer (+ workflow-dev)
    # 七页签逐个可切换且面板挂载
    for i in range(len(TAB_ORDER)):
        page.locator("[data-agent-detail] [role='tab']").nth(i).click()
        assert page.locator("[data-agent-detail] [role='tabpanel']").count() == 1
    # 技能面板接收当前角色 ID
    page.locator("[data-agent-detail] [role='tab']", has_text="Skills").click()
    slot = page.locator("[data-agent-panel-slot='skills'] > [data-agent-id]")
    assert slot.get_attribute("data-agent-id") == "dev"


def test_reorder_keeps_default_and_menu_sets_default(agents_page):
    page, port, _ = agents_page
    before = [a["id"] for a in _get(port, "/api/agents")]
    default0 = _get(port, "/api/agents/default")["id"]
    assert default0 == before[0]
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    # Alt+↓ 把第一行下移一位
    page.locator(f"li[data-agent-id='{before[0]}'] [role='option']").focus()
    page.keyboard.press("Alt+ArrowDown")
    page.wait_for_function(
        "ids => Array.from(document.querySelectorAll('li[data-agent-id]')).map(e => e.dataset.agentId).join() === ids",
        arg=",".join([before[1], before[0], *before[2:]]),
        timeout=5000,
    )
    after = [a["id"] for a in _get(port, "/api/agents")]
    assert after[0] == before[1]
    # 排序不改默认：默认人仍是原值，徽标跟随它
    assert _get(port, "/api/agents/default")["id"] == default0
    badge_row = page.locator(f"li[data-agent-id='{default0}'] >> text=Default")
    assert badge_row.count() == 1
    # 更多菜单 设 research 为默认
    _click_row(page, "research")
    _more(page, "Set as default")
    page.wait_for_function(
        "() => document.querySelector(\"li[data-agent-id='research']\")?.textContent.includes('Default')",
        timeout=5000,
    )
    assert _get(port, "/api/agents/default") == {"id": "research", "source": "explicit", "configured": "research"}


def test_subagent_override_save_and_reset(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    _click_row(page, "dev")
    page.locator("[data-agent-detail] [role='tab']", has_text="Sub-agents").click()
    row = page.locator("li[data-subagent-type='researcher']")
    row.wait_for(timeout=5000)
    # 类型默认文案与工具范围可读
    assert "Unrestricted" in row.inner_text() or "mcp_" in row.inner_text()
    puts = []
    page.on(
        "request",
        lambda r: puts.append(r.url) if r.method == "PUT" and r.url.endswith("/api/agents/dev") else None,
    )
    sel = row.locator("select")
    # 跟随父会话 → 选 custom 的模型（唯一 option 为 provider 默认或其模型）
    val = sel.locator("option").nth(1).get_attribute("value")
    assert val and val.startswith("[")  # JSON [provider, model]
    sel.select_option(val)
    page.wait_for_selector("[data-agent-save]:not([disabled])")
    page.click("[data-agent-save]")
    page.wait_for_selector("[data-agent-feedback=ok]", timeout=5000)
    assert page.locator("[data-agent-save]").is_disabled()
    assert len(puts) == 1, puts  # 保存恰好一次 PUT
    saved = next(a for a in _get(port, "/api/agents") if a["id"] == "dev")
    assert set(saved["subagent_models"]) == {"researcher"}
    # 恢复继承：只移除目标项
    sel.select_option("")
    page.wait_for_selector("[data-agent-save]:not([disabled])")
    page.click("[data-agent-save]")
    page.wait_for_selector("[data-agent-feedback=ok]", timeout=5000)
    assert page.locator("[data-agent-save]").is_disabled()
    assert len(puts) == 2
    saved2 = next(a for a in _get(port, "/api/agents") if a["id"] == "dev")
    assert saved2["subagent_models"] == {}


def test_clone_defaults_and_readonly_copy(agents_page):
    page, port, home = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    _click_row(page, "research")
    _more(page, "Duplicate")
    page.wait_for_selector("[data-clone-opt]")
    # P04-03 / P14-08：默认全不勾
    for k in ("tools", "connectors", "subagentModels"):
        assert page.locator(f"[data-clone-opt='{k}']").is_checked() is False
    page.get_by_role("button", name="Duplicate", exact=True).last.click()
    page.wait_for_selector("[role='dialog']", state="detached", timeout=8000)
    agents = _get(port, "/api/agents")
    copies = [a for a in agents if a["id"].startswith("research")]
    assert len(copies) == 2, [a["id"] for a in agents]
    copy = next(a for a in copies if a["id"] != "research")
    assert copy["tools_allow"] == ["read_file", "glob_files", "grep_files", "todo_*"]
    assert copy["subagent_models"] == {} and copy["is_default"] is False
    assert not (home / "agents" / copy["id"]).exists()  # 记忆目录不带入


def test_archive_guard_and_restore(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    # 默认人（dev）：未选替代时确认禁用
    _click_row(page, "dev")
    _more(page, "Archive " + _get(port, "/api/agents/dev")["name"])
    page.wait_for_selector("[role='dialog'] select")
    # 未选替代（无其它可用角色时）确认禁用；有替代则先确认初始禁用态不可知，
    # 这里直接断言：选中替代前若已启用则说明 needDefault 判定失效
    sel = page.locator("[role='dialog'] select")
    assert sel.get_attribute("disabled") is None
    btn = page.get_by_role("button", name="Archive", exact=True).last
    assert btn.is_disabled(), "默认人未选替代时归档确认必须禁用"
    # 下拉第一项是显式占位（显示与「确认禁用」一致），选它仍不可归档
    assert sel.locator("option").nth(0).inner_text().strip() == "Choose a replacement default…"
    sel.select_option(index=0)
    assert btn.is_disabled()
    sel.select_option(index=1)
    assert btn.is_enabled()
    btn.click()
    page.wait_for_selector("[role='dialog']", state="detached", timeout=8000)
    ids = [a["id"] for a in _get(port, "/api/agents")]
    assert "dev" not in ids
    new_default = _get(port, "/api/agents/default")["id"]
    assert new_default != "dev"
    # 显示已归档 → 出现带 Archived 徽标的行；详情只读
    page.locator("label").filter(has_text="Show archived").click()
    assert page.get_by_label("Show archived").is_checked()
    page.wait_for_selector("li[data-agent-id='dev']", timeout=5000)
    page.click("li[data-agent-id='dev'] [role='option']")
    page.wait_for_selector("[data-agent-archived='true']")
    assert "Start chat" in page.locator("[data-agent-detail]").inner_text()
    assert page.get_by_role("button", name="Start chat").is_disabled()
    _identity_tab(page)
    assert page.locator("[id$='-name']").is_disabled()
    assert page.locator("[data-agent-save]").count() == 0
    assert page.locator("[data-agent-detail] header [data-icon-studio] > button").is_disabled()
    page.get_by_role("tab", name="Sub-agents").click()
    assert page.locator("li[data-subagent-type='researcher'] select").is_disabled()
    page.get_by_role("tab", name="Memory").click()
    memory = page.get_by_test_id("agent-memory-panel")
    memory.get_by_role("button", name="Entries", exact=True).click()
    assert memory.get_by_test_id("mem-new").is_disabled()
    memory.get_by_role("button", name="Global memory", exact=True).click()
    assert memory.get_by_role("button", name="Edit global file").is_disabled()
    # 恢复
    page.get_by_role("button", name="Restore").click()
    page.wait_for_function("() => document.querySelector('[data-agent-detail]')?.dataset.agentArchived === 'false'", timeout=8000)
    assert "dev" in [a["id"] for a in _get(port, "/api/agents")]


def test_search_empty_state_is_explicit(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    page.get_by_label("Search name, id or duties").fill("zzz-no-such-agent")
    page.get_by_text("No matching agents.").wait_for(timeout=3000)
    assert page.locator("[role='option']").count() == 0


# ---------------------------------------------------------------------------
# P04-04 描述生成草稿（可预览、不自动授权、不直接创建）
#   生成器用 Playwright 路由替身（本地假响应，按用例要求返回「含写权限的建议」）；
#   请求日志钉住：预览 / 取消阶段 POST /api/agents 恰好 0 次。
# ---------------------------------------------------------------------------

_DRAFT_FIXTURE = {
    "ok": True,
    "created": False,
    "draft": {
        "name": "Release Helper",
        "description": "Runs the weekly release",
        "system_prompt": "You prepare and ship releases.",
        "icon": "rocket",
        "color": "violet",
        "tools_allow": ["read_file", "glob_files", "grep_files", "todo_*"],
        "suggested_tools": [
            {"tool": "read_file", "write": False},
            {"tool": "git_push", "write": True},
            {"tool": "bash", "write": True},
        ],
    },
}


def _draft_route(page):
    calls = []

    def handler(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(_DRAFT_FIXTURE))

    page.route("**/api/agents/draft", handler)
    return calls


def _creates(page):
    posts = []
    page.on(
        "request",
        lambda r: posts.append(r.post_data) if r.method == "POST" and r.url.endswith("/api/agents") else None,
    )
    return posts


def test_describe_draft_preview_cancel_then_create_without_write_tools(agents_page):
    page, port, _ = agents_page
    n0 = len(_get(port, "/api/agents"))
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    gen_calls = _draft_route(page)
    creates = _creates(page)

    # 模板：预览后取消 → 0 新增，目录无占位
    page.click("[data-agent-new]")
    page.click("[data-new-agent-mode='template']")
    page.select_option("[role='dialog'] select", "writer")
    page.wait_for_function(
        "() => document.querySelector('[role=\"dialog\"] textarea')?.value.includes('writer')",
        timeout=3000,
    )
    page.click("[data-new-agent-cancel]")
    page.wait_for_selector("[role='dialog']", state="detached", timeout=5000)
    assert len(_get(port, "/api/agents")) == n0 and creates == []
    assert page.locator("[role='option']").count() == n0

    # 描述生成：草稿预览 ≠ 已创建
    page.click("[data-agent-new]")
    page.click("[data-new-agent-mode='describe']")
    page.fill("[data-agent-job]", "帮我每周发版，需要时提交代码")
    page.click("[data-agent-generate]")
    page.wait_for_selector("[data-draft-preview='ready']", timeout=5000)
    assert len(gen_calls) == 1 and gen_calls[0]["description"].startswith("帮我每周发版")
    assert page.get_by_text("Draft preview · not created yet").count() == 1
    assert page.input_value("[data-agent-name]") == "Release Helper"
    # 权限勾选可见：建议逐项列出，写权限带「write」标记且默认不勾
    tools = page.locator("[data-draft-permissions] [data-draft-tool]")
    assert tools.count() == 3
    assert [tools.nth(i).get_attribute("data-write") for i in range(3)] == ["false", "true", "true"]
    assert all(tools.nth(i).is_checked() is False for i in range(3))
    assert len(_get(port, "/api/agents")) == n0  # 预览阶段仍未创建

    # 取消 → 目录无临时占位，POST /api/agents 0 次
    page.click("[data-new-agent-cancel]")
    page.wait_for_selector("[role='dialog']", state="detached", timeout=5000)
    assert creates == [] and len(_get(port, "/api/agents")) == n0
    assert page.locator("li[data-agent-id='release-helper']").count() == 0

    # 再来一次：取消写权限（保持不勾）后保存 → 只创建 1 个，权限以确认值为准
    page.click("[data-agent-new]")
    page.click("[data-new-agent-mode='describe']")
    page.fill("[data-agent-job]", "帮我每周发版")
    page.click("[data-agent-generate]")
    page.wait_for_selector("[data-draft-preview='ready']", timeout=5000)
    page.locator("[data-draft-tool='git_push']").check()
    page.locator("[data-draft-tool='git_push']").uncheck()  # 取消写权限
    page.locator("[data-draft-tool='read_file']").check()  # 只读项勾选（与基线去重）
    page.click("[data-new-agent-submit]")
    page.wait_for_selector("[role='dialog']", state="detached", timeout=8000)
    assert len(creates) == 1, creates
    body = json.loads(creates[0])
    assert body["name"] == "Release Helper" and body["description"] == "Runs the weekly release"
    assert body["tools_allow"] == ["read_file", "glob_files", "grep_files", "todo_*"]
    assert "git_push" not in body["tools_allow"] and "bash" not in body["tools_allow"]
    agents = _get(port, "/api/agents")
    assert len(agents) == n0 + 1
    made = next(a for a in agents if a["id"] == "release-helper")
    assert made["tools_allow"] == ["read_file", "glob_files", "grep_files", "todo_*"]


# ---------------------------------------------------------------------------
# P04-06 表单冲突：双窗口 + 未保存提示 + 版本冲突弹窗（差异可读、焦点回原控件）
# ---------------------------------------------------------------------------


def test_dual_window_unsaved_prompt_and_revision_conflict(tmp_path):
    smoke._require_runtime()
    from playwright.sync_api import sync_playwright

    iso = smoke._spawn_isolated(tmp_path)
    try:
        iso.wait_health()
        port = iso.port
        url = f"http://127.0.0.1:{port}/settings/agents"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context()
            ctx.add_init_script("window.localStorage.setItem('ginno.language', 'en')")
            a = ctx.new_page()
            b = ctx.new_page()
            a.set_viewport_size({"width": 1280, "height": 800})
            b.set_viewport_size({"width": 1280, "height": 800})
            for p in (a, b):
                p.goto(url, wait_until="load")
                p.wait_for_selector("[role='option']")
                _click_row(p, "research")
                _identity_tab(p)
            rev0 = next(x for x in _get(port, "/api/agents") if x["id"] == "research")["revision"]

            # 甲：修改未保存 → 切到另一角色 → 未保存提示 → 取消 → 草稿仍在
            a.fill("[id$='-name']", "Research A")
            a.wait_for_selector("[data-agent-save]:not([disabled])")
            a.click("li[data-agent-id='writer'] [role='option']")
            dlg = a.get_by_role("dialog")
            dlg.wait_for(timeout=3000)
            assert "Unsaved changes" in dlg.inner_text()
            dlg.get_by_role("button", name="Cancel").click()
            a.wait_for_selector("[role='dialog']", state="detached", timeout=3000)
            assert a.locator("[data-agent-detail]").get_attribute("data-agent-detail") == "research"
            assert a.input_value("[id$='-name']") == "Research A"
            # 然后保存成功
            a.click("[data-agent-save]")
            a.wait_for_function(
                "() => document.querySelector('[data-agent-save]')?.disabled", timeout=5000,
            )
            assert next(x for x in _get(port, "/api/agents") if x["id"] == "research")["name"] == "Research A"
            # 未保存提示与版本冲突是两个不同的弹窗
            assert a.locator("[data-conflict-diff]").count() == 0

            # 乙：仍停在旧版本（revision 未变），提交旧版本 → 版本冲突 + 差异
            assert b.input_value("[id$='-name']") != "Research A"
            b.fill("[id$='-name']", "Research B")
            b.click("[data-agent-save]")
            b.wait_for_selector("[data-conflict-diff]", timeout=5000)
            conflict = b.get_by_role("dialog")
            assert "Version conflict" in conflict.inner_text() and str(rev0 + 1) in conflict.inner_text()
            rows = conflict.locator("tbody tr")
            assert rows.count() >= 1
            assert "name" in rows.first.inner_text()
            assert '"Research B"' in rows.first.inner_text() and '"Research A"' in rows.first.inner_text()
            # 甲配置未被覆盖
            assert next(x for x in _get(port, "/api/agents") if x["id"] == "research")["name"] == "Research A"
            # 取消 → 焦点回到原控件（保存按钮），草稿保留
            conflict.get_by_role("button", name="Cancel").click()
            b.wait_for_selector("[data-conflict-diff]", state="detached", timeout=3000)
            b.wait_for_function(
                "() => document.activeElement?.hasAttribute('data-agent-save')", timeout=3000,
            )
            assert b.input_value("[id$='-name']") == "Research B"
            # 重新读取 → 显示甲的值，乙的旧草稿不覆盖
            b.click("[data-agent-save]")
            b.wait_for_selector("[data-conflict-diff]", timeout=5000)
            b.get_by_role("button", name="Load latest").click()
            b.wait_for_selector("[data-conflict-diff]", state="detached", timeout=3000)
            b.wait_for_function(
                "() => document.querySelector(\"[id$='-name']\")?.value === 'Research A'", timeout=5000,
            )
            assert next(x for x in _get(port, "/api/agents") if x["id"] == "research")["name"] == "Research A"
            browser.close()
    finally:
        iso.stop()


# ---------------------------------------------------------------------------
# P10-02 断线：离线可辨、保存失败不显示成功、重连保留草稿且不重复提交
# ---------------------------------------------------------------------------


def test_offline_draft_survives_reconnect_without_duplicate_submit(agents_page):
    page, port, _ = agents_page
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    _click_row(page, "writer")
    _identity_tab(page)
    assert page.locator("[data-agent-offline]").count() == 0
    puts = []
    page.on(
        "request",
        lambda r: puts.append(r.post_data) if r.method == "PUT" and r.url.endswith("/api/agents/writer") else None,
    )

    # 切断网络 → 离线提示出现；详情仍可编辑（显示的是上次加载的数据）
    page.context.set_offline(True)
    page.wait_for_selector("[data-agent-offline='true']", timeout=5000)
    page.fill("[id$='-name']", "Writer offline draft")
    page.click("[data-agent-save]")
    page.wait_for_selector("[data-agent-feedback='error']", timeout=5000)
    assert "Saved" not in page.locator("[data-agent-feedback]").inner_text()
    assert page.input_value("[id$='-name']") == "Writer offline draft"
    assert next(x for x in _get(port, "/api/agents") if x["id"] == "writer")["name"] != "Writer offline draft"

    # 重连 → 离线条消失、重连提示、草稿完整、无自动重试（PUT 仍只 1 次）
    page.context.set_offline(False)
    page.wait_for_selector("[data-agent-offline='true']", state="detached", timeout=10000)
    page.wait_for_selector("[data-agent-banner='ok']", timeout=10000)
    assert page.input_value("[id$='-name']") == "Writer offline draft"
    assert page.locator("[data-agent-feedback='error']").count() == 0
    page.wait_for_timeout(800)
    assert len(puts) == 1, puts
    # 用户再次点击才提交，且只提交一次
    page.click("[data-agent-save]")
    page.wait_for_function(
        "() => fetch('/api/agents').then(r => r.json()).then(a => a.find(x => x.id === 'writer')?.name === 'Writer offline draft')",
        timeout=8000,
    )
    assert len(puts) == 2, puts
    assert next(x for x in _get(port, "/api/agents") if x["id"] == "writer")["name"] == "Writer offline draft"


# ---------------------------------------------------------------------------
# P10-01 窄屏 390px：目录与详情、新建弹窗无横向溢出，页签可滚到最后一项
# ---------------------------------------------------------------------------


def test_narrow_390_no_horizontal_overflow_and_tabs_reachable(agents_page):
    page, port, _ = agents_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
    page.wait_for_selector("[role='option']")
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - window.innerWidth"
    )
    assert overflow <= 1, overflow
    # 窄屏：选中一个角色进入详情；最后一页签（Sub-agents）滚入视图并可点击
    _click_row(page, "dev")
    page.wait_for_selector("[data-agent-detail] [role='tab']")
    tabs = page.locator("[data-agent-detail] [role='tab']")
    last = tabs.last
    last.scroll_into_view_if_needed()
    box = last.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390 + 1, box
    last.click()
    assert last.get_attribute("aria-selected") == "true"
    assert page.locator("[data-agent-detail] [role='tabpanel']").count() == 1
    assert page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1
    # 新建弹窗（含描述生成的权限清单）在 390px 下不溢出、按钮可达
    _draft_route(page)
    page.click("[data-agent-back-to-directory]")
    page.click("[data-agent-new]")
    page.click("[data-new-agent-mode='describe']")
    page.fill("[data-agent-job]", "x")
    page.click("[data-agent-generate]")
    page.wait_for_selector("[data-draft-preview='ready']", timeout=5000)
    dlg = page.get_by_role("dialog")
    box = dlg.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390 + 1, box
    assert dlg.evaluate("e => e.scrollWidth - e.clientWidth") <= 1
    page.locator("[data-draft-tool='bash']").scroll_into_view_if_needed()
    page.click("[data-new-agent-cancel]")
    page.wait_for_selector("[role='dialog']", state="detached", timeout=5000)
    assert page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1


def test_gradient_pixel_icon_roundtrip_and_prompt_cancel(agents_page):
    from playwright.sync_api import expect

    page, port, _ = agents_page
    page.emulate_media(color_scheme="dark")
    page.goto(f"http://127.0.0.1:{port}/settings/agents")
    expect(page.locator("html")).to_have_css("color-scheme", "dark")
    _click_row(page, "dev")
    _identity_tab(page)
    panel = page.get_by_role("tabpanel")
    prompt = panel.locator("textarea[id$='-prompt']")
    original = prompt.input_value()
    panel.get_by_role("button", name="Expand", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.locator("textarea").fill("discard this system prompt")
    dialog.get_by_text("Cancel", exact=True).click()
    expect(dialog).to_have_count(0)
    expect(prompt).to_have_value(original)
    save = page.locator("[data-agent-save]")
    expect(save).to_be_disabled()
    page.set_viewport_size({"width": 390, "height": 844})
    hero = page.locator("[data-agent-detail] header [data-icon-studio] > button")
    hero.click()
    dialog.get_by_role("button", name="Pixel art").click()
    dialog.get_by_role("button", name="Clear", exact=True).click()
    apply = dialog.get_by_role("button", name="Apply icon")
    expect(apply).to_be_disabled()
    for name in ("1, 1", "8, 8", "cyan", "Gradient"):
        dialog.get_by_role("button", name=name, exact=True).click()
    assert dialog.evaluate("e => e.scrollWidth - e.clientWidth") <= 1
    apply.click()
    expect(save).to_be_enabled()
    save.click()
    expect(page.locator("[data-agent-feedback=ok]")).to_be_visible()
    expect(save).to_be_disabled()
    agent = _get(port, "/api/agents/dev")
    assert agent["icon"] == "gradient-pixel-8000000000000001"
    assert agent["color"] == "cyan" and agent["system_prompt"] == original
    page.reload()
    _click_row(page, "dev")
    expect(hero.locator("svg svg rect")).to_have_count(2)
    assert "linear-gradient" in hero.locator(":scope > svg").evaluate("e => getComputedStyle(e).backgroundImage")
    hero.click()
    for name in ("1, 1", "8, 8", "cyan", "Gradient"):
        expect(dialog.get_by_role("button", name=name, exact=True)).to_have_attribute("aria-pressed", "true")


def test_tools_catalog_filters_and_narrow_tabs(agents_page):
    from playwright.sync_api import expect

    page, port, _ = agents_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"http://127.0.0.1:{port}/settings/agents")
    _click_row(page, "dev")
    detail = page.locator("[data-agent-detail]")
    panel = detail.get_by_role("tabpanel")
    for title in TAB_ORDER:
        tab = detail.get_by_role("tab", name=title)
        tab.click()
        expect(tab).to_have_attribute("aria-selected", "true")
        if title == "Tools & permissions":
            query = panel.get_by_role("searchbox")
            category = panel.get_by_label("All categories")
            status = panel.get_by_label("All statuses")
            tools = panel.locator("li code")
            expect(tools.filter(has_text="read_file").first).to_be_visible()
            query.fill("read_file")
            category.select_option("other")
            status.select_option("matched")
            expect(tools).to_have_text(["read_file"])
            status.select_option("excluded")
            expect(tools).to_have_count(0)
            status.select_option("")
            category.select_option("MCP")
            expect(tools).to_have_count(0)
            category.select_option("")
            expect(tools).to_have_text(["read_file"])
        elif title == "Memory":
            expect(panel.get_by_role("region", name="Private entries")).to_be_visible()
        elif title == "Skills":
            expect(panel.get_by_test_id("agent-skills-status")).to_be_visible()
        elif title == "Instincts":
            expect(panel.get_by_test_id("agent-instincts-policy")).to_be_visible()
        elif title == "Sub-agents":
            expect(panel.locator("li[data-subagent-type=researcher]")).to_be_visible()
        for area in (page.locator("html"), detail, panel):
            assert area.evaluate("e => e.scrollWidth - e.clientWidth") <= 1, title
        expect(detail.locator("[data-agent-save]")).to_be_disabled()


def test_identity_draft_after_instinct_toggle(agents_page):
    from playwright.sync_api import expect

    page, port, _ = agents_page
    agent = "/api/agents/dev"
    policy = agent + "/instincts/policy"
    before = _get(port, agent)
    initial = _get(port, policy)
    page.goto(f"http://127.0.0.1:{port}/settings/agents")
    _click_row(page, "dev")
    _identity_tab(page)
    name = page.locator("[id$='-name']")
    name.fill("Dev with instincts")
    page.locator("[data-agent-detail] [role='tab']", has_text="Instincts").click()
    toggle = page.get_by_test_id("agent-instincts-learn")
    expect(toggle).to_be_checked(checked=initial["learn"])
    with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(policy)) as update:
        toggle.click()
    assert update.value.ok
    expect(toggle).to_be_enabled()
    middle = _get(port, agent)
    assert middle["name"] == before["name"] and middle["revision"] > before["revision"]
    _identity_tab(page)
    expect(name).to_have_value("Dev with instincts")
    with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(agent)) as save:
        page.locator("[data-agent-save]").click()
    assert save.value.request.post_data_json["expected_revision"] == middle["revision"]
    assert save.value.ok and save.value.json()["ok"]
    assert _get(port, agent)["name"] == "Dev with instincts"
    final = _get(port, policy)
    assert final["learn"] is not initial["learn"] and final["apply"] == initial["apply"]
