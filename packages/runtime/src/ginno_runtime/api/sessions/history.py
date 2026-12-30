"""Paged view of the same transcript used by the full history contract."""

import hashlib
import re
from bisect import bisect_right
from collections import Counter

import orjson


def _digest(value: object) -> str:
    data = orjson.dumps(value, option=orjson.OPT_SORT_KEYS | orjson.OPT_NON_STR_KEYS, default=str)
    return hashlib.sha256(data).hexdigest()[:24]


def address_rows(
    rows: list[dict], seen: Counter[str] | None = None, turn_id: str | None = None,
) -> Counter[str]:
    """Give older records without message IDs the same address in every view.

    ``seen``/``turn_id`` let an incremental projection continue the
    deterministic suffix counters and turn attribution of an addressed prefix.
    """
    if seen is None:
        seen = Counter()
    for row in rows:
        if not row.get("id"):
            identity = _digest([row["role"], row["blocks"]])
            seen[identity] += 1
            row["id"] = f"history-{identity}-{seen[identity]}"
        if row["role"] == "user":
            turn_id = row.get("turnId") or row["id"]
        if row["role"] == "assistant" and turn_id:
            # Recovery rows have their own trace even without a visible user row.
            row.setdefault("turnId", turn_id)
    return seen


def _tool_header(block: dict) -> str:
    content = block["content"]
    first = content.lstrip().split("\n", 1)[0].rstrip()
    if content.strip() == "(interrupted)":
        return "(interrupted)"
    if block["name"] == "bg_run" and (task := re.search(r"\btask=t_[0-9a-f]+", content)):
        return task[0]
    if block["name"] == "delegate_agent" and first.startswith("[delegate "):
        link = re.search(r"^delegation=[0-9a-f]+$", content, re.M)
        return first + (f"\n{link[0]}" if link else "")
    if re.match(r"^\[(?:exit -?\d+|timeout after [^\]]+)\]\n", content):
        exit_line = content.partition("\n")[0]
        stderr = content.partition("\n--- stderr ---\n")[2].strip().partition("\n")[0]
        return f"{exit_line}\n\n--- stderr ---\n{stderr[:300]}" if stderr and exit_line != "[exit 0]" else exit_line + "\n"
    if block.get("failed") or re.match(r"^\[(?:error\]|blocked:)", content, re.I):
        return first[:300]
    return ""


def tool_records_numbered(rows: list[dict]):
    for ordinal, row in enumerate(rows):
        for index, block in enumerate(row["blocks"]):
            if block.get("kind") != "tool" or not (block.get("content") or block.get("diff")):
                continue
            # Include the result revision: a cache entry for a checkpoint that
            # precedes microcompaction must never resurrect a cleared output.
            key = _digest([row["id"], index, block.get("id"), block["content"], block.get("diff")])
            yield ordinal, row, index, block, key


def tool_records(rows: list[dict]):
    for _, row, index, block, key in tool_records_numbered(rows):
        yield row, index, block, key


def stub_tool_records(rows: list[dict], *, session_id: str) -> None:
    """Replace tool bodies in ``rows`` with headers + detail handles in place."""
    for row, index, block, key in tool_records(rows):
        content = block["content"]
        stub = {
            **block,
            "content": _tool_header(block),
            "detail": {"sessionId": session_id, "key": key, "chars": len(content),
                       "lines": content.count("\n") + 1},
        }
        if diff := block.get("diff"):
            stub["diff"] = {**diff, "text": ""}
        row["blocks"][index] = stub


def revision_from_digests(
    row_ids: list[str], row_digests: list[str], boundaries: set[int],
    notice_digest: str | None, last_error: dict | None,
) -> tuple[str, dict[int, str]]:
    """Continue the prefix revision chain from stored per-row digests."""
    prefix = hashlib.sha256()
    cursors = {}
    for index in range(int(notice_digest is not None), len(row_digests)):
        if index in boundaries:
            cursors[index] = f"{row_ids[index]}:{prefix.hexdigest()[:24]}"
        prefix.update(row_digests[index].encode())
    if notice_digest is not None:
        prefix.update(notice_digest.encode())
    if last_error:
        prefix.update(_digest(last_error).encode())
    return prefix.hexdigest()[:24], cursors


def history_revision(
    rows: list[dict], boundaries: set[int], last_error: dict | None,
) -> tuple[str, dict[int, str]]:
    """Hash the addressed full projection before tool bodies are replaced by stubs."""
    # Prefix cursors survive appends. A rewrite forces a new page projection.
    notice = rows[0] if rows and str(rows[0]["id"]).startswith("microcompact:") else None
    row_ids = [row["id"] for row in rows]
    row_digests = [_digest(row) for row in rows]
    return revision_from_digests(
        row_ids, row_digests, boundaries, _digest(notice) if notice is not None else None,
        last_error,
    )


def plan_page(
    row_ids: list[str], starts: set[int], aliases: dict[str, tuple[int, int | None]], *,
    notice: dict | None, turns: int, before: str | None, refresh: str | None,
    coverage: str | None, revision: str | None, target: str | None,
    current: str, cursors: dict[int, str],
) -> dict:
    """Resolve a page request against addressed row identities.

    Shared by the original full-projection path and the persistent index path
    so every cursor/mode/target rule stays identical.
    """
    count = len(row_ids)
    first = int(notice is not None)
    boundaries = sorted({first, *(i for i in starts if first <= i < count)})
    start_set = set(boundaries)
    positions = {cursor: index for index, cursor in cursors.items()}
    by_id = {row_id: index for index, row_id in enumerate(row_ids)}
    tail = boundaries[max(0, len(boundaries) - turns)]
    start = tail
    end = count
    mode = "replace"
    if before:
        # Anchor by identity if the preceding rows were rewritten. The
        # response then replaces the entire loaded span, including the tail.
        cursor_id = before.rsplit(":", 1)[0]
        anchor = by_id.get(cursor_id)
        if anchor in start_set:
            ordinal = bisect_right(boundaries, anchor) - 1
            start = boundaries[max(0, ordinal - turns)]
            if revision == current and positions.get(before) == anchor:
                end = anchor
                mode = "prepend"
    elif refresh in positions:
        start = positions[refresh]
        mode = "refresh"
    if mode == "replace" and coverage:
        if coverage in by_id:
            start = min(start, boundaries[bisect_right(boundaries, by_id[coverage]) - 1])
        elif refresh or before:
            # Compaction can delete the oldest visited row while keeping
            # later visited turns. Rebuild from the surviving prefix.
            start = first
    target_index = None
    target_block = None
    if target is not None:
        target_index, target_block = aliases.get(target, (by_id.get(target), None))
        covered = by_id.get(coverage)
        if revision == current and (target_index is None or (covered is not None and target_index >= covered)):
            mode = "locate"
            start = end
        elif target_index is not None and target_index >= first:
            start = min(start, boundaries[bisect_right(boundaries, target_index) - 1])
    return {
        "start": start,
        "end": end,
        "mode": mode,
        "tail": cursors.get(tail),
        "before": cursors.get(start) if start > first else None,
        "coverage": row_ids[start] if start < count else None,
        "revision": current,
        "notice": notice,
        "target": (
            {"id": row_ids[target_index], "block": target_block}
            if target_index is not None and target_index < count else None
        ),
    }


def paginate(
    rows: list[dict], starts: set[int], aliases: dict[str, tuple[int, int | None]], *, session_id: str,
    turns: int, before: str | None, refresh: str | None, coverage: str | None,
    revision: str | None, target: str | None, last_error: dict | None = None,
) -> tuple[list[dict], dict]:
    address_rows(rows)

    notice = None
    if rows and str(rows[0].get("id", "")).startswith("microcompact:"):
        notice = rows[0]
    first = int(notice is not None)
    boundaries = sorted({first, *(i for i in starts if first <= i < len(rows))})
    current, cursors = history_revision(rows, set(boundaries), last_error)
    plan = plan_page(
        [row["id"] for row in rows], starts, aliases, notice=notice, turns=turns,
        before=before, refresh=refresh, coverage=coverage, revision=revision,
        target=target, current=current, cursors=cursors,
    )
    page_rows = rows[plan.pop("start"):plan.pop("end")]
    stub_tool_records(page_rows, session_id=session_id)
    return page_rows, plan


def checkpoint_version(slug: str, session_id: str) -> str | None:
    """Cheap equality token shared by visible-session heartbeats and tail reads."""
    from ...checkpointer import _file_sig, existing_checkpoint_path

    path = existing_checkpoint_path(slug, session_id)
    if path is None:
        return "empty"
    sig = _file_sig(path)
    return ":".join(map(str, sig)) if sig else None
