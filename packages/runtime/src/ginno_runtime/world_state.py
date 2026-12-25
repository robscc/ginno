"""WorldState — sectioned, snapshot-diffed model-visible state (plan C1/C2).

Ported from the Codex harness discipline, adapted to Ginno's LangGraph shape:

* The model-visible world (date, permission mode, active agent, skills,
  memory, MCP toolset) is split into named **sections**, each producing a
  small structured **snapshot**.
* Every turn the server rebuilds the current snapshot and diffs it against
  the session baseline (``sessions/<id>.world.json``). Changed sections
  produce ONE merged ``[world state update]`` message placed before the
  turn's user message, plus a ``context.updated`` WS event for the UI chip.
* The stable system prompt is rendered from the same sections every model
  call (see ``graph.build_stable_system``), so between changes it stays
  byte-identical — the precondition for prefix caching (plan B2).

Ginno-specific simplification vs Codex: the baseline never has to be
replayed from a rollout, because the system prompt is rebuilt from live state
on every call; the persisted snapshot only serves change detection across
runtime restarts.

Sections implemented: environment (A1), permissions (A3), agent (A4),
skills (A6), memory (change awareness; budget deferred), mcp (A7).
"""

from __future__ import annotations

import hashlib
import platform
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ginno_runtime import jsonx as json

from . import paths
from .context_activity import FOLDER_RULES, GLOBAL_MEMORY
from .lang import current_locale, t
from .permission.policy import PermissionPolicy, is_bypass_permissions
from .skills.loader import SkillLoader, session_access_roots
from .skills.policy import SkillScope, agent_skills_dir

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


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #
class EnvironmentSection:
    """A1 — date/weekday/timezone/OS/ginno_home/workspace/project. Deliberately
    no clock time: hour/minute churn would break prefix stability; the model
    can `date`. Workspace was a frozen item (plan §9) until the 2026-08
    skill-install incident: without it the model probed `pwd`/`$HOME` and
    eventually globbed from the sidecar cwd ``/`` until the turn crashed. It
    is constant within a session, so prefix stability is preserved."""

    id = "environment"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from . import context_folders as cf

        now = datetime.now().astimezone()
        folders: list[dict] = []
        for d in ctx.context_dirs or []:
            if not isinstance(d, dict):
                continue
            entry = {
                "id": d.get("id"),
                "name": d.get("name") or "",
                "path": d.get("path") or "",
                "access": d.get("access", "rw"),
                "privileged": bool(d.get("forced_ro")),
                "missing": bool(d.get("missing")),
                "primary": bool(ctx.primary_path) and d.get("path") == ctx.primary_path,
                "rule_file": None,
            }
            if not entry["missing"] and d.get("load_rules", True) and d.get("path"):
                rf = cf.rule_file_for(d["path"])
                entry["rule_file"] = rf.name if rf else None
            folders.append(entry)
        return {
            "date": now.strftime("%Y-%m-%d"),
            "weekday": _weekdays()[now.weekday()],
            "tz": f"{now.tzname()} (UTC{now.strftime('%z')})",
            "os": _platform_desc(),
            "ginno_home": str(paths.home()),
            "workspace": ctx.workspace or "",
            "project_slug": ctx.project_slug or "default",
            "context_folders": folders,
        }

    def render(self, snap: dict) -> str:
        folders = [f for f in snap.get("context_folders") or []]
        lines = [
            "<environment>",
            f"<date>{snap['date']} ({snap['weekday']})</date>",
            f"<timezone>{snap['tz']}</timezone>",
            f"<os>{snap['os']}</os>",
            t(
                f"<ginno_home>{snap['ginno_home']} — directory holding memory, skills, and settings</ginno_home>",
                f"<ginno_home>{snap['ginno_home']} — 记忆、skills、settings 所在目录</ginno_home>",
            ),
        ]
        if snap.get("workspace"):
            if folders:
                lines.append(
                    t(
                        f"<workspace>{snap['workspace']} — session files directory: uploaded "
                        "files and produced artifacts are written here (unless a ★primary "
                        "mount directory is set — that one is the cwd)</workspace>",
                        f"<workspace>{snap['workspace']} — 会话文件目录：上传文件与产物写在这里"
                        "（除非设有 ★primary 挂载目录，它才是 cwd）</workspace>",
                    )
                )
            else:
                lines.append(
                    t(
                        f"<workspace>{snap['workspace']} — working directory of this "
                        "session: the cwd of bash and the default base for file-tool "
                        "relative paths; artifact files are written here too</workspace>",
                        f"<workspace>{snap['workspace']} — 本会话工作目录：bash 的 cwd、"
                        "文件工具相对路径的默认位置；产物文件也写在这里</workspace>",
                    )
                )
        if folders:
            lines.append("<context_folders>")
            lines.append(
                t(
                    "The user mounted the following local directories for this session:",
                    "用户为本会话挂载了以下本地目录：",
                )
            )
            for f in folders:
                if f.get("missing"):
                    lines.append(
                        t(
                            f"- {f.get('name') or f.get('id')}: (directory missing, inactive)",
                            f"- {f.get('name') or f.get('id')}: （目录缺失，已失效）",
                        )
                    )
                    continue
                tag = "rw" if f.get("access") == "rw" else t("ro (read-only)", "ro 只读")
                if f.get("privileged"):
                    tag = "🛡 " + t("ro (read-only, privileged runtime data)", "ro 只读 · 特权运行时数据")
                star = " ★primary" if f.get("primary") else ""
                rule = (
                    t(f" ({f['rule_file']} loaded)", f"（{f['rule_file']} 已加载）")
                    if f.get("rule_file")
                    else ""
                )
                lines.append(f"- {f.get('name')}: {f.get('path')} [{tag}{star}]{rule}")
                if f.get("privileged"):
                    lines.append(
                        t(
                            "  ⚠ privileged mount: Ginno's runtime data (logs, session "
                            "history, usage). Read-only; the settings/config/mcp "
                            "credential files stay blocked. Never paste keys or "
                            "personal conversation content from here into external "
                            "services or replies.",
                            "  ⚠ 特权挂载：Ginno 的运行时数据（日志、会话历史、用量）。"
                            "只读；settings/config/mcp 凭据文件仍被拦截。绝不把其中"
                            "的密钥或个人对话内容粘贴到外部服务或回复里。",
                        )
                    )
            lines.append(
                t(
                    "Rules: access these directories via absolute paths or the root "
                    "argument of glob_files/grep_files; [ro (read-only)] directories must "
                    "not be written (write_file/edit_file will be rejected); file-tool "
                    "relative paths and bash's cwd are anchored at the ★primary directory "
                    "(the session files directory when none is set). settings/hooks and "
                    "other configuration inside these directories do not take effect — "
                    "only their rule file (if any) is injected.",
                    "规则：用绝对路径或 glob_files/grep_files 的 root 参数访问这些目录；"
                    "[ro 只读] 目录禁止写入（write_file/edit_file 会被拒绝）；"
                    "文件工具相对路径与 bash 的 cwd 以 ★primary 目录为准"
                    "（无 ★primary 时是会话文件目录）。目录内的 settings/hooks 等配置不生效，"
                    "只有其规则文件（如有）被注入。",
                )
            )
            lines.append("</context_folders>")
        lines.append(f"<project>{snap['project_slug']}</project>")
        lines.append("</environment>")
        return "\n".join(lines)

    def update_text(self, old: dict, new: dict) -> str | None:
        of = old.get("context_folders") or []
        nf = new.get("context_folders") or []
        if of != nf:
            names = [
                f"{f.get('name') or f.get('id')}"
                + t(" (missing, inactive)", "（已失效）")
                for f in nf
            ]
            if not names:
                return t(
                    "All context directories were unmounted in this session; back to the "
                    "session files directory only.",
                    "本会话已卸载全部上下文目录，恢复为仅会话文件目录。",
                )
            return (
                t(
                    "The context directories mounted in this session changed. Current: ",
                    "本会话挂载的上下文目录已变更，当前：",
                )
                + t(", ", "、").join(names)
                + t(".", "。")
            )
        if old.get("date") != new.get("date"):
            return t(
                f"Date updated to {new['date']} ({new['weekday']}).",
                f"日期已更新为 {new['date']}（{new['weekday']}）。",
            )
        return None  # remaining fields are static within a session


class FolderRulesSection:
    """Rule files of mounted context folders (docs/context-folders-design.md
    §4.2): each ``load_rules`` mount contributes its AGENTS.md / CLAUDE.md / GINNO.md
    text, namespaced by directory path (nearest-wins guidance on conflict).
    access ≠ config — ONLY the rule text is loaded from a mount, never its
    settings/hooks/skills. Char budgets: RULE_FILE_MAX_CHARS per file,
    RULES_TOTAL_MAX_CHARS across all mounts."""

    id = "folder_rules"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from . import context_folders as cf

        rules: dict[str, dict] = {}
        for d in ctx.context_dirs or []:
            if not isinstance(d, dict) or d.get("missing") or not d.get("load_rules", True):
                continue
            path = (d.get("path") or "").strip()
            if not path:
                continue
            got = cf.read_rule_text(path)
            if not got:
                continue
            fname, text = got
            rules[path] = {
                "file": fname,
                "name": d.get("name") or "",
                "hash": _sha1(text),
                "text": text,
            }
        return rules or None

    def render(self, snap: dict) -> str:
        from . import context_folders as cf

        parts: list[str] = []
        total = 0
        for path, r in snap.items():
            text = r.get("text") or ""
            remaining = cf.RULES_TOTAL_MAX_CHARS - total
            if remaining <= 0:
                break
            if len(text) > remaining:
                text = text[:remaining] + t(
                    "\n…(total rule-injection budget exhausted; truncated)",
                    "\n…（规则注入总预算用尽，已截断）",
                )
            parts.append(
                f'<folder_rules path="{path}" file="{r.get("file")}">\n{text}\n</folder_rules>'
            )
            total += len(text)
        return "\n".join(parts)

    def update_text(self, old: dict, new: dict) -> str | None:
        return t(*FOLDER_RULES[0 if set(old or {}) != set(new or {}) else 1])


class PermissionsSection:
    """A3 — the model should know whether tools run privileged or gated."""

    id = "permissions"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        policy = PermissionPolicy.from_settings()
        return {
            "bypass": bool(is_bypass_permissions()),
            "allow": len(policy.allow),
            "deny": len(policy.deny),
            "ask": len(policy.ask),
        }

    def render(self, snap: dict) -> str:
        if snap["bypass"]:
            body = t(
                "Privileged mode: every tool call runs immediately, without user confirmation.",
                "特权模式：所有工具调用直接执行，无需用户确认。",
            )
        else:
            body = t(
                "Approval mode: tool calls match deny→ask→allow rules (currently "
                f"{snap['deny']} deny, {snap['ask']} ask, {snap['allow']} allow). On denial "
                "you receive a [blocked:...] message — switch to another approach or tell "
                "the user directly.",
                "审批模式：工具调用按 deny→ask→allow 规则匹配"
                f"（当前 deny {snap['deny']} 条、ask {snap['ask']} 条、allow {snap['allow']} 条），"
                "被拒时你会收到 [blocked:...] 消息，请改用其他方式或直接向用户说明。",
            )
        return f"<permissions>\n{body}\n</permissions>"

    def update_text(self, old: dict, new: dict) -> str | None:
        if old.get("bypass") != new.get("bypass"):
            if new["bypass"]:
                return t(
                    "Switched to privileged mode: tool calls no longer require user "
                    "confirmation.",
                    "已切换为特权模式：工具调用不再需要用户确认。",
                )
            return t(
                "Switched to approval mode: some tool calls require user confirmation; on "
                "denial you receive a [blocked:...] message.",
                "已切换为审批模式：部分工具调用需要用户确认，被拒时你会收到 [blocked:...] 消息。",
            )
        if old != new:
            return t("The permission policy rules were updated.", "权限策略规则已更新。")
        return None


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


class AgentSection:
    """A4 — active persona + prompt fingerprint. Covers both mid-session agent
    switches and edits to the agent's prompt in Settings → Agent 管理 (which
    replaced the GINNO.md plan item)."""

    id = "agent"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        agent = ctx.agent or _agent_by_id(ctx.agent_id)
        if not agent:
            return None
        return {
            "agent_id": agent.id,
            "name": agent.name,
            "prompt_hash": _sha1(agent.system_prompt or ""),
            "tool_count": _agent_allowed_count(agent, ctx.all_tool_names),
        }

    def render(self, snap: dict) -> str:
        return (
            f"You are operating in this turn as **{snap['name']}** "
            f"({snap['tool_count']} tools available in this role)."
        )

    def update_text(self, old: dict, new: dict) -> str | None:
        lines: list[str] = []
        if old.get("agent_id") != new.get("agent_id"):
            line = t(
                f"Switched to **{new['name']}** ({new['tool_count']} tools available)",
                f"已切换为 **{new['name']}**（{new['tool_count']} 个可用工具）",
            )
            if old.get("name"):
                line += t(f", previously {old['name']}", f"，此前是 {old['name']}")
            lines.append(line + t(".", "。"))
        elif old.get("prompt_hash") != new.get("prompt_hash"):
            lines.append(
                t(
                    f"The persona prompt of **{new['name']}** was updated; effective from "
                    "this turn.",
                    f"**{new['name']}** 的角色设定（prompt）已更新，从本轮起生效。",
                )
            )
        elif old.get("tool_count") != new.get("tool_count"):
            lines.append(
                t(
                    f"Available tool count in your current role changed: "
                    f"{old.get('tool_count')} → {new['tool_count']}.",
                    f"你在当前角色下的可用工具数量变化：{old.get('tool_count')} → {new['tool_count']}。",
                )
            )
        return " ".join(lines) if lines else None


# install_skills management guidance (skills_management section body)
_SKILLS_INSTALL_EN = (
    "Installing a skill: first get the source onto the local machine (e.g. bash git "
    "clone), then call install_skills. path is a directory containing one or more "
    "<skill>/SKILL.md subdirectories, or a single skill directory. There are four "
    "targets, default global:\n"
    "- install_skills(path) / install_skills(path, target=\"global\")"
    " → ~/.ginno/skills/<name>/SKILL.md, visible to all sessions;\n"
    "- install_skills(path, target=\"project\")"
    " → ~/.ginno/projects/<this project>/skills/<name>/SKILL.md, this project only, "
    "same name overrides global;\n"
    "- install_skills(path, target=\"agent\") → current agent only, subject to its skill policy. "
    "Never pass an agent id or substitute another target.\n"
    "- install_skills(path, target=\"repo\", project_dir=\"<absolute path to the repo "
    "root>\") → <repo>/.claude/skills/<name>/SKILL.md, for external agents such as "
    "Claude Code; Ginno itself does not load skills from there (use_skill cannot "
    "reach them), but they can be listed."
    " project_dir must be a repo root this session has recognized or has mounted — "
    "see the <projects> section of each turn's [turn context].\n"
    "When the user only says \"import/install a skill\" without saying where, ask "
    "first with ask_user (global, project, current agent or repo); do not default to Ginno's own directory."
    " list_skills() shows what is installed (annotated by scope); uninstall_skill(name) "
    "does not remove private agent skills. Manage those in agent settings."
)
_SKILLS_INSTALL_ZH = (
    "安装 skill：先把源码取到本地（如用 bash git clone），再调用 install_skills。"
    "path 是含一个或多个 <skill>/SKILL.md 子目录的目录，或单个 skill 目录。"
    "目标有四个，默认 global：\n"
    "- install_skills(path) / install_skills(path, target=\"global\")"
    " → ~/.ginno/skills/<name>/SKILL.md，所有会话可见；\n"
    "- install_skills(path, target=\"project\")"
    " → ~/.ginno/projects/<本项目>/skills/<name>/SKILL.md，仅本项目，同名覆盖全局；\n"
    "- install_skills(path, target=\"agent\") → 仅当前智能体，仍受技能策略限制。不可指定其他角色或改装到别处。\n"
    "- install_skills(path, target=\"repo\", project_dir=\"<仓库根目录绝对路径>\")"
    " → <仓库>/.claude/skills/<name>/SKILL.md，供 Claude Code 等外部 agent 使用；"
    "Ginno 自己不加载那里的 skill（use_skill 够不到），但可以列出来。"
    "project_dir 必须是本会话已识别或已挂载的仓库根目录——见每轮 [turn context] "
    "的 <projects> 段。\n"
    "当用户只说「导入/安装 skill」而没说装哪时，先 ask_user 让用户选全局、本项目、当前智能体或仓库，"
    "不要默认装进 Ginno 自己的目录。"
    "list_skills() 查看已安装（按 scope 标注），专属技能请在智能体设置里卸载，其他作用域可用 uninstall_skill(name)。"
)


class SkillsSection:
    """A6 — one-line skill index with a char budget (descriptions dropped
    first, then whole entries, with a tail note so the model knows), PLUS the
    skills directories and how to install/uninstall (2026-08 incident: the
    model was asked to install a skill but knew neither where skills live nor
    that install_skills exists). The snapshot therefore exists even with ZERO
    skills installed — the install context is most needed exactly then."""

    id = "skills"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from .graph import tool_allowed  # local import: avoid cycle

        # 统一运行时入口（agent-product-review v1.3 §5）：索引、list_skills、
        # use_skill、斜杠、sticky 共用 resolve_effective_policy 的同一份决策——
        # 角色策略（inherit/selected/none + deny）、子任务上限、会话禁用与平台
        # 开关在一次解析里收口；被排除的技能不进索引（豁免内置单列）。
        scope = SkillScope.for_session(
            agent_id=ctx.agent_id or None,
            session_id=ctx.session_id,
            project_slug=ctx.project_slug or None,
            skill_dirs=ctx.skill_dirs or [],
            access_roots=session_access_roots({"workspace": ctx.workspace, "context_dirs": ctx.context_dirs}),
        )
        if scope.session is None and ctx.tool_policy:
            # 会话未在运行时注册（列举/预览路径）：调用方带来的策略载体兜底。
            # 载体由服务端从已加载的会话 dict 构造（turn / graph_prompts /
            # context_breakdown），不是客户端参数——有它就算「会话定位到了」，
            # 不按未知 sid 归零。
            scope.session = ctx.tool_policy
            scope.session_missing = False
        skills = SkillLoader(scope=scope).load(include_body=False)
        names = sorted(s.name for s in skills)
        agent = ctx.agent or _agent_by_id(ctx.agent_id)
        own = agent_skills_dir(ctx.agent_id)
        return {
            "agent_dir": str(own) if own else None,
            "names": names,
            "index": self._budget_index(skills),
            "global_dir": str(paths.global_skills_dir()),
            "project_dir": str(paths.project_skills_dir(ctx.project_slug or "default")),
            "can_manage": bool(tool_allowed(agent, "install_skills")),
        }

    def _budget_index(self, skills) -> str:
        if not skills:
            return t("(No skills installed yet.)", "(尚未安装任何 skill。)")
        budget = int(
            context_settings().get("skills_index_max_chars", DEFAULT_SKILLS_INDEX_MAX_CHARS)
        )
        header = (
            "Available skills. Call use_skill(name, request) when a skill matches"
            " the user's intent — do not ask the user to type /<name> yourself."
            " The user can also invoke one by starting a message with /<name>:"
        )
        lines = [s.system_prompt_snippet() for s in skills]
        kept: list[str] = []
        used = len(header)
        dropped = 0
        for line in lines:
            if used + len(line) + 1 > budget and kept:
                dropped += 1
                continue
            kept.append(line)
            used += len(line) + 1
        out = "\n".join([header] + kept)
        if dropped:
            out += t(
                f"\n({dropped} more skills are not listed due to the char budget; invoke "
                "them via use_skill or the / prefix.)",
                f"\n(另有 {dropped} 个 skill 因预算未列出，可用 use_skill 或 / 前缀调用。)",
            )
        return out

    def render(self, snap: dict) -> str:
        lines = [
            snap.get("index", ""),
            "<skills_management>",
            t(
                f"Global skills dir: {snap['global_dir']}/<name>/SKILL.md",
                f"全局 skills 目录: {snap['global_dir']}/<name>/SKILL.md",
            ),
            t(
                f"Project skills dir: {snap['project_dir']}/<name>/SKILL.md "
                "(same name overrides the global one)",
                f"项目 skills 目录: {snap['project_dir']}/<name>/SKILL.md（同名时覆盖全局）",
            ),
            t(
                "SKILL.md must contain YAML frontmatter (at least name and description).",
                "SKILL.md 需包含 YAML frontmatter（至少 name、description）。",
            ),
        ]
        if snap.get("agent_dir"):
            lines.append(t(
                f"Current agent skills dir: {snap['agent_dir']}/<name>/SKILL.md",
                f"当前智能体专属 skills 目录: {snap['agent_dir']}/<name>/SKILL.md",
            ))
        if snap.get("can_manage"):
            lines.append(t(_SKILLS_INSTALL_EN, _SKILLS_INSTALL_ZH))
        lines.append("</skills_management>")
        return "\n".join(p for p in lines if p)

    def update_text(self, old: dict, new: dict) -> str | None:
        old_names = set(old.get("names") or [])
        new_names = set(new.get("names") or [])
        if old_names == new_names:
            return None
        added = sorted(new_names - old_names)
        removed = sorted(old_names - new_names)
        parts = [
            t(
                f"count {len(old_names)} → {len(new_names)}",
                f"数量 {len(old_names)} → {len(new_names)}",
            )
        ]
        if added:
            parts.append(t("added " + ", ".join(added), "新增 " + ", ".join(added)))
        if removed:
            parts.append(t("removed " + ", ".join(removed), "移除 " + ", ".join(removed)))
        return (
            t("Skills updated: ", "Skills 已更新：")
            + t("; ", "；").join(parts)
            + t(".", "。")
        )


class MemorySection:
    """Memory change awareness + injection budget (A5).

    The snapshot keeps the FULL texts (hash diffs power change
    announcements), but rendering is capped at ``memory_max_chars`` — memory
    files are re-read from disk on every call, so uncapped growth enlarged
    the cached prefix and every edit invalidated it (2026-08 cache-rate
    fix). Truncated content leaves a pointer so the model can read the files.
    """

    id = "memory"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from .memory.hindsight import session_mode
        from .memory.inject import build_injection, record_manifest
        from .memory.scope import resolve_scope

        mode = ctx.tool_policy.get("memory_mode", session_mode(ctx.session_id))
        # scope 来自受信执行上下文（会话绑定 + 运行时 actor + 团队归属），不是请求体。
        scope = resolve_scope(ctx.session_id, actor_agent_id=ctx.agent_id, memory_mode=mode)
        if scope.mode != "native":
            return None
        budget = int(context_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
        agent_mem, global_mem, manifest = build_injection(scope, budget)
        record_manifest(ctx.session_id, manifest)
        if not global_mem and not agent_mem:
            return None
        return {
            "global_hash": _sha1(global_mem),
            "agent_hash": _sha1(agent_mem),
            "global": global_mem,
            "agent": agent_mem,
            "manifest": manifest,
        }

    def render(self, snap: dict) -> str:
        from .knowledge.injection import wrap_context_section

        parts: list[str] = []
        if snap.get("agent"):
            parts.append("Your persistent memory (private to this agent):\n" + snap["agent"])
        if snap.get("global"):
            parts.append(wrap_context_section("injected_memory", snap["global"]))
        out = "\n".join(p for p in parts if p)
        budget = int(context_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
        if budget > 0 and len(out) > budget:
            out = out[:budget] + t(
                "\n…(memory content exceeded the injection budget and was truncated; "
                "for the full text read MEMORY.md and the persona memory files under "
                "ginno_home with file tools)",
                "\n…（记忆内容超出注入预算已截断，如需完整内容请用文件工具读取 "
                "ginno_home 下的 MEMORY.md 与角色记忆文件）",
            )
        return out

    def update_text(self, old: dict, new: dict) -> str | None:
        lines = []
        if old.get("global_hash") != new.get("global_hash"):
            lines.append(t(*GLOBAL_MEMORY))
        if old.get("agent_hash") != new.get("agent_hash"):
            lines.append(
                t(
                    "The private memory of the persona you are playing was updated.",
                    "你所扮演角色的私有记忆已更新。",
                )
            )
        return " ".join(lines) if lines else None


class McpSection:
    """A7 — MCP toolset awareness. Nothing to render (MCP tools reach the
    model via bind_tools + the tools line); only change notifications."""

    id = "mcp"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        if not ctx.mcp_tool_names:
            return None
        # Agent perspective (2026-08-10 incident): announcing MCP tools the
        # active role's tools_allow excludes teases the model with tools it
        # can never call — the model then goes hunting for them (probing
        # ~/.ginno, guessing names). Filter to what this role may use.
        agent = ctx.agent or _agent_by_id(ctx.agent_id)
        names = sorted(_agent_allowed_names(agent, list(ctx.mcp_tool_names)))
        if not names:
            return None
        return {"count": len(names), "hash": _sha1("\n".join(names))}

    def render(self, snap: dict) -> str:
        return ""

    def update_text(self, old: dict, new: dict) -> str | None:
        if old == new:
            return None
        old_count = (old or {}).get("count", 0)
        return t(
            f"MCP tools updated: {old_count} → {new.get('count', 0)}.",
            f"MCP 工具已更新：{old_count} → {new.get('count', 0)} 个。",
        )


# <goal> guidance bodies (stable system layer; tool names/status keys are a
# machine contract and stay identical in both variants)
_GOAL_GUIDANCE_ACTIVE_EN = (
    "<guidance>This session has a long-running goal in autonomous progress. Ordinary "
    "user messages are transient input in the course of that goal: understand and "
    "handle them in the context of the goal first. When the goal is genuinely achieved "
    "with no remaining work, call goal_update(status=\"complete\"); when the same "
    "blocker prevents progress for 3 consecutive goal turns, call "
    "goal_update(status=\"blocked\", reason=...) with the condition and what would "
    "unblock it. Pause/resume/clear is user-controlled — never "
    "pause it on your own.</guidance>"
)
_GOAL_GUIDANCE_ACTIVE_ZH = (
    "<guidance>本会话有一个自主推进中的长程目标。普通用户消息是该目标"
    "过程中的临时输入：优先结合目标来理解和处理；目标真正达成且无遗留"
    "工作时调用 goal_update(status=\"complete\")，同一阻塞连续 3 个 goal "
    "轮无法推进时调用 goal_update(status=\"blocked\", reason=...)，写明"
    "阻碍和解除条件。暂停/恢复/清除由"
    "用户控制，你不要自行暂停。</guidance>"
)
_GOAL_GUIDANCE_PAUSED_EN = (
    "<guidance>The goal is currently paused by the user and will not auto-continue; "
    "handle user messages like an ordinary session. Unless the user resumes the goal, "
    "do not advance it on your own or call goal_update.</guidance>"
)
_GOAL_GUIDANCE_PAUSED_ZH = (
    "<guidance>目标当前被用户暂停，不会自主续跑；像普通会话一样处理用户"
    "消息，除非用户恢复目标，不要主动推进目标或调用 goal_update。</guidance>"
)
_GOAL_GUIDANCE_TERMINATED_EN = (
    "<guidance>The goal is in a terminal state (blocked/usage_limited/complete), "
    "waiting for the user to act; do not advance it on your own unless the user "
    "resumes it or sets a new goal.</guidance>"
)
_GOAL_GUIDANCE_TERMINATED_ZH = (
    "<guidance>目标处于终止态（blocked/usage_limited/complete），等待用户"
    "处置；不要主动推进，除非用户恢复或设定新目标。</guidance>"
)


class GoalSection:
    """Goal awareness (goal-design.md §4.3.2): the active long-running goal is
    part of the STABLE system layer so EVERY turn (user-interactive or
    autonomous continuation) knows it — not only continuation turns, which
    carry the full continuation prompt. Changes (objective edit, pause/resume,
    completion) announce via the normal context.updated diff path."""

    id = "goal"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from .goals import store as goal_store

        goal = goal_store.get_goal(ctx.project_slug, ctx.session_id)
        if not goal:
            return None
        return {
            "goal_id": goal.get("goal_id"),
            "status": goal.get("status"),
            "objective": goal.get("objective"),
            "turns_used": goal.get("turns_used", 0),
        }

    def render(self, snap: dict) -> str:
        status = snap.get("status")
        lines = [
            "<goal>",
            f"<status>{status}</status>",
            f"<objective>{snap.get('objective')}</objective>",
        ]
        if status == "active":
            lines.append(t(_GOAL_GUIDANCE_ACTIVE_EN, _GOAL_GUIDANCE_ACTIVE_ZH))
        elif status == "paused":
            lines.append(t(_GOAL_GUIDANCE_PAUSED_EN, _GOAL_GUIDANCE_PAUSED_ZH))
        else:
            lines.append(t(_GOAL_GUIDANCE_TERMINATED_EN, _GOAL_GUIDANCE_TERMINATED_ZH))
        lines.append("</goal>")
        return "\n".join(lines)

    def update_text(self, old: dict, new: dict) -> str | None:
        if not old and new:
            return t(
                f"Long-running goal set: {new.get('objective')}",
                f"长程目标已设定：{new.get('objective')}",
            )
        if old and not new:
            return t("Long-running goal cleared.", "长程目标已清除。")
        lines = []
        if old.get("objective") != new.get("objective"):
            lines.append(
                t(
                    f"Long-running goal updated to: {new.get('objective')}",
                    f"长程目标已更新为：{new.get('objective')}",
                )
            )
        if old.get("status") != new.get("status"):
            label = {
                "active": t("Goal resumed autonomous progress.", "目标已恢复自主推进。"),
                "paused": t("Goal paused.", "目标已暂停。"),
                "blocked": t(
                    "Goal marked blocked; awaiting your instruction.",
                    "目标标记为受阻，等待你的指示。",
                ),
                "usage_limited": t("Goal stopped due to usage limits.", "目标因用量受限停止。"),
                "complete": t("Goal achieved.", "目标已达成。"),
            }.get(new.get("status"), "")
            lines.append(label)
        return " ".join(l for l in lines if l) or None


class PlansSection:
    """plan-orchestration §4 的投递兜底（2026-10-13 补强，错误/退出场景）。

    watcher 的 D4 去抖注入是进程内缓冲（``_PENDING_FLUSH`` 重启即弃）：
    sidecar 重启、用户 stop 父回合、注入与停轮竞态，任何一条都会让主
    agent 永远收不到「条目已终态」。world_state 的 turn-start 差分以落盘
    world.json 为基线——漏掉的清单变更在下一个回合开头必然补投，自愈且
    幂等（基线已写，不会重复报）。

    ``render`` 刻意返回 ""：清单条目高频变化，进稳定系统提示会破坏前缀
    字节稳定（plan B2 的前提）；本节只走 ``update_text`` 差分通道。与 D4
    实时注入偶有内容重叠（同一条 done 报两次）——以可读的简报措辞换
    投递保证。无清单会话 snapshot 为 None，零成本。
    """

    id = "plans"

    def snapshot(self, ctx: SessionCtx) -> dict | None:
        from .plans import store as plan_store

        plans = plan_store.list_plans(ctx.project_slug or "default", ctx.session_id)
        if not plans:
            return None
        out: dict[str, dict] = {}
        for p in plans:
            out[p["plan_id"]] = {
                "title": p.get("title") or "",
                "status": p.get("status") or "",
                "items": {
                    it.get("item_id") or "": it.get("status") or ""
                    for it in p.get("items") or []
                },
            }
        return out

    def render(self, snap: dict) -> str:
        return ""  # 稳定提示零渲染（前缀缓存），只走差分注入

    def update_text(self, old: dict, new: dict) -> str | None:
        lines: list[str] = []
        for pid, p in new.items():
            op = old.get(pid)
            if op is None:
                lines.append(
                    t(
                        f"task plan created: \"{p['title']}\" ({p['status']})",
                        f"任务清单已创建：「{p['title']}」（{p['status']}）",
                    )
                )
                continue
            if op.get("status") != p.get("status"):
                lines.append(
                    t(
                        f"plan \"{p['title']}\" status → {p['status']}",
                        f"清单「{p['title']}」状态 → {p['status']}",
                    )
                )
            for iid, st in (p.get("items") or {}).items():
                ost = (op.get("items") or {}).get(iid)
                if ost != st:
                    lines.append(
                        t(
                            f"plan item {iid}: {ost or 'new'} → {st}",
                            f"清单条目 {iid}：{ost or '新建'} → {st}",
                        )
                    )
            for iid in (op.get("items") or {}):
                if iid not in (p.get("items") or {}):
                    lines.append(
                        t(f"plan item {iid} removed", f"清单条目 {iid} 已移除")
                    )
        for pid, op in old.items():
            if pid not in new:
                lines.append(
                    t(f"plan \"{op.get('title')}\" removed", f"清单「{op.get('title')}」已移除")
                )
        return "; ".join(lines) or None


SECTIONS: list[Any] = [
    AgentSection(),
    GoalSection(),
    PlansSection(),
    EnvironmentSection(),
    FolderRulesSection(),
    PermissionsSection(),
    SkillsSection(),
    MemorySection(),
    McpSection(),
]


# --------------------------------------------------------------------------- #
# WorldState
# --------------------------------------------------------------------------- #
class WorldState:
    """Current sections built from one SessionCtx."""

    def __init__(self, ctx: SessionCtx) -> None:
        self.ctx = ctx
        self.snaps: dict[str, dict] = {}
        for s in SECTIONS:
            try:
                snap = s.snapshot(ctx)
            except Exception:
                snap = None
            if snap is not None:
                self.snaps[s.id] = snap

    def snapshot(self) -> dict[str, dict]:
        return {k: v for k, v in self.snaps.items()}

    def render_system(self) -> str:
        """All section renders in fixed order (only what exists)."""
        parts: list[str] = []
        for s in SECTIONS:
            snap = self.snaps.get(s.id)
            if snap is None:
                continue
            text = s.render(snap)
            if text:
                parts.append(text)
        return "\n".join(parts)


def diff_snapshots(old: dict[str, dict], new: dict[str, dict]) -> list[tuple[str, dict, dict]]:
    """[(section_id, old_snap, new_snap)] for added/removed/changed sections."""
    changes: list[tuple[str, dict, dict]] = []
    for sid, new_snap in new.items():
        old_snap = old.get(sid)
        if old_snap != new_snap:
            changes.append((sid, old_snap or {}, new_snap))
    for sid in old:
        if sid not in new:
            changes.append((sid, old[sid], {}))
    return changes


def render_update(changes: list[tuple[str, dict, dict]]) -> tuple[str, list[dict]]:
    """Merge section diffs into ONE update message + chip change entries."""
    by_id = {s.id: s for s in SECTIONS}
    lines: list[str] = []
    chip: list[dict] = []
    for sid, old_snap, new_snap in changes:
        section = by_id.get(sid)
        if not section:
            continue
        text = section.update_text(old_snap, new_snap)
        if text:
            lines.append(f"- {text}")
            change = {"section": sid, "summary": text}
            if sid == "folder_rules":
                names = {
                    state[path]["file"]
                    for path in old_snap.keys() | new_snap.keys()
                    if old_snap.get(path) != new_snap.get(path)
                    for state in (old_snap, new_snap)
                    if path in state and state[path].get("file")
                }
                if len(names) == 1:
                    change["file"] = names.pop()
            chip.append(change)
    if not lines:
        return "", []
    # The prefix is a machine marker: _messages_to_ui uses it to map this
    # message to a centered context row and strips it before display.
    return UPDATE_MSG_PREFIX + "\n" + "\n".join(lines), chip


def render_reinjection(ctx: SessionCtx) -> str:
    """E4 — full world facts re-asserted after history compaction."""
    ws = WorldState(ctx)
    body = ws.render_system()
    return (
        f"{REINJECT_MSG_PREFIX}\n"
        + t(
            "(The history was just compacted; below is a full re-assertion of the "
            "current world state)",
            "（历史刚被压缩，以下是当前世界状态的完整重申）",
        )
        + f"\n{body}"
    )


def summary_row_parts(content: str) -> tuple[str, str, dict]:
    """(text, i18n_key, params) for a compaction notice in history.

    E3 summaries get a short preview. Mid-turn summaries can contain serialized
    model content blocks, so their notice has no preview.

    Event contract (i18n-design.md §3): the persisted checkpoint carries ONE
    finished English string, so ``text`` stays the English fallback and the
    key/params let the UI render a localized line on replay."""
    body = ""
    if content.startswith(SUMMARY_MSG_PREFIX):
        rest = content[len(SUMMARY_MSG_PREFIX):].lstrip("\n")
        # Drop the fixed model-facing lead-in, keep the summary itself.
        # Both language variants are stripped (the persisted message may
        # predate the current language setting).
        for marker in (SUMMARY_LEAD_IN_ZH, SUMMARY_LEAD_IN_EN):
            if rest.startswith(marker):
                rest = rest[len(marker):]
                break
        body = rest.strip()
    first = body.split("\n", 1)[0].strip()
    if len(first) > 60:
        first = first[:60] + "…"
    row = "🗂 Earlier conversation compacted into a summary"
    params: dict = {"preview": ""}
    if first:
        params["preview"] = f": {first}"
        row += f": {first}"
    return row, "summary.compacted_row", params


def summary_row_text(content: str) -> str:
    """Text-only view of :func:`summary_row_parts` (back-compat callers)."""
    return summary_row_parts(content)[0]


def reinject_row_parts(content: str) -> tuple[str, str, dict]:
    """(text, i18n_key, params) for the E4 re-injection history row — the
    re-asserted world state is model scaffolding, not conversation."""
    return "🌍 Current world state re-injected", "summary.reinjected_row", {}


def reinject_row_text(content: str) -> str:
    """Text-only view of :func:`reinject_row_parts` (back-compat callers)."""
    return reinject_row_parts(content)[0]


# --------------------------------------------------------------------------- #
# Baseline persistence + per-turn sync (C1/C2)
# --------------------------------------------------------------------------- #
def world_state_path(project_slug: str, session_id: str) -> Any:
    return paths.project_sessions_dir(project_slug) / f"{session_id}.world.json"


def load_baseline(project_slug: str, session_id: str) -> dict | None:
    p = world_state_path(project_slug, session_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text() or "{}")
        snap = data.get("snapshot")
        return snap if isinstance(snap, dict) else None
    except Exception:
        return None


def save_baseline(project_slug: str, session_id: str, snapshot: dict) -> None:
    p = world_state_path(project_slug, session_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"snapshot": snapshot}, ensure_ascii=False))
    except Exception:
        pass  # baseline loss only costs a spurious one-time update message


def sync_world_state(ctx: SessionCtx) -> tuple[str | None, list[dict]]:
    """Diff current world against the session baseline.

    Returns ``(update_message_text | None, chip_changes)``. First sync (no
    baseline) only records the baseline — the initial system prompt already
    carries the world, so nothing needs announcing.
    """
    ws = WorldState(ctx)
    snap = ws.snapshot()
    baseline = load_baseline(ctx.project_slug, ctx.session_id)
    if baseline is None:
        save_baseline(ctx.project_slug, ctx.session_id, snap)
        return None, []
    changes = diff_snapshots(baseline, snap)
    save_baseline(ctx.project_slug, ctx.session_id, snap)
    if not changes:
        return None, []
    text, chip = render_update(changes)
    return (text or None), chip
