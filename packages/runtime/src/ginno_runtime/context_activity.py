"""Bounded, session-scoped UI records for background context changes."""

import hashlib
import logging
import re
import time
from pathlib import Path
from threading import Lock

from langchain_core.messages import HumanMessage

from . import jsonx, paths
from .atomic_json import write_json

LIMIT = 50
WORLD_ACTIVITY_TURN = "ginno_context_activity_turn_id"
GLOBAL_MEMORY = (
    "Global long-term memory (MEMORY.md) was updated.",
    "全局长期记忆（MEMORY.md）已更新。",
)
FOLDER_RULES = (
    ("The set of rule files (AGENTS.md/CLAUDE.md/GINNO.md) injected from mounted directories changed.",
     "挂载目录的规则文件（AGENTS.md/CLAUDE.md/GINNO.md）注入集合已变化。"),
    ("The content of the rule files (AGENTS.md/CLAUDE.md/GINNO.md) injected from mounted directories was updated.",
     "挂载目录的规则文件（AGENTS.md/CLAUDE.md/GINNO.md）内容已更新。"),
)
_MARKERS = {
    **{summary: "folder_rules" for pair in FOLDER_RULES for summary in pair},
    **dict.fromkeys(GLOBAL_MEMORY, "memory"),
}
_TOOL_UPDATES = {
    "Available tool count in your current role changed: ": ("role_tools", "."),
    "你在当前角色下的可用工具数量变化：": ("role_tools", "。"),
    "MCP tools updated: ": ("mcp_tools", "."),
    "MCP 工具已更新：": ("mcp_tools", " 个。"),
}
_TOOL_COUNTS = re.compile(r"([0-9]{1,12}|None) → ([0-9]{1,12})")
# Older builds sometimes stored this scaffolding without the machine prefix.
LEGACY_WS_UPDATE_MARKERS = (
    *(f"- {prefix.rstrip('：: ')}" for prefix in _TOOL_UPDATES),
    "- Skills 已更新", "Skills 已更新", "- Skills updated: ",
)
_lock = Lock()
_log = logging.getLogger(__name__)


def _tool_update(text: str) -> dict | None:
    for prefix, (kind, suffix) in _TOOL_UPDATES.items():
        if text.startswith(prefix) and text.endswith(suffix):
            if counts := _TOOL_COUNTS.fullmatch(text[len(prefix):-len(suffix)]):
                previous, current = counts.groups()
                return {"kind": kind, "previous_count": None if previous == "None" else int(previous),
                        "count": int(current)}
    return None


def partition_update(body: str, *, keep_tool_changes: bool = False) -> tuple[str, list[dict]]:
    """Extract generated activity. Keep tool deltas when preparing model input."""
    kept = []
    entries = {}
    for line in body.splitlines():
        bullet = "- " if line.startswith("- ") else ""
        text = line.removeprefix(bullet)
        marker = next((m for m in _MARKERS if text == m or text.startswith(m + " ")), None)
        if marker:
            kind = _MARKERS[marker]
            entries.setdefault(kind, {"kind": kind})
            if remainder := text[len(marker):].lstrip():
                kept.append(bullet + remainder)
        elif not keep_tool_changes and (entry := _tool_update(text)):
            entries.setdefault(entry["kind"], entry)
        else:
            kept.append(line)
    return "\n".join(kept).strip(), list(entries.values())


def _file(project_slug: str, session_id: str) -> Path:
    return paths.project_sessions_dir(project_slug) / "_context_activity" / f"{session_id}.json"


def _read(file: Path) -> list[dict]:
    try:
        rows = jsonx.loads(file.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            return []
        return [
            row for row in rows[-LIMIT:]
            if isinstance(row, dict) and isinstance(row.get("id"), str)
            and row.get("kind") in ("tool_cleanup", "folder_rules", "memory", "compaction", "role_tools", "mcp_tools", "tool_disclosure", "compaction_paused", "cleared")
        ]
    except (OSError, ValueError):
        return []


def record(project_slug: str, session_id: str, entries: list[dict]) -> list[dict]:
    """Stamp and persist before sending live frames so reload and live share IDs."""
    if not entries:
        return []
    file = _file(project_slug, session_id)
    at = time.time()
    with _lock:
        rows = _read(file)
        by_id = {r["id"]: r for r in rows}
        stamped = [by_id.get(r["id"], {**r, "at": at}) for r in entries]
        try:
            updated = {**by_id, **{r["id"]: r for r in stamped}}
            if len(updated) != len(by_id):
                file.parent.mkdir(parents=True, exist_ok=True)
                write_json(file, list(updated.values())[-LIMIT:])
        except OSError:
            _log.warning("context_activity_write_failed session=%s", session_id, exc_info=True)
    return stamped


def clear(project_slug: str, session_id: str) -> None:
    with _lock:
        try:
            _file(project_slug, session_id).unlink(missing_ok=True)
        except OSError:
            _log.warning("context_activity_clear_failed session=%s", session_id, exc_info=True)


def legacy_activity(
    messages: list, recorded_ids: set[str] | None = None, *, has_tool_cleanup: bool = False,
) -> list[dict]:
    """Activity entries derived from old checkpoint scaffolding (no file rows)."""
    from .microcompact import cleared_outputs_notice
    from .world_state import UPDATE_MSG_PREFIX

    legacy: list[dict] = []
    recorded_ids = set(recorded_ids or ())
    update_prefixes = (UPDATE_MSG_PREFIX, *LEGACY_WS_UPDATE_MARKERS)
    # Older checkpoints stored the synthetic update message. Recover its UI
    # summary without moving the message or showing it in the transcript.
    for m in reversed(messages):
        if not isinstance(m, HumanMessage) or not isinstance(m.content, str):
            continue
        if not m.content.startswith(update_prefixes):
            continue
        _, entries = partition_update(m.content.removeprefix(UPDATE_MSG_PREFIX))
        if not entries:
            continue
        turn = m.additional_kwargs.get(WORLD_ACTIVITY_TURN)
        if isinstance(turn, str) and turn:
            key = f"world:{turn}"
        else:
            message_key = m.id or hashlib.sha256(m.content.encode()).hexdigest()
            key = f"legacy:{message_key}"
        for entry in reversed(entries):
            activity_id = f"{key}:{entry['kind']}"
            if activity_id not in recorded_ids:
                legacy.append({"id": activity_id, **entry})
                recorded_ids.add(activity_id)
        if len(legacy) >= LIMIT:
            break
    # The placeholder count in old checkpoints is cumulative. Display a single
    # historical snapshot only when there are no recorded per-cleanup events.
    if not has_tool_cleanup:
        n, notice_id = cleared_outputs_notice(messages)
        if notice_id:
            legacy.append({"id": notice_id, "kind": "tool_cleanup", "count": n, "historical": True})
    return legacy


def _merge_history(rows: list[dict], legacy: list[dict]) -> list[dict]:
    if len(rows) >= LIMIT:
        return rows
    recorded_ids = {row["id"] for row in rows}
    kept = [entry for entry in legacy if entry["id"] not in recorded_ids]
    # A recorded per-cleanup event supersedes the historical snapshot.
    if any(row["kind"] == "tool_cleanup" for row in rows):
        kept = [
            entry for entry in kept
            if not (entry.get("kind") == "tool_cleanup" and entry.get("historical"))
        ]
    return [*reversed(kept), *rows][-LIMIT:]


def history(project_slug: str, session_id: str, messages: list) -> list[dict]:
    rows = _read(_file(project_slug, session_id))
    if len(rows) >= LIMIT:
        return rows
    legacy = legacy_activity(
        messages, {row["id"] for row in rows},
        has_tool_cleanup=any(row["kind"] == "tool_cleanup" for row in rows),
    )
    return _merge_history(rows, legacy)


def legacy_activity_for_session(project_slug: str, session_id: str, messages: list) -> list[dict]:
    """Full message-derived activity for the index; file rows are merged on read.

    Keeping the message-derived snapshot independent of the current activity
    file lets a later file change (or clear) be reflected without rebuilding
    the display index.
    """
    return legacy_activity(messages, set(), has_tool_cleanup=False)


def history_from_legacy(project_slug: str, session_id: str, legacy: list[dict]) -> list[dict]:
    """Merge stored message-derived activity with the current file rows."""
    rows = _read(_file(project_slug, session_id))
    if len(rows) >= LIMIT:
        return rows
    return _merge_history(rows, legacy)
