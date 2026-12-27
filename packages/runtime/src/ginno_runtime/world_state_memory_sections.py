"""WorldState sections（二）：memory / mcp / goal / plans。

从 world_state.py 拆出（纯搬移）：world_state 继续 re-export 全部符号，
外部调用方零改动。
"""

from __future__ import annotations

from .context_activity import GLOBAL_MEMORY
from .lang import t
from .world_state_core import (
    DEFAULT_MEMORY_MAX_CHARS,
    SessionCtx,
    _agent_allowed_names,
    _agent_by_id,
    _sha1,
)


def _ctx_settings() -> dict:
    """context 设置（经 world_state 命名空间解析）。

    settings 访问器定义在 world_state_core，但既有调用方/测试 patch 的是
    ``world_state.context_settings``——这里延迟按模块属性取值，保持原语义。
    """
    from . import world_state

    return world_state.context_settings()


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
        budget = int(_ctx_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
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
        budget = int(_ctx_settings().get("memory_max_chars", DEFAULT_MEMORY_MAX_CHARS))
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
