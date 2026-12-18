"""Packaged e2e: P05 独立技能（agent-product-review v1.3 §5）。

两层：

1. ``test_packaged_agent_skills_api_contract`` —— 对**打包 sidecar**（隔离 HOME /
   GINNO_HOME、内核空闲端口）走真实 HTTP 面验证技能策略闭环：保存 → 视图与
   运行时同一决策（同名来源、缺失不回退、专属隔离）→ 发布预览 / 确认 / 重名不
   覆盖。断言打在服务端最终状态（GET 视图 + 磁盘），不依赖 UI 渲染。
2. ``test_packaged_agent_skills_panel`` —— 设置页面板的 DOM 用例（三种模式、
   勾选禁用、重绑、发布预览取消一次再确认）。面板以默认导出交付，**设置外壳由
   别的任务接入**；外壳未接入前（页面找不到 ``[data-testid="agent-skills"]``）
   该条 skip 并写明原因，接入后同一用例自动生效——不算通过。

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


@pytest.mark.xfail(strict=True, reason="skills 分支后续提交修复复选框绑定本地草稿，待收尾复核合入")
def test_packaged_agent_skills_panel(tmp_path: Path):
    """设置 → 智能体 → 技能页签的面板 DOM 用例（集成后外壳已接入，不再 skip）。

    集成实测发现：已合入的 skills 提交（05833885）里「仅选中」复选框的 checked 读的是
    服务端视图 item.selected 而非本地草稿 policy.refs——取消勾选后回弹，保存出去的
    名单与所见不一致。skills 分支后续提交已修（见收尾复核），合入前本用例 xfail(strict)。
    """
    harness._require_runtime()
    sidecar = harness._spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        for name, body in (("K", K_BODY), ("L", L_BODY)):
            assert _api(port, "POST", "/api/skills", {"name": name, "body": body})["ok"]
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
                panel = page.locator('[data-testid="agent-skills"]')
                if panel.first.count() == 0:
                    # 集成后（P04 设置外壳已接入）：面板挂在「设置 → 智能体 → 详情 → 技能」
                    # 页签下，默认停在概览——先选中 dev 再切到技能页签。不再 skip。
                    page.click("li[data-agent-id='dev'] [role='option']")
                    page.get_by_role("tab", name="Skills", exact=True).click()
                panel.first.wait_for(state="visible", timeout=15_000)
                assert panel.first.get_attribute("data-agent-id") == "dev"
                page.set_viewport_size({"width": 1280, "height": 800})
                # 状态行 = 本轮实际可见数（含非豁免内置如 todo）；以服务端为准，不写死 2
                before = _api(port, "GET", "/api/agents/dev/skills")
                visible_n = len(before["loaded"]["visible"])
                assert "K" in before["loaded"]["visible"] and "L" in before["loaded"]["visible"]
                expect(page.get_by_test_id("agent-skills-status")).to_have_text(f"{visible_n} usable", timeout=15_000)
                # 三种模式单选；继承/关闭下勾选禁用；零项空态与加载中分开
                expect(page.get_by_test_id("agent-skills-mode-inherit")).to_be_checked()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_disabled()
                # 「仅选中」预选 = 本轮全部可见项；取消 L 后保存，服务端名单 = 可见项 − L
                page.get_by_test_id("agent-skills-mode-selected").check()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_enabled()
                page.get_by_test_id("agent-skills-check-L-global").uncheck()
                expect(page.get_by_test_id("agent-skills-check-L-global")).not_to_be_checked()
                with page.expect_response(_is_policy_put, timeout=10_000):
                    page.get_by_test_id("agent-skills-save").click()
                view = _api(port, "GET", "/api/agents/dev/skills")
                names = [r["name"] for r in view["policy"]["refs"]]
                assert "K" in names and "L" not in names, names
                assert names == [n for n in before["loaded"]["visible"] if n != "L"]
                # 关闭可选技能：零项空态（与加载中分开），勾选重新禁用
                page.get_by_test_id("agent-skills-mode-none").check()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_disabled()
                assert _api(port, "GET", "/api/agents/dev/skills")["policy"]["mode"] == "selected"  # 未保存前服务端不变
                # 窄屏：保存按钮仍可达
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.get_by_test_id("agent-skills-save")).to_be_in_viewport(ratio=1)
            finally:
                browser.close()
    finally:
        sidecar.stop()
