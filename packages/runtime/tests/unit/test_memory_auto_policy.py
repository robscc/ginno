"""记忆策略的新旧默认（全自动记忆，2026-12-19）。

钉住三件事：
1. **新建智能体 / 新装**默认 ``capture=auto-save`` × ``write_target=agent``（全自动），复用既有双开关、没有新字段；
2. **老配置**：文件里没有 ``memory_policy``（或只写了部分键）按 ``LEGACY_MEMORY_POLICY``（先审）补齐，
   用户已明确选择的关闭 / 仅显式 / 先审原样保留——任何无关更新、局部更新都不把它悄悄迁到全自动；
3. 复制出来的新智能体用新默认；工作流 fork 是执行副本，沿用来源角色的策略；``validate_memory_policy`` 的 ``defaults`` 只影响缺省键与坏值回落。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ginno_runtime.agents import registry as reg
from ginno_runtime.memory import p1_auto

pytestmark = pytest.mark.unit

FULL = {"capture": "auto-save", "write_target": "agent"}
OLD = {"capture": "auto", "write_target": "review"}


def _policy(agent_id: str) -> dict:
    agent = reg.get_agent(agent_id)
    assert agent is not None
    return dict(agent.memory_policy)


def _write_raw(agent_id: str, data: dict) -> None:
    reg.paths.agents_dir().mkdir(parents=True, exist_ok=True)
    reg._agent_path(agent_id).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _cfg(agent_id: str, **policy) -> dict:
    return {"id": agent_id, "name": agent_id.title(), "tools_allow": ["read_file"], "memory_policy": policy}


# ------------------------------------------------------ 新建 / 新装 ----

def test_new_install_seeds_default_to_full_auto(isolated_home) -> None:
    reg.ensure_seeded()
    ids = [c.id for c in reg.list_agents()]
    assert ids, "seeds missing"
    for aid in ids:
        pol = _policy(aid)
        assert (pol["capture"], pol["write_target"]) == ("auto-save", "agent"), aid
        # 其余键不变；没有新增策略字段
        assert set(pol) == {"read_private", "read_global", "capture", "write_target", "team_private", "hindsight_write"}
        assert pol["hindsight_write"] is False and pol["team_private"] is False
        assert p1_auto.effective_policy(aid)["capture_mode"] == "auto-save"
    # 升级补种的 workflow-dev 也是新建
    reg.ensure_workflow_dev()
    assert _policy("workflow-dev")["capture"] == "auto-save"


def test_create_agent_without_policy_is_full_auto(isolated_home) -> None:
    reg.ensure_seeded()
    cfg = reg.create_agent({"id": "alfred", "name": "Alfred"})
    assert {k: cfg.memory_policy[k] for k in FULL} == FULL
    assert _policy("alfred")["write_target"] == "agent"
    # 显式给了部分键：没写的键取新默认
    partial = reg.create_agent({"id": "partial", "name": "P", "memory_policy": {"capture": "off"}})
    assert partial.memory_policy == {**reg.DEFAULT_MEMORY_POLICY, "capture": "off"}
    # 显式选择先审 / 仅显式的新建智能体照用户的来
    review = reg.create_agent({"id": "rev", "name": "R", "memory_policy": {"capture": "review", "write_target": "review"}})
    assert review.memory_policy["capture"] == "review" and not p1_auto.effective_policy("rev")["capture_mode"] == "auto-save"
    # 坏值仍然严格拒绝
    with pytest.raises(ValueError):
        reg.create_agent({"id": "bad", "name": "B", "memory_policy": {"capture": "sometimes"}})


def test_clone_is_a_new_agent_but_fork_keeps_the_source_choice(isolated_home) -> None:
    reg.ensure_seeded()
    reg.update_agent("dev", {"memory_policy": {**reg.DEFAULT_MEMORY_POLICY, **OLD, "read_global": False}})
    assert _policy("dev")["capture"] == "auto"
    # 复制 = 用户新建一个智能体 → 新默认（全自动）；边界类设置（读全局）随身份复制，策略按新默认
    clone = reg.clone_agent("dev", new_id="dev-copy")
    assert {k: clone.memory_policy[k] for k in FULL} == FULL
    # fork = 工作流运行时的执行副本，沿用来源角色的策略（用户对那个角色的选择不因 fork 改变）
    fork = reg.fork_agent("dev", "dev-fork")
    assert (fork.memory_policy["capture"], fork.memory_policy["write_target"]) == ("auto", "review")


# ---------------------------------------------------------- 老配置 ----

@pytest.mark.parametrize("policy,label", [
    (None, "no memory_policy field"),
    ({"capture": "off", "write_target": "agent"}, "explicit off"),
    ({"capture": "review", "write_target": "review"}, "explicit only"),
    ({"capture": "auto", "write_target": "review"}, "review first"),
    ({"capture": "auto-save", "write_target": "review"}, "auto-save downgraded to review"),
    ({"capture": "off"}, "partial: only capture=off"),
])
def test_legacy_files_keep_their_choice_and_are_never_migrated(isolated_home, policy, label) -> None:
    data = {"id": "legacy", "name": "Legacy", "tools_allow": ["read_file"]}
    if policy is not None:
        data["memory_policy"] = policy
    _write_raw("legacy", data)
    before = _policy("legacy")
    expected_capture = (policy or {}).get("capture", "auto")
    expected_target = (policy or {}).get("write_target", "review")
    assert (before["capture"], before["write_target"]) == (expected_capture, expected_target), label
    assert p1_auto.effective_policy("legacy")["capture_mode"] != "auto-save", label

    # 无关更新（改工具 / 改名字 / 改模型）不会把老配置迁到全自动
    reg.update_agent("legacy", {"tools_allow": ["read_file", "grep_files"]})
    reg.update_agent("legacy", {"name": "Renamed"})
    after = _policy("legacy")
    assert (after["capture"], after["write_target"]) == (expected_capture, expected_target), label
    assert reg.get_agent("legacy").name == "Renamed"
    on_disk = json.loads(reg._agent_path("legacy").read_text(encoding="utf-8"))["memory_policy"]
    assert (on_disk["capture"], on_disk["write_target"]) == (expected_capture, expected_target), label


def test_partial_update_fills_missing_keys_from_existing_not_new_default(isolated_home) -> None:
    _write_raw("old", {"id": "old", "name": "Old"})              # 没有 memory_policy 的老文件
    reg.update_agent("old", {"memory_policy": {"hindsight_write": True}})   # 只想开 Hindsight 写入
    pol = _policy("old")
    assert pol["hindsight_write"] is True
    assert (pol["capture"], pol["write_target"]) == ("auto", "review")     # 没写的键保持先审，不是新默认
    assert pol["read_private"] is True and pol["team_private"] is False
    # 老文件里只写了 capture：write_target 仍按老默认补，而不是 agent
    _write_raw("half", {"id": "half", "name": "Half", "memory_policy": {"capture": "auto-save"}})
    assert _policy("half") == {**reg.LEGACY_MEMORY_POLICY, "capture": "auto-save"}
    assert p1_auto.effective_policy("half")["blocker"] == "write_target_review"


def test_user_can_switch_to_full_auto_and_back_with_two_fields(isolated_home) -> None:
    _write_raw("switch", {"id": "switch", "name": "S"})        # 老配置：先审
    # 设置页的开关：一次 PUT 只带两字段
    reg.update_agent("switch", {"memory_policy": FULL})
    assert p1_auto.effective_policy("switch")["capture_mode"] == "auto-save"
    assert _policy("switch")["read_global"] is True             # 其它键原样
    # 关回去 = 先审（不是关闭；「仅显式 / 不采集」仍在记忆边界里单独选）
    reg.update_agent("switch", {"memory_policy": OLD})
    assert p1_auto.effective_policy("switch")["capture_mode"] == "review"
    reg.update_agent("switch", {"memory_policy": {"capture": "off", "write_target": "agent"}})
    assert p1_auto.effective_policy("switch")["capture_mode"] == "off"


def test_validate_memory_policy_defaults_only_affect_missing_or_bad_keys() -> None:
    base = reg.validate_memory_policy(None)
    assert (base["capture"], base["write_target"]) == ("auto-save", "agent")
    legacy = reg.validate_memory_policy(None, defaults=reg.LEGACY_MEMORY_POLICY)
    assert (legacy["capture"], legacy["write_target"]) == ("auto", "review")
    custom = {"read_private": False, "capture": "review", "write_target": "agent", "team_private": True, "hindsight_write": True, "read_global": True}
    assert reg.validate_memory_policy({"capture": "off"}, defaults=custom) == {**custom, "capture": "off"}
    # 坏值：strict 抛；lenient 回落到 defaults（不是写死的新默认）
    with pytest.raises(ValueError):
        reg.validate_memory_policy({"capture": "nope"}, defaults=custom)
    lenient = reg.validate_memory_policy({"capture": "nope", "write_target": 3}, strict=False, defaults=custom)
    assert (lenient["capture"], lenient["write_target"]) == ("review", "agent")
    assert reg.validate_memory_policy({}, defaults=custom) == custom
    assert reg.validate_memory_policy("x", strict=False, defaults=custom) == custom
    with pytest.raises(ValueError):
        reg.validate_memory_policy({"bogus": True}, defaults=custom)


def test_legacy_memory_scope_field_still_maps(isolated_home) -> None:
    _write_raw("l2", {"id": "l2", "name": "L2", "memory_scope": "off"})
    pol = _policy("l2")
    assert pol["capture"] == "off" and pol["read_private"] is False and pol["read_global"] is False
    _write_raw("l3", {"id": "l3", "name": "L3", "memory_scope": "global"})
    assert _policy("l3")["read_private"] is False and _policy("l3")["capture"] == "auto"
    # 新字段优先于旧字段
    _write_raw("l4", {"id": "l4", "name": "L4", "memory_scope": "off", "memory_policy": {"capture": "auto-save", "write_target": "agent"}})
    assert p1_auto.effective_policy("l4")["capture_mode"] == "auto-save"
