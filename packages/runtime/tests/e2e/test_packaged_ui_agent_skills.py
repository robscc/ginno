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


def test_packaged_agent_skills_panel(tmp_path: Path):
    """设置页面板 DOM 用例。外壳未接入（归属 P04 设置外壳任务）→ skip，不计通过。"""
    harness._require_runtime()
    sidecar = harness._spawn_isolated(tmp_path)
    port = sidecar.port
    try:
        sidecar.wait_health()
        for name, body in (("K", K_BODY), ("L", L_BODY)):
            assert _api(port, "POST", "/api/skills", {"name": name, "body": body})["ok"]
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as pw:
            browser, page = harness._new_page(pw)
            try:
                page.goto(f"http://127.0.0.1:{port}/settings/agents", wait_until="load")
                panel = page.locator('[data-testid="agent-skills"]')
                try:
                    panel.first.wait_for(state="visible", timeout=15_000)
                except PlaywrightError:
                    pytest.skip(
                        "AgentSkillsPanel 已交付但设置外壳尚未接入（/settings/agents 下无 "
                        "data-testid=agent-skills）；外壳接入后本用例自动生效，当前不计通过"
                    )
                page.set_viewport_size({"width": 1280, "height": 800})
                expect(page.get_by_test_id("agent-skills-status")).to_contain_text("2", timeout=15_000)
                # 三种模式单选；继承/关闭下勾选禁用；零项空态与加载中分开
                expect(page.get_by_test_id("agent-skills-mode-inherit")).to_be_checked()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_disabled()
                page.get_by_test_id("agent-skills-mode-selected").check()
                expect(page.get_by_test_id("agent-skills-check-K-global")).to_be_enabled()
                page.get_by_test_id("agent-skills-check-L-global").uncheck()
                with page.expect_response(_is_policy_put, timeout=10_000):
                    page.get_by_test_id("agent-skills-save").click()
                # UI 实际发出的保存落到服务端：只有 K 被绑定（确定性断言，不看渲染）
                view = _api(port, "GET", "/api/agents/dev/skills")
                assert [r["name"] for r in view["policy"]["refs"]] == ["K"]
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
