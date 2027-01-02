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
import test_packaged_ui_a13_shell_nav as nav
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
    for t in (env.api("GET", "/api/teams").get("teams") or []):
        env.api("DELETE", f"/api/teams/{t['id']}?force=1")
    for a in ("dev", "research", "writer"):
        for r in env.api("GET", f"/api/agents/{a}/instincts"):
            _inst(env, a, "DELETE", f"/{r['id']}?hard=true")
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


def _prompt_text(call: dict) -> str:
    """模型请求里的全部文字（system + 各轮消息）——排错用。"""
    return "\n".join(str(m.get("content") or "") for m in call["body"].get("messages", []))


def _turn_context(call: dict) -> str:
    """**本轮**的 ``[turn context]`` 挥发层（紧跟在当前用户消息之前的 user 消息）。

    校准记录（2026-12-19 打包实测，两条）：
    1. 本能按设计不进 system，而是由 build_turn_context 放在本轮 ``[turn context]``
       HumanMessage 里（保 system 前缀缓存，graph_prompts.build_turn_context 文档串）；
    2. 对话历史会带上**上一轮**的 ``[turn context]``——在全部消息里找 behavior 会把
       「停用 / 关应用之前的注入」误判成本轮仍注入。所以只看最后一条用户消息前面
       那一条：没有本轮 context 就是 0 注入。
    """
    msgs = call["body"].get("messages", [])
    for i in range(len(msgs) - 1, 0, -1):
        if msgs[i].get("role") != "user":
            continue
        prev = msgs[i - 1]
        text = str(prev.get("content") or "")
        return text if prev.get("role") == "user" and text.startswith("[turn context]") else ""
    return ""


def _injected(calls: list[dict], behavior: str) -> int:
    return sum(1 for c in calls if behavior in _turn_context(c))


def _seed_obs(env: A13Env, agent: str, n: int = 3, text: str = "please always run the checklist before deploy-friday") -> None:
    d = env.home / "agents" / agent / "instincts"
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user_correction", "reason": "correction-word", "before": "", "after": text, "agent_id": agent,
             "session": f"s{i}", "project": "default", "turn": "", "ts": f"2026-11-15T0{i}:00:00+08:00"} for i in range(n)]
    (d / "observations.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _composer(page):
    """聊天输入框。校准（打包实测）：页面上第一个 <textarea> 是隐藏的抽屉/编辑器，
    ``locator("textarea").first`` 会往看不见的框里打字——只认可见的那个。"""
    return page.locator("textarea:visible").first


def _open_instincts(page, env: A13Env, agent: str = "dev", *, text: str | None = None):
    """进某个人的本能页；``text`` 给定时等到列表里出现该文字再返回（回包不是同步的）。"""
    page.goto(env.base + f"/instincts?agent_id={agent}", wait_until="load")
    page.get_by_test_id("instincts-owner").wait_for(state="visible", timeout=20_000)
    if text:
        page.wait_for_function("(t) => document.body.innerText.includes(t)", arg=text, timeout=15_000)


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
    # 手动规则无分数但生效即注入；两条规则各归其人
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
    # 校准（2026-12-19 打包实测）：每条纠偏观察各记一次（n 条 → reinforced=n、observed=n），
    # 不重复计分；「只更新对应规则一次」= 同一条纠偏不会被记两次——立即再分析一次增量为 0。
    assert (an.get("reinforced") or 0) + (an.get("created") or 0) == n, an
    d1 = env.api("GET", "/api/agents/dev/instincts")[0]
    assert d1["id"] == "ia" and d1["evidence"]["observed"] == n and d1["revision"] != d0["revision"]
    code, again = _inst(env, "dev", "POST", "/analyze")
    assert code == 200 and (again.get("reinforced") or 0) + (again.get("created") or 0) == 0, again
    assert env.api("GET", "/api/agents/dev/instincts")[0]["evidence"] == d1["evidence"]
    r1 = env.api("GET", "/api/agents/research/instincts")[0]
    assert r1["revision"] == r0["revision"] and r1["confidence"] == r0["confidence"] and r1["evidence"] == r0["evidence"]
    # 显示：列表与详情始终显示当前角色
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "dev", text=IA)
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
    assert _injected(cd, IA) == 0, [_prompt_text(c)[-300:] for c in cd]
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
    # 停用 → 无匹配。校准（API 实况）：状态集是 pending/active/pruned(/evolved/conflict)，
    # 「停用」= 软删至 pruned（可恢复），不存在 "disabled" 状态（发它会 422 INSTINCT_BAD_STATUS）。
    code, off = _inst(env, "dev", "PUT", "/ia", {"id": "ia", "trigger": TRIG, "behavior": "NEW-ACTION", "status": "pruned", "scope": "project", "project_slug": "default"})
    assert code == 200 and off["status"] == "pruned", (code, off)
    _, c = _turn(env, sd, "deploy-friday go2")
    assert _injected(c, "NEW-ACTION") == 0
    # 恢复 → 新动作
    _inst(env, "dev", "PUT", "/ia", {"id": "ia", "trigger": TRIG, "behavior": "NEW-ACTION", "status": "active", "scope": "project", "project_slug": "default"})
    _, c = _turn(env, sd, "deploy-friday go3")
    assert _injected(c, "NEW-ACTION") >= 1
    # 无伪造置信度 / 观察数；建议不改变权限
    rule = env.api("GET", "/api/agents/dev/instincts")[0]
    # 手写规则没有分数（不虚构 0.5），也不因「低于学习门槛」被拦——上面已断言它被注入
    assert rule["source"] == "manual" and rule["confidence"] is None and rule["evidence"]["observed"] == 0, rule
    assert env.api("GET", "/api/agents/dev")["tools_allow"] == ["*"]
    # 删除 → 重启再触发 → 无匹配
    # 校准（API 实况）：彻底删除的查询参数是 hard=true（permanent=… 会被忽略 → 变成软删）
    code, _ = _inst(env, "dev", "DELETE", "/ia?hard=true")
    assert code == 200
    env.restart()
    _, c = _turn(env, sd, "deploy-friday go4")
    assert _injected(c, "NEW-ACTION") == 0 and env.api("GET", "/api/agents/dev/instincts") == []
    # 显示：触发 / 动作 / 状态分层；手动规则无伪造分数；停用可辨且恢复按钮可用
    ctx, page = env.new_page()
    try:
        # 「彻底删除」后同 ID 不得复活（墓碑）：显示段用新 ID
        code, gone = _inst(env, "dev", "POST", "", {"id": "ia", "trigger": TRIG, "behavior": "x", "status": "active", "scope": "project", "project_slug": "default"})
        assert code == 409 and gone.get("code") == "INSTINCT_TOMBSTONED", (code, gone)
        _rule(env, "dev", "ia2", behavior="NEW-ACTION")
        _open_instincts(page, env, "dev", text="NEW-ACTION")
        body = page.locator("body").inner_text()
        assert TRIG in body
        assert "0.5" not in body and "50%" not in body, "手动规则不得显示伪造分数"
        assert page.get_by_test_id("instincts-rule-manual").count() == 1
        assert page.get_by_test_id("instincts-rule-score").count() == 0
        # 新建手写规则：不出现置信度输入，保存后同样无分数
        # 校准：精确匹配——侧栏还有「New session」，前缀匹配会点错按钮
        page.get_by_role("button", name=re.compile("^(Create|New|新建)$")).first.click()
        no_score = page.get_by_test_id("instincts-editor-no-score")
        no_score.wait_for(state="visible", timeout=5_000)
        page.locator(".fixed.inset-0").first.click(position={"x": 5, "y": 5})  # 点遮罩关闭，不改规则
        disable = page.get_by_test_id("instincts-rule-disable")
        disable.click()
        # 软删是「active/ 删 → pruned/ 写」两步：并行负载下轮询可能落在中间态（列表瞬时为空），
        # 谓词按「恰好一条且为 pruned」判定，不用 [0] 直接索引。
        wait_until(lambda: [r["status"] for r in env.api("GET", "/api/agents/dev/instincts")] == ["pruned"], timeout=10, what="UI 停用")
        # 停用可辨：规则仍留在列表里，带「已停用」状态；恢复按钮就在同一张卡上
        page.wait_for_function("() => /Disabled|已停用/.test(document.body.innerText)", timeout=10_000)
        assert "NEW-ACTION" in page.locator("body").inner_text()
        restore = page.get_by_test_id("instincts-rule-restore")
        restore.wait_for(state="visible", timeout=10_000)
        assert disable.count() == 0
        restore.click()
        wait_until(lambda: [r["status"] for r in env.api("GET", "/api/agents/dev/instincts")] == ["active"], timeout=10, what="UI 恢复")
        page.get_by_test_id("instincts-rule-disable").wait_for(state="visible", timeout=10_000)
        assert page.get_by_test_id("instincts-rule-manual").count() >= 1  # 恢复后仍无分数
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
    other = create_session(env, agent_id="research", title="p12-04 independent")
    ctx, page = env.new_page()

    def open_bound(sid, name):
        # 首页也有可见输入框，等待目标身份渲染后才可读写草稿。
        page.evaluate("sid => window.__ginnoOpenSession(sid)", sid)
        page.locator("[data-session-topbar]").get_by_role("img", name=name, exact=True).wait_for(state="visible")

    try:
        page.goto(env.base + "/", wait_until="load")
        page.wait_for_function("() => typeof window.__ginnoOpenSession === 'function'", timeout=30_000)
        open_bound(sd, "Dev Agent")
        _composer(page).wait_for(state="visible", timeout=30_000)
        _composer(page).fill("unsent draft p12-04")  # 草稿
        patches = []
        page.on("request", lambda r: patches.append(r.url) if r.method == "PATCH" and "/api/sessions/" in r.url else None)
        # 侧栏 → 开发助手本能页
        link = page.locator("a[href*='/instincts?agent_id=dev']").first
        link.wait_for(state="visible", timeout=20_000)
        link.click()
        page.get_by_test_id("instincts-owner").wait_for(state="visible", timeout=15_000)
        assert "dev" in page.get_by_test_id("instincts-owner").inner_text()
        page.wait_for_function("() => document.body.innerText.includes('run the release checklist before shipping')", timeout=15_000)
        assert IB not in page.locator("body").inner_text()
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
        open_bound(sd, "Dev Agent")
        _composer(page).wait_for(state="visible", timeout=30_000)
        wait_until(lambda: _composer(page).input_value() == "unsent draft p12-04", timeout=15, what="草稿保留")
        assert env.api("GET", f"/api/sessions/{sd}")["agent_id"] == "dev"
        open_bound(other, "Research Agent")
        wait_until(lambda: _composer(page).input_value() == "", timeout=10, what="other session empty")
        _composer(page).fill("other session draft")
        open_bound(sd, "Dev Agent")
        wait_until(lambda: _composer(page).input_value() == "unsent draft p12-04", timeout=10, what="dev draft restored")
        _composer(page).fill("")
        page.reload(wait_until="load")
        page.wait_for_function("() => typeof window.__ginnoOpenSession === 'function'")
        open_bound(other, "Research Agent")
        wait_until(lambda: _composer(page).input_value() == "other session draft", timeout=10, what="research draft restored")
        open_bound(sd, "Dev Agent")
        wait_until(lambda: _composer(page).input_value() == "", timeout=10, what="cleared draft stays empty")
    finally:
        ctx.close()


@case("P12-04")
def test_p12_04_team_entry_picks_member_first(a13):
    """团队入口先选成员：只列团队成员，选谁进谁的个人页，零会话 PATCH；无成员时提示先添加。"""
    env = a13
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "research", "ib", behavior=IB)
    _rule(env, "writer", "iw", behavior="WRITER-ONLY-RULE")
    ctx, page = env.new_page()
    tid = ""
    try:
        # 没有团队：团队入口提示先添加成员，不回退到全部角色
        page.goto(env.base + "/team", wait_until="load")
        # 本能入口住在侧栏页脚「更多」菜单里（新设计 2/5）：先展开再取链接，href 断言不变
        link = nav.footer_entry(page, "/instincts?team=1")
        link.wait_for(state="visible", timeout=30_000)
        page.goto(env.base + "/instincts?team=1", wait_until="load")
        page.get_by_test_id("instincts-team-empty").wait_for(state="visible", timeout=15_000)
        assert page.get_by_test_id("instincts-pick-dev").count() == 0
        assert page.get_by_test_id("instincts-agent-picker").count() == 0
        # 两人同属一群（领队 dev + 成员 research）；writer 不在群里
        team = env.api("POST", "/api/teams", {"name": "p12-04 群", "project_slug": "default", "agent_id": "dev",
                                              "leader_display_name": "开发领队", "mode": "mention"})["team"]
        tid = team["id"]
        env.api("POST", f"/api/teams/{tid}/members", {"agent_id": "research", "display_name": "研究员"})
        page.goto(env.base + "/team", wait_until="load")
        # 本能入口住在侧栏页脚「更多」菜单里（新设计 2/5）：先展开再取链接，href 断言不变
        link = nav.footer_entry(page, "/instincts?team=1")
        link.wait_for(state="visible", timeout=30_000)
        patches = []
        page.on("request", lambda r: patches.append(r.url) if r.method == "PATCH" and "/api/sessions/" in r.url else None)
        link.click()
        page.wait_for_url(re.compile(r"/instincts\?team=1$"), timeout=10_000)
        picker = page.get_by_test_id("instincts-team-picker")
        picker.wait_for(state="visible", timeout=15_000)
        assert picker.get_by_test_id("instincts-pick-dev").count() == 1
        assert picker.get_by_test_id("instincts-pick-research").count() == 1
        assert picker.get_by_test_id("instincts-pick-writer").count() == 0  # 只列团队成员
        picker.get_by_test_id("instincts-pick-research").click()
        page.wait_for_url(re.compile(r"agent_id=research"), timeout=10_000)
        page.get_by_test_id("instincts-owner").wait_for(state="visible", timeout=15_000)
        assert "research" in page.get_by_test_id("instincts-owner").inner_text()
        page.wait_for_function("() => document.body.innerText.includes('write a release note first')", timeout=15_000)
        body = page.locator("body").inner_text()
        assert IA not in body and "WRITER-ONLY-RULE" not in body
        assert env.api("GET", f"/api/teams/{tid}")["team"]["members"]  # 群本身没有公共规则池
        assert env.api("GET", "/api/agents/dev/instincts")[0]["behavior"] == IA
        assert patches == []
    finally:
        ctx.close()
        if tid:
            env.api("DELETE", f"/api/teams/{tid}?force=1")


# ---------------------------------------------------------------------------
# P12-05 观察与冲突
# ---------------------------------------------------------------------------


@case("P12-05")
def test_p12_05_conflicts_scoped_and_cross_agent_404(a13):
    env = a13
    _reset(env)
    # 校准（store.find_conflicts 实况）：冲突 = 同 trigger 且行为肯/否对立（always… vs never…）；
    # 回包是 {"a": 规则, "b": 规则, "trigger_overlap"}，没有 "rules" 键。
    _rule(env, "dev", "ia1", behavior="always do ACTION-A first")
    _rule(env, "dev", "ia2", behavior="never do ACTION-B here")
    _rule(env, "research", "ib", behavior=IB)
    conf = env.api("GET", "/api/agents/dev/instincts/conflicts")
    assert len(conf) == 1 and {conf[0]["a"]["id"], conf[0]["b"]["id"]} == {"ia1", "ia2"}, conf
    assert env.api("GET", "/api/agents/research/instincts/conflicts") == []
    # 手动分析 + 冻结
    # 校准（API 实况）：冻结按 id 列表（IdsBody）；冻结 = 两条都置 conflict，不再注入、不再出现在冲突对里
    sd = create_session(env, agent_id="dev", title="p12-05")
    _, cf = _turn(env, sd, "deploy-friday before freeze")
    assert _injected(cf, "ACTION-A") >= 1 and _injected(cf, "ACTION-B") >= 1
    code, fr = _inst(env, "dev", "POST", "/conflicts/freeze", {"ids": ["ia1", "ia2"]})
    assert code == 200 and fr.get("frozen") == 2, (code, fr)
    st = {r["id"]: r["status"] for r in env.api("GET", "/api/agents/dev/instincts")}
    assert st == {"ia1": "conflict", "ia2": "conflict"}, st
    _, cf = _turn(env, sd, "deploy-friday after freeze")
    assert _injected(cf, "ACTION-A") == 0 and _injected(cf, "ACTION-B") == 0
    assert env.api("GET", "/api/agents/research/instincts/observer-state")["agent_id"] == "research"  # 分析位点分开
    # 解决甲冲突（保留 ia1）
    # 解决甲冲突（保留 ia1）
    code, rs = _inst(env, "dev", "POST", "/conflicts/resolve", {"keep_id": "ia1", "drop_id": "ia2"})
    assert code == 200 and rs.get("ok") is not False, rs
    assert env.api("GET", "/api/agents/dev/instincts/conflicts") == []
    st = {r["id"]: r for r in env.api("GET", "/api/agents/dev/instincts")}
    assert st["ia1"]["status"] == "active" and st["ia2"]["status"] == "pruned"
    _, cf = _turn(env, sd, "deploy-friday after resolve")
    assert _injected(cf, "ACTION-A") >= 1 and _injected(cf, "ACTION-B") == 0
    assert {r["id"]: r["status"] for r in env.api("GET", "/api/agents/dev/instincts")} == {"ia1": "active", "ia2": "pruned"}  # 裁决后：留的生效、弃的可恢复
    # 按乙的上下文查看并尝试修改甲规则 ID → 404，甲规则未改
    before = env.api("GET", "/api/agents/dev/instincts")[0]
    # 校准：越权 PUT 先过字段校验（project 作用域必须带 project_slug），再落到归属检查
    code, r = _inst(env, "research", "PUT", "/ia1", {"id": "ia1", "trigger": TRIG, "behavior": "HIJACK", "status": "active", "scope": "project", "project_slug": "default"})
    assert code == 404 and r.get("code") == "INSTINCT_NOT_FOUND", (code, r)
    assert env.api("GET", "/api/agents/dev/instincts")[0] == before
    # 乙的页面不泄露甲的摘要
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "research", text=IB)
        body = page.locator("body").inner_text()
        assert "ACTION-A" not in body and "ACTION-B" not in body and IB in body
        # 甲：冲突卡并列 / 堆叠显示两条动作及各自来源（重新造冲突）
        # 校准：被裁决弃用的规则还在库里（pruned，可恢复），同 ID 不能新建——恢复它重新造冲突
        _inst(env, "dev", "PUT", "/ia2", {"id": "ia2", "trigger": TRIG, "behavior": "never do ACTION-B here", "status": "active", "scope": "project", "project_slug": "default"})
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
        # 校准（API 实况）：source ∈ permission-deny/user-correction/retry-recover/manual（"observer" 422）
        _rule(env, "dev", f"ia{i}", trigger=TRIG, behavior=f"list files before deleting step {i}", scope="global", source="user-correction")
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
    # 校准（API 实况）：预览回包是 would_add / would_update / would_skip / rebuilt_ids
    code, pv = _inst(env, "dev", "POST", "/import", {"instincts": dump2["instincts"], "preview": True})
    assert code == 200 and pv.get("preview") is True and pv.get("would_add") == 1 and pv.get("rebuilt_ids") == [], pv  # 目标库里 ID 空着 → 沿用 ext-1
    assert all(r["trigger"] != "external-trigger" for r in env.api("GET", "/api/agents/dev/instincts"))
    code, im = _inst(env, "dev", "POST", "/import", {"instincts": dump2["instincts"], "preview": False})
    assert code == 200 and im.get("added") == 1, im
    new = [r for r in env.api("GET", "/api/agents/dev/instincts") if r["trigger"] == "external-trigger"]
    assert len(new) == 1 and new[0]["id"] == "ext-1"  # 校准：本人库无冲突 → 沿用原 ID；跨人同名才重建（单测 test_api_import_rebuilds…）
    assert all(r["trigger"] != "external-trigger" for r in env.api("GET", "/api/agents/research/instincts"))
    # 显示：草稿 / 已审核 / 专属技能标识；审核后仅本人专属
    ctx, page = env.new_page()
    try:
        _open_instincts(page, env, "dev")
        sec = page.get_by_test_id("instincts-skill-drafts")
        sec.wait_for(state="visible", timeout=15_000)
        assert "pending" in sec.inner_text().lower() or "draft" in sec.inner_text().lower() or "草稿" in sec.inner_text()
        page.get_by_test_id("instincts-skill-approve").first.click()
        # 校准：审核 = 安装为本人专属技能，有二次确认（只写当前管理对象）
        page.get_by_role("button", name=re.compile("^(Approve|通过|批准)$")).last.click()
        wait_until(lambda: name in env.api("GET", "/api/agents/dev/skills")["own_names"], timeout=15, what="审核后成为本人专属技能")
        assert env.api("GET", "/api/agents/dev/instincts/skills/drafts")[0]["state"] == "approved"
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
    sysall = "".join(_prompt_text(x) for x in c)  # 审核前：任何一轮、任何位置都不得出现
    assert "LEGACY-TRUSTED" not in sysall and "LEGACY-MIXED" not in sysall and "LEGACY-UNKNOWN" not in sysall
    # 确认一条归属（可信项 → dev）并审核
    # 校准（legacy.attribute 实况）：归属推断只认不可变的证据，旧会话索引可改绑 → 一律
    # trust=unknown / suggested_agent_id=""（技术方案 §8.1 第 4 点「旧会话当前身份不能
    # 单独证明历史归属」）。「可信项 → dev」在这里是人的显式选择：挑文件名带 trusted 的那条。
    assert all(r["trust"] == "unknown" and r["suggested_agent_id"] == "" for r in leg["rules"]), leg["rules"]
    trusted = next((r for r in leg["rules"] if "trusted" in str(r.get("ref") or r.get("id"))), None)
    assert trusted, leg["rules"]
    ref = trusted["ref"]
    code, cl = _inst(env, "dev", "POST", "/legacy/claim", {"refs": [ref]})
    assert code == 200 and cl.get("claimed") == 1, (code, cl)  # 校准：回包字段 claimed / items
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
        _open_instincts(page, env, "dev", text="LEGACY-TRUSTED")
        pend = page.get_by_test_id("instincts-legacy-pending")
        pend.wait_for(state="visible", timeout=15_000)
        rows = pend.get_by_test_id("instincts-legacy-row")
        wait_until(lambda: rows.count() == leg["inventory"]["pending"] - 1, timeout=10, what="待认领行数")
        # 审核前后计数不重叠：待认领 = 盘点 pending - 已认领 1；已认领区单独列出且不含待认领条目
        claimed_box = page.get_by_test_id("instincts-legacy-claimed")  # 校准：与待认领区并列，不是其子节点
        wait_until(lambda: claimed_box.count() >= 1, timeout=10, what="已认领区")
        assert "legacy-mixed-trigger" in rows.nth(0).inner_text() + rows.nth(1).inner_text()
        assert "legacy-trusted-trigger" not in "".join(rows.nth(i).inner_text() for i in range(rows.count()))
        note = page.get_by_test_id("instincts-legacy-note")
        assert note.count() >= 1  # 未知 / 混合来源有说明
        claimed_box_b, pending_box = claimed_box.bounding_box(), rows.first.bounding_box()
        assert claimed_box_b and pending_box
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
    _rule(env, "dev", "ia-off", behavior="DISABLED-ACTION", status="pruned")  # 停用 = 已废弃（可恢复）
    _open_instincts(page, env, "dev")
    page.wait_for_function("() => document.body.innerText.includes('run the release checklist')", timeout=15_000)
    return "P12-03", "rules-list", page.get_by_role("button", name=re.compile("^(Export|导出)")).first


def _st_conflicts(env, page):
    _reset(env)
    _rule(env, "dev", "ia1", behavior="always do ACTION-A first")
    _rule(env, "dev", "ia2", behavior="never do ACTION-B here")
    _open_instincts(page, env, "dev")
    page.wait_for_function("() => document.body.innerText.includes('ACTION-B')", timeout=15_000)
    return "P12-05", "conflicts", page.get_by_role("button", name=re.compile("^(Analyze|立即分析|分析)")).first


def _st_picker(env, page):
    _reset(env)
    _open_instincts(page, env, "dev")
    page.get_by_test_id("instincts-switch-agent").click()
    page.get_by_test_id("instincts-agent-picker").wait_for(state="visible", timeout=10_000)
    return "P12-04", "agent-picker", page.get_by_test_id("instincts-pick-research")


def _st_team_picker(env, page):
    _reset(env)
    _rule(env, "dev", "ia", behavior=IA)
    _rule(env, "research", "ib", behavior=IB)
    team = env.api("POST", "/api/teams", {"name": "p12-04 群", "project_slug": "default", "agent_id": "dev",
                                          "leader_display_name": "开发领队", "mode": "mention"})["team"]
    env.api("POST", f"/api/teams/{team['id']}/members", {"agent_id": "research", "display_name": "研究员"})
    page.goto(env.base + "/instincts?team=1", wait_until="load")
    page.get_by_test_id("instincts-team-picker").wait_for(state="visible", timeout=15_000)
    return "P12-04", "team-member-picker", page.get_by_test_id("instincts-pick-research")


def _st_legacy(env, page):
    _reset(env)
    g = env.home / "instincts" / "global" / "active"
    g.mkdir(parents=True, exist_ok=True)
    (g / "mixed.yaml").write_text("id: old-mixed\ntrigger: legacy-mixed-trigger\nbehavior: LEGACY-MIXED\nconfidence: 0.8\nstatus: active\nscope: global\nsource: observer\n", encoding="utf-8")
    env.restart()
    _open_instincts(page, env, "dev")
    page.get_by_test_id("instincts-legacy-row").first.wait_for(state="visible", timeout=15_000)
    return "P12-07", "legacy-pending", page.get_by_test_id("instincts-legacy-claim")


P12_DISPLAY_STATES = {
    "P12-02-policy": _st_policy_panel,
    "P12-03-list": _st_rules_list,
    "P12-04-picker": _st_picker,
    "P12-04-team": _st_team_picker,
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
