"""Packaged e2e: P05 独立技能（agent-product-review v1.3 §5）。

两层：

1. ``test_packaged_agent_skills_api_contract`` —— 对**打包 sidecar**（隔离 HOME /
   GINNO_HOME、内核空闲端口）走真实 HTTP 面验证技能策略闭环：保存 → 视图与
   运行时同一决策（同名来源、缺失不回退、专属隔离）→ 发布预览 / 确认 / 重名不
   覆盖。断言打在服务端最终状态（GET 视图 + 磁盘），不依赖 UI 渲染。
2. ``test_packaged_agent_skills_panel`` —— 设置页面板的 DOM 用例（三种模式、
   勾选禁用、保存落库、窄屏可达）。先点目录行 → 角色详情的 Skills 页签，再断言
   面板挂在页签槽位。集成已收口（面板 + 设置外壳都在树里）：本用例**不 skip**，
   外壳标记 / 目录行 / 页签 / 面板任一缺失都直接失败。

运行模式沿用 test_packaged_ui_tasks_overview 的 harness（packaged / source）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

import test_packaged_ui_tasks_overview as harness

pytestmark = pytest.mark.e2e

K_BODY = "---\nname: K\ndescription: skill K\ntrigger: both\n---\n\nK-BODY\n"
L_BODY = "---\nname: L\ndescription: skill L\ntrigger: both\n---\n\nL-BODY\n"


def _api(port: int, method: str, path: str, body: dict | None = None):
    return harness._api(port, method, path, body)


def _is_policy_put(response) -> bool:
    return response.request.method == "PUT" and response.url.endswith("/api/agents/dev/skills")


def test_packaged_agent_skills_api_contract(tmp_path: Path):
    harness._require_runtime()
    sidecar = harness._spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        # 公共库装 K、L（真实安装面：POST /api/skills）
        for name, body in (("K", K_BODY), ("L", L_BODY)):
            assert _api(port, "POST", "/api/skills", {"name": name, "body": body})["ok"]
        dev = _api(port, "GET", "/api/agents/dev/skills")
        assert {i["name"] for i in dev["items"]} >= {"K", "L"}
        assert dev["policy"]["mode"] == "inherit"

        # 绑定公共 K（精确来源）；同名不回退：项目来源缺失时提示重绑
        policy = {"mode": "selected", "refs": [{"scope": "project", "source_id": "gone", "name": "K"}], "deny": []}
        r = _api(port, "PUT", "/api/agents/dev/skills", {"policy": policy})
        assert r["ok"] is True
        view = r["view"]
        assert view["stale_refs"][0]["name"] == "K" and "global/local" in view["stale_refs"][0]["elsewhere"]
        assert "K" not in view["loaded"]["visible"]

        policy["refs"] = [{"scope": "global", "source_id": "local", "name": "K"}]
        view = _api(port, "PUT", "/api/agents/dev/skills", {"policy": policy})["view"]
        assert view["loaded"]["optional"] == ["K"]
        assert next(i for i in view["items"] if i["name"] == "L")["reason"] == "not_selected"
        # 持久化到角色文件，且其余字段未动
        agent = _api(port, "GET", "/api/agents/dev")
        assert agent["skill_policy"] == policy and agent["tools_allow"] == ["*"]
        # 另一个角色集合不变
        assert _api(port, "GET", "/api/agents/research/skills")["policy"]["mode"] == "inherit"
        # 校验失败不落盘
        assert _api(port, "PUT", "/api/agents/dev/skills", {"policy": {"mode": "nope"}})["ok"] is False
        assert _api(port, "GET", "/api/agents/dev")["skill_policy"] == policy

        # 专属技能：只属于 dev；发布需预览 + 显式确认；重名不覆盖
        own = "---\nname: mine\ndescription: mine\ntrigger: both\n---\n\nMINE\n"
        assert _api(port, "POST", "/api/agents/dev/skills/exclusive", {"name": "mine", "body": own})["ok"]
        assert "mine" not in {i["name"] for i in _api(port, "GET", "/api/agents/research/skills")["items"]}
        pub = "/api/agents/dev/skills/exclusive/mine/publish"
        assert _api(port, "POST", pub, {"confirm": False})["ok"] is False
        assert not (sidecar.home / "skills" / "mine").exists()
        preview = _api(port, "POST", pub + "/preview")["preview"]
        assert preview["conflict"] is None and preview["sensitive"] == []
        assert {a["id"] for a in preview["affected_agents"]} >= {"research"}
        assert not (sidecar.home / "skills" / "mine").exists()
        assert _api(port, "POST", pub, {"confirm": True})["ok"] is True
        assert (sidecar.home / "skills" / "mine" / "SKILL.md").exists()
        assert (sidecar.home / "agents" / "dev" / "skills" / "mine" / "SKILL.md").exists()  # 原件独立
        conflict = _api(port, "POST", pub, {"confirm": True})
        assert conflict["ok"] is False and conflict["error"] == "conflict"
        # 发布后公共库可见
        assert any(i["name"] == "mine" and i["scope"] == "global"
                   for i in _api(port, "GET", "/api/agents/research/skills")["items"])
    finally:
        sidecar.stop()


# 集成已收口：设置外壳（settings/agents/AgentDetail.tsx）与面板都在集成树里，
# 本用例**不允许 skip**——外壳标记缺失直接失败（不再按「前置未满足」跳过）。
_SHELL_MARKER = harness._REPO.parents[1] / "apps" / "web" / "src" / "components" / "settings" / "agents" / "AgentDetail.tsx"


def test_packaged_agent_skills_panel(tmp_path: Path):
    """设置页面板 DOM 用例（集成收尾：首轮 it_8 的 xfail(strict) 包壳已撤，
    分支修复「复选框绑定本地草稿」随 6ae825e1/dd16304b 合入后本用例必须真通过）：先点开角色详情的 Skills 页签，再在面板里走一遍
    三种模式 / 勾选禁用 / 保存落到服务端 / 窄屏可达。"""
    harness._require_runtime()
    assert _SHELL_MARKER.exists(), "设置外壳 settings/agents/AgentDetail.tsx 缺失：技能面板无处挂载，集成树不完整"
    sidecar = harness._spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        for name, body in (("K", K_BODY), ("L", L_BODY)):
            assert _api(port, "POST", "/api/skills", {"name": name, "body": body})["ok"]
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.set_viewport_size({"width": 1280, "height": 800})
                page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
                # 选择器与 feat/agent13-settings 的 test_packaged_ui_agents_directory 一致：
                # 目录行 li[data-agent-id] [role='option'] → 详情页签 [data-agent-detail] [role='tab']。
                row = page.locator("li[data-agent-id='dev'] [role='option']")
                row.first.wait_for(state="visible", timeout=15_000)
                row.first.click()
                tabs = page.locator("[data-agent-detail] [role='tab']")
                tabs.first.wait_for(state="visible", timeout=10_000)
                tabs.filter(has_text="Skills").click()
                # 面板必须是页签槽位的直接子节点且带 agentId（外壳契约 agents/panels.ts）
                slot = page.locator("[data-agent-panel-slot='skills'] > [data-agent-id]")
                slot.wait_for(state="visible", timeout=10_000)
                assert slot.get_attribute("data-agent-id") == "dev"
                assert slot.get_attribute("data-testid") == "agent-skills"
                page.get_by_test_id("agent-skills-status").wait_for(state="visible", timeout=15_000)
                from playwright.sync_api import expect

                # 状态行的「N usable」= 服务端视图 loaded.visible 的条数（含豁免内置；随发行
                # 内置技能变化，以服务端同一决策为准，不写死数字）
                expected_visible = len(_api(port, "GET", "/api/agents/dev/skills")["loaded"]["visible"])
                assert expected_visible >= 3  # K、L 已装 + 豁免 browser
                expect(page.get_by_test_id("agent-skills-status")).to_contain_text(f"{expected_visible} usable", timeout=15_000)
                query = slot.get_by_role("searchbox")
                scope = slot.get_by_label("All sources")
                status = slot.get_by_label("All statuses")
                k = slot.get_by_test_id("agent-skills-check-K-global")
                other = slot.get_by_test_id("agent-skills-check-L-global")
                scope.select_option("global")
                status.select_option("visible")
                expect(other).to_be_visible()
                query.fill("skill K")
                expect(k).to_be_visible()
                expect(other).to_have_count(0)
                status.select_option("hidden")
                expect(k).to_have_count(0)
                query.clear()
                scope.select_option("")
                status.select_option("")
                expect(other).to_be_visible()
                # 窄屏（设置外壳的目录/详情二选一布局）：从目录进入详情后保存按钮可达。
                # 外壳 P10-01：点行即进入窄屏详情态（narrowDetail），目录与详情互斥显示。
                # 宽屏下已选中 dev → narrowDetail 已为 true，缩到 390px 后详情直接可见，
                # 不必再点目录（目录此时 hidden，点了只会超时）。
                page.set_viewport_size({"width": 390, "height": 844})
                page.locator("[data-agent-detail]").wait_for(state="visible", timeout=10_000)
                assert page.locator("li[data-agent-id='dev'] [role='option']").is_hidden()
                page.locator("[data-agent-detail] [role='tab']").filter(has_text="Skills").click()
                page.get_by_test_id("agent-skills-save").wait_for(state="visible", timeout=10_000)
                # 可达 = 滚动后完整进入视口（固定/不滚动的布局里滚不动会停在外面）
                page.get_by_test_id("agent-skills-save").scroll_into_view_if_needed(timeout=10_000)
                expect(page.get_by_test_id("agent-skills-save")).to_be_in_viewport(ratio=1)
                page.set_viewport_size({"width": 1280, "height": 800})
                # 三种模式单选；继承/关闭下勾选禁用；零项空态与加载中分开
                expect(page.get_by_test_id("agent-skills-mode-inherit")).to_be_checked()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_disabled()
                page.get_by_test_id("agent-skills-mode-selected").check()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_enabled()
                # 切到「仅选中」时默认全选当前可见项；只保留 K（其余逐个取消）
                visible_items = _api(port, "GET", "/api/agents/dev/skills")["items"]
                for item in visible_items:
                    if item["name"] == "K" or item["status"] == "exempt":
                        continue
                    box = page.get_by_test_id(f"agent-skills-check-{item['name']}-{item['scope']}")
                    box.wait_for(state="attached", timeout=10_000)
                    if box.is_checked():
                        box.uncheck()
                expect(page.get_by_test_id("agent-skills-check-L-global")).not_to_be_checked()
                # 技能面板独立保存，切页取消保留草稿，不能由底栏误提交。
                tabs.filter(has_text="Memory").click()
                leave = page.get_by_role("dialog", name="Unsaved changes")
                expect(leave).to_be_visible()
                expect(leave.get_by_role("button", name="Save and continue")).to_have_count(0)
                leave.get_by_role("button", name="Cancel").click()
                expect(other).not_to_be_checked()
                expect(page.locator("[data-agent-save]")).to_be_disabled()
                with page.expect_response(_is_policy_put, timeout=10_000):
                    page.get_by_test_id("agent-skills-save").click()
                # UI 实际发出的保存落到服务端：只有 K 被绑定（确定性断言，不看渲染）
                view = _api(port, "GET", "/api/agents/dev/skills")
                assert [r["name"] for r in view["policy"]["refs"]] == ["K"]
                # 关闭可选技能：零项空态（与加载中分开），勾选重新禁用
                page.get_by_test_id("agent-skills-mode-none").check()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_disabled()
                assert _api(port, "GET", "/api/agents/dev/skills")["policy"]["mode"] == "selected"  # 未保存前服务端不变
            finally:
                browser.close()
    finally:
        sidecar.stop()


@pytest.fixture
def skill_editor(tmp_path):
    from playwright.sync_api import sync_playwright

    harness._require_runtime()
    sidecar = harness._spawn_isolated(tmp_path)
    try:
        sidecar.wait_health()
        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                yield page, sidecar.port, sidecar.home
            finally:
                browser.close()
    finally:
        sidecar.stop()


def _open_skills(page, port):
    page.goto(f"http://127.0.0.1:{port}/settings/agents")
    page.locator("li[data-agent-id='dev'] [role='option']").click()
    page.locator("[data-agent-detail='dev'] [role='tab']", has_text="Skills").click()
    page.get_by_test_id("agent-skills-status").wait_for()


def test_exclusive_edit_full_document(skill_editor):
    from playwright.sync_api import expect

    page, port, home = skill_editor
    url = "/api/agents/dev/skills"
    raw = "---\r\nname: mine\r\n# preserve me\r\ndescription: first\r\ntrigger: both\r\n---\r\n\r\nold body\r\n"
    assert _api(port, "POST", url + "/exclusive", {"name": "mine", "body": raw})["ok"]
    original = next(x for x in _api(port, "GET", url)["exclusive"] if x["name"] == "mine")
    _open_skills(page, port)
    row = page.get_by_test_id("agent-skills-exclusive-mine")
    edit = row.get_by_role("button", name="Edit", exact=True)
    edit.click()
    body = page.get_by_test_id("agent-skills-exclusive-body")
    expect(body).to_have_value(raw.replace("\r\n", "\n"))
    updated = raw.replace("first", "second").replace("old body", "new body")
    body.fill(updated.replace("\r\n", "\n"))
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(url + "/exclusive")) as save:
        page.get_by_test_id("agent-skills-exclusive-save").click()
    assert save.value.request.post_data_json["expected_revision"] == original["file_revision"]
    assert save.value.ok and save.value.json()["ok"]
    expect(row).to_contain_text("second")
    assert (home / "agents/dev/skills/mine/SKILL.md").read_bytes() == updated.encode()
    edit.click()
    expect(body).to_have_value(updated.replace("\r\n", "\n"))


def test_skill_policy_stale_draft(skill_editor):
    from playwright.sync_api import expect

    page, port, _ = skill_editor
    url = "/api/agents/dev/skills"
    assert _api(port, "POST", "/api/skills", {"name": "K", "body": K_BODY})["ok"]
    rev = _api(port, "GET", url)["agent"]["revision"]
    _open_skills(page, port)
    mode = page.get_by_test_id("agent-skills-mode-selected")
    mode.check()
    k = page.get_by_test_id("agent-skills-check-K-global")
    expect(k).to_be_checked()
    winner = _api(port, "PUT", url, {"policy": {"mode": "none", "refs": [], "deny": []}, "expected_revision": rev})["view"]
    assert winner["policy"]["mode"] == "none"
    with page.expect_response(_is_policy_put) as save:
        page.get_by_test_id("agent-skills-save").click()
    assert save.value.request.post_data_json["expected_revision"] == rev
    assert save.value.status == 409 and save.value.json()["code"] == "AGENT_REVISION_CONFLICT"
    expect(page.get_by_test_id("agent-skills").get_by_role("alert")).to_contain_text("Your draft is kept")
    expect(mode).to_be_checked()
    expect(k).to_be_checked()
    current = _api(port, "GET", url)
    assert current["policy"] == winner["policy"] and current["agent"]["revision"] == winner["agent"]["revision"]
    page.get_by_role("button", name="Discard policy draft and reload").click()
    expect(page.get_by_test_id("agent-skills-mode-none")).to_be_checked()
    expect(page.get_by_test_id("agent-skills-save")).to_be_disabled()
