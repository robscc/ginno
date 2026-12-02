"""Bounded, session-scoped UI records for background context changes."""

import hashlib
import logging
import time
from pathlib import Path
from threading import Lock

from langchain_core.messages import HumanMessage

from . import jsonx, paths
from .atomic_json import write_json

LIMIT = 50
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
_lock = Lock()
_log = logging.getLogger(__name__)


def partition_update(body: str) -> tuple[str, list[str]]:
    """Extract the known generated sentences while preserving other world-state text."""
    kept = []
    kinds = []
    for line in body.splitlines():
        bullet = "- " if line.startswith("- ") else ""
        text = line.removeprefix(bullet)
        marker = next((m for m in _MARKERS if text == m or text.startswith(m + " ")), None)
        if marker:
            kinds.append(_MARKERS[marker])
            if remainder := text[len(marker):].lstrip():
                kept.append(bullet + remainder)
        else:
            kept.append(line)
    return "\n".join(kept).strip(), list(dict.fromkeys(kinds))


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
            and row.get("kind") in ("tool_cleanup", "folder_rules", "memory", "compaction")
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


def history(project_slug: str, session_id: str, messages: list) -> list[dict]:
    from .microcompact import cleared_outputs_notice
    from .world_state import UPDATE_MSG_PREFIX

    rows = _read(_file(project_slug, session_id))
    if len(rows) >= LIMIT:
        return rows
    legacy = []
    # Older checkpoints stored the synthetic update message. Recover its UI
    # summary without moving the message or showing it in the transcript.
    for m in reversed(messages):
        if not isinstance(m, HumanMessage) or not isinstance(m.content, str):
            continue
        if not m.content.startswith(UPDATE_MSG_PREFIX):
            continue
        _, kinds = partition_update(m.content.removeprefix(UPDATE_MSG_PREFIX).lstrip("\n"))
        if kinds:
            message_key = getattr(m, "id", None) or hashlib.sha256(m.content.encode()).hexdigest()
            legacy.extend({"id": f"legacy:{message_key}:{k}", "kind": k} for k in kinds)
            if len(legacy) >= LIMIT:
                break
    # The placeholder count in old checkpoints is cumulative. Display a single
    # historical snapshot only when there are no recorded per-cleanup events.
    if not any(r["kind"] == "tool_cleanup" for r in rows):
        n, notice_id = cleared_outputs_notice(messages)
        if notice_id:
            legacy.append({"id": notice_id, "kind": "tool_cleanup", "count": n, "historical": True})
    return [*reversed(legacy), *rows][-LIMIT:]
