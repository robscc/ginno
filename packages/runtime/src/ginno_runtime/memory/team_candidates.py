"""Team memory candidates (技术方案 §6「团队实例 → 仅候选实例笔记，团队共识需确认」).

Team sessions (main / instance / topic / subtree) never write a private pool
or the global pool. A sanitized turn becomes a *candidate*:

|会话位置|候选文件|接受后去向（需 ``confirm``）|
|---|---|---|
|成员实例 / 子树|``teams/<tid>/members/<iid>/memory-candidates.jsonl``|该实例 ``notes.md``；显式 ``target="team"`` 才进 ``TEAM.md``|
|主会话 / 话题公共流|``teams/<tid>/memory-candidates.jsonl``|``TEAM.md``（团队共识，必须确认）|

Nothing here is automatic: candidates only leave the file through
``review_candidates`` (the user's accept / reject). Accepted lines are
appended to notes / TEAM.md verbatim-but-sanitized; rejected ids and accepted
ids are remembered in ``memory-candidates-resolved.json`` so a replayed turn
(the same ``turn_id`` + content) can neither re-enter nor be revived.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from .. import paths
from .pool import sanitize_for_memory

ACTION_ACCEPT = "accept"
ACTION_REJECT = "reject"
TARGET_NOTES = "notes"
TARGET_TEAM = "team"


def candidate_path(team_id: str, instance_id: str = "") -> Path:
    """Main-session (and topic) candidates live at the team root; an instance's
    candidates live beside its notes."""
    base = paths.teams_dir() / team_id
    return (base / "members" / instance_id if instance_id else base) / "memory-candidates.jsonl"


def resolved_path(team_id: str) -> Path:
    return paths.teams_dir() / team_id / "memory-candidates-resolved.json"


def _all_candidate_paths(team_id: str) -> list[Path]:
    return [candidate_path(team_id), *sorted((paths.teams_dir() / team_id / "members").glob("*/memory-candidates.jsonl"))]


def _read_resolved(team_id: str) -> dict[str, Any]:
    try:
        data = json.loads(resolved_path(team_id).read_text(encoding="utf-8") or "{}")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_resolved(team_id: str, data: dict[str, Any]) -> None:
    path = resolved_path(team_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def candidate_id(team_id: str, instance_id: str, turn_id: str | None, content: str) -> str:
    key = f"{team_id}\0{instance_id}\0{turn_id or ''}\0{content}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


def _read_file(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def known_ids(team_id: str) -> set[str]:
    """Every candidate id already recorded anywhere in this team (pending or resolved)."""
    ids = {str(row.get("id")) for p in _all_candidate_paths(team_id) for row in _read_file(p) if row.get("id")}
    return ids | set(_read_resolved(team_id))


def append_candidate(team_id: str, instance_id: str, *, session_id: str, agent_id: str, content: str,
                     cited: bool = False, tags: list[str] | None = None, turn_id: str | None = None,
                     team_role: str = "") -> str | None:
    """Append one sanitized candidate. Returns its id, or None when it is a
    duplicate (same turn + content already pending / accepted / rejected) or
    empty. Append-only; never touches notes, TEAM.md or any memory pool."""
    sanitized = sanitize_for_memory(content)
    if not sanitized:
        return None
    cid = candidate_id(team_id, instance_id, turn_id, sanitized)
    if cid in known_ids(team_id):
        return None
    entry: dict[str, Any] = {
        "id": cid, "session_id": session_id, "agent_id": agent_id, "instance_id": instance_id,
        "team_id": team_id, "team_role": team_role, "timestamp": time.time(), "content": sanitized,
        "cited": bool(cited), "scope": "team",
    }
    if tags:
        entry["tags"] = list(tags)
    if turn_id:
        entry["turn_id"] = turn_id
    path = candidate_path(team_id, instance_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:  # append-only candidate log
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return cid


def list_candidates(team_id: str) -> list[dict[str, Any]]:
    """Pending candidates (not yet accepted / rejected), oldest first."""
    resolved = _read_resolved(team_id)
    rows = [row for p in _all_candidate_paths(team_id) for row in _read_file(p)]
    return sorted((r for r in rows if str(r.get("id")) not in resolved), key=lambda r: r.get("timestamp") or 0)


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    current = ""
    try:
        current = path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        current = ""
    body = f"{current.rstrip()}\n" if current.strip() else ""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(f"{body}- {line}\n", encoding="utf-8")
    tmp.replace(path)


def review_candidates(team_id: str, ids: list[str], *, action: str, target: str = TARGET_NOTES,
                      confirm: bool = False) -> dict[str, Any]:
    """Resolve candidate ids explicitly. Accepting requires ``confirm`` and
    writes only to the instance notes, or to TEAM.md when ``target="team"``.
    Rejected candidates are dropped, never revived. Returns per-id outcomes."""
    if action not in (ACTION_ACCEPT, ACTION_REJECT):
        return {"ok": False, "error": "invalid_action"}
    if target not in (TARGET_NOTES, TARGET_TEAM):
        return {"ok": False, "error": "invalid_target"}
    if action == ACTION_ACCEPT and not confirm:
        return {"ok": False, "error": "confirm_required"}
    wanted = list(dict.fromkeys(str(i) for i in ids))
    if not wanted:
        return {"ok": False, "error": "ids_required"}
    pending = {str(r.get("id")): r for r in list_candidates(team_id)}
    missing = [i for i in wanted if i not in pending]
    if missing:
        return {"ok": False, "error": "unknown_or_resolved_candidates", "ids": missing}
    resolved = _read_resolved(team_id)
    outcomes: list[dict[str, Any]] = []
    for cid in wanted:
        row = pending[cid]
        content = sanitize_for_memory(str(row.get("content") or ""))
        instance_id = str(row.get("instance_id") or "")
        if action == ACTION_ACCEPT:
            if target == TARGET_TEAM or not instance_id:
                _append_line(paths.team_md_path(team_id), content)
                where = "team"
            else:
                _append_line(paths.team_member_notes_dir(team_id, instance_id) / "notes.md", content)
                where = "notes"
        else:
            where = ""
        resolved[cid] = {"action": action, "target": where, "at": time.time()}
        outcomes.append({"id": cid, "action": action, "target": where})
    _write_resolved(team_id, resolved)
    return {"ok": True, "team_id": team_id, "resolved": outcomes, "pending": len(list_candidates(team_id))}
