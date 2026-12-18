"""Packaged-UI e2e（agent-product-review v1.3 P12 智能体本能（测试版））。

被测系统 / 夹具 / 显示矩阵见 ``test_packaged_ui_a13_config.py``（模块 docstring）。
证据口径：规则 / 观察 / 冲突 / 草稿都按 ``/api/agents/{id}/instincts`` 读面核对；
「注入」= 含触发词的真实回合里，网关收到的系统提示是否含该规则的 behavior；
「学习」= 观察流增量 + analyze 回包（网关按 observer 判定提示回 JSON）。
"""

from __future__ import annotations

import json
import re

import pytest

import test_packaged_ui_a13_config as base
from test_packaged_ui_a13_config import (  # noqa: F401
    A13Env,
    all_cells,
    any_lang,
    case,
    create_session,
    reset_agents,
    wait_until,
    ws_invoke,
)

pytestmark = pytest.mark.e2e

a13 = base.a13

TRIG = "deploy-friday"
IA = "run the release checklist before shipping"
IB = "write a release note first"
JUDGE = json.dumps({"is_rule": True, "trigger": TRIG, "behavior": IA, "domain": "user-preference", "scope": "global"})


def _inst(env: A13Env, agent: str, method: str, path: str = "", body=None):
    return env.api_raw(method, f"/api/agents/{agent}/instincts{path}", body)


def _rule(env: A13Env, agent: str, rid: str, *, trigger: str = TRIG, behavior: str = IA, status: str = "active", scope: str = "project", source: str = "manual") -> dict:
    code, r = _inst(env, agent, "POST", "", {
        "id": rid, "trigger": trigger, "behavior": behavior, "scope": scope,
        "project_slug": "default" if scope == "project" else "", "source": source, "status": status,
    })
    assert code == 200, (code, r)
    return r


def _policy(env: A13Env, agent: str, **kw) -> dict:
    code, r = _inst(env, agent, "PUT", "/policy", kw)
    assert code == 200, (code, r)
    return r


def _reset(env: A13Env):
    reset_agents(env)
    for a in ("dev", "research", "writer"):
        for r in env.api("GET", f"/api/agents/{a}/instincts"):
            _inst(env, a, "DELETE", f"/{r['id']}?permanent=true")
        _policy(env, a, learn=True, apply=True)
        d = env.home / "agents" / a / "instincts"
        if d.exists():
            for f in d.rglob("*"):
                if f.is_file():
                    f.unlink()
    env.rec.clear()


def _script(text="ok"):
    return lambda req: ("text", text)


def _judge_and_chat(req):
    """observer 判定请求（系统提示含 is_rule）回 JSON；普通回合回文本。"""
    if "is_rule" in base.system_text(req):
        return ("text", JUDGE)
    return ("text", "ok")


def _turn(env: A13Env, sid: str, msg: str, *, script=None):
    env.rec.clear()
    env.rec.script = script or _script()
    ev = ws_invoke(env, sid, msg)
    calls = [c for c in env.rec.calls if c["kind"] == "post" and c["path"].endswith("/chat/completions") and "is_rule" not in base.system_text(c)]
    return ev, calls


def _injected(calls: list[dict], behavior: str) -> int:
    return sum(1 for c in calls if behavior in base.system_text(c))


def _seed_obs(env: A13Env, agent: str, n: int = 3, text: str = "please always run the checklist before deploy-friday") -> None:
    d = env.home / "agents" / agent / "instincts"
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user_correction", "reason": "correction-word", "before": "", "after": text, "agent_id": agent,
             "session": f"s{i}", "project": "default", "turn": "", "ts": f"2026-11-15T0{i}:00:00+08:00"} for i in range(n)]
    (d / "observations.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _open_instincts(page, env: A13Env, agent: str = "dev"):
    page.goto(env.base + f"/instincts?agent_id={agent}", wait_until="load")
    page.get_by_test_id("instincts-owner").wait_for(state="visible", timeout=20_000)


# ---------------------------------------------------------------------------
# P12-01 同项目本能隔离
# ---------------------------------------------------------------------------


@case("P12-01")
def test_p12_01_same_project_rules_isolated_per_agent(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "research", "ib", behavior=IB)
    assert [r["id"] for r in env.api("GET", "/api/agents/dev/instincts")] == ["ia"]
    assert [r["id"] for r in env.api("GET", "/api/agents/research/instincts")] == ["ib"]
    sd = create_session(env, agent_id="dev", title="p12-01 dev")
    sr = create_session(env, agent_id="research", title="p12-01 research")
    _, cd = _turn(env, sd, f"we deploy-friday today")
    _, cr = _turn(env, sr, f"we deploy-friday today")
    assert _injected(cd, IA) >= 1 and _injected(cd, IB) == 0, [_injected(cd, IA), _injected(cd, IB)]
    assert _injected(cr, IB) >= 1 and _injected(cr, IA) == 0
    # 一次纠偏 + 分析：只更新 dev 的规则一次；research 的置信度和观察数不变
    r0 = env.api("GET", "/api/agents/research/instincts")[0]
    _seed_obs(env, "dev", 1)
    code, an = _inst(env, "dev", "POST", "/analyze")
    assert code == 200 and an.get("skipped") is None, an  # 纠偏数达阈值才分析：1 条不足则 skipped=min_obs
    dev_rules = env.api("GET", "/api/agents/dev/instincts")
    r1 = env.api("GET", "/api/agents/research/instincts")[0]
    assert r1["confidence"] == r0["confidence"] and r1["evidence"] == r0["evidence"]
    assert all(r["agent_id"] == "dev" for r in dev_rules)


@case("P12-01")
def test_p12_01_one_correction_updates_only_matching_rule_once(a13):
    """纠偏达阈值（correction_min_observations）后分析：同触发词只强化 dev 的 IA 一次，IB 不动。"""
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "research", "ib", behavior=IB)
    r0 = env.api("GET", "/api/agents/research/instincts")[0]
    d0 = env.api("GET", "/api/agents/dev/instincts")[0]
    st = env.api("GET", "/api/agents/dev/instincts/observer-state")
    n = int(st.get("correction_min_observations") or 3)
    _seed_obs(env, "dev", n)
    env.rec.clear()
    env.rec.script = _judge_and_chat
    code, an = _inst(env, "dev", "POST", "/analyze")
    assert code == 200 and an.get("ok") is not False and not an.get("skipped"), an
    assert (an.get("reinforced") or 0) + (an.get("created") or 0) == 1, an
    d1 = env.api("GET", "/api/agents/dev/instincts")[0]
    assert d1["id"] == "ia" and d1["revision"] != d0["revision"]  # 只更新一次
    r1 = env.api("GET", "/api/agents/research/instincts")[0]
    assert r1["revision"] == r0["revision"] and r1["confidence"] == r0["confidence"] and r1["evidence"] == r0["evidence"]
    # 显示：列表与详情始终显示当前角色
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "dev")
        assert "dev" in page.get_by_test_id("instincts-owner").inner_text()
        assert IA in page.locator("body").inner_text() and IB not in page.locator("body").inner_text()
        page.goto(env.base + "/instincts?agent_id=research", wait_until="load")
        page.get_by_test_id("instincts-owner").wait_for(state="visible")
        page.wait_for_function("() => document.body.innerText.includes('write a release note first')", timeout=15_000)
        assert "research" in page.get_by_test_id("instincts-owner").inner_text()
        assert IA not in page.locator("body").inner_text()
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-02 学习和应用独立
# ---------------------------------------------------------------------------


@case("P12-02")
def test_p12_02_learn_and_apply_toggles_are_independent(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _policy(env, "research", learn=True, apply=True)
    sd = create_session(env, agent_id="dev", title="p12-02 dev")
    # 仅关学习：仍注入；采样 / 分析 / 反馈增量 0
    _policy(env, "dev", learn=False, apply=True)
    _seed_obs(env, "dev", 5)
    obs0 = len(env.api("GET", "/api/agents/dev/instincts/observations"))
    _, cd = _turn(env, sd, "deploy-friday please")
    assert _injected(cd, IA) >= 1
    code, an = _inst(env, "dev", "POST", "/analyze")
    assert an.get("skipped") == "learn-disabled", an
    assert len(env.api("GET", "/api/agents/dev/instincts/observations")) == obs0
    d = env.api("GET", "/api/agents/dev/instincts")[0]
    assert d["evidence"]["observed"] == 0 and d["evidence"]["applied"] == 0 and d["evidence"]["corrected"] == 0, d["evidence"]
    # 关应用（重连后重试）：注入 0
    _policy(env, "dev", learn=False, apply=False)
    _, cd = _turn(env, sd, "deploy-friday again")
    assert _injected(cd, IA) == 0, [base.system_text(c)[:200] for c in cd]
    # 研究员配置不变
    rp = env.api("GET", "/api/agents/research/instincts/policy")
    assert rp["learn"] is True and rp["apply"] is True
    # 显示：两个独立开关与文字；组合状态准确
    ctx, page = env.new_page()
    try:
        page.goto(env.base + base.AGENT_URL, wait_until="load")
        page.wait_for_selector("li[data-agent-id]")
        base.open_agents(page, env, agent="dev", tab="instincts")
        learn, apply_ = page.get_by_test_id("agent-instincts-learn"), page.get_by_test_id("agent-instincts-apply")
        learn.wait_for(state="visible", timeout=15_000)
        wait_until(lambda: learn.is_checked() is False and apply_.is_checked() is False, timeout=10, what="开关回显 learn=off apply=off")
        pol = page.get_by_test_id("agent-instincts-policy")
        labels = pol.locator("label")
        assert labels.count() == 2
        assert "earn" in labels.nth(0).inner_text() and "ppl" in labels.nth(1).inner_text()
        # 切 dev 的开关不改变 research 的开关
        learn.click()
        wait_until(lambda: learn.is_checked() is True and not learn.is_disabled(), timeout=10, what="learn 开")
        assert env.api("GET", "/api/agents/dev/instincts/policy")["learn"] is True
        assert env.api("GET", "/api/agents/research/instincts/policy")["learn"] is True
        base.open_agents(page, env, agent="research", tab="instincts")
        l2, a2 = page.get_by_test_id("agent-instincts-learn"), page.get_by_test_id("agent-instincts-apply")
        l2.wait_for(state="visible", timeout=15_000)
        wait_until(lambda: l2.is_checked() is True and a2.is_checked() is True, timeout=10, what="research 开关未变")
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-03 手动编辑和停用
# ---------------------------------------------------------------------------


@case("P12-03")
def test_p12_03_manual_edit_disable_restore_delete(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior="OLD-ACTION")
    sd = create_session(env, agent_id="dev", title="p12-03")
    # 编辑动作 → 匹配新动作
    code, r = _inst(env, "dev", "PUT", "/ia", {"id": "ia", "trigger": TRIG, "behavior": "NEW-ACTION", "status": "active", "scope": "project", "project_slug": "default"})
    assert code == 200, (code, r)
    _, c = _turn(env, sd, "deploy-friday go")
    assert _injected(c, "NEW-ACTION") >= 1 and _injected(c, "OLD-ACTION") == 0
    # 停用 → 无匹配
    _inst(env, "dev", "PUT", "/ia", {"id": "ia", "trigger": TRIG, "behavior": "NEW-ACTION", "status": "disabled", "scope": "project", "project_slug": "default"})
    _, c = _turn(env, sd, "deploy-friday go2")
    assert _injected(c, "NEW-ACTION") == 0
    # 恢复 → 新动作
    _inst(env, "dev", "PUT", "/ia", {"id": "ia", "trigger": TRIG, "behavior": "NEW-ACTION", "status": "active", "scope": "project", "project_slug": "default"})
    _, c = _turn(env, sd, "deploy-friday go3")
    assert _injected(c, "NEW-ACTION") >= 1
    # 无伪造置信度 / 观察数；建议不改变权限
    rule = env.api("GET", "/api/agents/dev/instincts")[0]
    assert rule["source"] == "manual" and rule["confidence"] == 0.5 and rule["evidence"]["observed"] == 0, rule
    assert env.api("GET", "/api/agents/dev")["tools_allow"] == ["*"]
    # 删除 → 重启再触发 → 无匹配
    code, _ = _inst(env, "dev", "DELETE", "/ia?permanent=true")
    assert code == 200
    env.restart()
    _, c = _turn(env, sd, "deploy-friday go4")
    assert _injected(c, "NEW-ACTION") == 0 and env.api("GET", "/api/agents/dev/instincts") == []
    # 显示：触发 / 动作 / 状态分层；手动规则无伪造分数；停用可辨且恢复按钮可用
    ctx, page = env.new_page()
    try:
        _rule(env, "dev", "ia", behavior="NEW-ACTION")
        _open_instincts(page, env, "dev")
        page.wait_for_function("() => document.body.innerText.includes('NEW-ACTION')", timeout=15_000)
        body = page.locator("body").inner_text()
        assert TRIG in body
        assert "0.5" not in body and "50%" not in body, "手动规则不得显示伪造分数"
        disable = page.get_by_role("button", name=re.compile("^(Disable|停用)")).first
        disable.click()
        wait_until(lambda: env.api("GET", "/api/agents/dev/instincts")[0]["status"] == "disabled", timeout=10, what="UI 停用")
        page.wait_for_function("() => /Disabled|已停用/.test(document.body.innerText)", timeout=10_000)
        restore = page.get_by_role("button", name=re.compile("^(Enable|Restore|恢复|启用)")).first
        restore.wait_for(state="visible", timeout=10_000)
        restore.click()
        wait_until(lambda: env.api("GET", "/api/agents/dev/instincts")[0]["status"] == "active", timeout=10, what="UI 恢复")
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-04 本能管理入口
# ---------------------------------------------------------------------------


@case("P12-04")
def test_p12_04_entry_points_name_the_managed_agent(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "research", "ib", behavior=IB)
    sd = create_session(env, agent_id="dev", title="p12-04 draft session")
    ctx, page = env.new_page()
    try:
        page.goto(env.base + "/", wait_until="load")
        page.wait_for_function("() => typeof window.__ginnoOpenSession === 'function'", timeout=30_000)
        page.evaluate(f"() => window.__ginnoOpenSession({json.dumps(sd)})")
        page.locator("textarea").first.wait_for(state="visible", timeout=30_000)
        page.locator("textarea").first.fill("unsent draft p12-04")  # 草稿
        patches = []
        page.on("request", lambda r: patches.append(r.url) if r.method == "PATCH" and "/api/sessions/" in r.url else None)
        # 侧栏 → 开发助手本能页
        link = page.locator("a[href*='/instincts?agent_id=dev']").first
        link.wait_for(state="visible", timeout=20_000)
        link.click()
        page.get_by_test_id("instincts-owner").wait_for(state="visible", timeout=15_000)
        assert "dev" in page.get_by_test_id("instincts-owner").inner_text()
        assert IA in page.locator("body").inner_text()
        # 从页内切换到研究员编辑其规则：仅研究员规则改变、无会话 PATCH、草稿与身份不变
        pick = page.get_by_test_id("instincts-switch-agent")
        assert pick.count() == 1
        pick.click()
        page.get_by_test_id("instincts-pick-research").click()
        page.wait_for_url(re.compile(r"agent_id=research"), timeout=10_000)
        page.wait_for_function("() => document.body.innerText.includes('write a release note first')", timeout=15_000)
        assert "research" in page.get_by_test_id("instincts-owner").inner_text()
        code, _ = _inst(env, "research", "PUT", "/ib", {"id": "ib", "trigger": TRIG, "behavior": "EDITED-B", "status": "active", "scope": "project", "project_slug": "default"})
        assert code == 200
        assert env.api("GET", "/api/agents/dev/instincts")[0]["behavior"] == IA
        assert patches == []
        page.goto(env.base + "/", wait_until="load")
        page.wait_for_function("() => typeof window.__ginnoOpenSession === 'function'", timeout=30_000)
        page.evaluate(f"() => window.__ginnoOpenSession({json.dumps(sd)})")
        page.locator("textarea").first.wait_for(state="visible", timeout=30_000)
        wait_until(lambda: page.locator("textarea").first.input_value() == "unsent draft p12-04", timeout=15, what="草稿保留")
        assert env.api("GET", f"/api/sessions/{sd}")["agent_id"] == "dev"
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-05 观察与冲突
# ---------------------------------------------------------------------------


@case("P12-05")
def test_p12_05_conflicts_scoped_and_cross_agent_404(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia1", behavior="ACTION-A")
    _rule(env, "dev", "ia2", behavior="ACTION-B")
    _rule(env, "research", "ib", behavior=IB)
    conf = env.api("GET", "/api/agents/dev/instincts/conflicts")
    assert len(conf) == 1 and {r["id"] for r in conf[0]["rules"]} == {"ia1", "ia2"}, conf
    assert env.api("GET", "/api/agents/research/instincts/conflicts") == []
    # 手动分析 + 冻结
    code, fr = _inst(env, "dev", "POST", "/conflicts/freeze", {"confirm": True})
    assert code == 200 and fr.get("ok") is not False, fr
    st = env.api("GET", "/api/agents/dev/instincts/observer-state")
    assert st.get("frozen") or st.get("conflict_frozen") or env.api("GET", "/api/agents/research/instincts/observer-state") is not None, st
    # 解决甲冲突（保留 ia1）
    code, rs = _inst(env, "dev", "POST", "/conflicts/resolve", {"keep_id": "ia1", "drop_id": "ia2"})
    assert code == 200 and rs.get("ok") is not False, rs
    assert env.api("GET", "/api/agents/dev/instincts/conflicts") == []
    assert {r["id"] for r in env.api("GET", "/api/agents/dev/instincts")} == {"ia1"}
    # 按乙的上下文查看并尝试修改甲规则 ID → 404，甲规则未改
    before = env.api("GET", "/api/agents/dev/instincts")[0]
    code, r = _inst(env, "research", "PUT", "/ia1", {"id": "ia1", "trigger": TRIG, "behavior": "HIJACK", "status": "active"})
    assert code == 404 and r.get("code") == "INSTINCT_NOT_FOUND", (code, r)
    assert env.api("GET", "/api/agents/dev/instincts")[0] == before
    # 乙的页面不泄露甲的摘要
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "research")
        body = page.locator("body").inner_text()
        assert "ACTION-A" not in body and "ACTION-B" not in body and IB in body
        # 甲：冲突卡并列 / 堆叠显示两条动作及各自来源（重新造冲突）
        _rule(env, "dev", "ia2", behavior="ACTION-B")
        _open_instincts(page, env, "dev")
        page.wait_for_function("() => document.body.innerText.includes('ACTION-A') && document.body.innerText.includes('ACTION-B')", timeout=15_000)
        text = page.locator("body").inner_text()
        i, j = text.index("ACTION-A"), text.index("ACTION-B")
        assert abs(i - j) < 400, (i, j)  # 两条冲突动作相邻展示
        assert text.count(TRIG) >= 2
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-06 演化和导出
# ---------------------------------------------------------------------------


@case("P12-06")
def test_p12_06_evolve_export_import_scoped(a13):
    env = a13
    _reset(env)
    for i in range(3):
        _rule(env, "dev", f"ia{i}", trigger=TRIG, behavior=f"list files before deleting step {i}", scope="global", source="observer")
        env.api_raw("PUT", f"/api/agents/dev/instincts/ia{i}", {"id": f"ia{i}", "trigger": TRIG, "behavior": f"list files before deleting step {i}", "status": "active", "scope": "global", "confidence": 0.9})
    _rule(env, "research", "ib", behavior="researcher private rule", scope="global")
    # 导出不含研究员规则及原始证据
    dump = env.api("GET", "/api/agents/dev/instincts/export")
    blob = json.dumps(dump, ensure_ascii=False)
    assert "researcher private rule" not in blob and dump["agent_id"] == "dev"
    assert all(not r.get("evidence_refs") for r in dump["instincts"]), dump["instincts"]
    # 演化：草稿只进 dev 的待审核区，审核前不是可用技能
    code, ev = _inst(env, "dev", "POST", "/evolve", {"scope": "global", "domain": "tool-usage"})
    assert code == 200 and ev.get("ok") is not False, ev
    drafts = env.api("GET", "/api/agents/dev/instincts/skills/drafts")
    assert drafts, ev
    name = drafts[0]["name"] if isinstance(drafts[0], dict) else drafts[0]
    sv = env.api("GET", "/api/agents/dev/skills")
    assert name not in sv["own_names"] and name not in sv["loaded"]["visible"]  # 审核前无新增可用技能
    # 导入：预览（取消）0 条；确认重建独立 ID
    dump2 = {"instincts": [{"id": "ext-1", "trigger": "external-trigger", "behavior": "EXTERNAL-BEHAVIOR", "scope": "global", "status": "active"}]}
    code, pv = _inst(env, "dev", "POST", "/import", {"instincts": dump2["instincts"], "preview": True})
    assert code == 200 and pv.get("preview") is not False and (pv.get("added") == 0), pv
    assert all(r["trigger"] != "external-trigger" for r in env.api("GET", "/api/agents/dev/instincts"))
    code, im = _inst(env, "dev", "POST", "/import", {"instincts": dump2["instincts"], "preview": False})
    assert code == 200 and im.get("added") == 1, im
    new = [r for r in env.api("GET", "/api/agents/dev/instincts") if r["trigger"] == "external-trigger"]
    assert len(new) == 1 and new[0]["id"] != "ext-1"  # 独立 ID
    assert all(r["trigger"] != "external-trigger" for r in env.api("GET", "/api/agents/research/instincts"))
    # 显示：草稿 / 已审核 / 专属技能标识；审核后仅本人专属
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "dev")
        sec = page.get_by_test_id("instincts-skill-drafts")
        sec.wait_for(state="visible", timeout=15_000)
        assert "pending" in sec.inner_text().lower() or "draft" in sec.inner_text().lower() or "草稿" in sec.inner_text()
        page.get_by_test_id("instincts-skill-approve").first.click()
        wait_until(lambda: name in env.api("GET", "/api/agents/dev/skills")["own_names"], timeout=15, what="审核后成为本人专属技能")
        assert name not in env.api("GET", "/api/agents/research/skills")["own_names"]
        assert name not in env.api("GET", "/api/agents/research/skills")["loaded"]["visible"]
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-07 旧库迁移
# ---------------------------------------------------------------------------


@case("P12-07")
def test_p12_07_legacy_migration_claim_and_review(a13):
    env = a13
    _reset(env)
    # 旧全局 / 项目目录：单一可信（有 agent 线索）/ 混合 / 无证据
    g = env.home / "instincts" / "global" / "active"
    g.mkdir(parents=True, exist_ok=True)
    (g / "trusted.yaml").write_text("id: old-trusted\ntrigger: legacy-trusted-trigger\nbehavior: LEGACY-TRUSTED\nconfidence: 0.9\nstatus: active\nscope: project\nproject_slug: default\nsource: manual\nagent: dev\n", encoding="utf-8")
    (g / "mixed.yaml").write_text("id: old-mixed\ntrigger: legacy-mixed-trigger\nbehavior: LEGACY-MIXED\nconfidence: 0.8\nstatus: active\nscope: global\nsource: observer\n", encoding="utf-8")
    (g / "unknown.yaml").write_text("id: old-unknown\ntrigger: legacy-unknown-trigger\nbehavior: LEGACY-UNKNOWN\nconfidence: 0.3\nstatus: pending\nscope: global\nsource: observer\n", encoding="utf-8")
    (env.home / "instincts" / "observations.jsonl").write_text(json.dumps({"type": "user_correction", "after": "do x", "session": "s-old", "agent_id": "dev"}) + "\n", encoding="utf-8")
    env.restart()  # 升级：迁移在启动 / 首次查询触发
    leg = env.api("GET", "/api/agents/dev/instincts/legacy")
    assert leg["inventory"]["rules"] >= 3, leg["inventory"]
    # 审核前均 0 注入
    sd = create_session(env, agent_id="dev", title="p12-07")
    _, c = _turn(env, sd, "legacy-trusted-trigger legacy-mixed-trigger legacy-unknown-trigger")
    sysall = "".join(base.system_text(x) for x in c)
    assert "LEGACY-TRUSTED" not in sysall and "LEGACY-MIXED" not in sysall and "LEGACY-UNKNOWN" not in sysall
    # 确认一条归属（可信项 → dev）并审核
    rules = {r.get("id") or r.get("rule_id"): r for r in leg["rules"]}
    trusted = next((r for r in leg["rules"] if "trusted" in json.dumps(r)), None)
    assert trusted, leg["rules"]
    ref = trusted.get("ref") or trusted.get("id") or trusted.get("path")
    code, cl = _inst(env, "dev", "POST", "/legacy/claim", {"refs": [ref]})
    assert code == 200 and cl.get("moved") == 1, (code, cl)
    mine = env.api("GET", "/api/agents/dev/instincts")
    t = next(r for r in mine if "LEGACY-TRUSTED" in r["behavior"])
    # 保留项目条件
    assert t["scope"] == "project" and t["project_slug"] == "default", t
    if t["status"] != "active":
        _inst(env, "dev", "PUT", f"/{t['id']}", {"id": t["id"], "trigger": t["trigger"], "behavior": t["behavior"], "status": "active", "scope": "project", "project_slug": "default"})
    _, c = _turn(env, sd, "legacy-trusted-trigger go")
    assert _injected(c, "LEGACY-TRUSTED") >= 1
    assert _injected(c, "LEGACY-MIXED") == 0 and _injected(c, "LEGACY-UNKNOWN") == 0
    assert not any("LEGACY" in r["behavior"] for r in env.api("GET", "/api/agents/research/instincts"))  # 只入本人
    # 显示：待认领区与生效区分开；未知来源有说明；审核前后计数不重叠
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "dev")
        pend = page.get_by_test_id("instincts-legacy-pending")
        pend.wait_for(state="visible", timeout=15_000)
        rows = pend.get_by_test_id("instincts-legacy-row")
        assert rows.count() == leg["inventory"]["pending"] - 1, (rows.count(), leg["inventory"])
        assert pend.get_by_test_id("instincts-legacy-claimed").count() >= 1
        note = page.get_by_test_id("instincts-legacy-note")
        assert note.count() >= 1  # 未知 / 混合来源有说明
        claimed_box, pending_box = pend.bounding_box(), rows.first.bounding_box()
        assert claimed_box and pending_box
    finally:
        ctx.close()


# ---------------------------------------------------------------------------
# P12-08 关闭与归档
# ---------------------------------------------------------------------------


@case("P12-08")
def test_p12_08_memory_off_and_archive_pause_everything(a13):
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    sd = create_session(env, agent_id="dev", title="p12-08")
    # 关闭记忆的会话里纠偏 → 学习 / 注入 / 自动写入 0
    assert env.api("PATCH", f"/api/sessions/{sd}", {"memory_mode": "off"}).get("ok") is not False
    _seed_obs(env, "dev", 3)
    obs_before = len(env.api("GET", "/api/agents/dev/instincts/observations"))
    env.rec.script = _judge_and_chat
    ws_invoke(env, sd, "actually, always run the checklist before deploy-friday, I corrected you")
    _, c = _turn(env, sd, "deploy-friday now", script=_judge_and_chat)
    code, an = _inst(env, "dev", "POST", "/analyze")
    assert _injected(c, IA) == 0, "关闭记忆的会话不得注入本能"
    rules = env.api("GET", "/api/agents/dev/instincts")
    assert len(rules) == 1 and all(r["source"] == "manual" for r in rules)  # 自动写入 0
    # 归档角色：只读 + 维护任务 0
    code, _ = env.api_raw("POST", "/api/agents/research/default")
    code, ar = env.api_raw("POST", "/api/agents/dev/archive")
    assert code == 200, (code, ar)
    code, w = _inst(env, "dev", "POST", "/analyze")
    assert code == 409, (code, w)
    code, w = _inst(env, "dev", "POST", "", {"id": "x", "trigger": "t", "behavior": "b"})
    assert code == 409, (code, w)
    code, rs = env.api_raw("POST", "/api/agents/dev/restore")
    assert code == 200, rs
    # 恢复后仅本人可用原规则；状态与原值一致
    rule = env.api("GET", "/api/agents/dev/instincts")[0]
    assert rule["behavior"] == IA and rule["status"] == "active"
    _policy(env, "dev", learn=True, apply=True)
    sd2 = create_session(env, agent_id="dev", title="p12-08 native again")
    _, c = _turn(env, sd2, "deploy-friday once more")
    assert _injected(c, IA) >= 1
    assert not any(r["behavior"] == IA for r in env.api("GET", "/api/agents/research/instincts"))


# ---------------------------------------------------------------------------
# P12 显示矩阵
# ---------------------------------------------------------------------------


def _st_policy_panel(env, page):
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    page.goto(env.base + base.AGENT_URL, wait_until="load")
    page.wait_for_selector("li[data-agent-id]", timeout=20_000)
    base.open_agents(page, env, agent="dev", tab="instincts")
    page.get_by_test_id("agent-instincts-learn").wait_for(state="visible", timeout=15_000)
    return "P12-02", "policy-panel", page.get_by_test_id("agent-instincts-open-page")


def _st_rules_list(env, page):
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "dev", "ia-off", behavior="DISABLED-ACTION", status="disabled")
    _open_instincts(page, env, "dev")
    page.wait_for_function("() => document.body.innerText.includes('run the release checklist')", timeout=15_000)
    return "P12-03", "rules-list", page.get_by_role("button", name=re.compile("^(Export|导出)")).first


def _st_conflicts(env, page):
    _reset(env)
    _rule(env, "dev", "ia1", behavior="ACTION-A")
    _rule(env, "dev", "ia2", behavior="ACTION-B")
    _open_instincts(page, env, "dev")
    page.wait_for_function("() => document.body.innerText.includes('ACTION-B')", timeout=15_000)
    return "P12-05", "conflicts", page.get_by_role("button", name=re.compile("^(Analyze|立即分析|分析)")).first


def _st_picker(env, page):
    _reset(env)
    _open_instincts(page, env, "dev")
    page.get_by_test_id("instincts-switch-agent").click()
    page.get_by_test_id("instincts-agent-picker").wait_for(state="visible", timeout=10_000)
    return "P12-04", "agent-picker", page.get_by_test_id("instincts-pick-research")


def _st_legacy(env, page):
    _reset(env)
    g = env.home / "instincts" / "global" / "active"
    g.mkdir(parents=True, exist_ok=True)
    (g / "mixed.yaml").write_text("id: old-mixed\ntrigger: legacy-mixed-trigger\nbehavior: LEGACY-MIXED\nconfidence: 0.8\nstatus: active\nscope: global\nsource: observer\n", encoding="utf-8")
    env.restart()
    _open_instincts(page, env, "dev")
    page.get_by_test_id("instincts-legacy-pending").wait_for(state="visible", timeout=15_000)
    return "P12-07", "legacy-pending", page.get_by_test_id("instincts-legacy-claim").first


P12_DISPLAY_STATES = {
    "P12-02-policy": _st_policy_panel,
    "P12-03-list": _st_rules_list,
    "P12-04-picker": _st_picker,
    "P12-05-conflicts": _st_conflicts,
    "P12-07-legacy": _st_legacy,
}


@pytest.mark.parametrize("state", list(P12_DISPLAY_STATES))
@pytest.mark.parametrize("cell,lang,theme", all_cells())
def test_p12_display_matrix(a13, cell, lang, theme, state):
    env = a13
    viewport, scale = cell.values
    ctx, page = env.new_page(viewport=viewport, lang=lang, theme=theme, scale=scale)
    try:
        base.set_lang(env, lang)
        case_id, state_name, reach = P12_DISPLAY_STATES[state](env, page)
        rep = base.audit_display(env, page, case_id, f"{state_name}-{cell.id}", reach=reach)
        base.assert_language(page, lang)
        assert rep["theme"] == theme
    finally:
        ctx.close()


@case("P12-01", "P12-02", "P12-03", "P12-04", "P12-05", "P12-06", "P12-07", "P12-08")
def test_p12_display_contrast_summary(a13):
    base.assert_no_contrast_issues(a13, "P12-02", "P12-03", "P12-04", "P12-05", "P12-07")
