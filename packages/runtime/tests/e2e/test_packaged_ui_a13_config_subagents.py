"""Packaged-UI e2e（agent-product-review v1.3 P14 子智能体配置）。

被测系统 / 夹具 / 显示矩阵见 ``test_packaged_ui_a13_config.py``（模块 docstring）。
关键手法：父会话的真实 turn 经本地假模型网关回一个 ``spawn_subagent`` 工具调用
（网关按用户消息里的 ``SPAWNTOKEN`` 识别、且该会话尚未派发过），于是「子请求
实际打到哪家供应商、哪个模型」= 网关留档的 ``(Authorization, model)``，不靠 UI 自述。
"""

from __future__ import annotations

import json
import re
import threading

import pytest

import test_packaged_ui_a13_config as base
from test_packaged_ui_a13_config import (  # noqa: F401
    KEY_A,
    KEY_B,
    A13Env,
    all_cells,
    any_lang,
    case,
    create_session,
    open_agents,
    reset_agents,
    wait_until,
    ws_invoke,
)

pytestmark = pytest.mark.e2e

a13 = base.a13  # 模块级夹具：隔离 sidecar + 可记录网关（定义在 test_packaged_ui_a13_config.py）

TYPES = ("researcher", "reviewer", "implementer")


def _spawn_script(req):
    msgs = req["body"]["messages"]
    already = any(m.get("role") == "assistant" and m.get("tool_calls") for m in msgs)
    blob = json.dumps(msgs, ensure_ascii=False)
    m = re.search(r"SPAWNTOKEN-([a-z]+)", blob)
    if m and not already:
        return ("tool", "spawn_subagent", {
            "goal": "Independent task: summarize the release notes and report three bullet points.",
            "agent_type": m.group(1), "constraints": "read-only", "acceptance": "three bullets",
        })
    return ("text", "delegated")


def _chat(env: A13Env):
    return [c for c in env.rec.calls if c["kind"] == "post" and c["path"].endswith("/chat/completions")]


def _dispatch(env: A13Env, agent: str, type_name: str, *, title: str) -> str:
    """从 agent 的新父会话派一个 type_name 子任务；等到子任务完成并回注父会话。"""
    env.rec.script = _spawn_script
    sid = create_session(env, agent_id=agent, title=title, provider="custom", model="M1")
    ws_invoke(env, sid, f"SPAWNTOKEN-{type_name} please delegate")
    wait_until(lambda: len([c for c in _chat(env) if c["key"] == KEY_A and c["model"] == "M1"]) >= 3
               and len(_chat(env)) >= 4, timeout=90, what="子任务完成并回注父会话")
    return sid


def set_provider(env: A13Env, pid: str, **fields) -> None:
    """经 PUT /api/providers 改一家供应商（掩码密钥由服务端还原）；其余不动。"""
    cur = env.api("GET", "/api/providers")
    provs = cur["providers"]
    provs[pid].update(fields)
    r = env.api("PUT", "/api/providers", {"providers": provs, "default_provider": cur.get("default_provider", "custom")})
    assert r.get("ok") is not False, r


def _preview(env: A13Env, agent: str) -> dict:
    rows = env.api("GET", f"/api/agents/{agent}/subagent-models?parent_provider=custom&parent_model=M1")["rows"]
    return {r["type"]: r for r in rows}


def _set_type(env: A13Env, name: str, **fields):
    r = env.api("PUT", f"/api/subagent_types/{name}", fields)
    assert r["ok"], r


def _open_subagents_tab(env: A13Env, page, agent: str = "dev"):
    open_agents(page, env, agent=agent, tab="subagents")
    page.locator("li[data-subagent-type]").first.wait_for(timeout=15_000)


def _binding_value(page, type_name: str, model_label: str) -> str:
    """下拉里显示文本为 model_label 的 option 值（JSON [provider, model]）。"""
    sel = page.locator(f"li[data-subagent-type='{type_name}'] select")
    return sel.locator("option", has_text=model_label).first.get_attribute("value")


def _save(page, env: A13Env, agent: str) -> list:
    puts = []
    page.on("request", lambda r: puts.append(r) if r.method == "PUT" and r.url.endswith(f"/api/agents/{agent}") else None)
    page.click("[data-agent-save]")
    base.wait_saved(page)
    return puts


# ---------------------------------------------------------------------------
# P14-01 父角色独立覆盖
# ---------------------------------------------------------------------------


@case("P14-01")
def test_p14_01_parent_role_override_survives_restart_and_isolated(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        # 只给开发助手的研究型绑定 供应商乙 + M3
        _open_subagents_tab(env, page, "dev")
        sel = page.locator("li[data-subagent-type='researcher'] select")
        sel.select_option(_binding_value(page, "researcher", "M3"))
        assert len(_save(page, env, "dev")) == 1
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}}
        env.restart()
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}}
        # 两角色分别派同型任务
        env.rec.clear()
        p_dev = _dispatch(env, "dev", "researcher", title="p14-01 dev parent")
        dev_children = [c for c in _chat(env)]
        n_dev = len(dev_children)
        p_res = _dispatch(env, "research", "researcher", title="p14-01 research parent")
        res_children = [c for c in _chat(env)][n_dev:]
        # 真实子请求：dev → 乙 M3；research → 类型默认 M2（甲）
        assert any(c["key"] == KEY_B and c["model"] == "M3" for c in dev_children), [(c["key"], c["model"]) for c in dev_children]
        assert not any(c["key"] == KEY_B for c in res_children), [(c["key"], c["model"]) for c in res_children]
        assert any(c["model"] == "M2" for c in res_children), [(c["key"], c["model"]) for c in res_children]
        # 研究员配置与全局类型未改；两个主会话身份不变
        assert env.api("GET", "/api/agents/research")["subagent_models"] == {}
        assert next(t for t in env.api("GET", "/api/subagent_types") if t["name"] == "researcher")["model"] == "M2"
        assert env.api("GET", f"/api/sessions/{p_dev}")["agent_id"] == "dev"
        assert env.api("GET", f"/api/sessions/{p_res}")["agent_id"] == "research"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14-02 多类型与恢复继承
# ---------------------------------------------------------------------------


@case("P14-02")
def test_p14_02_reset_inherit_only_touches_target_row(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}})
    ctx, page = env.new_page()
    try:
        _open_subagents_tab(env, page)
        # 逐行三种来源：本人覆盖 / 类型默认 / 跟随父会话
        src = {ty: page.locator(f"li[data-subagent-type='{ty}']").inner_text() for ty in TYPES}
        assert "Own override" in src["researcher"] and "Own override" in src["reviewer"]
        assert "Follows parent session" in src["implementer"]  # 无类型默认 → 跟随父会话
        assert "Type default: M2" in src["researcher"]
        # 恢复继承（研究型）→ 只移除研究型覆盖，保存 1 次
        page.locator("li[data-subagent-type='researcher'] select").select_option("")
        assert len(_save(page, env, "dev")) == 1
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"reviewer": {"provider": "custom", "model": "M2"}}
        env.rec.clear()
        for ty in TYPES:
            _dispatch(env, "dev", ty, title=f"p14-02 {ty}")
        kinds = {(c["key"], c["model"]) for c in _chat(env)}
        assert (KEY_B, "M3") not in kinds, kinds           # 研究型覆盖已移除
        assert (KEY_A, "M2") in kinds                      # 研究型走类型默认 M2
        # 评审型仍 M2（本人覆盖），执行型走父会话 M1：按会话分别核对
        pv = _preview(env, "dev")
        assert pv["researcher"]["effective"] == {"provider": "custom", "model": "M2", "source": "type"}
        assert pv["reviewer"]["effective"] == {"provider": "custom", "model": "M2", "source": "override"}
        assert pv["implementer"]["effective"] == {"provider": "custom", "model": "M1", "source": "parent"}
        # 保存一次无其它配置丢失
        dev = env.api("GET", "/api/agents/dev")
        assert dev["name"] == "Dev Agent" and dev["tools_allow"] == ["*"]
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14-03 供应商默认和失效
# ---------------------------------------------------------------------------


@case("P14-03")
def test_p14_03_provider_default_then_invalid_fallbacks(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": ""}})  # 乙的供应商默认
    ctx, page = env.new_page()
    try:
        # 首次解析：乙默认 M3
        pv = _preview(env, "dev")
        assert pv["researcher"]["effective"] == {"provider": "beta", "model": "M3", "source": "override"} and not pv["researcher"]["invalid_reason"]
        env.rec.clear()
        _dispatch(env, "dev", "researcher", title="p14-03 default")
        assert any(c["key"] == KEY_B and c["model"] == "M3" for c in _chat(env)), [(c["key"], c["model"]) for c in _chat(env)]
        # 禁用乙 → 行内显示原绑定 + 原因 + 实际回退来源；不对乙发请求
        set_provider(env, "beta", enabled=False)
        pv = _preview(env, "dev")
        assert pv["researcher"]["invalid_reason"] and pv["researcher"]["effective"]["source"] == "type"
        assert pv["researcher"]["effective"]["model"] == "M2"
        _open_subagents_tab(env, page)
        row = page.locator("li[data-subagent-type='researcher']")
        row.locator("[role='status']").wait_for(timeout=10_000)
        assert "invalid" in row.locator("[role='status']").inner_text().lower() and "Type default" in row.inner_text()
        assert json.loads(row.locator("select").input_value()) == ["beta", ""]  # 原绑定保留可改
        env.rec.clear()
        _dispatch(env, "dev", "researcher", title="p14-03 disabled provider")
        assert not any(c["key"] == KEY_B for c in _chat(env)) and any(c["model"] == "M2" for c in _chat(env))
        # 恢复乙、移除显式模型（= 供应商默认）→ 仍 M3
        set_provider(env, "beta", enabled=True)
        assert env.api("PUT", "/api/agents/dev", {"subagent_models": {"researcher": {"provider": "beta", "model": "M3"}}})["ok"]
        assert env.api("PUT", "/api/agents/dev", {"subagent_models": {"researcher": {"provider": "beta", "model": ""}}})["ok"]
        assert _preview(env, "dev")["researcher"]["effective"]["model"] == "M3"
        # 清空乙默认 → 回落类型默认 M2（空模型无默认可用）
        set_provider(env, "beta", default_model="", model="", models=[])
        pv = _preview(env, "dev")
        assert pv["researcher"]["effective"] == {"provider": "custom", "model": "M2", "source": "type"}, pv["researcher"]
        env.rec.clear()
        _dispatch(env, "dev", "researcher", title="p14-03 no provider default")
        assert not any(c["key"] == KEY_B for c in _chat(env)) and any(c["model"] == "M2" for c in _chat(env))
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14-04 类型表加载失败
# ---------------------------------------------------------------------------


@case("P14-04")
def test_p14_04_save_error_is_associated_with_rejected_type(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    _open_subagents_tab(env, page)
    row = page.locator("li[data-subagent-type='researcher']")
    pick = row.locator("select")
    original = pick.input_value()
    pick.select_option(value=_binding_value(page, "researcher", "M1") if 'M1' not in original else "")
    endpoint = re.compile(r".*/api/agents/dev$")

    def stale_binding(route):
        if route.request.method != "PUT":
            return route.continue_()
        body = route.request.post_data_json
        body["subagent_models"]["researcher"] = {"provider": "ghost", "model": "M9"}
        route.continue_(post_data=json.dumps(body))

    page.route(endpoint, stale_binding)
    try:
        page.locator("[data-agent-save]").click()
        row.locator('[role="alert"]').wait_for(timeout=5000)
        assert "ghost" in row.locator('[role="alert"]').inner_text()
        assert pick.get_attribute("aria-invalid") == "true"
        assert page.locator('li[data-subagent-type] [aria-invalid="true"]').count() == 1
        pick.select_option(value=original)
        assert row.locator('[role="alert"]').count() == 0
    finally:
        page.unroute(endpoint, stale_binding)
        ctx.close()


@case("P14-04")
def test_p14_04_type_table_load_failure_keeps_bindings(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}})
    ctx, page = env.new_page()
    try:
        # 模拟类型目录请求失败
        page.route(re.compile(r".*/api/agents/dev/subagent-models.*"), lambda route: route.abort())
        page.goto(env.base + base.AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        open_agents(page, env, agent="dev", tab="subagents")
        alert = page.locator("[data-agent-detail] [role='alert']")
        alert.wait_for(timeout=10_000)
        assert "Failed to load sub-agent types" in alert.inner_text()
        assert alert.get_by_role("button", name=base.any_lang("subagents.retry").pattern and re.compile("^(Retry|重试)$")).count() == 1
        assert page.locator("li[data-subagent-type]").count() == 0  # 不用空表冒充无配置
        # 编辑角色名称并保存：不提交空映射，两项绑定原值保持
        base.detail_tab(page, "identity")
        page.fill("[id$='-name']", "Dev Renamed")
        puts = _save(page, env, "dev")
        assert len(puts) == 1
        body = json.loads(puts[0].post_data)
        assert "subagent_models" not in body, body
        dev = env.api("GET", "/api/agents/dev")
        assert dev["name"] == "Dev Renamed"
        assert dev["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
        # 未知类型 / 无供应商的显式覆盖：保存失败且无部分写入
        code, resp = env.api_raw("PUT", "/api/agents/dev", {"name": "Dev Broken", "subagent_models": {"nope-type": {"provider": "custom", "model": "M1"}}})
        assert (code in (400, 422)) or (code == 200 and resp.get("ok") is False), (code, resp)  # 保存被拒
        assert env.api("GET", "/api/agents/dev")["name"] == "Dev Renamed"
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
        # 幽灵供应商（未配置的 provider）的显式覆盖：保存失败且无部分写入
        code, resp = env.api_raw("PUT", "/api/agents/dev", {"name": "Dev Broken", "subagent_models": {"researcher": {"provider": "ghost", "model": "M1"}}})
        assert code == 200 and resp.get("ok") is False, (code, resp)
        assert "unknown provider" in resp["error"] and "ghost" in resp["error"], resp
        assert env.api("GET", "/api/agents/dev")["name"] == "Dev Renamed"
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
        # 恢复目录加载 → 重试 → 两行回显
        page.unroute(re.compile(r".*/api/agents/dev/subagent-models.*"))
        base.detail_tab(page, "subagents")
        try:
            page.locator("li[data-subagent-type='researcher']").wait_for(timeout=6000)  # 重新进入页签即重取成功
        except AssertionError:
            retry = page.get_by_role("button", name=re.compile("^(Retry|重试)$"))
            retry.scroll_into_view_if_needed()
            try:
                retry.click(timeout=4000)
            except Exception:
                # 被粘性保存条遮挡时走 DOM click 完成功能流；遮挡本身由显示矩阵 P14-04-load-failed 判定
                retry.evaluate("e => e.click()")
            page.locator("li[data-subagent-type='researcher']").wait_for(timeout=10_000)
        assert page.locator("li[data-subagent-type]").count() == len(env.api("GET", "/api/subagent_types"))
        # 已存绑定事后失效（供应商被禁用）：行内仍展示原绑定；UI 只改名字保存时
        # 仅浏览类型表后改名，未修改覆盖时不重写绑定，原值必须保留。
        set_provider(env, "beta", enabled=False)
        page.reload(wait_until="load")
        page.wait_for_selector("[data-agent-detail='dev']")
        base.detail_tab(page, "subagents")
        row = page.locator("li[data-subagent-type='researcher']")
        row.locator("[role='status']").wait_for(timeout=10_000)
        assert json.loads(row.locator("select").input_value()) == ["beta", "M3"]
        base.detail_tab(page, "identity")
        page.fill("[id$='-name']", "Dev Kept Invalid")
        puts = _save(page, env, "dev")
        assert len(puts) == 1
        body = json.loads(puts[0].post_data)
        assert "subagent_models" not in body, body
        assert body["name"] == "Dev Kept Invalid"
        kept = env.api("GET", "/api/agents/dev")
        assert kept["name"] == "Dev Kept Invalid"
        assert kept["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
        # 也保留旧客户端整表原样回传失效绑定时的兼容性验证。
        assert env.api("PUT", "/api/agents/dev", {"subagent_models": kept["subagent_models"]})["ok"]
        assert env.api("GET", "/api/agents/dev")["subagent_models"] == kept["subagent_models"]
    finally:
        ctx.close()
        set_provider(env, "beta", enabled=True)


# ---------------------------------------------------------------------------
# P14-05 工具与技能上限
# ---------------------------------------------------------------------------


@case("P14-05")
def test_p14_05_tool_and_skill_cap_intersection(a13):
    env = a13
    reset_agents(env)
    env.api("POST", "/api/skills", {"name": "K", "body": "---\nname: K\ndescription: skill K\ntrigger: both\n---\nK-BODY-SECRET\n"})
    # 父：只允许读（含 use_skill 做对照）且关闭 K；子类型允许读写。
    # spawn_subagent 不在权限豁免集（worker_bus/tools.py：用户显式配置 tools_allow 即按表裁剪），
    # 父要能派子任务必须显式列入——这是前置，不是被测的交集规则。
    PARENT_TOOLS = ["read_file", "grep_files", "use_skill", "list_skills", "spawn_subagent"]
    assert env.api("PUT", "/api/agents/dev", {"tools_allow": PARENT_TOOLS})["ok"]
    r = env.api("PUT", "/api/agents/dev/skills", {"policy": {"mode": "inherit", "refs": [], "deny": ["K"]}})
    assert r["ok"] and "K" not in r["view"]["loaded"]["visible"]
    _set_type(env, "researcher", model="M2", tools_allow=["read_file", "grep_files", "write_file", "use_skill"])
    ctx, page = env.new_page()
    try:
        env.rec.clear()
        env.rec.script = lambda req: _spawn_then_use(req)
        sid = create_session(env, agent_id="dev", title="p14-05 cap", provider="custom", model="M1")
        ws_invoke(env, sid, "SPAWNTOKEN-researcher delegate")
        wait_until(lambda: len(_chat(env)) >= 4, timeout=90, what="子任务跑完")
        child = [c for c in _chat(env) if c["model"] == "M2"]
        tools = {t["function"]["name"] for t in child[0]["body"].get("tools", [])}
        assert "write_file" not in tools, tools            # 写入 0 次可用
        assert {"read_file", "grep_files"} <= tools        # 授权读取可用
        outs = [str(m.get("content")) for c in child for m in c["body"]["messages"] if m.get("role") == "tool"]
        assert outs and "K" in outs[-1] and ("disabled" in outs[-1].lower() or "off" in outs[-1].lower()), outs[-1:]
        assert not any("K-BODY-SECRET" in json.dumps(c["body"]) for c in _chat(env))  # K 正文 0 次
        # 收紧类型至仅写 → 交集为空：无工具执行；父权限不扩大
        _set_type(env, "researcher", tools_allow=["write_file"])
        env.rec.clear()
        sid2 = create_session(env, agent_id="dev", title="p14-05 empty", provider="custom", model="M1")
        ws_invoke(env, sid2, "SPAWNTOKEN-researcher delegate")
        wait_until(lambda: len([c for c in _chat(env) if c["model"] == "M2"]) >= 1, timeout=90, what="空交集子任务起跑")
        child2 = [c for c in _chat(env) if c["model"] == "M2"]
        wait_until(lambda: len(child2) >= 1 and (not child2[-1]["body"].get("tools") or len(_chat(env)) >= 3), timeout=60, what="子任务结束")
        tools2 = {t["function"]["name"] for t in child2[0]["body"].get("tools", [])}
        assert not (tools2 & {"read_file", "grep_files", "write_file", "use_skill", "bash"}), tools2
        assert env.api("GET", "/api/agents/dev")["tools_allow"] == PARENT_TOOLS
        # 显示：未设限制 vs 无可用工具 可区分
        pv = _preview(env, "dev")
        assert pv["researcher"]["tools_allow"] == ["write_file"]
        _open_subagents_tab(env, page)
        assert "write_file" in page.locator("li[data-subagent-type='researcher']").inner_text()
        assert "Unrestricted" not in page.locator("li[data-subagent-type='researcher']").inner_text()
        _set_type(env, "implementer", tools_allow=[])
        page.reload(wait_until="load")
        _open_subagents_tab(env, page)
        assert "Unrestricted" in page.locator("li[data-subagent-type='implementer']").inner_text()
    finally:
        ctx.close()


def _spawn_then_use(req):
    msgs = req["body"]["messages"]
    has_tc = any(m.get("role") == "assistant" and m.get("tool_calls") for m in msgs)
    blob = json.dumps(msgs, ensure_ascii=False)
    if "SPAWNTOKEN" in blob and not has_tc:
        return ("tool", "spawn_subagent", {"goal": "Read the notes and use skill K.", "agent_type": "researcher"})
    if "SPAWNTOKEN" not in blob and not has_tc:
        return ("tool", "use_skill", {"name": "K"})  # 子任务：请求 K
    return ("text", "ok")


# ---------------------------------------------------------------------------
# P14-06 全局类型影响
# ---------------------------------------------------------------------------


@case("P14-06")
def test_p14_06_global_type_edit_cancel_confirm_and_impact(a13):
    env = a13
    reset_agents(env)
    assert env.api("PUT", "/api/agents/writer", {"subagent_models": {"researcher": {"provider": "beta", "model": "M3"}}})["ok"]
    ctx, page = env.new_page()
    try:
        open_agents(page, env, agent="dev", tab="tools")
        # 展开类型卡片：点卡片头部的类型名（不能用全页首个 "researcher" 文本——
        # 前序用例给 dev 留了研究型覆盖时，工具页签里更靠前的是覆盖行徽标）
        page.locator("div.cursor-pointer span.font-mono", has_text=re.compile(r"^researcher$")).first.click()
        edit_btn = page.locator("button[aria-label*='researcher']").filter(has_text=any_lang("subagents.globalEdit"))
        edit_btn.wait_for(state="visible", timeout=10_000)
        # 影响范围：继承人数（dev + research）与显式覆盖者（writer）
        puts = []
        page.on("request", lambda r: puts.append(r) if r.method == "PUT" and "/api/subagent_types/" in r.url else None)
        edit_btn.click()
        dlg = page.get_by_role("dialog")
        dlg.wait_for(timeout=10_000)
        title = dlg.inner_text()
        assert "researcher" in title, title
        assert "2 inherit" in title and "1 override" in title, title
        # 弹窗标明影响范围；与个人保存按钮动作名不同
        assert dlg.get_by_role("button", name=any_lang("subagents.confirmGlobal")).count() == 1
        assert any_lang("subagents.confirmGlobal").pattern not in any_lang("cloneDlg.confirm").pattern
        # 先取消：全局写入 0 次
        dlg.get_by_role("button", name=any_lang("subagents.cancelGlobal")).click()
        dlg.wait_for(state="detached", timeout=5_000)
        page.wait_for_timeout(500)
        assert puts == []
        typ0 = next(t for t in env.api("GET", "/api/subagent_types") if t["name"] == "researcher")
        assert typ0["model"] == "M2"
        # 改提示 / 默认模型 / 工具后再确认：只改类型一次
        notes = base.tr("typeModelNote")
        card = edit_btn.locator("xpath=ancestor::div[contains(@class,'rounded-lg border')][1]")
        model_in = card.locator(f"input[placeholder*='{notes[0]}'], input[placeholder*='{notes[1]}']")
        model_in.wait_for(state="visible", timeout=10_000)
        model_in.fill("M3")
        assert model_in.input_value() == "M3"
        edit_btn.click()
        dlg.wait_for(timeout=10_000)
        dlg.get_by_role("button", name=any_lang("subagents.confirmGlobal")).click()
        wait_until(lambda: len(puts) == 1, timeout=10, what="全局保存恰好一次")
        assert json.loads(puts[0].post_data)["model"] == "M3", puts[0].post_data
        typ = next(t for t in env.api("GET", "/api/subagent_types") if t["name"] == "researcher")
        assert typ["model"] == "M3"
        # 两个继承者用新默认，显式覆盖保持
        pv_dev, pv_res, pv_w = _preview(env, "dev"), _preview(env, "research"), _preview(env, "writer")
        assert pv_dev["researcher"]["effective"] == {"provider": "custom", "model": "M3", "source": "type"}
        assert pv_res["researcher"]["effective"] == {"provider": "custom", "model": "M3", "source": "type"}
        assert pv_w["researcher"]["effective"] == {"provider": "beta", "model": "M3", "source": "override"}
        assert env.api("GET", "/api/agents/writer")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}}
        # 工具限制对三者均生效：类型收紧到只读后，三个角色派出的子请求都没有 write_file
        assert env.api("PUT", "/api/subagent_types/researcher", {"tools_allow": ["read_file", "grep_files"]})["ok"]
        env.rec.clear()
        for ag in ("dev", "research", "writer"):
            _dispatch(env, ag, "researcher", title=f"p14-06 {ag}")
        children = [c for c in _chat(env) if not (c["key"] == KEY_A and c["model"] == "M1")]
        assert len(children) >= 3, [(c["key"], c["model"]) for c in children]
        for c in children:
            names = {t["function"]["name"] for t in c["body"].get("tools", [])}
            assert "write_file" not in names and "bash" not in names, names
        assert {(c["key"], c["model"]) for c in children} >= {(KEY_A, "M3"), (KEY_B, "M3")}
    finally:
        ctx.close()


@case("P14-06")
def test_p14_06_global_type_stale_draft(a13):
    from playwright.sync_api import expect

    env = a13
    reset_agents(env)
    base.set_lang(env, "en")
    url = "/api/subagent_types/researcher"
    initial = next(t for t in env.api("GET", "/api/subagent_types") if t["name"] == "researcher")
    ctx, page = env.new_page()
    try:
        open_agents(page, env, agent="dev", tab="tools")
        page.locator("div.cursor-pointer span.font-mono", has_text=re.compile(r"^researcher$")).first.click()
        edit = page.locator("button[aria-label*='researcher']").filter(has_text=any_lang("subagents.globalEdit"))
        card = edit.locator("xpath=ancestor::div[contains(@class,'rounded-lg border')][1]")
        model = card.locator(f"input[placeholder*='{base.tr('typeModelNote')[0]}']")
        expect(model).to_have_value("M2")
        model.fill("M3")
        edit.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("researcher")
        winner = env.api("PUT", url, {"expected_revision": initial["revision"], "model": "M1"})["type"]
        assert winner["model"] == "M1" and winner["revision"] != initial["revision"]
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(url)) as save:
            dialog.get_by_role("button", name=any_lang("subagents.confirmGlobal")).click()
        assert save.value.request.post_data_json["expected_revision"] == initial["revision"]
        assert save.value.status == 409 and save.value.json()["code"] == "SUBAGENT_TYPE_REVISION_CONFLICT"
        expect(card.get_by_role("status")).to_contain_text("Your draft is still here")
        expect(model).to_have_value("M3")
        assert next(t for t in env.api("GET", "/api/subagent_types") if t["name"] == "researcher") == winner
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14-07 子会话与个人会话
# ---------------------------------------------------------------------------


@case("P14-07")
def test_p14_07_child_session_under_parent_row_result_once(a13):
    env = a13
    reset_agents(env)
    ctx, page = env.new_page()
    try:
        env.rec.clear()
        env.rec.script = _spawn_script
        page.goto(env.base + "/", wait_until="load")
        page.locator("textarea").first.wait_for(state="visible", timeout=30_000)
        page.locator("textarea").first.fill("SPAWNTOKEN-researcher delegate")
        page.locator("textarea").first.press("Enter")
        sid = wait_until(lambda: next((s["id"] for s in env.api("GET", "/api/sessions") if s.get("title") == "SPAWNTOKEN-researcher delegate"), None),
                         timeout=30, what="UI 创建父会话")["id"] if False else wait_until(
            lambda: [s["id"] for s in env.api("GET", "/api/sessions") if s.get("title") == "SPAWNTOKEN-researcher delegate"],
            timeout=30, what="UI 创建父会话")[0]

        def _results() -> list:
            hist = env.api("GET", f"/api/sessions/{sid}/history")["messages"]
            return [b for m in hist for b in (m.get("blocks") or []) if isinstance(b, dict) and b.get("kind") == "subagent_result"]
        wait_until(lambda: [c for c in _chat(env) if c["key"] == KEY_A and c["model"] == "M1" and len(c["body"]["messages"]) >= 6],
                   timeout=90, what="结果回注父会话")
        results = wait_until(lambda: _results() or None, timeout=30, what="子任务成果块落盘")
        child_ids = {b.get("sessionId") for b in results}
        assert len(child_ids) == 1 and len(results) == 1, results  # 仅父会话下 1 个子会话；成果只回传一次
        child = env.api("GET", f"/api/sessions/{child_ids.pop()}")
        assert child["type"] == "subagent" and child["parent_session_id"] == sid
        assert child["subagent"]["agent_type"] == "researcher" and child["subagent"]["status"] == "done"
        assert env.api("GET", f"/api/sessions/{sid}")["agent_id"] == "dev"
        assert [a["id"] for a in env.api("GET", "/api/agents")] == ["dev", "research", "writer"]  # 不创建个人智能体
        # 显示：子任务缩进显示在父行下（父行下方、左缘更靠右）；类型 / 状态 / 实际模型可读；只一份结果卡
        sidebar = page.locator("#workspace-sessions")
        parent_row = sidebar.get_by_text("SPAWNTOKEN-researcher delegate", exact=True)
        child_row = sidebar.get_by_text("Independent task", exact=False)
        child_row.wait_for(state="visible", timeout=20_000)
        assert child_row.count() == 1
        pb, cb = parent_row.bounding_box(), child_row.bounding_box()
        assert cb["y"] > pb["y"] and cb["x"] > pb["x"] + 4, (pb, cb)
        assert page.get_by_test_id("subagent-result-card").count() <= 1
        # 子行：类型徽标 + 状态（可访问 title）；打开子会话：类型与实际模型 M2 可读
        row_html = child_row.locator("xpath=ancestor::button[1]").inner_html()
        assert 'title="Subagent type: researcher"' in row_html and "Status:" in row_html, row_html
        child_row.click()
        wait_until(lambda: "M2" in page.locator("body").inner_text() and "researcher" in page.locator("body").inner_text(),
                   timeout=20, what="子会话页显示类型与实际模型")
        assert page.get_by_test_id("subagent-result-card").count() <= 1
    finally:
        ctx.close()


# P14-07 补充（跨项目 / 时间视图、可暂停子任务、重启）：基础断言见上方
# test_p14_07_child_session_under_parent_row_result_once。

CHILD_GOAL = "Independent task: summarize the release notes and report three bullet points."


def _spawn_hold_script(req):
    """父会话：首个请求派研究型子任务；子请求（M3）挂起到 release；其后回文本。"""
    msgs = req["body"]["messages"]
    already = any(m.get("role") == "assistant" and m.get("tool_calls") for m in msgs)
    m = re.search(r"SPAWNTOKEN-([a-z]+)", json.dumps(msgs))
    if m and not already:
        return ("tool", "spawn_subagent", {
            "goal": CHILD_GOAL, "agent_type": m.group(1),
            "constraints": "read-only", "acceptance": "three bullets",
        })
    if req["model"] == "M3":
        return ("hold", "p14-07-child")
    return ("text", "delegated")


def _children(env: A13Env, sid: str) -> list:
    return [s for s in env.api("GET", "/api/sessions") if s.get("parent_session_id") == sid]


def _assert_nested(page, parent_title: str, *, status: str) -> None:
    """父行下恰好 1 条缩进子行；类型、状态、实际模型可读。"""
    parent = page.locator(".nav-item").filter(has=page.get_by_text(parent_title, exact=True)).first
    parent.wait_for(timeout=15_000)
    kids = parent.locator("xpath=following-sibling::div[1]//div[contains(@class,'nav-item')]")
    kids.first.wait_for(timeout=15_000)
    assert kids.count() == 1, kids.count()
    kid = kids.first
    # 缩进：子行内容（行首状态图标所在按钮）比父行内容靠右 ≥12px（深度缩进是行内 padding）
    pb, cb = parent.locator("button").first.bounding_box(), kid.locator("button").first.bounding_box()
    assert cb["x"] >= pb["x"] + 12, (pb, cb)
    rb = parent.bounding_box()
    assert cb["y"] >= rb["y"] + rb["height"] - 1, (rb, cb)  # 且位于父行下方（DOM 上是父行的后续兄弟容器）
    assert kid.get_by_text("researcher", exact=True).count() == 1, kid.inner_text()
    assert kid.locator("[title^='Subagent type: researcher']").count() == 1
    wait_until(lambda: kid.locator(f"[title*='{status}']").first.is_visible(), timeout=15,
               what=f"子行状态显示为 {status}；实际行文本={kid.inner_text()!r}")
    assert kid.get_by_text("M3", exact=True).count() == 1, kid.inner_text()  # 实际模型


@case("P14-07")
def test_p14_07_child_row_across_views_paused_and_restart(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}})
    agents0 = sorted(a["id"] for a in env.api("GET", "/api/agents"))
    proj = env.tmp_path / "p14-07-proj"
    proj.mkdir(exist_ok=True)
    folder = env.api("POST", "/api/folders", {"path": str(proj), "name": "P14 Proj", "access": "rw"})["folder"]
    title = "p14-07 parent"
    made = env.api("POST", "/api/sessions", {
        "project_slug": "default", "workspace": str(env.tmp_path / "ws"), "title": title,
        "agent_id": "dev", "provider": "custom", "model": "M1",
        "context_folders": [folder["id"]], "primary_folder": folder["id"],
    })
    assert made.get("ok") is not False, made
    sid = made.get("session_id") or made["id"]
    assert env.api("GET", f"/api/sessions/{sid}").get("primary_folder") == folder["id"]
    env.rec.script = _spawn_hold_script
    env.rec.clear()
    t = threading.Thread(target=ws_invoke, args=(env, sid, "SPAWNTOKEN-researcher please delegate"), daemon=True)
    t.start()
    try:
        wait_until(lambda: len(_children(env, sid)) == 1 and env.rec.held.get("p14-07-child"), timeout=90, what="子会话出现且子请求挂起")
        kid = _children(env, sid)[0]
        cid = kid["id"]
        assert kid["type"] == "subagent" and kid["title"].startswith(CHILD_GOAL[:30]), kid
        assert env.api("GET", f"/api/sessions/{kid['id']}").get("parent_session_id") == sid  # parent_session_id 准确
        assert kid["agent_id"] == "dev" and kid.get("provider") == "beta" and kid.get("model") == "M3", kid
        assert sorted(a["id"] for a in env.api("GET", "/api/agents")) == agents0  # 子任务不创建个人智能体
        ctx, page = env.new_page()
        try:
            page.goto(env.base + "/", wait_until="load")
            page.get_by_role("button", name="Time", exact=True).click()
            _assert_nested(page, title, status="Running")
            # 切到项目视图：父行落在项目分组里，子行仍缩进其下
            page.get_by_role("button", name="Projects", exact=True).click()
            page.get_by_text("P14 Proj", exact=True).first.wait_for(timeout=10_000)
            _assert_nested(page, title, status="Running")
            # 释放子任务 → 完成；成果只回传一次；父 ID 不变
            env.rec.release("p14-07-child")
            t.join(timeout=120)
            wait_until(lambda: _children(env, sid)[0].get("subagent", {}).get("status") == "done", timeout=90, what="子任务完成")
            wait_until(lambda: len([c for c in _chat(env) if c["key"] == KEY_A]) >= 3, timeout=60, what="父会话收到回注")
            hist = json.dumps(env.api("GET", f"/api/sessions/{sid}/history"), ensure_ascii=False)
            assert hist.count("released") == 1, hist.count("released")  # 子回复正文只出现一次
            # 成果块（subagent_result）恰好一份，且指向这一个子会话
            blocks = [b for m in env.api("GET", f"/api/sessions/{sid}/history")["messages"]
                      for b in (m.get("blocks") or []) if isinstance(b, dict) and b.get("kind") == "subagent_result"]
            assert len(blocks) == 1 and blocks[0].get("sessionId") == cid, blocks
            assert len(_children(env, sid)) == 1 and _children(env, sid)[0]["id"] == cid
            assert env.api("GET", f"/api/sessions/{sid}")["id"] == sid
            _assert_nested(page, title, status="Completed")
            assert page.locator(".nav-item").get_by_text("released", exact=True).count() <= 1
        finally:
            ctx.close()
        # 重启：父子关系与父 ID 不变，子会话仍只有 1 个
        env.restart()
        kids = _children(env, sid)
        assert len(kids) == 1 and kids[0]["id"] == cid and kids[0]["parent_session_id"] == sid, kids
        ctx, page = env.new_page()
        try:
            page.goto(env.base + "/", wait_until="load")
            page.get_by_role("button", name="Time", exact=True).click()
            _assert_nested(page, title, status="Completed")
            assert json.dumps(env.api("GET", f"/api/sessions/{sid}/history"), ensure_ascii=False).count("released") == 1
        finally:
            ctx.close()
    finally:
        env.rec.release("p14-07-child")
        t.join(timeout=10)


# ---------------------------------------------------------------------------
# P14-08 复制时选择绑定
# ---------------------------------------------------------------------------


@case("P14-08")
def test_p14_08_clone_with_and_without_subagent_bindings(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}})
    ctx, page = env.new_page()
    try:
        types0 = env.api("GET", "/api/subagent_types")
        for i, checked in enumerate((False, True)):
            open_agents(page, env, agent="dev")
            base.more_action(page, "clone")
            page.wait_for_selector("[data-clone-opt='subagentModels']")
            box = page.locator("[data-clone-opt='subagentModels']")
            assert not box.is_checked()  # 初始未选（独立勾选框）
            if checked:
                box.check()
            page.get_by_role("dialog").get_by_role("button", name=any_lang("cloneDlg.confirm"), exact=True).last.click()
            page.wait_for_selector("[role='dialog']", state="detached", timeout=10_000)
            copies = [a for a in env.api("GET", "/api/agents") if a["id"].startswith("dev")]
            copies = [a for a in copies if a["id"] != "dev"]
            copy = copies[-1]
            if not checked:
                assert copy["subagent_models"] == {}
            else:
                assert copy["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
                # 编辑第二个副本 → 源角色与类型库不变
                assert env.api("PUT", f"/api/agents/{copy['id']}", {"subagent_models": {"researcher": {"provider": "custom", "model": "M1"}}})["ok"]
                assert env.api("GET", "/api/agents/dev")["subagent_models"] == {"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}}
                assert env.api("GET", "/api/subagent_types") == types0
                # 副本概览：覆盖项数量与明细相符（概览 1 → 子智能体页签 1 行为本人覆盖）
                open_agents(page, env, agent=copy["id"], tab="overview")
                page.wait_for_selector(f"[data-agent-overview='{copy['id']}']")
                overview = page.locator(f"[data-agent-overview='{copy['id']}']").inner_text()
                _open_subagents_tab(env, page, copy["id"])
                owned = page.locator("li[data-subagent-type]").filter(has_text=base.tr("subagents.override")[0])
                n_owned = owned.count()
                m = re.search(r"Sub-agent model overrides\s*(\d+)", overview) or re.search(r"(\d+)\s*Sub-agent model overrides", overview)
                assert m and int(m.group(1)) == n_owned == 1, (overview, n_owned)
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14-09 团队成员派子任务
# ---------------------------------------------------------------------------


@case("P14-09")
def test_p14_09_team_member_dispatch_uses_member_agent_and_limits(a13):
    env = a13
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}})
    _set_type(env, "researcher", model="M2", tools_allow=["read_file", "grep_files", "write_file"])
    team = env.api("POST", "/api/teams", {"name": "研发群", "project_slug": "a13", "mode": "mention"})["team"]
    member = env.api("POST", f"/api/teams/{team['id']}/members", {"agent_id": "dev", "display_name": "研究员", "restrict_tools": ["read_*", "grep_*"]})["member"]
    other = env.api("POST", "/api/teams", {"name": "行业群", "project_slug": "a13", "mode": "mention"})["team"]
    env.api("POST", f"/api/teams/{other['id']}/members", {"agent_id": "dev", "display_name": "行业研究员"})
    ctx, page = env.new_page()
    try:
        msid = member["session_id"]
        env.rec.clear()
        env.rec.script = _spawn_script
        ws_invoke(env, msid, "SPAWNTOKEN-researcher delegate")
        wait_until(lambda: len([c for c in _chat(env) if c["key"] == KEY_B]) >= 1, timeout=90, what="成员派出的子任务打到成员角色的覆盖")
        child = [c for c in _chat(env) if c["key"] == KEY_B and c["model"] == "M3"]
        tools = {t["function"]["name"] for t in child[0]["body"].get("tools", [])}
        assert "write_file" not in tools and {"read_file", "grep_files"} <= tools, tools  # 受团队禁写限制
        # 仅原话题（成员会话）收到结果；个人列表与另一群均无该任务正文
        def _has(sid_: str) -> bool:
            return "Independent task" in json.dumps(env.api("GET", f"/api/sessions/{sid_}/history"), ensure_ascii=False)
        wait_until(lambda: _has(msid), timeout=30, what="成员会话收到子任务成果")
        other_member = env.api("GET", f"/api/teams/{other['id']}")["team"]["members"][0]
        assert not _has(other_member["session_id"])
        personal = [s for s in env.api("GET", "/api/sessions") if (s.get("parent_session_id") == msid) or s.get("team_id") == team["id"]]
        assert personal == [], personal  # 子任务不进个人列表
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P14 显示矩阵
# ---------------------------------------------------------------------------

LONG_PROVIDER = "乙 Provider Beta " + "长名称" * 20  # 长供应商名


def _st_rows(env, page):
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}, "reviewer": {"provider": "custom", "model": "M2"}})
    _open_subagents_tab(env, page)
    return "P14-02", "three-sources", page.locator("li[data-subagent-type='implementer'] select")


def _st_invalid(env, page):
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": ""}})
    set_provider(env, "beta", enabled=False)
    _open_subagents_tab(env, page)
    page.locator("li[data-subagent-type='researcher'] [role='status']").wait_for(timeout=10_000)
    return "P14-03", "invalid-binding", page.locator("li[data-subagent-type='researcher'] select")


def _st_long_provider(env, page):
    reset_agents(env, bindings={"researcher": {"provider": "beta", "model": "M3"}})
    set_provider(env, "beta", name=LONG_PROVIDER)
    set_provider(env, "custom", name="甲" * 40)
    _open_subagents_tab(env, page)
    return "P14-03", "long-provider-name", page.locator("li[data-subagent-type='researcher'] select")


def _st_load_failed(env, page):
    reset_agents(env)
    page.route(re.compile(r".*/subagent-models.*"), lambda route: route.abort())
    _open_subagents_tab_noload(env, page)
    page.locator("[data-agent-detail] [role='alert']").wait_for(timeout=10_000)
    return "P14-04", "load-failed-retry", page.locator("[data-agent-detail] [role='alert'] button")


def _open_subagents_tab_noload(env, page):
    page.goto(env.base + base.AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]", timeout=20_000)
    page.click("li[data-agent-id='dev'] [role='option']")
    page.wait_for_selector("[data-agent-detail='dev']")
    base.detail_tab(page, "subagents")


def _st_impact(env, page):
    reset_agents(env)
    assert env.api("PUT", "/api/agents/writer", {"subagent_models": {"researcher": {"provider": "beta", "model": "M3"}}})["ok"]
    open_agents(page, env, agent="dev", tab="tools")
    edit = page.get_by_role("button", name=any_lang("subagents.globalEdit")).first
    edit.scroll_into_view_if_needed()
    edit.click()
    # 弹窗标题「Impact: <类型名>」；.first 打开的是类型表第一项（explore），不写死 researcher
    page.get_by_text(re.compile(r"^(Impact: \S+|影响范围：\S+)")).wait_for(timeout=10_000)
    return "P14-06", "global-impact", page.get_by_role("button", name=any_lang("subagents.cancelGlobal"))


P14_DISPLAY_STATES = {
    "P14-02-rows": _st_rows,
    "P14-03-invalid": _st_invalid,
    "P14-03-long": _st_long_provider,
    "P14-04-load-failed": _st_load_failed,
    "P14-06-impact": _st_impact,
}


@pytest.mark.parametrize("state", list(P14_DISPLAY_STATES))
@pytest.mark.parametrize("cell,lang,theme", all_cells())
def test_p14_display_matrix(a13, cell, lang, theme, state):
    env = a13
    viewport, scale = cell.values
    ctx, page = env.new_page(viewport=viewport, lang=lang, theme=theme, scale=scale)
    try:
        base.set_lang(env, lang)
        case_id, state_name, reach = P14_DISPLAY_STATES[state](env, page)
        rep = base.audit_display(env, page, case_id, f"{state_name}-{cell.id}", reach=reach)
        base.assert_language(page, lang)
        assert rep["theme"] == theme
    finally:
        ctx.close()


@case("P14-01", "P14-02", "P14-03", "P14-04", "P14-05", "P14-06", "P14-07", "P14-08", "P14-09")
def test_p14_display_contrast_summary(a13):
    base.assert_no_contrast_issues(a13, "P14-02", "P14-03", "P14-04", "P14-06")
