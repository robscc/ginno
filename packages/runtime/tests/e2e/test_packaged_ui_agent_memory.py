"""Private memory panel for one agent (agent-product-review 技术方案 v1.3 P06).

打包 UI 验收：Settings → 智能体 → 记忆 → 选中某个智能体后挂载
``<AgentMemoryPanel agentId={id} />``（深链 ``/settings/agents/memory?agent=dev``）。
用隔离 sidecar（临时 GINNO_HOME + GINNO_FAKE_LLM=1，绝不碰 8787 与真实数据），
断言打在确定性的服务端状态上（条目数 / revision / memory_policy 值 / 404），
不做视觉或时序类检查。

记忆分区、全文编辑和确认框均走真实 UI。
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
POLICY_URL = "/api/agents/dev"


def _panel(page, port):
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=dev", wait_until="load")
    panel = page.get_by_test_id("agent-memory-panel")
    expect(panel).to_be_visible(timeout=8_000)
    expect(panel).to_have_attribute("data-agent-id", "dev")
    return panel


def _api_raw(port: int, method: str, path: str, body=None):
    """(status, 原始文本)——错误体断言需要原文。"""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _entries(harness, port):
    return harness._api(port, "GET", MEM + "?limit=200")["entries"]


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_agent_memory_panel_crud_policy_and_review(app, request, tmp_path):  # noqa: F811
    import test_packaged_ui_tasks_overview as harness

    page, port, _sid = app
    # 夹具：一条既有私有条目 + 一条旧文件（无 frontmatter）
    seeded = harness._api(port, "POST", MEM, {"text": "SENTINEL-PRIVATE 只属于 dev", "pinned": True})
    assert seeded["ok"] and len(seeded["entry"]["id"]) == 32
    legacy_dir = tmp_path / "agents" / "dev" / "memory"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "old-note.md").write_text("旧手写笔记\n", encoding="utf-8")

    panel = _panel(page, port)
    panel.get_by_role("button", name="条目", exact=True).click()
    entries = panel.get_by_test_id("agent-memory-entries")
    # 1. 列表：服务端两条（固定优先），旧文件带只读标记 + 导入按钮
    expect(entries.get_by_test_id("mem-entry")).to_have_count(2)
    assert [e["id"] for e in _entries(harness, port)] == [seeded["entry"]["id"], "old-note"]
    row = entries.get_by_test_id("mem-entry").filter(has_text="旧手写笔记")
    expect(row.get_by_role("button", name="导入")).to_be_visible()

    # 2. 新建：一次提交 → 服务端 +1
    entries.get_by_test_id("mem-new").fill("面板新增的条目")
    entries.get_by_test_id("mem-new").press("Enter")
    expect(entries.get_by_test_id("mem-entry")).to_have_count(3)
    created = next(e for e in _entries(harness, port) if e["text"] == "面板新增的条目")
    assert created["revision"] == 1 and created["actor"] == "user"

    # 3. 编辑走 If-Match：revision 1 → 2（按 entry id 定位行：编辑态正文在 textarea 里）
    row = entries.locator('[data-entry-id="' + created['id'] + '"]')
    row.get_by_role("button", name="编辑").click()
    editor = page.get_by_role("dialog")
    expect(editor.locator("textarea")).to_have_value("面板新增的条目")
    editor.locator("textarea").fill("面板修改后的条目")
    _confirm_save(editor)
    panel.get_by_role("button", name="条目", exact=True).click()
    expect(row).to_contain_text("面板修改后的条目")
    expect(row).to_contain_text("版本 2")
    assert next(e for e in _entries(harness, port) if e["id"] == created["id"])["revision"] == 2

    # 4. 并发冲突：另一客户端先改到 rev 3，面板用 rev 2 保存 → 409，不覆盖
    other = harness._api(port, "PATCH", f"{MEM}/{created['id']}", {"text": "另一客户端写入的版本"})
    assert other["entry"]["revision"] == 3
    row.get_by_role("button", name="编辑").click()
    editor.locator("textarea").fill("过期版本试图覆盖")
    editor.get_by_role("button", name="对比修改").click()
    submit = editor.get_by_role("button", name="确认保存")
    submit.click()
    expect(editor.get_by_role("alert")).to_contain_text("内容已变化")
    expect(submit).to_be_disabled()
    editor.get_by_role("button", name="取消").click()
    page.get_by_role("dialog", name="放弃修改").get_by_role("button", name="放弃修改").click()
    panel.get_by_role("button", name="条目", exact=True).click()
    current = next(e for e in _entries(harness, port) if e["id"] == created["id"])
    assert current["text"] == "另一客户端写入的版本" and current["revision"] == 3
    expect(row).to_contain_text("另一客户端写入的版本")

    # 5. 删除：确认后软删除；同 id 再删 → 404；条目不再列出
    row.get_by_role("button", name="删除").click()
    page.get_by_role("dialog").get_by_role("button", name="删除").click()
    expect(entries.get_by_test_id("mem-entry")).to_have_count(2)
    assert all(e["id"] != created["id"] for e in _entries(harness, port))
    status, body = _api_raw(port, "DELETE", f"{MEM}/{created['id']}")
    assert status == 404 and json.loads(body)["code"] == "entry_not_found"

    # 6. 记忆边界：关掉「读取全局」并保存 → 服务端 memory_policy 精确更新，其余键不变
    panel.get_by_role("button", name="记忆边界").click()
    policy = panel.get_by_test_id("agent-memory-policy")
    save = policy.get_by_test_id("mem-policy-save")
    expect(save).to_be_disabled()
    assert harness._api(port, "GET", POLICY_URL)["memory_policy"]["capture"] == "auto-save"
    policy.get_by_test_id("mem-read-global").uncheck()
    policy.get_by_test_id("mem-write-target").select_option("review")
    expect(save).to_be_enabled()
    save.click()
    expect(panel.get_by_role("status").filter(has_text="已保存")).to_be_visible()
    saved = harness._api(port, "GET", POLICY_URL)["memory_policy"]
    assert saved["read_global"] is False and saved["write_target"] == "review"
    assert saved["read_private"] is True and saved["team_private"] is False and saved["capture"] == "auto-save"
    expect(save).to_be_disabled()  # 已保存：无脏数据不可重复提交

    # 7. 提炼待审：样本不足 → 生成按钮禁用；写入 3 条样本 → 生成 → 接受只写 dev
    panel.get_by_role("button", name="待审核").click()
    review = panel.get_by_test_id("agent-memory-review")
    build = review.get_by_test_id("mem-draft-build")
    expect(build).to_be_disabled()
    pool_dir = tmp_path / "agents" / "dev" / ".memory" / "pool"
    pool_dir.mkdir(parents=True, exist_ok=True)
    with open(pool_dir / "samples.jsonl", "w", encoding="utf-8") as fh:
        for i in range(3):
            fh.write(json.dumps({"session_id": "s", "agent_id": "dev", "timestamp": time.time() + i,
                                 "content": f"待提炼样本 {i}", "cited": False, "id": f"sample{i}", "scope": "agent"}) + "\n")
    assert harness._api(port, "GET", MEM)["pool_entries"] == 3
    page.reload(wait_until="load")
    panel = page.get_by_test_id("agent-memory-panel")
    panel.get_by_role("button", name="待审核").click()
    expect(panel.get_by_test_id("mem-draft-build")).to_be_enabled(timeout=15_000)
    panel.get_by_test_id("mem-draft-build").click()
    pending = panel.get_by_test_id("mem-draft-pending")
    expect(pending).to_contain_text("待提炼样本 2")
    before = {e["id"] for e in _entries(harness, port)}
    global_memory_before = (tmp_path / "MEMORY.md").read_text(encoding="utf-8")
    # 先审：样本原文只是参考，必须由人改写成结论后才能接受（原文整段不入记忆）
    expect(panel.get_by_test_id("mem-draft-accept")).to_be_disabled()
    panel.get_by_test_id("mem-draft-text").fill("dev 偏好：待提炼事项先列清单再执行")
    panel.get_by_test_id("mem-draft-accept").click()
    expect(panel.get_by_test_id("mem-draft-pending")).to_have_count(0)
    deadline = time.time() + 10
    while time.time() < deadline and len(_entries(harness, port)) == len(before):
        time.sleep(0.1)
    after = _entries(harness, port)
    new_ids = {e["id"] for e in after} - before
    assert len(new_ids) == 1, after
    distilled = next(e for e in after if e["id"] in new_ids)
    assert distilled["actor"] == "distill" and distilled["text"] == "dev 偏好：待提炼事项先列清单再执行"
    assert "待提炼样本 0" not in distilled["text"]  # 样本原文不入记忆
    # 只清理已确认样本：池清空、全局草稿队列与全局 MEMORY.md 不涉及
    assert harness._api(port, "GET", MEM)["pool_entries"] == 0
    assert harness._api(port, "GET", "/api/memory/draft")["draft"] is None
    # 全局 MEMORY.md 是启动时播种的文件：内容必须逐字节不变
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == global_memory_before
    assert "待提炼样本" not in global_memory_before
    # 其它智能体看不到 dev 的任何条目
    assert harness._api(port, "GET", "/api/agents/writer/memories")["entries"] == []

    # 8. 窄屏：策略保存按钮仍完整在视口内（可操作性）
    page.set_viewport_size({"width": 390, "height": 780})
    page.reload(wait_until="load")
    # 面板挂在全局记忆页下方：窄屏下需滚动可达，滚入后整颗按钮在视口内且可操作
    panel.get_by_role("button", name="记忆边界").click()
    save = page.get_by_test_id("mem-policy-save")
    save.scroll_into_view_if_needed()
    expect(save).to_be_in_viewport(ratio=1)
    save.scroll_into_view_if_needed()
    page.get_by_test_id("mem-read-global").check()
    expect(save).to_be_enabled()


def _confirm_save(editor, count=1, *, global_file=False):
    editor.get_by_role("button", name=f"对比修改 ({count})", exact=True).click()
    action = "确认替换全局原文" if global_file else "确认保存"
    editor.get_by_role("button", name=f"{action} ({count})", exact=True).click()
    expect(editor).to_have_count(0)


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_memory_full_text_and_protected_index(app):  # noqa: F811
    import test_packaged_ui_tasks_overview as harness

    page, port, _ = app
    items = [harness._api(port, "POST", MEM, {"text": word})["entry"] for word in ("甲原文", "乙原文")]
    panel = _panel(page, port)
    panel.get_by_role("button", name="聚合全文").click()
    panel.get_by_role("button", name="编辑全文").click()
    editor = page.get_by_role("dialog")
    for item in items:
        field = editor.locator(f'textarea[aria-label^="{item["id"]}"]')
        expect(field).to_have_value(item["text"])
        field.fill(item["text"] + "已改")
    _confirm_save(editor, 2)
    assert {e["id"]: (e["text"], e["revision"]) for e in _entries(harness, port)} == {
        e["id"]: (e["text"] + "已改", 2) for e in items
    }
    index_url = POLICY_URL + "/memory/index"
    original = harness._api(port, "GET", index_url)
    assert original["generated"]
    panel.get_by_role("button", name="索引原文").click()
    panel.get_by_role("button", name="编辑手写区").click()
    expect(editor.locator("textarea")).to_have_count(2)
    expect(editor.locator("pre")).to_have_text(original["generated"])
    editor.get_by_label("手写区 · 前段").fill("保留前段\n")
    editor.get_by_label("手写区 · 后段").fill("\n保留后段")
    _confirm_save(editor, 2)
    saved = harness._api(port, "GET", index_url)
    assert saved["content"] == "保留前段\n" + original["generated"] + "\n保留后段"


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_global_memory_discard_guard_and_cross_agent_visibility(app, tmp_path):  # noqa: F811
    page, port, _ = app
    panel = _panel(page, port)
    panel.get_by_role("button", name="全局记忆", exact=True).click()
    panel.get_by_role("button", name="编辑全局原文").click()
    editor = page.get_by_role("dialog", name="全局 MEMORY.md")
    field = editor.locator("textarea")
    original = field.input_value()
    marker = "共享测试行-DEV-TO-WRITER"
    field.fill(original + "\n" + marker)
    editor.get_by_role("button", name="取消").click()
    guard = page.get_by_role("dialog", name="放弃修改")
    guard.get_by_role("button", name="取消").click()
    expect(field).to_have_value(original + "\n" + marker)
    assert (tmp_path / "MEMORY.md").read_text() == original
    _confirm_save(editor, global_file=True)
    assert marker in (tmp_path / "MEMORY.md").read_text()
    page.goto(f"http://127.0.0.1:{port}/settings/agents/memory?agent=writer")
    expect(panel).to_have_attribute("data-agent-id", "writer")
    expect(panel.get_by_role("region", name="私有条目全文")).not_to_contain_text(marker)
    panel.get_by_role("button", name="全局记忆", exact=True).click()
    expect(panel.get_by_role("region", name="全局 MEMORY.md")).to_contain_text(marker)


@pytest.mark.parametrize("app", ["zh-CN"], indirect=True)
def test_broken_index_is_read_only(app, tmp_path):  # noqa: F811
    page, port, _ = app
    path = tmp_path / "agents" / "dev" / "MEMORY.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    broken = "手写前段\n<!-- ginno:entries:start -->\n缺少结束标记"
    path.write_text(broken, encoding="utf-8")
    panel = _panel(page, port)
    panel.get_by_role("button", name="索引原文").click()
    expect(panel).to_contain_text("标记异常，整个索引只读")
    expect(panel.get_by_role("button", name="编辑手写区")).to_be_disabled()
    assert path.read_text(encoding="utf-8") == broken
