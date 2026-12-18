"""P05 独立技能 · 统一技能决策（agent-product-review v1.3 §5）。

覆盖：三种模式、来源精确绑定（同名不回退 / 缺失 / 版本 / 歧义）、专属技能隔离、
角色 deny、子任务上限（空集合 ≠ 全部）、会话禁用文案不变，以及**各运行时入口在
技能被关闭后实际正文加载次数为 0**（索引、list_skills、use_skill、斜杠、
sticky 重验、shell handoff、工作流节点、/help）。

正文加载计数：monkeypatch ``skills.loader._parse_skill_file``，统计
``include_body=True`` 的调用——所有正文读取都必须经过它，鉴权先于加载意味着
被关闭技能的该计数恒为 0。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime import agents as agents_reg
from ginno_runtime.skills import loader as loader_mod
from ginno_runtime.skills.loader import SkillLoader
from ginno_runtime.skills.policy import (
    REASON_AGENT_DENY,
    REASON_AGENT_NONE,
    REASON_AMBIGUOUS,
    REASON_CAP,
    REASON_MISSING,
    REASON_NOT_SELECTED,
    REASON_SESSION_DISABLED,
    REASON_VERSION,
    SkillScope,
    normalize_skill_policy,
    session_skill_cap,
)

pytestmark = pytest.mark.unit

SLUG = "repo"


def _write_skill(root: Path, name: str, marker: str, *, version: str = "", tools: list[str] | None = None,
                 sticky: bool = False, trigger: str = "both") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    fm = [f"name: {name}", "description: desc-" + name, f"trigger: {trigger}"]
    if tools:
        fm.append("tools: [" + ", ".join(tools) + "]")
    if sticky:
        fm.append("sticky: true")
    if version:
        fm.append(f"version: {version}")
    (d / "SKILL.md").write_text("---\n" + "\n".join(fm) + f"\n---\n\n{marker}\n", encoding="utf-8")
    return d


@pytest.fixture
def body_reads(monkeypatch):
    """→ 计数表 {path: include_body=True 的调用次数}。"""
    counts: dict[str, int] = {}
    real = loader_mod._parse_skill_file

    def counting(p: Path, builtin: bool = False, *, include_body: bool = True):
        if include_body:
            counts[str(p)] = counts.get(str(p), 0) + 1
        return real(p, builtin=builtin, include_body=include_body)

    monkeypatch.setattr(loader_mod, "_parse_skill_file", counting)
    return counts


@pytest.fixture
def world(isolated_home):
    """公共 K/L；项目同名 K（不同正文、带版本）；research 专属 E。"""
    paths.project_skills_dir(SLUG).mkdir(parents=True, exist_ok=True)
    g_k = _write_skill(paths.global_skills_dir(), "K", "GLOBAL-K-BODY")
    _write_skill(paths.global_skills_dir(), "L", "GLOBAL-L-BODY")
    p_k = _write_skill(paths.project_skills_dir(SLUG), "K", "PROJECT-K-BODY", version="2.0")
    own = paths.agents_dir() / "research" / "skills"
    e = _write_skill(own, "E", "EXCL-E-BODY")
    agents_reg.list_agents()  # ensure seeded
    return {
        "global_k": g_k / "SKILL.md", "project_k": p_k / "SKILL.md", "excl_e": e / "SKILL.md",
        "k_body": "GLOBAL-K-BODY",
    }


def _set(agent_id: str, policy: dict | None):
    agents_reg.update_agent(agent_id, {"skill_policy": policy} if policy is not None else {})


def _policy(agent_id: str, session: dict | None = None, *, slug: str | None = SLUG):
    scope = SkillScope(agent_id=agent_id, project_slug=slug, session=session)
    return SkillLoader(scope=scope).policy()


def _names(policy) -> set[str]:
    """可选集合，剔除随 Ginno 发行但**不豁免**的内置技能（如 todo——现规则只按名
    豁免 browser）。它们是可选集合的一员（可被关闭），不属于任何来源绑定测试。"""
    return {n for n, e in policy.optional.items() if e.scope != "builtin"}


# --------------------------------------------------------------------------- #
# registry 字段
# --------------------------------------------------------------------------- #
def test_default_policy_is_inherit_and_roundtrips(world):
    cfg = agents_reg.get_agent("dev")
    assert cfg.skill_policy == {"mode": "inherit", "refs": [], "deny": []}
    _set("dev", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "L"}], "deny": ["K"]})
    again = agents_reg.get_agent("dev")
    assert again.skill_policy["mode"] == "selected"
    assert again.skill_policy["deny"] == ["K"]
    assert again.tools_allow == cfg.tools_allow  # 其余字段不动
    assert normalize_skill_policy(None) == {"mode": "inherit", "refs": [], "deny": []}


def test_registry_rejects_malformed_policy_strictly(world):
    with pytest.raises(ValueError, match="mode"):
        agents_reg.update_agent("dev", {"skill_policy": {"mode": "everything"}})
    with pytest.raises(ValueError, match="refs"):
        agents_reg.update_agent("dev", {"skill_policy": {"mode": "selected", "refs": [{"scope": "web", "name": "K"}]}})
    with pytest.raises(ValueError, match="deny"):
        agents_reg.update_agent("dev", {"skill_policy": {"mode": "selected", "deny": "K"}})
    assert agents_reg.get_agent("dev").skill_policy["mode"] == "inherit"
    # 手改文件（_read）容错：坏值降级为 inherit + 警告，不让整个 agent 失效
    p = paths.agents_dir() / "dev.json"
    import json

    data = json.loads(p.read_text())
    data["skill_policy"] = {"mode": "weird", "refs": "nope"}
    p.write_text(json.dumps(data))
    assert agents_reg.get_agent("dev").skill_policy == {"mode": "inherit", "refs": [], "deny": []}


def test_fork_drops_bindings_to_someone_elses_exclusive_dir(world):
    _set("research", {"mode": "selected", "refs": [
        {"scope": "global", "source_id": "local", "name": "K"},
        {"scope": "agent", "source_id": "research", "name": "E"},
    ], "deny": []})
    fork = agents_reg.fork_agent("research", "research-copy")
    refs = fork.skill_policy["refs"]
    assert refs == [{"scope": "global", "source_id": "local", "name": "K"}]


# --------------------------------------------------------------------------- #
# 三种模式（P05-01）
# --------------------------------------------------------------------------- #
def test_inherit_sees_every_source_and_other_agent_is_untouched(world):
    research, dev = _policy("research"), _policy("dev")
    assert _names(research) == {"K", "L", "E"}
    assert _names(dev) == {"K", "L"}  # 专属技能不参加他人的公共扫描
    # inherit 沿用旧优先级：project 覆盖 global
    assert research.optional["K"].scope == "project" and dev.optional["K"].scope == "project"
    assert research.exempt and all(k in ("browser", "todo") for k in research.exempt)  # 豁免内置单列


def test_selected_binds_exactly_and_other_agent_keeps_inherit(world):
    _set("research", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    research = _policy("research")
    assert _names(research) == {"K"}
    assert research.optional["K"].scope == "global"  # 精确绑定公共版本，不被项目同名覆盖
    assert research.hidden["L"] == REASON_NOT_SELECTED and research.hidden["E"] == REASON_NOT_SELECTED
    assert research.denial("L") and "'L'" in research.denial("L")
    assert research.denial("K") is None
    assert _names(_policy("dev")) == {"K", "L"}  # 另一个角色集合不变


@pytest.mark.parametrize("policy", [{"mode": "selected", "refs": [], "deny": []}, {"mode": "none", "refs": [], "deny": []}])
def test_empty_selection_and_none_mean_zero_optional(world, policy):
    _set("research", policy)
    research = _policy("research")
    assert research.optional == {}
    assert research.exempt, "豁免内置仍单列"
    expected = REASON_NOT_SELECTED if policy["mode"] == "selected" else REASON_AGENT_NONE
    assert research.hidden["K"] == expected
    assert research.reason("nope-skill") is None and not research.is_candidate("nope-skill")  # 未知 ≠ 被禁用


def test_agent_deny_removes_from_every_mode(world):
    _set("research", {"mode": "inherit", "refs": [], "deny": ["K"]})
    research = _policy("research")
    assert "K" not in research.optional and research.hidden["K"] == REASON_AGENT_DENY
    assert research.exempt  # deny 不影响豁免内置


# --------------------------------------------------------------------------- #
# 同名来源（P05-03）
# --------------------------------------------------------------------------- #
def test_same_name_binds_the_chosen_source_and_never_falls_back(world, body_reads):
    _set("research", {"mode": "selected", "refs": [{"scope": "project", "source_id": SLUG, "name": "K", "version": "2.0"}], "deny": []})
    scope = SkillScope(agent_id="research", project_slug=SLUG)
    loader = SkillLoader(scope=scope)
    k = loader.get("K")
    assert "PROJECT-K-BODY" in k.body and k.scope == "project"
    assert body_reads[str(world["project_k"])] == 1 and body_reads.get(str(world["global_k"]), 0) == 0

    # 卸载项目目录：绑定保留、提示缺失、公共同名加载 0 次
    import shutil

    shutil.rmtree(paths.project_skills_dir(SLUG) / "K")
    policy = _policy("research")
    assert "K" not in policy.optional and policy.hidden["K"] == REASON_MISSING
    assert [r["name"] for r in policy.stale_refs] == ["K"]
    assert "global/local" in policy.stale_refs[0]["elsewhere"]
    text = policy.denial("K")
    assert "'K'" in text and "project/repo" in text and "global/local" in text
    body_reads.clear()
    assert loader.get("K") is None and body_reads == {}
    assert loader.policy().agent_policy["refs"][0]["scope"] == "project"  # 选择未被改写

    # 重新挂载并确认来源：按原引用生效，警告消失
    _write_skill(paths.project_skills_dir(SLUG), "K", "PROJECT-K-BODY", version="2.0")
    assert "K" in _policy("research").optional and _policy("research").stale_refs == []


def test_version_mismatch_and_ambiguous_bindings_are_refused(world):
    _set("research", {"mode": "selected", "refs": [{"scope": "project", "source_id": SLUG, "name": "K", "version": "1.0"}], "deny": []})
    policy = _policy("research")
    assert policy.hidden["K"] == REASON_VERSION and policy.stale_refs[0]["current"] == "2.0"

    _set("research", {"mode": "selected", "refs": [
        {"scope": "global", "source_id": "local", "name": "K"}, {"scope": "project", "source_id": SLUG, "name": "K"}], "deny": []})
    policy = _policy("research")
    assert policy.hidden["K"] == REASON_AMBIGUOUS and policy.denial("K")


# --------------------------------------------------------------------------- #
# 会话收紧 / 子任务上限（P05-02 / P14-05）
# --------------------------------------------------------------------------- #
def test_session_disable_uses_the_legacy_text_and_wins_over_selection(world):
    _set("research", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    session = {"tool_policy": {"mode": "custom", "skills_disabled": ["K"]}}
    policy = _policy("research", session)
    assert "K" not in policy.optional and policy.hidden["K"] == REASON_SESSION_DISABLED
    from ginno_runtime.tool_policy import skill_denial

    assert policy.denial("K") == skill_denial("K", session)
    # 裸策略 dict（turn 重建路径的历史载体）同样识别
    assert _policy("research", session["tool_policy"]).hidden["K"] == REASON_SESSION_DISABLED
    minimal = _policy("research", {"tool_policy": {"mode": "minimal"}})
    assert minimal.optional == {} and minimal.exempt


def test_subagent_cap_distinguishes_unset_from_empty(world):
    assert session_skill_cap({}) is None and session_skill_cap({"skill_cap": []}) == []
    _set("research", {"mode": "inherit", "refs": [], "deny": []})
    assert _names(_policy("research", {"skill_cap": None})) == {"K", "L", "E"}
    assert _names(_policy("research", {"skill_cap": None})) | {"todo"} == set(_policy("research").optional)
    # 空集合 = 上限为零个，绝不能被旧接口解释成「全部」；豁免内置不受限
    capped = _policy("research", {"skill_cap": []})
    assert capped.optional == {} and capped.hidden["K"] == REASON_CAP and capped.exempt
    assert _names(_policy("research", {"skill_cap": ["K", "L"]})) == {"K", "L"}


def test_parent_skill_cap_snapshots_the_parent_set(world):
    from ginno_runtime.skills.policy import parent_skill_cap

    _set("research", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "K"}], "deny": []})
    parent = {"agent_id": "research", "project_slug": SLUG}
    assert parent_skill_cap(parent) == ["K"]
    # 父角色关闭可选技能 → 子上限是空集合（不是 None）
    _set("research", {"mode": "none", "refs": [], "deny": []})
    assert parent_skill_cap(parent) == []
    # 父会话层禁用也计入（随 Ginno 发行但不豁免的 todo 属于可选集合）
    _set("research", {})
    assert parent_skill_cap({**parent, "tool_policy": {"mode": "custom", "skills_disabled": ["K", "L"]}}) == ["E", "todo"]
    # 父会话未注册 / 无法判定 → 默认拒绝（空集合），绝不放大成全部
    assert parent_skill_cap({"agent_id": "ghost-agent"}) == []


# --------------------------------------------------------------------------- #
# 全入口：关闭后实际正文加载 0 次（P05-02）
# --------------------------------------------------------------------------- #
@pytest.fixture
def k_off(world):
    _set("research", {"mode": "inherit", "refs": [], "deny": ["K"]})
    return SkillScope(agent_id="research", project_slug=SLUG)


def _research_tools(k_off):
    from ginno_runtime.tools.skill_tools import build_skill_tools

    return {t.name: t for t in build_skill_tools(project_slug=SLUG, agent_id="research")}


def test_use_skill_refuses_without_reading_body(k_off, world, body_reads):
    tools = _research_tools(k_off)
    out = tools["use_skill"].invoke({"name": "K", "request": "x"})
    # 文案点名技能与原因（中英任一）
    assert out.startswith("[error] skill 'K'")
    assert "已被该智能体关闭" in out or "turned off for this agent" in out
    assert body_reads.get(str(world["global_k"]), 0) == 0 and body_reads.get(str(world["project_k"]), 0) == 0
    assert "[error] unknown skill: nope" in tools["use_skill"].invoke({"name": "nope"})
    # 对照：未被关闭的技能正常加载（证明计数器有效）
    ok = tools["use_skill"].invoke({"name": "L"})
    assert "GLOBAL-L-BODY" in ok and body_reads.get(str(paths.global_skills_dir() / "L" / "SKILL.md"), 0) >= 1


def test_use_skill_reports_tool_gap_without_granting(k_off, world):
    _write_skill(paths.global_skills_dir(), "W", "W-BODY", tools=["write_file"])
    agents_reg.update_agent("research", {"tools_allow": ["read_file"]})
    out = _research_tools(k_off)["use_skill"].invoke({"name": "W"})
    assert "W-BODY" in out and "[!] Tool dependency gap: `write_file`" in out
    assert "No permission was granted automatically" in out
    assert agents_reg.get_agent("research").tools_allow == ["read_file"]  # 未新增授权


def test_list_skills_and_help_omit_disabled(k_off, world, body_reads):
    from ginno_runtime.commands.help_cmds import _help_handler

    listing = _research_tools(k_off)["list_skills"].invoke({})
    assert "- L [global]" in listing and "K [global]" not in listing and "K [project]" not in listing
    help_text = _help_handler(SLUG, {"agent_id": "research", "project_slug": SLUG})
    assert "`/L`" in help_text and "`/K`" not in help_text
    assert body_reads == {}


def test_slash_is_refused_with_a_notice_and_never_substitutes(k_off, world, body_reads):
    from ginno_runtime.commands.resolver import denied_slash, resolve_turn, substitute_skill

    session = {"agent_id": "research", "project_slug": SLUG, "session_id": "s1"}
    text, name = substitute_skill("/K do this", SLUG, k_off)
    assert text == "/K do this" and name is None
    assert body_reads == {}
    plan = resolve_turn({"message": "/K do this"}, session)
    assert plan.builtin_reply and plan.builtin_reply.startswith("[error] skill 'K'")
    assert "已被该智能体关闭" in plan.builtin_reply or "turned off for this agent" in plan.builtin_reply
    assert plan.text == "/K do this" and plan.skill_name is None
    assert denied_slash("/tmp/path is here", k_off) is None  # 非技能斜杠不受影响
    # 可用技能照常展开
    ok = resolve_turn({"message": "/L hi"}, session)
    assert ok.skill_name == "L" and "GLOBAL-L-BODY" in ok.text


def test_index_excludes_disabled(k_off, world, body_reads):
    from ginno_runtime.world_state import SessionCtx, SkillsSection

    snap = SkillsSection().snapshot(SessionCtx(
        session_id="", project_slug=SLUG, agent_id="research", tool_policy={})) or {}
    assert "L" in snap["names"] and "K" not in snap["names"] and snap["index"]
    assert body_reads == {}


def test_sticky_records_do_not_revive(k_off, world, body_reads):
    from ginno_runtime.graph import _skill_extra_allow
    from ginno_runtime.skills.policy import sticky_ref_of
    from ginno_runtime.tools.shell_handoff import _skill_allows

    _write_skill(paths.global_skills_dir(), "STK", "STK-BODY", tools=["write_file"], sticky=True)
    state = {"agent_id": "research", "project_slug": SLUG,
             "sticky_skills": ["K", "STK"], "active_skills": []}
    # 无快照（旧 checkpoint）：按角色层重验——K 被 deny，不放宽工具
    assert _skill_extra_allow(state) == []
    # 带来源的记录：技能正文变更后摘要不符 → 需重新激活
    sk = SkillLoader(scope=SkillScope(agent_id="research", project_slug=SLUG)).get("STK")
    ref = sticky_ref_of(sk)
    changed = {**state, "sticky_skill_refs": {"STK": ref + "x"}}
    assert _skill_extra_allow(changed) == []
    # 本轮快照（会话层关闭 K / STK）：两者都失效，正文 0 次加载
    snap_state = {**state, "skill_policy": {"mode": "inherit", "visible": ["L"], "hidden": {"K": "session_disabled"}}}
    body_reads.clear()
    assert _skill_extra_allow(snap_state) == [] and body_reads == {}
    assert _skill_allows(snap_state) is True
    # 对照：快照里仍可见 → 放宽生效（证明断言不是空转）
    live = {**state, "sticky_skill_refs": {"STK": ref},
            "skill_policy": {"mode": "inherit", "visible": ["STK"], "hidden": {}}}
    assert _skill_extra_allow(live) == ["write_file"]


def test_legacy_sticky_record_without_source_never_auto_activates(world, body_reads):
    """v1.3：升级前留下的无来源 sticky 记录不再自动激活；非法格式与「快照可见
    但现场解析不到」同样拒绝。本轮 use_skill / 斜杠刚放进 active_skills 的名字
    不受此限（显式激活，不是历史遗留）。"""
    from ginno_runtime.graph import _skill_extra_allow
    from ginno_runtime.skills.policy import sticky_ref_of, sticky_skill_allowed

    _write_skill(paths.global_skills_dir(), "STK", "STK-BODY", tools=["write_file"], sticky=True)
    ref = sticky_ref_of(SkillLoader(scope=SkillScope(agent_id="research", project_slug=SLUG)).get("STK"))
    base = {"agent_id": "research", "project_slug": SLUG, "sticky_skills": ["STK"]}
    snap = {"skill_policy": {"mode": "inherit", "visible": ["STK"], "hidden": {}}}
    body_reads.clear()  # 构造 ref 时读了一次正文；下面的断言只统计重验路径
    # 旧无来源记录：名称级可见也不放宽（无快照 / 有快照两种路径都拒绝）
    assert sticky_skill_allowed("STK", base) is False
    assert _skill_extra_allow({**base, "active_skills": []}) == []
    assert _skill_extra_allow({**base, "active_skills": [], **snap}) == []
    # 非法格式（段数不对 / 非字符串）
    for bad in ("global", "a\x1fb\x1fc\x1fd", "", 42):
        assert sticky_skill_allowed("STK", {**base, "sticky_skill_refs": {"STK": bad}}) is False
    # 来源对不上（项目来源的记录，实际在公共库）
    assert sticky_skill_allowed("STK", {**base, "sticky_skill_refs": {"STK": "project\x1frepo\x1f" + ref.split("\x1f")[2]}}) is False
    # 快照说可见，但现场解析不到（绑定来源已缺失）→ 拒绝
    gone = {**base, "skill_policy": {"mode": "selected", "visible": ["STK"], "hidden": {}},
            "sticky_skill_refs": {"STK": ref}}
    agents_reg.update_agent("research", {"skill_policy": {
        "mode": "selected", "refs": [{"scope": "project", "source_id": "gone", "name": "STK"}], "deny": []}})
    assert sticky_skill_allowed("STK", gone) is False
    assert body_reads == {}  # 全程未打开 STK 正文
    # 对照 1：带来源且一致 → 放宽（正向）
    agents_reg.update_agent("research", {"skill_policy": {"mode": "inherit", "refs": [], "deny": []}})
    good = {**base, "sticky_skill_refs": {"STK": ref}, "skill_policy": {"mode": "inherit", "visible": ["STK"], "hidden": {}}}
    assert _skill_extra_allow(good) == ["write_file"]
    assert reads_at_least_once(body_reads, "STK")
    # 对照 2：本轮显式激活（active_skills，旧 checkpoint 没有来源记录）→ 仍放宽
    explicit = {**base, "active_skills": ["STK"]}
    assert _skill_extra_allow(explicit) == ["write_file"]
    # 对照 3：无角色层的会话保持旧语义
    assert sticky_skill_allowed("STK", {"sticky_skills": ["STK"]}) is True


def reads_at_least_once(counts: dict, name: str) -> bool:
    return any(f"/{name}/SKILL.md" in k and v >= 1 for k, v in counts.items())


def test_unresolvable_agent_never_falls_back_to_the_full_library(world, body_reads):
    """未知 / 已归档 / 策略损坏的角色：零个可选技能（原因码 agent_invalid）；
    合法的无策略角色保持继承；豁免内置不受影响。"""
    from ginno_runtime.skills.policy import REASON_AGENT_INVALID, sticky_skill_allowed

    # 未知角色（会话指向已删除的 agent）
    unknown = _policy("ghost")
    assert unknown.optional == {} and unknown.agent_unresolved == "unknown"
    assert unknown.reason("K") == REASON_AGENT_INVALID and unknown.reason("L") == REASON_AGENT_INVALID
    assert unknown.is_visible("browser")  # 豁免内置单列，不受影响
    assert "未放宽任何技能" in unknown.denial("K") or "No skills were widened" in unknown.denial("K")
    loader = SkillLoader(scope=SkillScope(agent_id="ghost", project_slug=SLUG))
    assert loader.get("K") is None and body_reads == {}
    assert "K" not in {s.name for s in loader.load()}
    # 旧合法无策略角色：继承（对照）
    assert "K" in _policy("dev").optional and _policy("dev").agent_unresolved == ""
    # 无角色的会话：旧语义继承（对照）
    assert "K" in _policy(None).optional

    # 策略字段手改坏：registry 读时会洗成继承，技能决策必须看原值 → 拒绝
    path = paths.agents_dir() / "dev.json"
    assert path.exists()
    data = json.loads(path.read_text())
    data["skill_policy"] = {"mode": "everything", "refs": "K"}
    path.write_text(json.dumps(data))
    assert agents_reg.get_agent("dev").skill_policy["mode"] == "inherit"  # registry 容错：读成继承
    corrupt = _policy("dev")
    assert corrupt.agent_unresolved == "corrupt" and corrupt.optional == {}
    assert corrupt.reason("K") == REASON_AGENT_INVALID
    # 修复后恢复
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "inherit", "refs": [], "deny": []}})
    assert "K" in _policy("dev").optional and _policy("dev").agent_unresolved == ""

    # 角色文件整个损坏（JSON 解析失败）：_read → None → 同样按未知处理
    path.write_text("{not json")
    assert agents_reg.get_agent("dev") is None
    assert _policy("dev").agent_unresolved == "unknown"
    # 快照对 sticky 的传导：未知角色的旧记录不复活
    assert sticky_skill_allowed("K", {"agent_id": "ghost", "sticky_skills": ["K"], "active_skills": [],
                                      "skill_policy": _policy("ghost").to_snapshot()}) is False


def test_archived_agent_flag_is_treated_as_unresolved(world, monkeypatch):
    from ginno_runtime.agents.registry import AgentConfig

    from ginno_runtime.agents import registry as reg

    real = reg.get_agent

    def fake(agent_id):
        cfg = real(agent_id)
        if cfg is not None and agent_id == "dev":
            cfg.archived = True
        return cfg

    monkeypatch.setattr(reg, "get_agent", fake)
    policy = _policy("dev")
    assert policy.optional == {} and policy.agent_unresolved == "unknown"
    assert "archived" not in AgentConfig.__dataclass_fields__  # 本分支尚无归档字段：合并设置分支后此守卫自然生效


def test_session_view_separates_recoverable_from_parent_ceiling(world):
    """权限面板：仅会话层挡住的项可恢复；被子上限挡住的项即使出现在会话禁用
    名单里也不可恢复，且清掉会话禁用后上限仍然生效。"""
    session = {"agent_id": "dev", "project_slug": SLUG, "skill_cap": ["L"], "skill_dirs": [],
               "tool_policy": {"mode": "custom", "skills_disabled": ["K", "L"]}}
    policy = _policy("dev", session)
    assert set(policy.session_recoverable()) == {"L"}  # K 被子上限挡住：不可恢复
    assert policy.reason("K") == REASON_CAP and policy.reason("L") == REASON_SESSION_DISABLED
    assert policy.visible_names() == ["browser"]
    # 面板把 L 重新打开（会话禁用清空）：K 仍被上限挡住
    opened = {**session, "tool_policy": {"mode": "all", "skills_disabled": []}}
    after = _policy("dev", opened)
    assert "L" in after.optional and "K" not in after.optional and after.reason("K") == REASON_CAP
    # 普通会话（无上限）禁用 K：可恢复
    plain = _policy("dev", {"tool_policy": {"mode": "custom", "skills_disabled": ["K"]}})
    assert set(plain.session_recoverable()) == {"K"}
    # 精简模式：全部可选项都是「会话层」挡住 → 可恢复；豁免内置不列入
    minimal = _policy("dev", {"tool_policy": {"mode": "minimal"}})
    assert "K" in minimal.session_recoverable() and "browser" not in minimal.session_recoverable()
    # 角色关闭的项不在可恢复集合里
    agents_reg.update_agent("dev", {"skill_policy": {"mode": "inherit", "refs": [], "deny": ["K"]}})
    deny_then_disable = _policy("dev", {"tool_policy": {"mode": "custom", "skills_disabled": ["K"]}})
    assert "K" not in deny_then_disable.session_recoverable() and deny_then_disable.reason("K") == REASON_AGENT_DENY


def test_workflow_node_and_handoff_follow_the_same_decision(k_off, world, body_reads):
    from ginno_runtime.workflows.nodes.builtin import _skill_extra_for

    _write_skill(paths.global_skills_dir(), "STK", "STK-BODY", tools=["write_file"], sticky=True)
    agents_reg.update_agent("research", {"skill_policy": {"mode": "inherit", "refs": [], "deny": ["K", "STK"]}})
    assert _skill_extra_for(["K", "STK"], "research") == []
    assert body_reads == {}
    assert "write_file" in _skill_extra_for(["STK"], "dev")  # 其他角色不受影响


def test_invalid_agent_id_never_scans_a_directory(world):
    from ginno_runtime.skills.policy import agent_skills_dir

    assert agent_skills_dir("../dev") is None and agent_skills_dir("Dev") is None
    assert agent_skills_dir("research") == paths.agents_dir() / "research" / "skills"


def test_turn_snapshot_is_written_into_agent_state(world):
    """turn 入口把本轮决策写进 AgentState（图内只读它）。"""
    from ginno_runtime.api.stream.turn import _skill_policy_snapshot, _slash_sticky, _slash_sticky_refs
    from ginno_runtime.state import AgentState  # noqa: F401 — 键存在性由 tsc 式的 TypedDict 保证

    _set("research", {"mode": "selected", "refs": [{"scope": "global", "source_id": "local", "name": "L"}], "deny": []})
    session = {"agent_id": "research", "project_slug": SLUG, "session_id": "", "skill_dirs": []}
    snap = _skill_policy_snapshot(session, "research")
    assert snap["visible"] == sorted(set(snap["visible"])) and "K" not in snap["visible"] and "L" in snap["visible"]
    assert snap["hidden"]["K"] == REASON_NOT_SELECTED
    scope = SkillScope.from_session(session)
    assert _slash_sticky("K", SLUG, [], session, scope) == []
    assert _slash_sticky_refs("K", ["K"], scope) == {}


def test_loader_without_scope_keeps_legacy_behaviour(world):
    """管理页 / 安装器等无作用域调用方仍是全量。"""
    names = {s.name for s in SkillLoader(project_slug=SLUG).load()}
    assert {"K", "L"} <= names and "E" not in names
    assert "PROJECT-K-BODY" in SkillLoader(project_slug=SLUG).get("K").body
