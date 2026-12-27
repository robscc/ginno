"""Agent 配置模型（AgentConfig）与 memory_policy 校验。

从 agents/registry.py 拆出（纯搬移）：registry 继续 re-export 全部符号，
外部调用方零改动。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

MEMORY_CAPTURE_VALUES = ("auto", "review", "auto-save", "off")
MEMORY_WRITE_TARGETS = ("agent", "review")
# 全自动记忆（2026-12-19）：新建智能体与新装默认 capture=auto-save × write_target=agent——
# 复用既有双开关，不新增策略字段。生效仍受全局采集开关、个人会话、身份核验约束。
DEFAULT_MEMORY_POLICY: dict[str, Any] = {
    "read_private": True,
    "read_global": True,
    "capture": "auto-save",
    # 可靠新事实与「唯一对象 + 本人原句」的纠正提炼后直接存入本人私有记忆（memory/p1_core.automate_turns），
    # 其余进待审；每次自动落库可撤销。
    "write_target": "agent",
    "team_private": False,
    "hindsight_write": False,
}
# 旧默认（先审）。只用于「老配置」：文件里没有 memory_policy（或只写了部分键）的智能体
# 按它补齐——老用户已明确选择的关闭 / 仅显式 / 先审原样保留，不随新默认悄悄迁移。
LEGACY_MEMORY_POLICY: dict[str, Any] = {
    **DEFAULT_MEMORY_POLICY,
    "capture": "auto",
    "write_target": "review",
}


def validate_memory_policy(
    value: Any, *, strict: bool = True, defaults: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Normalize ``memory_policy``; unknown keys rejected, bad values → ValueError (strict)
    or default (lenient read). ``defaults`` 决定缺省键 / 坏值回落到哪一套：新建用
    ``DEFAULT_MEMORY_POLICY``（全自动），读老文件 / 局部更新用调用方传入的既有策略。"""
    base = DEFAULT_MEMORY_POLICY if defaults is None else {**LEGACY_MEMORY_POLICY, **defaults}
    if value is None or value == {}:
        return dict(base)
    if not isinstance(value, dict):
        if strict:
            raise ValueError("memory_policy must be an object")
        return dict(base)
    out: dict[str, Any] = {}
    for key, default in base.items():
        raw = value.get(key, default)
        if key in ("read_private", "read_global", "team_private", "hindsight_write"):
            if not isinstance(raw, bool):
                if strict:
                    raise ValueError(f"memory_policy.{key} must be a boolean")
                raw = default
            out[key] = raw
        elif key == "capture":
            if raw not in MEMORY_CAPTURE_VALUES:
                if strict:
                    raise ValueError(f"memory_policy.capture must be one of {MEMORY_CAPTURE_VALUES}")
                raw = default
            out[key] = raw
        elif key == "write_target":
            if raw not in MEMORY_WRITE_TARGETS:
                if strict:
                    raise ValueError(f"memory_policy.write_target must be one of {MEMORY_WRITE_TARGETS}")
                raw = default
            out[key] = raw
    extra = sorted(set(value) - set(DEFAULT_MEMORY_POLICY))
    if extra and strict:
        raise ValueError(f"memory_policy has unknown keys: {extra}")
    return out


def _memory_policy_from(data: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """New field wins; otherwise map the legacy ``memory_scope``.

    老文件（没有 ``memory_policy``）按 ``LEGACY_MEMORY_POLICY``（先审）补齐，不迁到新默认；
    ``existing`` 给出时（局部更新）缺省键回落到智能体现有策略。"""
    if "memory_policy" in data:
        # 只写了部分键的文件：缺的键按老默认（先审）补——这种文件只可能出自全自动出现之前
        return validate_memory_policy(data.get("memory_policy"), strict=False,
                                      defaults=LEGACY_MEMORY_POLICY if existing is None else existing)
    policy = dict(LEGACY_MEMORY_POLICY if existing is None else existing)
    legacy = str(data.get("memory_scope") or "agent")
    if legacy in ("global", "shared"):
        policy["read_private"] = False
    elif legacy == "off":
        policy.update(read_private=False, read_global=False, capture="off")
    return policy


@dataclass
class AgentConfig:
    id: str
    name: str
    icon: str = "terminal"
    color: str = "blue"
    system_prompt: str = ""
    provider: str = "custom"
    # True = 用户在 Agents 设置里显式选过 provider(跟随全局默认 vs 刻意绑定的
    # 判据,2026-10-02)。未标记的历史值用 provider != "custom" 兼容推断。
    provider_explicit: bool = False
    model: str = ""
    # Per-type sub-agent model overrides (model-assignment-design.md §2.1):
    # {type_name: {"provider": str, "model": str}}。键缺席 = 继承（类型
    # frontmatter → 父会话模型）；model 空串 = 该 provider 的默认模型。
    subagent_models: dict[str, dict[str, str]] = field(default_factory=dict)
    # 默认思考档位(thinking-effort-design §9 P1):新建会话未显式选档时的
    # 兜底;""/缺省 = auto(跟随 provider 配置)。只影响会话创建,不改已建会话。
    thinking_effort: str = ""
    tools_allow: list[str] = field(default_factory=lambda: ["*"])
    # Per-agent connector denial (connector-module-design.md §8). Denylist on
    # purpose: per-agent config can only RESTRICT below the global connectors
    # section, and connectors registered later default to allowed.
    connectors_deny: list[str] = field(default_factory=list)
    # 旧字段，仅兼容读取（历史上从未被运行时消费）。读取时映射进 memory_policy，
    # 写出时保留原值不动。
    memory_scope: str = "agent"
    # agent-product-review v1.3 P04：详情头部的职责/简介（与 system_prompt 分开，
    # 目录与首页展示用；不进模型提示）。
    description: str = ""
    # P04 归档：ISO-8601 时间戳，None = 可用。归档后历史可读、暂停新调用、可恢复。
    archived_at: str | None = None
    # P04-06 乐观并发：每次 update +1；PUT 携带 expected_revision 不匹配即 409，
    # 防老客户端 / 多窗口全量覆盖。老文件缺省 0。
    revision: int = 0
    # 独立技能策略（agent-product-review v1.3 §5 / P05）：
    #   {"mode": "inherit"|"selected"|"none", "refs": [{scope, source_id, name}],
    #    "deny": [name]}
    # 缺省/空 = inherit（已有配置默认继承全部）。selected 精确绑定来源，来源
    # 缺失即拒绝、不回退同名；deny 为角色级关闭。校验见 validate_skill_policy。
    skill_policy: dict[str, Any] = field(default_factory=dict)
    # 记忆边界（agent-product-review 技术方案 §6）：读私有 / 读全局 / 自动采集 /
    # 写入去向 / 团队实例可读私有 / Hindsight 项目 Bank 写入。缺省 = 现状行为。
    memory_policy: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_MEMORY_POLICY))
    # 本能策略（agent-product-review §8.1 P12）：learn=是否采样/分析本人的
    # 权限拒绝与纠偏；apply=是否把本人 active 规则注入提示词。缺省全开。
    # 目录在 agents/<id>/instincts/，复制智能体不带任何样本。
    instinct_policy: dict[str, bool] = field(
        default_factory=lambda: {"learn": True, "apply": True}
    )
    status: str = "idle"  # runtime presence; default idle

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
