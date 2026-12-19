"""记忆 P0/P1 共享契约常量（docs/memory-p1/contract.md §2 的唯一代码落点）。

这里只有字面量枚举与默认值，不含任何业务逻辑：core / api / auto 三组都从
这里 import，禁止在各自模块里再抄一份字符串。前端对应文件是
``apps/web/src/lib/api/memoryP1.ts``；两端一致性由
``tests/unit/test_memory_p1_contract.py`` 钉住。
"""

from __future__ import annotations

from typing import Any

CONTRACT_VERSION = 1

# 一条记忆「是什么」
FACT_KIND_FACT = "fact"
FACT_KIND_PREFERENCE = "preference"
FACT_KIND_CONSTRAINT = "constraint"
FACT_KIND_DECISION = "decision"
FACT_KIND_CORRECTION = "correction"
FACT_KINDS: tuple[str, ...] = (
    FACT_KIND_FACT, FACT_KIND_PREFERENCE, FACT_KIND_CONSTRAINT, FACT_KIND_DECISION, FACT_KIND_CORRECTION,
)
# 自动提炼默认提取的全部类别（fact 之外的四个业务类别）
DEFAULT_AUTO_KINDS: tuple[str, ...] = (
    FACT_KIND_PREFERENCE, FACT_KIND_CONSTRAINT, FACT_KIND_DECISION, FACT_KIND_CORRECTION,
)

# 一条记忆「此刻是否生效」。删除不是状态：删除 = store 墓碑。
FACT_STATE_EFFECTIVE = "effective"
FACT_STATE_SUPERSEDED = "superseded"
FACT_STATE_CONFLICT = "conflict"
FACT_STATE_ARCHIVED = "archived"
FACT_STATES: tuple[str, ...] = (
    FACT_STATE_EFFECTIVE, FACT_STATE_SUPERSEDED, FACT_STATE_CONFLICT, FACT_STATE_ARCHIVED,
)

# 提炼产物进入审核区时的分类
PROPOSAL_NEW = "new"
PROPOSAL_DUPLICATE = "duplicate"
PROPOSAL_CONFLICT = "conflict"
PROPOSAL_CORRECTION = "correction"
PROPOSAL_KINDS: tuple[str, ...] = (PROPOSAL_NEW, PROPOSAL_DUPLICATE, PROPOSAL_CONFLICT, PROPOSAL_CORRECTION)

PROPOSAL_PENDING = "pending"
PROPOSAL_ACCEPTED = "accepted"
PROPOSAL_REJECTED = "rejected"
PROPOSAL_MERGED = "merged"
PROPOSAL_SUPERSEDED = "superseded"
PROPOSAL_STATUSES: tuple[str, ...] = (
    PROPOSAL_PENDING, PROPOSAL_ACCEPTED, PROPOSAL_REJECTED, PROPOSAL_MERGED, PROPOSAL_SUPERSEDED,
)

PROPOSAL_ACCEPT = "accept"
PROPOSAL_REJECT = "reject"
PROPOSAL_MERGE = "merge"
PROPOSAL_SUPERSEDE = "supersede"
PROPOSAL_ACTIONS: tuple[str, ...] = (PROPOSAL_ACCEPT, PROPOSAL_REJECT, PROPOSAL_MERGE, PROPOSAL_SUPERSEDE)

# 提炼的触发来源
TRIGGER_CHAT = "chat"        # 聊天里对某条消息点「记住」
TRIGGER_HISTORY = "history"  # 设置页多选本人历史会话
TRIGGER_IDLE = "idle"        # 空闲自动
TRIGGER_POOL = "pool"        # 私有池手动「立即提炼」/ 阈值
TRIGGER_ARCHIVE = "archive"  # 归档会话的一次性提炼（会话归档触发，不是条目到期）
TRIGGERS: tuple[str, ...] = (TRIGGER_CHAT, TRIGGER_HISTORY, TRIGGER_IDLE, TRIGGER_ARCHIVE, TRIGGER_POOL)

# 「为什么没有进入提示词」——注入清单 skipped.reason 与面板逐条原因共用
REASON_SUPERSEDED = "superseded"
REASON_CONFLICT = "conflict"
REASON_ARCHIVED = "archived"
REASON_LEGACY = "legacy_unparsed"
REASON_BUDGET = "budget"
REASON_MEMORY_OFF = "memory_off"
REASON_MODE = "not_injected_mode"          # hindsight 会话不注入原生记忆
REASON_POLICY_PRIVATE_OFF = "policy_read_private_off"
REASON_TEAM_NO_GRANT = "team_no_grant"
REASON_NO_IDENTITY = "identity_denied"
INEFFECTIVE_REASONS: tuple[str, ...] = (
    REASON_SUPERSEDED, REASON_CONFLICT, REASON_ARCHIVED, REASON_LEGACY, REASON_BUDGET,
    REASON_MEMORY_OFF, REASON_MODE, REASON_POLICY_PRIVATE_OFF, REASON_TEAM_NO_GRANT, REASON_NO_IDENTITY,
)
# 条目自身的 state/reason 能解释的原因（其余由 scope/预算在注入时决定）
ENTRY_REASONS: tuple[str, ...] = (REASON_SUPERSEDED, REASON_CONFLICT, REASON_ARCHIVED, REASON_LEGACY)

# 变更记录动作 = 事件 memory.changed 的 reason
CHANGE_CAPTURE = "capture"
CHANGE_PROPOSE = "propose"
CHANGE_ACCEPT = "accept"
CHANGE_REJECT = "reject"
CHANGE_MERGE = "merge"
CHANGE_SUPERSEDE = "supersede"
CHANGE_EDIT = "edit"
CHANGE_PIN = "pin"
CHANGE_ARCHIVE = "archive"
CHANGE_RESTORE = "restore"
CHANGE_DELETE = "delete"
CHANGE_IMPORT_HINDSIGHT = "import_hindsight"
CHANGE_DISTILL = "distill"
CHANGE_ACTIONS: tuple[str, ...] = (
    CHANGE_CAPTURE, CHANGE_PROPOSE, CHANGE_ACCEPT, CHANGE_REJECT, CHANGE_MERGE, CHANGE_SUPERSEDE,
    CHANGE_EDIT, CHANGE_PIN, CHANGE_ARCHIVE, CHANGE_RESTORE, CHANGE_DELETE, CHANGE_IMPORT_HINDSIGHT, CHANGE_DISTILL,
)

# 面板展示的「实际采集模式」：由 agent.memory_policy 推导，再被全局开关与会话属性压低
CAPTURE_MODE_OFF = "off"
CAPTURE_MODE_REVIEW = "review"
CAPTURE_MODE_AUTO_SAVE = "auto-save"
CAPTURE_MODES: tuple[str, ...] = (CAPTURE_MODE_OFF, CAPTURE_MODE_REVIEW, CAPTURE_MODE_AUTO_SAVE)

# 实际采集的阻断原因（effective_policy.blocker；"" = 没有阻断）
BLOCK_NONE = ""
BLOCK_POLICY_OFF = "policy_capture_off"          # memory_policy.capture = off
BLOCK_GLOBAL_OFF = "global_capture_off"          # 知识配置 capture=false（全局总开关）
BLOCK_WRITE_TARGET_REVIEW = "write_target_review"  # capture=auto-save 但 write_target=review → 降为 review（不算关）
BLOCK_AGENT_ARCHIVED = "agent_archived"
# 以下三条是会话级的，按所选会话报告（own_sessions 行的 capture_blocker），不进 agent 级 blocker
BLOCK_MODE_HINDSIGHT = "mode_hindsight"
BLOCK_MODE_OFF = "mode_off"
BLOCK_TEAM = "team_session"
BLOCK_IDENTITY = "identity_unverified"
BLOCK_LEGACY_UNBOUND = "legacy_unbound"          # 老会话没有 agent_id（换绑功能之前创建）
CAPTURE_BLOCKERS: tuple[str, ...] = (
    BLOCK_POLICY_OFF, BLOCK_GLOBAL_OFF, BLOCK_WRITE_TARGET_REVIEW, BLOCK_AGENT_ARCHIVED,
    BLOCK_MODE_HINDSIGHT, BLOCK_MODE_OFF, BLOCK_TEAM, BLOCK_IDENTITY, BLOCK_LEGACY_UNBOUND,
)
# 其中真正让采集 = off 的原因（其余要么只降级、要么是会话级）
CAPTURE_OFF_BLOCKERS: tuple[str, ...] = (
    BLOCK_POLICY_OFF, BLOCK_GLOBAL_OFF, BLOCK_AGENT_ARCHIVED,
    BLOCK_MODE_HINDSIGHT, BLOCK_MODE_OFF, BLOCK_TEAM, BLOCK_IDENTITY, BLOCK_LEGACY_UNBOUND,
)

# 每个智能体的 P1 配置默认值（文件 agents/<id>/.memory/p1-config.json）
DEFAULT_P1_CONFIG: dict[str, Any] = {
    "version": CONTRACT_VERSION,
    "idle_distill": False,      # 空闲自动提炼：默认关
    "idle_minutes": 30,         # 距本人最近一次会话活动多久算空闲
    "archive_after_days": 0,    # >0：生效条目超过 N 天未更新自动归档
    "archive_distill": False,   # 会话归档触发提炼：默认关；开启只处理「启用之后」新归档的会话
    "auto_kinds": list(DEFAULT_AUTO_KINDS),
}
P1_CONFIG_BOUNDS: dict[str, tuple[int, int]] = {"idle_minutes": (5, 24 * 60), "archive_after_days": (0, 365)}

MAX_SOURCES_PER_ENTRY = 4
MAX_HISTORY_SESSIONS_PER_RUN = 20
MAX_HISTORY_TURNS_PER_SESSION = 200
MIN_AUTO_SAMPLES = 3          # 自动路径（池/空闲/历史）样本下限；手动单条不受限
EXTRACT_MIN_CONFIDENCE = 0.6
DEDUPE_JACCARD = 0.8
CONFLICT_JACCARD = 0.6


def memory_p1_contract() -> dict[str, Any]:
    """给 GET …/memory/status 的 ``contract`` 字段与契约测试用：全部枚举的一次性快照。"""
    return {
        "version": CONTRACT_VERSION,
        "fact_kinds": list(FACT_KINDS),
        "fact_states": list(FACT_STATES),
        "proposal_kinds": list(PROPOSAL_KINDS),
        "proposal_statuses": list(PROPOSAL_STATUSES),
        "proposal_actions": list(PROPOSAL_ACTIONS),
        "triggers": list(TRIGGERS),
        "capture_modes": list(CAPTURE_MODES),
        "capture_off_blockers": list(CAPTURE_OFF_BLOCKERS),
        "ineffective_reasons": list(INEFFECTIVE_REASONS),
        "change_actions": list(CHANGE_ACTIONS),
        "limits": {
            "max_sources_per_entry": MAX_SOURCES_PER_ENTRY,
            "max_history_sessions_per_run": MAX_HISTORY_SESSIONS_PER_RUN,
            "max_history_turns_per_session": MAX_HISTORY_TURNS_PER_SESSION,
            "min_auto_samples": MIN_AUTO_SAMPLES,
        },
    }
