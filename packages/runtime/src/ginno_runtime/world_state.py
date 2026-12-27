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

from typing import Any

from ginno_runtime import jsonx as json

from . import paths
from .lang import t

# --------------------------------------------------------------------------- #
# 拆出的子模块（re-export：本模块对外符号面保持不变）
# --------------------------------------------------------------------------- #
from .world_state_core import (  # noqa: F401 — re-export
    ALL_CONTEXT_PREFIXES,
    GOAL_CONTEXT_PREFIX,
    DEFAULT_ASK_MAX_PER_TURN,
    DEFAULT_MEMORY_MAX_CHARS,
    DEFAULT_SKILLS_INDEX_MAX_CHARS,
    MID_COMPACT_PREFIX,
    REINJECT_MSG_PREFIX,
    SUMMARY_LEAD_IN_EN,
    SUMMARY_LEAD_IN_ZH,
    SUMMARY_MSG_PREFIX,
    TURN_CONTEXT_PREFIX,
    UPDATE_MSG_PREFIX,
    WEEKDAYS_CN,
    WEEKDAYS_EN,
    SessionCtx,
    _CONTEXT_DEFAULTS,
    _browser_tools_enabled,
    _platform_desc,
    _sha1,
    _weekdays,
    a2a_enabled,
    context_settings,
    external_agents_enabled,
    log_retention_days,
    plan_confirm_agent_plans,
    plan_resume_on_restart,
    summary_lead_in,
    workflow_parallel_enabled,
    workflow_result_cache_enabled,
)
from .world_state_core import _OS_DESC  # noqa: F401 — re-export
from .world_state_core import (  # noqa: F401 — re-export
    _agent_allowed_count,
    _agent_allowed_names,
    _agent_by_id,
)
from .world_state_memory_sections import (  # noqa: F401 — re-export
    GoalSection,
    McpSection,
    MemorySection,
    PlansSection,
    _GOAL_GUIDANCE_ACTIVE_EN,
    _GOAL_GUIDANCE_ACTIVE_ZH,
    _GOAL_GUIDANCE_PAUSED_EN,
    _GOAL_GUIDANCE_PAUSED_ZH,
    _GOAL_GUIDANCE_TERMINATED_EN,
    _GOAL_GUIDANCE_TERMINATED_ZH,
)
from .world_state_sections import (  # noqa: F401 — re-export
    _SKILLS_INSTALL_EN,
    _SKILLS_INSTALL_ZH,
    AgentSection,
    EnvironmentSection,
    FolderRulesSection,
    PermissionsSection,
    SkillsSection,
)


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
