"""WorldState 的共享底层：消息前缀常量、context 设置访问器、共享小工具与 SessionCtx。

从 world_state.py 拆出（纯搬移）：world_state 继续 re-export 全部符号，
外部调用方零改动；各 section 子模块也从这里取依赖（避免循环 import）。
"""

from __future__ import annotations

import hashlib
import platform
from dataclasses import dataclass, field
from typing import Any

from ginno_runtime import jsonx as json

from . import paths
from .lang import current_locale

# Message markers — the UI history endpoint maps these to "context" blocks and
# the model sees them as contextual user messages (Codex-style bundles).
UPDATE_MSG_PREFIX = "[world state update]"
REINJECT_MSG_PREFIX = "[world state re-injection]"
TURN_CONTEXT_PREFIX = "[turn context]"
SUMMARY_MSG_PREFIX = "[conversation summary]"
# mid-turn compaction（compaction.compact_check_node_factory）写回的摘要消息前缀。
# 登记 ALL_CONTEXT_PREFIXES 后：messages_ui 渲染为居中 context 行（非用户
# 气泡）、compaction._msg_line 摘录豁免 1500 截断、find_split_index 不计
# 用户轮（审计 D/E，2026-11-21）。
MID_COMPACT_PREFIX = "[compact]"

# Fixed lead-in between the machine prefix and the summary body (compaction
# writes it; summary_row_text strips it for the UI row). Language-dependent
# (lang.py) — the strip must try BOTH variants because old checkpoints carry
# the Chinese one regardless of the current setting.
SUMMARY_LEAD_IN_EN = "The following is a summary of the earlier conversation (the original messages were compacted):"
SUMMARY_LEAD_IN_ZH = "以下是此前对话的摘要（原始消息已被压缩）："


def summary_lead_in() -> str:
    from .lang import t

    return t(SUMMARY_LEAD_IN_EN, SUMMARY_LEAD_IN_ZH)
from .goals.templates import GOAL_CONTEXT_PREFIX  # noqa: E402

ALL_CONTEXT_PREFIXES = (
    UPDATE_MSG_PREFIX,
    REINJECT_MSG_PREFIX,
    TURN_CONTEXT_PREFIX,
    SUMMARY_MSG_PREFIX,
    GOAL_CONTEXT_PREFIX,
    MID_COMPACT_PREFIX,
)

WEEKDAYS_CN = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
WEEKDAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _weekdays() -> list[str]:
    """Weekday names in the active locale (model-facing date line)."""
    return WEEKDAYS_CN if current_locale() == "zh-CN" else WEEKDAYS_EN

# A6: skills index budget (chars) unless overridden in settings.context.
DEFAULT_SKILLS_INDEX_MAX_CHARS = 1500

# Anti-abuse cap on ask_user per turn segment. A model that can park the turn
# cheaply will; past the cap the tool refuses and the model must decide and
# state its assumption (tools/ask_tools.py).
DEFAULT_ASK_MAX_PER_TURN = 3

# A5: memory injection budget (chars) — the global MEMORY.md + agent memory
# used to ride the stable system layer IN FULL and are re-read from disk on
# every call, so growth there silently enlarged the cache prefix (and every
# edit invalidated it). Over-budget content is truncated with a pointer to
# the files (budget deferred → implemented 2026-08 cache-rate fix).
DEFAULT_MEMORY_MAX_CHARS = 8000

_CONTEXT_DEFAULTS = {
    # External Agents 设置页(2026-10-05):委托并发上限 + 权限模式钉死。
    # context_settings() 只透传本表内的键——不登记则 runtime 永远读不到
    # 用户设置,一直走默认值(cap=8 事故即此)。
    "max_active_delegations": 8,
    "delegation_mode": "",
    "world_state": True,
    "cache_control": True,
    "tool_disclosure": "full",  # pilot: set to "auto" to enable local chat discovery
    "tool_output_max_chars": 20000,
    # 压缩熔断：连续失败/无效多少次后暂停自动压缩，暂停多久。
    "compact_breaker_failures": 3,
    "compact_breaker_cooldown_s": 900,
    "tool_output_offload": "off",  # experimental: set to "spill" to save oversized output
    "microcompact_enabled": True,
    "microcompact_min_chars": 500,
    "microcompact_head_chars": 1200,
    "compaction_enabled": True,
    "compact_threshold_tokens": 500000,
    # /dev-swap 默认 repo 路径（2026-11-04）：显式参数 > 此配置 > build-info
    # 里打包时的源码树路径。桌面 dev 场景配一次即可裸发 /dev-swap。
    "dev_swap_repo": "",
    "compact_keep_turns": 3,
    "checkpoint_mode": "delta",
    "skills_index_max_chars": DEFAULT_SKILLS_INDEX_MAX_CHARS,
    # Stability plan P2/P3: multi-out-edge DSLs used to be silently mis-routed
    # (only the first edge was wired); strict mode turns that into a validate
    # error. Parallel loops are opt-in behind this flag plus the DSL field.
    "workflow_strict_multi_edge": True,
    "workflow_parallel_loops": False,
    # Cross-run step result cache (odw-comparison P1-①): replays the
    # prefix-matching cached results of pure-LLM nodes on retry / rerun_from /
    # fresh runs. Content-addressed fingerprints make it safe by construction;
    # per-run ``no_cache`` and this flag are the opt-outs.
    "workflow_result_cache": True,
    # Run 级 LLM 调用预算默认(odw-comparison P1-③):0 = 不设限。agent/llm
    # 每次尝试(含 retry、并行 item)各计一次,超限硬失败;per-run 参数与
    # DSL budget.maxAgentCalls 覆盖此默认。
    "workflow_max_agent_calls": 0,
    # 跨 run 全局并发上限(odw-comparison P1-③):调度触发的无人值守 run
    # 并行时全局限流;0 = 不限。排队等待中的 run 照常创建,只是引擎驱动
    # 按信号量依次放行。
    "workflow_max_concurrent_runs": 4,
    # External coding-agent delegation (external-agents-design.md): spends
    # money at external providers and can edit files, and the permission
    # node's "ask" is dormant while bypass_permissions is on — so opt-in.
    "external_agents_enabled": False,
    # A2A outbound delegation (a2a-connector-design.md §7.3): task content
    # leaves the machine to third-party agents over the network — opt-in,
    # same precedent as external_agents_enabled.
    "a2a_enabled": False,
    # Plan orchestration (plan-orchestration §6/§7 D2): True = agent-built
    # plans (create_subagent_plan) ALWAYS hold for user confirmation before
    # scheduling, regardless of the tool's needs_confirm arg. Default False =
    # autonomous start (the point of agent mode). The user split path has its
    # own confirmation card either way.
    "plan_confirm_agent_plans": False,
    # §6: sidecar restart with orphan pending items — True (default) resumes
    # scheduling; False cancels recovered active plans at startup instead of
    # letting them run unattended.
    "plan_resume_on_restart": True,
    "memory_max_chars": DEFAULT_MEMORY_MAX_CHARS,
    # Anti-abuse cap on ask_user per turn segment (see tools/ask_tools.py).
    "ask_user_max_per_turn": DEFAULT_ASK_MAX_PER_TURN,
    # 日志保留天数(maintenance.cleanup_old_logs):logs/ 下 mtime 早于该天数
    # 的文件启动时 + 每日清理;0 = 不清理。RotatingFileHandler 只按 5MB×3
    # 轮转,长驻进程的旧轮转件/各 mod 日志没有天数维度的退出机制。
    "log_retention_days": 7,
}


def context_settings() -> dict:
    """Merged settings.context block (defaults ← user settings)."""
    try:
        p = paths.settings_path()
        raw = json.loads(p.read_text() or "{}") if p.exists() else {}
    except Exception:
        raw = {}
    out = dict(_CONTEXT_DEFAULTS)
    user = raw.get("context") or {}
    if isinstance(user, dict):
        out.update({k: v for k, v in user.items() if k in _CONTEXT_DEFAULTS})
    return out


def workflow_parallel_enabled() -> bool:
    """Gate for loop.parallel execution (stability plan P3).

    Double opt-in: the settings flag must be on AND the loop declares
    ``parallel``. ``GINNO_WF_PARALLEL`` overrides settings for tests/ops
    (1/true/on vs 0/false/off); unset falls back to settings.context."""
    import os

    env = (os.environ.get("GINNO_WF_PARALLEL") or "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    return bool(context_settings().get("workflow_parallel_loops"))


def workflow_result_cache_enabled() -> bool:
    """Gate for the cross-run step result cache (odw-comparison P1-①).

    Default ON — replay only skips work whose fingerprint (rendered input +
    writes schema + model) matches a recorded success, so it is safe by
    construction. ``GINNO_WF_RESULT_CACHE`` overrides settings for tests/ops
    (1/true/on vs 0/false/off); unset falls back to settings.context."""

    import os

    env = (os.environ.get("GINNO_WF_RESULT_CACHE") or "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    return bool(context_settings().get("workflow_result_cache"))


def external_agents_enabled() -> bool:
    """Gate for the delegate_agent tool (external-agents-design.md).

    Default OFF — delegation spends money at external providers and can
    edit files. ``GINNO_EXTERNAL_AGENTS`` overrides settings for tests/ops
    (1/true/on vs 0/false/off); unset falls back to settings.context."""
    import os

    env = (os.environ.get("GINNO_EXTERNAL_AGENTS") or "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    return bool(context_settings().get("external_agents_enabled"))


def a2a_enabled() -> bool:
    """Gate for the A2A outbound tools (a2a-connector-design.md §7.3).

    Default OFF — delegation sends task content to third-party agents over
    the network. ``GINNO_A2A`` overrides settings for tests/ops
    (1/true/on vs 0/false/off); unset falls back to settings.context."""
    import os

    env = (os.environ.get("GINNO_A2A") or "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    return bool(context_settings().get("a2a_enabled"))


def plan_confirm_agent_plans() -> bool:
    """plan-orchestration §7 D2：True = agent 建单一律挂起等用户确认
    （压过工具的 needs_confirm 参数）。默认 False = 自主启动。"""
    return bool(context_settings().get("plan_confirm_agent_plans"))


def plan_resume_on_restart() -> bool:
    """plan-orchestration §6：重启恢复时孤儿 pending 是否继续调度。
    False = 恢复期把 active 清单改为取消（不无人值守地跑）。"""
    return bool(context_settings().get("plan_resume_on_restart", True))


def log_retention_days() -> int:
    """logs/ 保留天数（settings.context.log_retention_days，默认 7；
    0 = 不清理）。非法值回落默认。"""
    try:
        return int(context_settings().get("log_retention_days") or 0)
    except (TypeError, ValueError):
        return 7


def _browser_tools_enabled() -> bool:
    """Mirror of the browser toolset's own gate (tools/browser_tools.py
    reads the same settings block). Keeps the skills index / use_skill
    gating in agreement with what build_browser_tools actually registers —
    the builtin browser skill must vanish exactly when its tools do."""
    try:
        from .browser.config import load_browser_config

        return bool(load_browser_config().enabled)
    except Exception:  # noqa: BLE001 — config read must never break the snapshot
        return False


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:12]


_OS_DESC: str | None = None


def _platform_desc() -> str:
    global _OS_DESC
    if _OS_DESC is None:
        _OS_DESC = f"{platform.system()} {platform.release()} ({platform.machine()})"
    return _OS_DESC


@dataclass
class SessionCtx:
    """Everything sections may read to build their snapshots.

    ``agent`` optionally carries the already-resolved agent object (the graph
    path); when absent, sections resolve it from the registry by ``agent_id``
    (the server sync path, where the registry is the source of truth).
    """

    session_id: str
    project_slug: str
    agent_id: str | None = None
    mcp_tool_names: list[str] = field(default_factory=list)
    all_tool_names: list[str] = field(default_factory=list)
    agent: Any = None
    # Session workspace (the session files dir). Constant within a session, so
    # it belongs in the STABLE system layer (prefix-cache safe). Was frozen
    # with F1/F2 until the 2026-08 skill-install incident proved the model
    # cannot improvise file operations without knowing where it is.
    workspace: str = ""
    # Session-scoped skill dirs (skill-paths design): feeds the skills
    # section's index so session-passed SKILL.md roots are discoverable.
    skill_dirs: list[str] = field(default_factory=list)
    # Mounted context folders (docs/context-folders-design.md): serializable
    # dicts {id, path, name, access, load_rules, missing}. Constant within a
    # mount set — mount changes rebuild the graph, so prefix stability holds.
    context_dirs: list[dict] = field(default_factory=list)
    # Resolved path of the primary mount ("" = session files dir stays cwd).
    primary_path: str = ""
    # Session Tool Policy（2026-11-12 P0）：skills 索引按会话黑名单过滤
    # （MCP 侧在 build/refresh 处过滤，不经这里）。
    tool_policy: dict = field(default_factory=dict)


def _agent_by_id(agent_id: str | None):
    from . import agents as agents_reg

    if agent_id:
        a = agents_reg.get_agent(agent_id)
        if a:
            return a
    lst = agents_reg.list_agents()
    return lst[0] if lst else None


def _agent_allowed_names(agent, all_tool_names: list[str]) -> list[str]:
    """Mirror of graph.tool_allowed for snapshot purposes (keep in sync)."""
    import fnmatch

    from .tools.artifact_tools import ARTIFACT_TOOL_NAMES
    from .tools.render_tools import RENDER_TOOL_NAMES
    from .tools.workflow_tools import WORKFLOW_TOOL_NAMES

    if not agent:
        return list(all_tool_names)
    allow = agent.tools_allow or ["*"]
    out: list[str] = []
    for name in all_tool_names:
        if name in RENDER_TOOL_NAMES or name in WORKFLOW_TOOL_NAMES or name in ARTIFACT_TOOL_NAMES:
            out.append(name)
            continue
        # Mirror the lazy tool families (graph.tool_allowed /
        # _LAZY_TOOL_PREFIXES): browser_* / todo_* never pre-bind via
        # tools_allow — only skill activation exposes them, which this
        # persona-level snapshot doesn't model.
        if name.startswith(("browser_", "todo_")):
            continue
        if "*" in allow or any(fnmatch.fnmatch(name, p) for p in allow):
            out.append(name)
    return out


def _agent_allowed_count(agent, all_tool_names: list[str]) -> int:
    return len(_agent_allowed_names(agent, all_tool_names))
