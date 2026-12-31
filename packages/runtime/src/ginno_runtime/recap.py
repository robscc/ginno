"""Session recap — an expandable "where were we" card for the chat UI.

The recap summarizes the visible conversation turns (user / assistant text rows,
never tool bodies or system scaffolding) and suggests 1-3 next actions. It is an
auxiliary LLM call using the global recap model or the session model by default.
It never runs as part of a turn, never blocks the turn
or the transcript, and is recorded with ``source="recap"`` under the
non-context usage sources (a recap is not part of the session's context window).

Billing / dedupe:

* Only turns not yet covered by the cached recap are sent to the model; earlier
  turns are represented by the cached summary (``covered_turn_ids``).
* If no new turns exist, the cached recap is returned without a model call.
* Automatic triggers (long turn end / reopening a session on a later day) cache
  by content hash: the same dialogue + previous recap + model returns the cached
  result instead of calling the model again.
* A per-session lock serializes concurrent requests so two panes cannot bill
  the same recap twice; the loser sees the freshly cached result.
* Inputs are byte-budgeted (``RECAP_MAX_BYTES``) by trimming each message's head
  on a UTF-8 boundary while keeping the newest turns.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from . import providers, settings_store
from . import usage as usage_mod
from .models import build_model
from .session_meta import _find_meta, _session_meta_patch

_log = logging.getLogger("ginno_runtime.recap")

RECAP_MAX_BYTES = 8192
RECAP_MAX_TURNS = 30
RECAP_TIMEOUT_S = 45.0
RECAP_COVERED_CAP = 400
RECAP_SUMMARY_MAX_CHARS = 800
RECAP_STEP_MAX_CHARS = 200
RECAP_MAX_STEPS = 4

RECAP_SYSTEM_PROMPT = (
    "You write a short session recap for a user returning to a chat with a "
    "programming assistant. The user stepped away and is coming back. Summarize "
    "the overall goal and current state in ONE or TWO plain sentences, then list "
    "1-3 concrete next actions. Skip tool internals, root-cause narratives and "
    "secondary tangents.\n\n"
    "Return ONLY a strict JSON object (no markdown fences, no prose):\n"
    '{"summary": "<1-2 plain sentences>", "next_steps": ["<short action>", ...]}\n\n'
    "Write in the primary language of the conversation (mainly the user's "
    "messages). Keep summary under 80 Chinese characters or 50 English words. "
    "next_steps may be [] when the work is clearly finished."
)

RECAP_USER_INSTRUCTION = (
    "Generate the session recap JSON for the conversation below. Return only the JSON object."
)


def _tail_bytes(text: str, limit: int) -> str:
    """Keep the last ``limit`` UTF-8 bytes without splitting a code point."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    if limit <= 0:
        return ""
    start = len(raw) - limit
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8", "ignore")


def _rows_to_turns(rows: list[dict]) -> list[dict]:
    """Visible UI rows -> ordered turns, keeping only text blocks.

    Mirrors what the transcript actually shows: user and assistant text blocks
    only (no tool bodies, thinking, widgets, system/context rows). Each row must
    carry a ``turnId`` (``address_rows`` assigns one to pre-id history rows).
    """
    turns: list[dict] = []
    by_id: dict[str, dict] = {}
    for index, row in enumerate(rows):
        role = row.get("role")
        if role not in ("user", "assistant"):
            continue
        parts = [
            str(block.get("text") or "").strip()
            for block in (row.get("blocks") or [])
            if isinstance(block, dict) and block.get("kind") == "text"
        ]
        text = "\n".join(p for p in parts if p).strip()
        if not text:
            continue
        turn_id = str(row.get("turnId") or row.get("id") or f"row-{index}")
        turn = by_id.get(turn_id)
        if turn is None:
            turn = {"turn_id": turn_id, "entries": []}
            by_id[turn_id] = turn
            turns.append(turn)
        turn["entries"].append({"role": role, "text": text, "turn_id": turn_id})
    return turns


def select_uncovered_turns(turns: list[dict], covered_ids: list[str] | None) -> list[dict]:
    """Turns whose id is not already covered by the cached recap."""
    covered = {str(t) for t in (covered_ids or [])}
    return [turn for turn in turns if str(turn.get("turn_id")) not in covered]


def budget_turns(
    turns: list[dict],
    *,
    system: str = RECAP_SYSTEM_PROMPT,
    instruction: str = RECAP_USER_INSTRUCTION,
    previous: str = "",
    max_bytes: int = RECAP_MAX_BYTES,
) -> list[dict]:
    """Trim turns to fit the prompt byte budget.

    Newest turns win: drop the oldest turn until every message gets a workable
    share, then keep each message's tail bytes on a UTF-8 boundary. The fixed
    prompt text (system + instruction + previous recap) is subtracted first.
    """
    turns = list(turns)
    entries: list[dict] = []
    share = 0
    while turns:
        entries = [entry for turn in turns for entry in turn.get("entries", [])]
        overhead = len(system.encode("utf-8")) + len(instruction.encode("utf-8"))
        if previous:
            overhead += len(previous.encode("utf-8")) + 64
        remaining = max_bytes - overhead
        share = remaining // max(1, len(entries))
        if share >= 32 or len(turns) == 1:
            break
        turns.pop(0)
    if not entries or share < 8:
        return []
    out: list[dict] = []
    for entry in entries:
        text = _tail_bytes(str(entry.get("text") or ""), share).strip()
        if text:
            out.append({"role": entry.get("role"), "text": text, "turn_id": entry.get("turn_id")})
    return out


def build_dialogue_user_message(entries: list[dict], previous: str = "") -> str:
    labels = {"user": "用户", "assistant": "助手"}
    lines = [f"{labels.get(e.get('role'), '用户')}: {e.get('text', '')}" for e in entries]
    parts: list[str] = []
    if previous:
        parts.append(f"更早回合已有回顾（不要重复，只需更新整体回顾）：\n{previous}")
    parts.append("新增可见对话：\n" + "\n".join(lines))
    parts.append(RECAP_USER_INSTRUCTION)
    return "\n\n".join(parts)


def recap_content_hash(model_name: str, entries: list[dict], previous: str = "") -> str:
    payload = json.dumps(
        {
            "model": model_name,
            "system": RECAP_SYSTEM_PROMPT,
            "instruction": RECAP_USER_INSTRUCTION,
            "previous": previous,
            "entries": [[e.get("role"), e.get("text")] for e in entries],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _clean_line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def parse_recap_output(raw: str) -> dict | None:
    """Model text -> ``{summary, next_steps}``; None when unusable.

    Strict JSON is requested, but a bare prose reply or a fenced JSON block is
    tolerated: the prose becomes the summary (next steps empty) instead of
    failing the whole recap for a formatting slip.
    """
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    data: Any = None
    try:
        data = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(cleaned[start : end + 1])
            except ValueError:
                data = None
    summary = ""
    steps: Any = []
    if isinstance(data, dict):
        summary = data.get("summary") or data.get("recap") or ""
        steps = data.get("next_steps")
        if steps is None:
            steps = data.get("nextSteps")
        if steps is None:
            steps = data.get("next")
    elif isinstance(text, str):
        match = re.search(r"<recap>([\s\S]*?)</recap>", text, flags=re.IGNORECASE)
        summary = match.group(1) if match else cleaned
    summary = _clean_line(summary, RECAP_SUMMARY_MAX_CHARS)
    if not summary:
        return None
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, list):
        steps = []
    next_steps = [
        line for line in (_clean_line(step, RECAP_STEP_MAX_CHARS) for step in steps) if line
    ][:RECAP_MAX_STEPS]
    return {"summary": summary, "next_steps": next_steps}


def _turns_from_messages(messages: list[Any], meta: dict, slug: str, session_id: str) -> list[dict]:
    from .api.messages_ui import _messages_to_ui
    from .api.sessions.history import address_rows

    if not messages:
        return []
    rows = _messages_to_ui(
        messages,
        meta.get("agent_id"),
        [],
        project_slug=slug,
        session_id=session_id,
    )
    address_rows(rows)
    return _rows_to_turns(rows)


def _load_visible_turns_sync(slug: str, session_id: str, meta: dict) -> list[dict]:
    """Read the session checkpoint and project its visible turns (sync)."""
    from .checkpointer import FileCheckpointer

    tup = FileCheckpointer(slug).get_tuple({"configurable": {"thread_id": session_id}})
    checkpoint = getattr(tup, "checkpoint", None) if tup is not None else None
    if not isinstance(checkpoint, dict):
        return []
    channel = checkpoint.get("channel_values") or {}
    return _turns_from_messages(channel.get("messages") or [], meta, slug, session_id)


_LOCKS: dict[str, asyncio.Lock] = {}


def _lock_for(session_id: str) -> asyncio.Lock:
    lock = _LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[session_id] = lock
    return lock


def _cached_recap(meta: dict) -> dict | None:
    recap = meta.get("recap")
    return recap if isinstance(recap, dict) and recap.get("summary") else None


def _result(
    *,
    ok: bool,
    outcome: str,
    recap: dict | None,
    cached: bool = False,
) -> dict:
    return {"ok": ok, "outcome": outcome, "recap": recap, "cached": cached}


async def _generate_locked(session_id: str, trigger: str) -> dict:
    found = _find_meta(session_id)
    if not found:
        return _result(ok=False, outcome="not_found", recap=None)
    meta, slug = found
    cached = _cached_recap(meta)
    doc = settings_store.load_doc()
    choice = doc.data.get("recap_model")
    if doc.corrupt or (choice is not None and not providers.available_recap_model(doc.data, choice)):
        return _result(ok=False, outcome="model_unavailable", recap=cached)
    source = choice if choice is not None else meta
    model_name = str(source.get("model") or "")
    provider = str(source.get("provider") or "")
    if not provider or not model_name:
        return _result(ok=False, outcome="model_unavailable", recap=cached)
    if os.environ.get("GINNO_FAKE_LLM"):
        # Deterministic-demo/test seam: never consume scripted models with an
        # auxiliary recap call (same rule as title_gen).
        return _result(ok=False, outcome="model_unavailable", recap=cached)
    try:
        turns = await asyncio.to_thread(_load_visible_turns_sync, slug, session_id, meta)
    except Exception:
        _log.exception("recap_load_failed session=%s", session_id)
        return _result(ok=False, outcome="generation_failed", recap=cached)
    if not turns:
        return _result(ok=True, outcome="insufficient_context", recap=cached, cached=bool(cached))

    # Keep the prior card for failures, but rebuild from visible turns after a model change.
    identity = f"{provider}/{model_name}"
    base = cached or {}
    if base.get("model") != identity and (choice is not None or base.get("model")):
        base = {}
    covered_ids = [str(t) for t in base.get("covered_turn_ids") or []]
    unseen = select_uncovered_turns(turns, covered_ids)
    if base and not unseen:
        return _result(ok=True, outcome="cached", recap=cached, cached=True)

    previous = str(base.get("summary") or "")
    entries = budget_turns(unseen, previous=previous)
    if not entries:
        return _result(ok=True, outcome="insufficient_context", recap=cached, cached=bool(cached))

    content_hash = recap_content_hash(model_name, entries, previous)
    if trigger == "auto" and base.get("content_hash") == content_hash:
        return _result(ok=True, outcome="cached", recap=cached, cached=True)

    try:
        model = build_model(provider, model_name, session_id=session_id)
    except Exception:
        _log.info("recap session=%s status=skipped reason=no_model", session_id)
        return _result(ok=False, outcome="model_unavailable", recap=cached)

    try:
        resp = await asyncio.wait_for(
            model.ainvoke(
                [
                    SystemMessage(content=RECAP_SYSTEM_PROMPT),
                    HumanMessage(content=build_dialogue_user_message(entries, previous)),
                ]
            ),
            timeout=RECAP_TIMEOUT_S,
        )
    except Exception:
        _log.exception("recap_failed session=%s trigger=%s", session_id, trigger)
        return _result(ok=False, outcome="generation_failed", recap=cached)

    try:
        usage_mod.record_message(
            resp,
            source="recap",
            provider=provider,
            model=model_name,
            session_id=session_id,
        )
    except Exception:  # noqa: BLE001 — telemetry must never fail the recap
        _log.exception("recap_usage_failed session=%s", session_id)

    from .title_gen import _content_text

    parsed = parse_recap_output(_content_text(resp))
    if not parsed:
        _log.info("recap session=%s status=skipped reason=empty", session_id)
        return _result(ok=False, outcome="generation_failed", recap=cached)

    new_covered = list(dict.fromkeys([*covered_ids, *(str(t["turn_id"]) for t in unseen)]))
    new_covered = new_covered[-RECAP_COVERED_CAP:]
    recap = {
        "summary": parsed["summary"],
        "next_steps": parsed["next_steps"],
        "generated_at": int(time.time()),
        "trigger": trigger,
        "covered_turn_ids": new_covered,
        "last_turn_id": new_covered[-1] if new_covered else "",
        "model": identity,
        "content_hash": content_hash,
    }
    try:
        _session_meta_patch(slug, session_id, {"recap": recap}, touch=False)
    except Exception:
        _log.exception("recap_persist_failed session=%s", session_id)
        return _result(ok=False, outcome="generation_failed", recap=cached)
    _log.info(
        "recap_generated session=%s trigger=%s covered=%d steps=%d",
        session_id,
        trigger,
        len(new_covered),
        len(recap["next_steps"]),
    )
    return _result(ok=True, outcome="success", recap=recap)


async def generate_recap(session_id: str, trigger: str = "manual") -> dict:
    """Generate (or return a cached) recap for one session.

    Never raises for model/IO failures: the caller gets ``ok=False`` with an
    ``outcome`` so a recap request can never break the main chat flow.
    """
    if trigger not in ("manual", "auto"):
        trigger = "manual"
    lock = _lock_for(session_id)
    async with lock:
        try:
            return await _generate_locked(session_id, trigger)
        except Exception:  # noqa: BLE001 — absolute backstop: recap never blocks chat
            _log.exception("recap_unhandled session=%s", session_id)
            found = _find_meta(session_id)
            cached = _cached_recap(found[0]) if found else None
            return _result(ok=False, outcome="generation_failed", recap=cached)
