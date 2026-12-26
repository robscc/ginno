"""Message → UI block conversion (chat history rendering).

Turns persisted LangChain messages into the chat UI's {role, blocks} shape;
shared by the history endpoint (api/sessions.py) and available to the
streaming layer for live rendering helpers.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ..mcp.app_results import message_app_result

from ginno_runtime import jsonx as json
from ginno_runtime.paths import session_files_dir

from .. import workflows as wf_store
from ..api import server_tools
from ..goals.templates import context_row_text as goal_context_row
from ..knowledge.citations import parse_citation_block, strip_citation_block
from ..models import responses_reasoning_parts, responses_request_id
from ..tools.artifact_tools import ARTIFACT_TOOL_NAMES
from ..tools.render_tools import RENDER_TOOL_NAMES, split_attach_tags, widget_event
from ..tools.workflow_tools import RUN_CACHE, WORKFLOW_TOOL_NAMES
from ..context_activity import LEGACY_WS_UPDATE_MARKERS, partition_update
from ..world_state import (
    ALL_CONTEXT_PREFIXES,
    GOAL_CONTEXT_PREFIX,
    MID_COMPACT_PREFIX,
    REINJECT_MSG_PREFIX,
    SUMMARY_MSG_PREFIX,
    TURN_CONTEXT_PREFIX,
    UPDATE_MSG_PREFIX,
    reinject_row_parts,
    summary_row_parts,
)

# Slash-skill turns: commands/resolver.substitute_skill replaces the leading
# ``/name`` with the SKILL.md body wrapped in ``<skill name="...">`` (model
# scaffolding, see wrap_skill_body). The persisted HumanMessage carries it,
# but the user bubble must show what the user actually typed — the SKILL.md
# injection is prompt plumbing, not conversation (same contract as the
# TURN_CONTEXT hide and the citation-block strip).
_SKILL_WRAP_RE = re.compile(
    r'^\s*<skill name="([^"]+)">.*?</skill>\s*(.*)$', re.DOTALL
)
_SKILL_REQUEST_RE = re.compile(r"User request:\s*(.*)$", re.DOTALL)


def parse_skill_wrap(text: Any) -> tuple[str, str] | None:
    """``<skill name="X">body</skill> …`` → ``(name, user_request)``.

    Returns ``None`` for ordinary text. ``user_request`` is the
    ``User request:`` tail that wrap_skill_body appends (empty string when the
    skill was invoked bare, e.g. just ``/todoist``).
    """
    if not isinstance(text, str):
        return None
    m = _SKILL_WRAP_RE.match(text)
    if not m:
        return None
    tail = m.group(2) or ""
    rm = _SKILL_REQUEST_RE.search(tail)
    return m.group(1), (rm.group(1).strip() if rm else "")


def skill_display_text(text: str) -> str | None:
    """Skill-wrapped user message → the user-facing one-liner ``/name request``
    (``None`` when *text* is not skill-wrapped). Feeds titles/seeds so the
    sidebar never shows the raw SKILL.md injection."""
    parsed = parse_skill_wrap(text)
    if not parsed:
        return None
    name, req = parsed
    return f"/{name} {req}" if req else f"/{name}"


def _skill_block(parsed: tuple[str, str]) -> dict:
    name, req = parsed
    blk: dict = {"kind": "skill", "name": name}
    if req:
        blk["text"] = req
    return blk


def _human_ui_blocks(content: Any) -> list[dict]:
    """HumanMessage content → UI blocks; a skill-wrapped slash-skill turn folds
    into a compact ``skill`` block. Handles both plain-text and multimodal
    content (image + skill text part)."""
    if isinstance(content, str):
        parsed = parse_skill_wrap(content)
        if parsed:
            return [_skill_block(parsed)]
        return _content_ui_blocks(content)
    if isinstance(content, list):
        blocks: list[dict] = []
        folded = False
        for item in content:
            text = (
                item.get("text")
                if isinstance(item, dict) and item.get("type") == "text"
                else item if isinstance(item, str) else None
            )
            if not folded and isinstance(text, str):
                parsed = parse_skill_wrap(text)
                if parsed:
                    blocks.append(_skill_block(parsed))
                    folded = True
                    continue
            if isinstance(item, (dict, str)):
                blocks.extend(_content_ui_blocks([item]))
        return blocks
    return _content_ui_blocks(content)


def _image_block_url(b: dict) -> str | None:
    """Normalize a provider image block (OpenAI ``image_url`` / Anthropic
    ``image``) to a displayable URL (data URL for base64 sources)."""
    if b.get("type") == "image_url":
        iu = b.get("image_url") or {}
        u = iu.get("url") if isinstance(iu, dict) else None
        return u or None
    src = b.get("source") or {}
    if isinstance(src, dict):
        if src.get("type") == "url":
            return src.get("url") or None
        if src.get("data"):
            return f"data:{src.get('media_type') or 'image/png'};base64,{src['data']}"
    return None


_RETURN_ENV_RE = re.compile(
    r"<(?P<tag>ginno_subagent_result|ginno_plan_update|ginno_worker_result)\b([^>]*)>(.*?)</(?P=tag)>", re.S
)


def _return_envelope_blocks(content: Any) -> list[dict]:
    """Fold all return envelopes in the order they were injected."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            p.get("text") or "" for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    else:
        return []
    out: list[dict] = []
    for m in _RETURN_ENV_RE.finditer(text):
        tag, attrs, raw = m.groups()

        def attr(name: str, attrs: str = attrs) -> str:
            am = re.search(rf"""(?:^|\s){name}\s*=\s*(?:"([^"]*)"|'([^']*)')""", attrs)
            return html.unescape(am.group(1) or am.group(2) or "") if am else ""

        body = html.unescape(raw).strip()
        if tag == "ginno_plan_update":
            # The action menu is model scaffolding, outside the status card.
            out.append({
                "kind": "plan_update",
                "planId": attr("plan"),
                "text": body.split("You can:", 1)[0].strip() or body,
            })
        elif tag == "ginno_worker_result":
            out.append({
                "kind": "worker_result",
                "sessionId": attr("session"),
                "msgId": attr("msg_id"),
                "from": attr("from"),
                "status": attr("status"),
                "goal": attr("goal"),
                "summary": body,
                "digest": attr("kind") == "digest",
                "viaFile": attr("via_file") == "1",
                "filePath": attr("file"),
            })
        else:
            out.append({
                "kind": "subagent_result",
                "sessionId": attr("session"),
                "goal": attr("goal"),
                "summary": body,
            })
    return out


def _task_event_blocks(kwargs: dict) -> list[dict]:
    events = kwargs.get("ginno_task_events")
    if not isinstance(events, list):
        events = [kwargs.get("ginno_task_event")]
    return [
        {
            "kind": "task_event",
            "taskId": str(event["task"]),
            "ev": str(event.get("kind") or ""),
            "title": str(event.get("title") or ""),
            "exit": event.get("exit"),
            "dur": str(event.get("dur") or ""),
        }
        for event in events if isinstance(event, dict) and event.get("task")
    ]


def _steer_band_blocks(content: Any, steer_kw: dict) -> list[dict]:
    """UI blocks for a mid-turn steered message: its band, then its attachments.

    The band text comes from the PERSISTED content — a str for a plain steer, or
    the multimodal list a steer the user attached images to carries (text blocks
    joined; image blocks become the usual gallery). The file chips come from the
    metadata-only ``files`` summary that ``server_shared.steer_messages`` stamps
    into ``additional_kwargs["ginno_steer"]``; the documents themselves were
    injected as a separate ``[turn context]`` message that is not reachable from
    here, and ``state["attached_files"]`` must never be used for them — it is
    last-value-wins with no reducer and the code below hangs its chips on the
    FIRST user bubble of the session.

    Images render from the CONTENT blocks, not from the ``images`` summary: the
    summary is metadata only (no payload — see steer_messages), while the
    content block where the picture actually lives is right here.
    """
    blocks = _content_ui_blocks(content)
    band = {
        "kind": "steer",
        "text": "\n".join(b["text"] for b in blocks if b["kind"] == "text"),
        "steerId": steer_kw.get("steer_id"),
        "injectedAt": steer_kw.get("injected_at") or 0,
    }
    chips = [
        {
            "kind": "file",
            "fileId": f.get("id"),
            "name": f.get("name"),
            "path": f.get("path"),
            "fileKind": f.get("kind"),
        }
        for f in (steer_kw.get("files") or [])
        if isinstance(f, dict)
    ]
    return [band, *chips, *(b for b in blocks if b["kind"] == "image")]


def _content_ui_blocks(content: Any) -> list[dict]:
    """Message content (str or multimodal list) -> UI text/image blocks."""
    blocks: list[dict] = []
    if isinstance(content, str):
        if content.strip():
            blocks.append({"kind": "text", "text": content})
    elif isinstance(content, list):
        for b in content:
            if isinstance(b, str):
                if b.strip():
                    blocks.append({"kind": "text", "text": b})
            elif isinstance(b, dict):
                bt = b.get("type")
                if bt == "text":
                    t = b.get("text") or ""
                    if t.strip():
                        blocks.append({"kind": "text", "text": t})
                elif bt in ("image", "image_url"):
                    url = _image_block_url(b)
                    if url:
                        blocks.append({"kind": "image", "url": url})
    return blocks


def _tool_content_str(content: Any) -> str:
    """ToolMessage.content (str or list of provider blocks) -> plain text for
    the UI tool bubble. Image parts become an ``[image]`` marker. Two machine
    trailers are stripped — they are metadata, not user-visible text: the
    code-generated-image one (bash; rendered as real image blocks instead, see
    _messages_to_ui) and the code-panel change one (write_file / edit_file;
    turned into ``code.changed`` WS events by stream.py). This single helper is
    what keeps the marker out of BOTH the replayed history bubbles and the live
    ``tool.end`` payload."""
    from ..files.code_changes import strip_code_marker
    from ..files.images import strip_images_marker

    if isinstance(content, str):
        return strip_code_marker(strip_images_marker(content))
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                bt = b.get("type")
                if bt == "text":
                    parts.append(b.get("text") or "")
                elif bt in ("image", "image_url"):
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(b, ensure_ascii=False, default=str))
        return strip_code_marker(strip_images_marker("\n".join(p for p in parts if p)))
    if content is None:
        return ""
    return strip_code_marker(
        strip_images_marker(json.dumps(content, ensure_ascii=False, default=str))
    )


# Live WS tool outputs are capped to keep frames small; the history endpoint
# returns the full untruncated result, so expanding a bubble after reload can
# show more than what streamed live.
TOOL_OUTPUT_WS_LIMIT = 4000


def _truncate_for_ws(text: str) -> str:
    if len(text) <= TOOL_OUTPUT_WS_LIMIT:
        return text
    return text[:TOOL_OUTPUT_WS_LIMIT] + f"\n…(truncated, {len(text)} chars total)"


# Keys most likely to carry the "headline" argument of a tool call, in display
# priority order. ask_user → question (the brief tool-bubble preview before
# the card lands reads the question text); bash → command; file tools → path;
# search/fetch → query/url.
_ARGS_PREVIEW_KEYS = ("question", "command", "path", "pattern", "url", "query", "content")
_ARGS_PREVIEW_CAP = 500


def _tool_args_preview(name: str, args: dict) -> str:
    """One-line preview of a tool call's args for the tool bubble.

    Lets the user see WHAT a tool is doing (e.g. the bash command) rather than
    just the generic label ("执行命令中…"). Returns the most informative string
    argument, collapsed to one line and truncated to a cap so huge payloads
    (e.g. write_file content) never ride the WebSocket / history payload.
    """
    if not isinstance(args, dict):
        return ""
    if name == "browser_handoff" and type(args.get("tabId")) is int:
        return f"tabId={args['tabId']}"
    if name == "browser_computer":
        return str(args.get("action", ""))[:40]
    if name == "spawn_subagent":
        # The goal is a full standalone brief (can be several KB); the bubble
        # only needs the task's first line so a parallel spawn batch doesn't
        # flood the transcript with three essays.
        _g = " ".join(str(args.get("goal") or "").split())
        return _g[:119] + "…" if len(_g) > 120 else _g
    for key in _ARGS_PREVIEW_KEYS:
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            break
    else:
        v = next((x for x in args.values() if isinstance(x, str) and x.strip()), "")
    text = str(v).strip()
    if not text:
        return ""
    text = " ".join(text.split())  # collapse newlines → keep it one line
    return text if len(text) <= _ARGS_PREVIEW_CAP else text[: _ARGS_PREVIEW_CAP - 1] + "…"


# web_search tool output lines: "[s1] Title — host\n    https://url"
_WEB_RESULT_RE = re.compile(r"\[(s\d+)\][^\n]*\n\s+(https?://\S+)")


def _web_ref_map(tool_results: dict) -> dict[str, str]:
    """sN → URL, reconstructed from persisted web_search outputs (the citation
    contract's `web|sN` ids are meaningless without the tool result that minted
    them; history replay resolves them here so the 来源 card is clickable)."""
    ref_map: dict[str, str] = {}
    for content in tool_results.values():
        if not content or "[s" not in content:
            continue
        for m in _WEB_RESULT_RE.finditer(content):
            ref_map[m.group(1).lower()] = m.group(2)
    return ref_map


def _resolve_source_items(items: list[dict], ref_map: dict[str, str]) -> list[dict]:
    if not ref_map:
        return items
    out = []
    for it in items:
        ref = it.get("ref") or ""
        if it.get("kind") == "web" and re.fullmatch(r"s\d+", ref, re.IGNORECASE):
            url = ref_map.get(ref.lower())
            if url:
                it = {**it, "ref": url}
        out.append(it)
    return out


def _text_with_citations(t: str, blocks: list[dict]) -> None:
    """Append a text block for *t*, folding a trailing ``<ginno_citations>``
    block into a ``sources`` block (citations-design.md §5.6 history replay).
    The raw block is machine metadata — never shown as prose, so it is
    stripped UNCONDITIONALLY: an empty block (or one whose entries all fail
    validation) still parses to zero entries but must not leak into display
    text (2026-08-21: turn b1463216 rendered a raw empty block)."""
    entries = parse_citation_block(t)
    t = strip_citation_block(t)
    if t.strip():
        blocks.append({"kind": "text", "text": t})
    if entries:
        # sources render under the prose (the block sits at the reply's end)
        blocks.append(
            {
                "kind": "sources",
                "items": [
                    {"kind": e.get("kind"), "ref": e.get("ref"), "note": e.get("note") or ""}
                    for e in entries
                ],
            }
        )


def _ai_content_blocks(content: Any, glm_blocks: dict[str, dict] | None = None) -> list[dict]:
    """AIMessage.content (str or list of provider blocks) -> UI text/thinking/image blocks.

    ``glm_blocks`` maps server_tool_use ids to pre-rendered tool blocks for
    Z.ai/GLM gateway server-side searches (see server_tools.py): the request
    block becomes a normal web_search tool bubble, its tool_result payload and
    the gateway's raw-JSON narration text are machine metadata — dropped.

    Narration is stripped *per segment* (``server_tools.split_narration``), not
    per block: the gateway consolidates a step's prose and all its narration
    into one text block (2026-10-23), and a block-level drop would take the
    model's answer with the JSON.
    """
    blocks: list[dict] = []

    def _text(t: str) -> None:
        # Ordered parts: prose and the recovered cards interleave exactly where
        # the gateway narrated them, so a search bubble sits under the sentence
        # that announced it instead of collecting at the bubble's end.
        for kind, payload in server_tools.split_narration_parts(t):
            if kind == "text":
                # Models that answer with XML-ish ``<attach_ref .../>`` tags
                # instead of calling the tool (deepseek-flash, 2026-10-23):
                # turn them into the same ref chips a real call produces and
                # keep the raw tags out of the bubble.
                clean, refs = split_attach_tags(payload)
                if clean.strip():
                    _text_with_citations(clean, blocks)
                for r in refs:
                    blocks.append(
                        {
                            "kind": "ref",
                            "refKind": r["kind"],
                            "name": r["name"],
                            "refId": r["ref_id"],
                        }
                    )
                continue
            tb = (glm_blocks or {}).get(payload["tool_id"])
            if tb:
                blocks.append(dict(tb))

    if isinstance(content, str):
        if content:
            _text(content)
    elif isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                bt = b.get("type")
                if bt == "thinking":
                    t = b.get("thinking") or b.get("text") or ""
                    if t:
                        blocks.append({"kind": "thinking", "text": t})
                elif bt == "text":
                    t = b.get("text") or ""
                    if t:
                        _text(t)
                elif bt == "server_tool_use":
                    tb = (glm_blocks or {}).get(str(b.get("id") or ""))
                    if tb:
                        blocks.append(dict(tb))
                elif bt == "tool_result":
                    pass  # gateway-side payload — surfaced via the block above
                elif bt in ("image", "image_url"):
                    url = _image_block_url(b)
                    if url:
                        blocks.append({"kind": "image", "url": url})
            elif isinstance(b, str) and b:
                _text(b)
    return blocks


def _search_tool_block(grp: dict, counter: list[int]) -> dict:
    """One synthesized ``web_search`` tool block for a gateway search group.
    ``counter`` is a one-element list so the sN numbering runs across ALL
    groups (structured and narration-recovered alike) in render order."""
    id_by_url: dict[str, str] = {}
    pairs: list[tuple[str, dict]] = []
    for h in grp["hits"]:
        sid = f"s{counter[0]}"
        counter[0] += 1
        id_by_url[h["url"]] = sid
        pairs.append((sid, h))
    content = server_tools.format_hits_block(grp["name"], grp["query"], pairs)
    return {
        "kind": "tool",
        "id": grp["tool_id"],
        "name": server_tools.DISPLAY_TOOL_NAME,
        "content": content,
        "pending": False,
        "argsPreview": _tool_args_preview(
            server_tools.DISPLAY_TOOL_NAME, {"query": grp["query"]}
        ),
    }


def _gateway_args_preview(args: dict) -> str:
    """A one-line label for a recovered built-in call: the arg a reader
    actually recognizes the action by (the file path, the widget title…)."""
    for key in ("path", "summary", "query", "search_query", "title"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:120]
    data = args.get("data")
    if isinstance(data, dict):
        t = data.get("title")
        if isinstance(t, str) and t.strip():
            return " ".join(t.split())[:120]
    return ""


def _gateway_args_summary(args: dict) -> str:
    """Readable stand-in for a recovered call's output: one ``key: value`` line
    per argument, long values elided. These calls ran gateway-side, so there
    is no tool result to show — only the args the model passed, and the raw
    JSON of a write_file carries a whole document."""
    lines: list[str] = []
    for key, val in args.items():
        if isinstance(val, str):
            flat = " ".join(val.split())
            if len(flat) > 200:
                flat = f"{flat[:200]}… ({len(val)} chars)"
            lines.append(f"{key}: {flat}")
        else:
            raw = json.dumps(val, ensure_ascii=False)
            lines.append(f"{key}: {raw[:200]}{'…' if len(raw) > 200 else ''}")
    return "\n".join(lines)


def _gateway_block(grp: dict, counter: list[int]) -> dict:
    """UI block for one gateway built-in call recovered from narration.

    Searches become the standard ``web_search`` hit card; a ``render_widget``
    round-trips through the real widget payload so the replay shows the card
    the gateway drew; anything else (``write_file`` …) becomes an ordinary
    tool bubble — same shape the local tools produce, instead of a page of raw
    JSON in the middle of the prose.
    """
    if grp["name"] in server_tools.SERVER_SEARCH_TOOL_NAMES:
        return _search_tool_block(grp, counter)
    args = grp.get("args") or {}
    if grp["name"] == "render_widget" and args.get("kind"):
        ev = widget_event(args, grp["tool_id"])
        return {
            "kind": "widget",
            "widgetKind": ev["kind"],
            "data": ev["data"],
            "renderId": ev["render_id"],
        }
    return {
        "kind": "tool",
        "id": grp["tool_id"],
        "name": grp["name"],
        "content": _gateway_args_summary(args),
        "pending": False,
        "argsPreview": _gateway_args_preview(args),
    }


def _glm_tool_blocks(messages: list[Any]) -> dict[str, dict]:
    """tool_id -> synthesized UI block for every Z.ai/GLM gateway built-in in
    the transcript (structured ``server_tool_use`` pairs *and* calls recovered
    from the model's narration). Numbering is assigned sequentially across ALL
    groups in content order, so the `[sN]` ids inside the rendered content are
    the same ones `_web_ref_map`'s callers merge into the citation ref map."""
    out: dict[str, dict] = {}
    counter = [1]
    for m in messages:
        if not isinstance(m, AIMessage):
            continue
        content = getattr(m, "content", None)
        if isinstance(content, str):
            _prose, groups = server_tools.split_narration(content)
            for grp in groups:
                out[grp["tool_id"]] = _gateway_block(grp, counter)
            continue
        if not isinstance(content, list):
            continue
        structured = {
            g["tool_id"]: g for g in server_tools.glm_server_search_groups(content)
        }
        # Walk blocks in order so sN numbering matches the render order of
        # _ai_content_blocks (which interleaves structured and narration cards).
        for b in content:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "server_tool_use":
                grp = structured.get(str(b.get("id") or ""))
                if grp:
                    out[grp["tool_id"]] = _gateway_block(grp, counter)
            elif bt == "text":
                _prose, groups = server_tools.split_narration(b.get("text") or "")
                for grp in groups:
                    out[grp["tool_id"]] = _gateway_block(grp, counter)
    return out


def _run_id_in(text: str) -> str | None:
    m = re.search(r"run_id=([0-9a-f]{6,})", text or "")
    return m.group(1) if m else None


def _json_or_none(text: str) -> dict | None:
    """Tolerant JSON-object parse of a tool result (None when it is not a JSON
    object — e.g. the literal ``(interrupted)`` a stopped turn writes)."""
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _ui_options(raw: object) -> list[str]:
    """Coerce a tool-call ``options`` arg into card labels.

    Models JSON-ENCODE array arguments — observed live 2026-09-20 (turn
    aa49c475) as ``'["装进仓库", "装进全局"]'``. Iterating that string renders
    ONE OPTION PER CHARACTER, so never iterate a raw value here."""
    from ..tools.ask_tools import normalize_options

    return normalize_options(raw)


def _question_block(tid: str | None, args: dict, result: str) -> dict | None:
    """ask_user tool call → UI question block, or None if it is not a card.

    No side store is needed: the checkpoint carries the card fields in the
    tool-call args and the user's choice in the tool result — an empty result
    means still parked (pending), ``(interrupted)`` means stopped while parked
    (skipped), otherwise the result is the tool's JSON receipt.

    Returns None for a call that NEVER SHOWED A CARD: an input-validation
    failure (the model stringified ``options``) or an ``[error]`` refusal (ask
    budget spent / unattended turn). Those replay as ordinary tool bubbles,
    matching what the live stream showed — rendering them as cards put two
    junk cards (one per character!) into a real transcript.
    """
    res = (result or "").strip()
    receipt = None
    if res and res != "(interrupted)":
        receipt = _json_or_none(res)
        if not isinstance(receipt, dict) or "ok" not in receipt:
            return None
    blk: dict = {
        "kind": "question",
        "question": str(args.get("question") or ""),
        "options": _ui_options(args.get("options")),
        "allowFreeText": bool(args.get("allow_free_text", True)),
        "status": "pending",
    }
    if tid:
        blk["id"] = tid
    header = str(args.get("header") or "").strip()
    if header:
        blk["header"] = header
    # ---- 多问题（契约 v2，ask_tools questions 参数）：args 逐题重建，
    # receipt.results 逐题回填答案（skipped 挂在子题上）。----
    raw_qs = args.get("questions")
    if isinstance(raw_qs, list) and len(raw_qs) >= 2:
        blk["multi"] = True
        blk["questions"] = [
            {
                "question": str(e.get("question") or ""),
                "header": (str(e.get("header") or "").strip() or None),
                "options": _ui_options(e.get("options")),
                "allowFreeText": bool(e.get("allow_free_text", True)),
            }
            for e in raw_qs
            if isinstance(e, dict)
        ]
        if not res:
            return blk  # still parked
        if receipt is None:
            blk["status"] = "skipped"
            return blk
        blk["status"] = "answered"
        results = receipt.get("results")
        results = results if isinstance(results, list) else []
        for i, sq in enumerate(blk["questions"]):
            r = results[i] if i < len(results) and isinstance(results[i], dict) else {}
            if r.get("source") == "skipped":
                sq["skipped"] = True
            else:
                sq["answer"] = str(r.get("answer") or "")
                ridx = r.get("option_index")
                sq["optionIndex"] = ridx if isinstance(ridx, int) else None
        return blk
    if not res:
        return blk  # still parked
    if receipt is None:
        # Stopped mid-park: never leave the card interactive on replay — a
        # pending block reads as a live ask.
        blk["status"] = "skipped"
        return blk
    if receipt.get("skipped") or receipt.get("source") == "skipped":
        blk["status"] = "skipped"
        return blk
    blk["status"] = "answered"
    blk["answer"] = str(receipt.get("answer") or receipt.get("free_text") or "")
    idx = receipt.get("option_index")
    blk["optionIndex"] = idx if isinstance(idx, int) else None
    return blk


def _gen_image_blocks(
    paths_list: list[str], slug: str | None, session_id: str | None, seen: set[str]
) -> list[dict]:
    """Resolve code-generated image paths (from the bash marker / the
    ``ginno_images`` anchor) into UI image blocks: ``{kind:"image", fileId,
    name, mtime}``. The frontend builds the actual URL from ``fileId`` via its
    inline preview helper (+ ``?t=mtime`` cache-busting).

    Self-heals: a path not yet in the file ledger (e.g. the live emit was lost
    to a restart) is registered here so replay still resolves it. ``seen``
    de-duplicates by file id across the merged bubble's sources.
    """
    from .. import artifacts as art_store
    from .. import files as files_mod

    blocks: list[dict] = []
    if not slug or not paths_list:
        return blocks
    reg = files_mod.get_registry(slug)
    for p in paths_list:
        pp = Path(p).expanduser()
        if not pp.is_file():
            continue
        norm = files_mod.norm_path(str(pp))
        entry = reg.find_by_path(norm)
        if entry is None:
            art = art_store.add_artifact(slug, "image", pp.name, norm, session_id or "")
            entry = reg.register(
                pp.name, str(pp), kind="image", session_id=session_id or "",
                artifact_id=art.get("id"),
            )
        fid = entry.get("id")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        blocks.append(
            {
                "kind": "image",
                "fileId": fid,
                "name": entry.get("name", pp.name),
                "mtime": int(entry.get("mtime") or 0),
            }
        )
    return blocks



def _replay_edit_diff(
    nm: str, args: dict, slug: str | None, session_id: str | None
) -> dict:
    """回放侧编辑 diff（2026-11-21）：edit/write 的 diff 从 checkpoint 自带
    的 tool_call args 惰性重算——数据天然持久（args + 首写前 baseline），
    无需 sidecar 文件（曾设计 diffs.jsonl，惰性计算更简且免写放大）。
    非 edit/write 或算不出 → 空 dict（调用处 **{} 展开零影响）。
    best-effort：任何异常退化无 diff。"""
    if nm not in ("edit_file", "write_file") or not isinstance(args, dict):
        return {}
    try:
        from ..editdiff import make_edit_diff
        from ..workflows.secret_redact import redact_text

        path = args.get("path") or ""
        if not path:
            return {}

        def preview(op, old, new):
            diff = make_edit_diff(op, path, old, new)
            if not diff:
                return {}
            return {"diff": {**diff, "path": redact_text(path), "text": redact_text(diff["text"])}}

        if nm == "edit_file":
            old, new = args.get("old"), args.get("new")
            if old is None or new is None:
                return {}
            return preview("edit", old, new)
        new = args.get("content")
        if new is None:
            return {}
        old: str | None = None
        try:
            if slug and session_id:
                from .files import _session_workspace
                from ..files.baselines import get_baseline

                pp = Path(path).expanduser()
                if not pp.is_absolute():
                    pp = Path(
                        str(_session_workspace(slug, session_id) / path)
                    ).expanduser()
                entry = get_baseline(session_id, pp)
                if entry and entry.get("content") is not None:
                    old = entry["content"]
        except Exception:  # noqa: BLE001 — baseline 缺失按新文件
            old = None
        return preview("add" if old is None else "overwrite", old, new)
    except Exception:  # noqa: BLE001
        return {}


def _code_mode_header(data: object) -> dict | None:
    """Project the public header from native graph or run-store metadata."""
    if not isinstance(data, dict) or not isinstance(data.get("runId"), str) or not data["runId"]:
        return None
    revision = data.get("revision", data.get("runRevision", 0))
    count = data.get("innerCount", 0)
    return {
        "runId": data["runId"],
        "revision": revision if type(revision) is int else 0,
        "innerCount": count if type(count) is int else 0,
        "detailAvailable": data.get("detailAvailable", True) is True,
        **({"purePython": True} if data.get("purePython") is True else {}),
    }


def _code_mode_child_details(data: dict) -> dict:
    from ..workflows.secret_redact import redact_text
    from ..tools.action_evidence import public_evidence

    strings = ("innerCallId", "name", "status", "argsPreview", "outputPreview", "stdoutPreview", "stderrPreview")
    integers = ("sequence", "exitCode")
    booleans = ("previewTruncated", "dataPartial", "timedOut")
    child = {key: redact_text(data[key]) for key in strings if isinstance(data.get(key), str)}
    child.update({key: data[key] for key in integers if type(data.get(key)) is int})
    child.update({key: data[key] for key in booleans if isinstance(data.get(key), bool)})
    if evidence := public_evidence(data.get("evidence")):
        child["evidence"] = evidence
    if isinstance(diff := data.get("diff"), str):
        child["diff"] = redact_text(diff)
    elif isinstance(diff, dict):
        strings = ("op", "path", "text")
        child["diff"] = {
            **{key: redact_text(diff[key]) for key in strings if isinstance(diff.get(key), str)},
            **{key: diff[key] for key in ("added", "removed") if type(diff.get(key)) is int},
            **({"truncated": diff["truncated"]} if isinstance(diff.get("truncated"), bool) else {}),
        }
    return child


def _code_mode_result_for_ui(text: str) -> str:
    from ..workflows.secret_redact import redact, redact_text

    try:
        value = json.loads(text)
    except ValueError:
        return redact_text(text)
    public = redact(value)
    return json.dumps(public, ensure_ascii=False) if public != value else text


def _history_code_mode(messages: list[Any], project_slug: str | None, session_id: str | None) -> dict:
    """Associate a native result with its own AI batch, even if call IDs repeat."""
    records: dict[tuple[int, str], tuple[dict, ToolMessage | None]] = {}
    current: dict[str, tuple[int, str]] = {}
    for index, message in enumerate(messages):
        if isinstance(message, AIMessage):
            current = {call["id"]: (index, call["id"]) for call in message.tool_calls if call.get("id")}
            stamp = message.additional_kwargs.get("ginno_code_mode")
            if isinstance(stamp, dict):
                for call_id, key in current.items():
                    if header := _code_mode_header(stamp.get(call_id)):
                        records[key] = (header, None)
        elif isinstance(message, ToolMessage) and (key := current.get(message.tool_call_id)):
            header = _code_mode_header(message.additional_kwargs.get("ginno_code_mode"))
            if header is not None:
                records[key] = (header, message)
            elif key in records:
                records[key] = (records[key][0], message)
    if records and project_slug and session_id:
        from ..code_mode.store import run_headers

        latest = run_headers(project_slug, session_id, list(dict.fromkeys(key[1] for key in records)))
        for key, (header, message) in records.items():
            candidate = _code_mode_header(latest.get(key[1]))
            if candidate and candidate["runId"] == header["runId"] and candidate["revision"] >= header["revision"]:
                records[key] = (candidate, message)
    return records


def _team_receipt_ui(envelope: dict) -> dict:
    """旧广场信封只证明路由意图。成员侧信封随实际收到的消息落盘。"""
    receipts = envelope.get("receipts") or {"": envelope}
    legacy = str(envelope.get("routed_to") or "") if not envelope.get("receipts") else ""
    rank = {"failed": 2, "stalled": 1, "delivered": 0}
    deliveries = []
    for r in receipts.values():
        target = r.get("agent_id", "")
        status = r.get("receipt")
        reason = r.get("reason", "")
        if status not in rank:
            if r is envelope and "routed_to" not in r and r.get("instance_id"):
                status = "delivered"
            else:
                status, reason = "stalled", "unconfirmed"
        deliveries.append({
            "agentId": target, "receipt": status, "reason": reason,
            "error": r.get("error", ""), "channel": r.get("channel", ""),
            "displayName": r.get("display_name") or target or legacy,
            "memberSessionId": r.get("session_id", ""), "teamId": r.get("team_id", ""),
            "instanceId": r.get("instance_id") or legacy,
        })
    return {
        **({"turnId": envelope["turn_id"]} if envelope.get("turn_id") else {}),
        "teamDeliveries": deliveries,
        "teamDelivery": max(reversed(deliveries), key=lambda d: rank[d["receipt"]]),
    }


def _live_turn_ids() -> set[str]:
    """经活性验证的运行中 turn 会话 id（懒导入避免 api 包环）。"""
    from ..server_shared import live_running_turns

    return set(live_running_turns(via="history"))


def _human_starts_ui_turn(message: HumanMessage) -> bool:
    """Whether this HumanMessage opens a new UI turn (mirrors start_turn calls)."""
    content_raw = getattr(message, "content", "")
    kwargs = getattr(message, "additional_kwargs", None) or {}
    if (
        kwargs.get("ginno_task_event")
        and isinstance(content_raw, str)
        and re.match(r"^(?:[2-9]|[1-9]\d+) background task events arrived:\n\n", content_raw)
    ):
        return True
    if kwargs.get("ginno_subagent_result") and _return_envelope_blocks(content_raw):
        return True
    if _task_event_blocks(kwargs):
        return True
    if kwargs.get("ginno_steer"):
        return False
    if isinstance(content_raw, str) and (
        content_raw.startswith(ALL_CONTEXT_PREFIXES)
        or content_raw.startswith(LEGACY_WS_UPDATE_MARKERS)
    ):
        return False
    return True


def starts_ui_turn(message: Any) -> bool:
    """True when appending ``message`` starts a fresh projected turn row."""
    return isinstance(message, HumanMessage) and _human_starts_ui_turn(message)


def _messages_to_ui(
    messages: list[Any],
    agent_id: str | None,
    attached_files: list[dict] | None = None,
    project_slug: str | None = None,
    session_id: str | None = None,
    *,
    turn_starts: set[int] | None = None,
    message_aliases: dict[str, tuple[int, int | None]] | None = None,
    seed: dict | None = None,
    context_out: dict | None = None,
    turn_start_messages: list[tuple[int, int]] | None = None,
    turn_contexts: list[tuple[int, set[str]]] | None = None,
) -> list[dict]:
    """Convert stored LangChain messages into the chat UI's {role, blocks} shape.

    Consecutive assistant steps between two human messages are merged into a
    single assistant bubble, matching how a live turn renders (one bubble/turn).
    Special tools (render_widget/attach_ref/workflow_*) reproduce their visual
    blocks; ordinary tools fold their ToolMessage result into a tool block.

    ``project_slug``/``session_id`` let code-generated images (bash marker →
    ``ginno_images`` anchor) resolve to file-ledger ids for inline rendering.
    """
    from ..files.images import parse_images_marker

    results: dict[str, str] = {}
    raw_results: dict[str, str] = {}
    failed_tools: set[str] = set()
    background_tools: dict[str, str] = {}
    tool_message_ids: dict[str, str] = {}
    # turn-meta（turn 右下角耗时+token）：读 session 的 turns.jsonl，按
    # message_id 对齐 assistant bubble（engine 收尾追加；缺失=老会话/工具轮）。
    _turn_metas: dict[str, dict] = {}
    if session_id and project_slug:
        try:
            _tf = Path(session_files_dir(project_slug, session_id)) / "turns.jsonl"
            for _line in _tf.read_text(encoding="utf-8").splitlines():
                try:
                    _r = json.loads(_line)
                except ValueError:
                    continue
                if isinstance(_r, dict) and _r.get("message_id"):
                    _turn_metas[str(_r["message_id"])] = _r
        except OSError:
            pass

    code_mode_records = _history_code_mode(messages, project_slug, session_id)
    from ..tools.action_evidence import message_evidence
    from ..tools.browser_tools import BROWSER_TOOL_NAMES
    from ..tools.read_snapshot import TOOLS as snapshot_tools, summary

    app_results = {}
    receipts = {}
    # A provider may reuse IDs in later AI batches. Bind receipts to the
    # requesting message so a denial cannot inherit a previous success.
    matched_results: dict[tuple[int, str], ToolMessage] = {}
    receipt_calls: dict[str, int] = {}
    for index, m in enumerate(messages):
        if isinstance(m, AIMessage):
            receipt_calls = {}
            for call in m.tool_calls:
                if call.get("name") in ("edit_file", "write_file", "bash", *BROWSER_TOOL_NAMES, *snapshot_tools) and (cid := call.get("id")):
                    receipt_calls[cid] = index if cid not in receipt_calls else -1
        if isinstance(m, ToolMessage):
            if _code_mode_header(m.additional_kwargs.get("ginno_code_mode")):
                continue
            raw = getattr(m, "content", "")
            tool_id = m.tool_call_id
            if tool_id in receipt_calls:
                matched_results[receipt_calls[tool_id], tool_id] = m
            if message_aliases is not None and m.id:
                tool_message_ids[tool_id] = m.id
            if evidence := message_evidence(m):
                receipts[tool_id] = evidence
            raw_results[tool_id] = raw if isinstance(raw, str) else ""
            results[tool_id] = _tool_content_str(raw)
            if app := message_app_result(m):
                app_results[tool_id] = app
            if isinstance(task_id := m.additional_kwargs.get("ginno_background_task"), str):
                background_tools[tool_id] = task_id
            if m.status == "error":
                failed_tools.add(tool_id)
    # Citation ids (web|sN) resolve against the web_search outputs of the SAME
    # transcript — build the map once, apply to every sources block below.
    # Z.ai/GLM server-side searches have no ToolMessage: their synthesized
    # web_search tool blocks carry the `[sN] …` lines instead, so merge those
    # in from the same rendering the bubbles will show (ids stay consistent).
    glm_blocks = _glm_tool_blocks(messages)
    glm_seen: set[str] = set(seed.get("glm_seen") or ()) if seed else set()
    if seed and seed.get("glm_seen"):
        for _gid in seed["glm_seen"]:
            glm_blocks.pop(_gid, None)
    ref_map = _web_ref_map(results)
    if seed and seed.get("ref_map"):
        ref_map = {**seed["ref_map"], **ref_map}
    for _tb in glm_blocks.values():
        for _m in _WEB_RESULT_RE.finditer(_tb.get("content") or ""):
            ref_map[_m.group(1).lower()] = _m.group(2)

    ui: list[dict] = []
    acc: list[dict] | None = None
    recovery_turn: str | None = None
    acc_id: str | None = None
    # Real per-bubble attribution read from the agent_id tag that agent_node
    # writes into AIMessage.additional_kwargs (graph.py). A merged bubble spans
    # exactly one turn, so the first tagged message wins; the session-level
    # ``agent_id`` argument stays as the fallback for old, untagged sessions.
    acc_agent: str | None = None
    # turn-meta 对齐键（见 AIMessage 分支注释）：当前 bubble 内最后一条
    # AIMessage 的 id——turns.jsonl 的 message_id 用同一键匹配。
    acc_last_ai_id: str | None = None
    acc_source_ids: list[str] = []
    # AgentTeam 回帖标记（agent-team-design.md §5.2 要点 2）：成员产出写回主会话
    # 时带 ``ginno_team_reply`` kw，序列化到 bubble 上让前端渲染成**回帖卡**
    # （带头像、可折叠、点「展开全文」跳成员工作台），而不是普通 assistant 气泡。
    acc_team_reply: dict | None = None
    # De-dupe generated-image blocks within a merged bubble (they can arrive via
    # the ginno_images anchor on several AIMessages and/or the bash tool marker).
    # Blocks accumulate separately and are appended at the bubble's end so the
    # pictures render after the turn's prose/tool blocks regardless of which
    # step produced them.
    acc_imgs: set[str] = set()
    acc_img_blocks: list[dict] = []
    # Steer bands awaiting an assistant step to attach to (see the steered
    # HumanMessage branch below): a band that lands before the turn's first
    # AIMessage would otherwise have to render as a standalone row, and the live
    # view (which inserts the band into the bubble it is already streaming into)
    # would then diverge from the replay. One GROUP per steered message — the
    # band plus its attachment chips/gallery — so a standalone row stays one
    # message even when a turn absorbed several.
    pending_bands: list[list[dict]] = []

    def flush_assistant() -> None:
        nonlocal acc, acc_id, acc_agent, acc_imgs, acc_img_blocks, acc_team_reply, acc_last_ai_id
        if acc:
            # A turn can produce the same ref twice — a real attach_ref call
            # plus the XML tag models sometimes write into the answer — and
            # the steps of one turn merge into one bubble, so dedupe here.
            _seen_refs: set[tuple] = set()
            _deduped: list[dict] = []
            for b in acc:
                if b.get("kind") == "ref":
                    key = (b.get("refKind"), b.get("name"), b.get("refId"))
                    if key in _seen_refs:
                        continue
                    _seen_refs.add(key)
                _deduped.append(b)
            acc = _deduped
            if acc_img_blocks:
                acc.extend(acc_img_blocks)
            # turn-meta（turn 右下角耗时+token）：turns.jsonl 按 message_id 精确
            # 对齐（engine 收尾写入；对不上就不显示——老会话/工具轮无 meta）。
            _tm = _turn_metas.get(acc_last_ai_id or "")
            if _tm:
                resolved = _tm.get("sources")
                if isinstance(resolved, list) and resolved:
                    acc = [block for block in acc if block.get("kind") != "sources"]
                    acc.append({"kind": "sources", "items": _resolve_source_items(resolved, ref_map)})
                # 2026-12-12 起新增：contextTokens 是回合末上下文，
                # inputTokens 保持为累计输入。老 turns.jsonl 没有这些键——
                # 缺席的键不下发（不发 null），前端按「只有累计值」显示。
                acc.append(
                    {
                        "kind": "turn_meta",
                        **{
                            k: v
                            for k, v in (
                                ("elapsedS", _tm.get("elapsed_s")),
                                ("inputTokens", _tm.get("input_tokens")),
                                ("outputTokens", _tm.get("output_tokens")),
                                ("contextTokens", _tm.get("context_tokens")),
                                ("calls", _tm.get("calls")),
                                ("cacheCreationTokens", _tm.get("cache_creation_tokens")),
                                ("cacheReadTokens", _tm.get("cache_read_tokens")),
                                ("reasoningTokens", _tm.get("reasoning_tokens")),
                            )
                            if v is not None
                        },
                    }
                )
            bubble = {"id": acc_id, "role": "assistant", "agentId": acc_agent or agent_id, "blocks": acc}
            if recovery_turn:
                bubble["turnId"] = recovery_turn
            if acc_team_reply:
                bubble["teamReply"] = acc_team_reply
            if message_aliases is not None:
                message_aliases.update(dict.fromkeys(acc_source_ids, (len(ui), None)))
                for index, block in enumerate(acc):
                    source_id = block.pop("_code_mode_message_id", None)
                    if not source_id and block.get("kind") == "tool" and "codeMode" not in block:
                        source_id = tool_message_ids.get(block.get("id"))
                    if source_id:
                        message_aliases[source_id] = (len(ui), index)
            ui.append(bubble)
        acc_source_ids.clear()
        acc = None
        acc_id = None
        acc_agent = None
        acc_team_reply = None
        acc_imgs = set()
        acc_img_blocks = []
        acc_last_ai_id = None

    # 运行中 turn 的悬挂工具调用（2026-12-19「刷新后看不到运行中命令」事故）：
    # checkpoint 在 agent_node 结束即落盘，工具仍在执行时 ToolMessage 还不存在，
    # 旧版把它输出成 pending=false + 空内容——刷新后正在跑的命令显示为已结束。
    # 悬挂调用只可能位于 transcript 的最后一条对话消息（带 tool_calls 的
    # AIMessage，其后没有新的用户/助手消息），且仅当本会话 turn 此刻确实在跑；
    # 崩溃遗留、或已被后续消息越过的悬挂调用保持非 pending。
    last_tool_call_index = max(
        (
            i
            for i, msg in enumerate(messages)
            if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None)
        ),
        default=-1,
    )
    last_dialogue_index = max(
        (i for i, msg in enumerate(messages) if isinstance(msg, (AIMessage, HumanMessage))),
        default=-1,
    )
    live_inflight = (
        last_tool_call_index >= 0
        and last_tool_call_index == last_dialogue_index
        and bool(session_id)
        and session_id in _live_turn_ids()
    )

    message_index = -1

    def start_turn() -> None:
        nonlocal recovery_turn
        flush_assistant()
        recovery_turn = None
        if turn_starts is not None:
            turn_starts.add(len(ui))
        if turn_start_messages is not None:
            turn_start_messages.append((message_index, len(ui)))
        if turn_contexts is not None:
            turn_contexts.append((message_index, set(glm_seen)))

    for message_index, m in enumerate(messages):
        if isinstance(m, HumanMessage):
            content_raw = getattr(m, "content", "")
            # Old idle batches only stamped the last event. The legacy
            # renderer needs the original headers to recover every receipt.
            if (
                m.additional_kwargs.get("ginno_task_event")
                and isinstance(content_raw, str)
                and re.match(r"^(?:[2-9]|[1-9]\d+) background task events arrived:\n\n", content_raw)
            ):
                start_turn()
                ui.append({
                    "id": m.id, "role": "user", "blocks": [{"kind": "text", "text": content_raw}],
                })
                continue
            # Mid-turn steered message (docs/steering-design.md §3.5): a REAL user
            # message — never folded into a context row — but it must not break
            # the assistant bubble either. One turn is ONE bubble, and the
            # injection point renders as a full-width band inside it (§4.2/§4.3),
            # so the band joins the open accumulator instead of flushing it.
            trace_id = m.response_metadata.get("ginno_original_turn_id") or m.id
            kwargs = m.additional_kwargs
            steer_kw = kwargs.get("ginno_steer")
            # runtime 注入的子代理结果也带 ginno_steer（steer_messages 合并），
            # 但它该折结果卡而非 steer 带——先于 steer 分支检查（契约 3）。
            if kwargs.get("ginno_subagent_result"):
                cards = _return_envelope_blocks(content_raw)
                if cards:
                    # Mid-turn reports sit between the steps that surround the injection.
                    # Only a wake-up envelope starts a separate assistant turn.
                    if steer_kw and acc is not None and all(
                        card["kind"] in {"subagent_result", "plan_update"} for card in cards
                    ):
                        acc.extend(cards)
                        continue
                    start_turn()
                    pending_bands.append(cards)
                    continue
            # 后台任务事件注入（background-tasks-design §5/评审决策 4）：合成
            # 消息是模型侧输入——UI 只出一个极薄的 task_event 标记块，前端按
            # taskId 折进同 transcript 里 bg_run 的常驻卡片；找不到卡片（很老
            # 的历史/卡片被清）时兜底渲染一行完成带。先于 steer 分支（steer
            # 路径注入的消息同时带 ginno_steer 戳）。
            task_blocks = _task_event_blocks(kwargs)
            if task_blocks:
                # 回执是**新 turn 的触发器**（bg 完成→新 turn），live 视图里
                # 下一段流式在新气泡里跑——回放必须先 flush 上一泡，否则把
                # 新 turn 的内容焊进旧气泡（2026-11-18 实锤：[task finished]
                # 后的 PR 合并 turn 焊进上一 turn，111 块巨无霸）。flush 后
                # pending_bands 让回执挂到新气泡头部。
                start_turn()
                # A notification-only receipt has no resume turn. Older compacted
                # snapshots may only retain a keep_ ID and the recovery marker.
                marker = kwargs.get("ginno_lastwords")
                if (task_blocks[0]["ev"] == "lastwords" and isinstance(trace_id, str)
                        and (trace_id.startswith("lw-") or (
                            trace_id.startswith("keep_") and isinstance(marker, dict)
                            and marker.get("recovery_id")
                        ))):
                    recovery_turn = trace_id
                    if trace_id.startswith("keep_"):
                        task_blocks[0]["legacyResume"] = True
                pending_bands.append(task_blocks)
                continue
            if steer_kw:
                group = _steer_band_blocks(content_raw, steer_kw)
                if acc is not None:
                    acc.extend(group)
                else:
                    pending_bands.append(group)
                continue
            # WorldState scaffolding messages (plan C2/E3/E4/B1): render the
            # user-facing ones as centered "context" rows (chips in the
            # transcript); hide the per-turn context bundle entirely — it is
            # model scaffolding, not conversation.
            if isinstance(content_raw, str) and (
                content_raw.startswith(ALL_CONTEXT_PREFIXES)
                or content_raw.startswith(LEGACY_WS_UPDATE_MARKERS)
            ):
                if content_raw.startswith(TURN_CONTEXT_PREFIX):
                    continue
                update_display = None
                if content_raw.startswith((UPDATE_MSG_PREFIX, *LEGACY_WS_UPDATE_MARKERS)):
                    update_display, _ = partition_update(content_raw.removeprefix(UPDATE_MSG_PREFIX))
                    if not update_display:
                        continue
                flush_assistant()
                # Goal steering messages (continuation / objective-updated) fold
                # into a SHORT centered row — the full prompt is model
                # scaffolding, not conversation (goal-design.md §4.3.2). The E3
                # summary and E4 re-injection follow the same contract: one
                # short row, never the raw machine prefix + full body.
                if content_raw.startswith(GOAL_CONTEXT_PREFIX):
                    display = goal_context_row(content_raw)
                    row_key: str | None = None
                    row_params: dict = {}
                elif content_raw.startswith((SUMMARY_MSG_PREFIX, MID_COMPACT_PREFIX)):
                    display, row_key, row_params = summary_row_parts(content_raw)
                elif content_raw.startswith(REINJECT_MSG_PREFIX):
                    display, row_key, row_params = reinject_row_parts(content_raw)
                else:
                    # The update prefix is a machine marker — never show it.
                    display = update_display if update_display is not None else content_raw
                    row_key = None
                    row_params = {}
                row_block: dict = {"kind": "context", "text": display}
                # Event contract (i18n-design.md §3): key + params ride the
                # block so replay renders localized; text stays the English
                # fallback so old clients / missing keys degrade gracefully.
                if row_key:
                    row_block["i18n_key"] = row_key
                    row_block["params"] = row_params
                ui.append(
                    {
                        "id": getattr(m, "id", None),
                        "role": "system",
                        "blocks": [row_block],
                    }
                )
                continue
            start_turn()
            blocks = _human_ui_blocks(content_raw)
            image_names = m.additional_kwargs.get("ginno_image_names")
            if isinstance(image_names, list):
                images = (block for block in blocks if block["kind"] == "image")
                for block, name in zip(images, image_names):
                    if isinstance(name, str) and name:
                        block["name"] = name
            if attached_files and not ui:
                # first user bubble carries the turn's file chips
                file_blocks = [
                    {
                        "kind": "file",
                        "fileId": f.get("id"),
                        "name": f.get("name"),
                        "path": f.get("path"),
                        "fileKind": f.get("kind"),
                    }
                    for f in attached_files
                ]
                blocks = file_blocks + blocks
            if blocks:
                _ub: dict = {"id": getattr(m, "id", None), "role": "user", "blocks": blocks, "turnId": trace_id}
                _td = (getattr(m, "additional_kwargs", None) or {}).get("ginno_team_delivery")
                if isinstance(_td, dict):
                    _ub.update(_team_receipt_ui(_td))
                ui.append(_ub)
        elif isinstance(m, AIMessage):
            if acc is None:
                acc = []
                acc_id = getattr(m, "id", None)
                # Steer bands absorbed before this step lead the bubble.
                if pending_bands:
                    for _group in pending_bands:
                        acc.extend(_group)
                    pending_bands.clear()
            # turn-meta 对齐键：bubble 内最后一条 AIMessage 的 id（engine 收尾
            # 写 turns.jsonl 用的同一键）。flush 时据此附加耗时+token 小字块。
            if getattr(m, "id", None):
                acc_last_ai_id = m.id
                if message_aliases is not None:
                    acc_source_ids.append(m.id)
            if acc_agent is None:
                acc_agent = (getattr(m, "additional_kwargs", None) or {}).get("agent_id")
            if acc_team_reply is None:
                acc_team_reply = (getattr(m, "additional_kwargs", None) or {}).get(
                    "ginno_team_reply"
                )
            step = list(_ai_content_blocks(getattr(m, "content", ""), glm_blocks))
            # The gateway replays a turn's server_tool_use blocks — and the
            # narration that names the same calls — on every continuation
            # request: show each synthesized bubble/card once. Widget blocks
            # carry their gateway id as ``renderId``.
            for blk in step:
                gid = blk.get("id") if blk.get("kind") == "tool" else blk.get("renderId")
                if gid in glm_blocks:
                    glm_blocks.pop(gid)
                    glm_seen.add(gid)
            # Resolve `web|sN` citation ids to URLs (from web_search outputs)
            # so the 来源 card is clickable on history replay.
            for blk in step:
                if blk.get("kind") == "sources" and blk.get("items"):
                    blk["items"] = _resolve_source_items(blk["items"], ref_map)
            request_id = responses_request_id(m, fallback_id=f"history-{message_index}")
            parts = responses_reasoning_parts(m, request_id=request_id)
            if parts:
                visible_parts = [part for part in parts if part["text"].strip()]
                if visible_parts:
                    step.insert(0, {"kind": "reasoning_summary", "requestId": request_id, "parts": visible_parts})
            else:
                reasoning = (getattr(m, "additional_kwargs", None) or {}).get("reasoning_content")
                if reasoning:
                    step.insert(0, {"kind": "thinking", "text": reasoning})
            for tc in getattr(m, "tool_calls", None) or []:
                nm = tc.get("name")
                args = tc.get("args") or {}
                tid = tc.get("id")
                res = results.get(tid, "")
                if record := code_mode_records.get((message_index, tid)):
                    header, result = record
                    block = {
                        "kind": "tool", "id": tid, "name": nm,
                        "executionMode": "code_mode", "codeMode": header,
                        "content": _code_mode_result_for_ui(_tool_content_str(result.content)) if result else "",
                        "pending": result is None,
                    }
                    if result is not None and result.status == "error":
                        block["failed"] = True
                    if message_aliases is not None and result is not None and result.id:
                        block["_code_mode_message_id"] = result.id
                    step.append(block)
                elif nm == "render_widget":
                    ev = widget_event(args, tid)
                    step.append({
                        "kind": "widget",
                        "widgetKind": ev["kind"],
                        "data": ev["data"],
                        "renderId": ev["render_id"],
                    })
                elif nm == "attach_ref":
                    step.append({
                        "kind": "ref",
                        "refKind": args.get("kind", "file"),
                        "name": args.get("name", ""),
                        "refId": args.get("ref_id", ""),
                    })
                elif nm in WORKFLOW_TOOL_NAMES:
                    rid = _run_id_in(res)
                    run = (RUN_CACHE.get(rid) if rid else None) or (wf_store.get_run(rid) if rid else None)
                    if run:
                        step.append({"kind": "workflow", "run": run})
                    else:
                        step.append({
                            "kind": "tool", "id": tid, "name": nm, "content": res,
                            "pending": False, "argsPreview": _tool_args_preview(nm, args),
                        })
                elif nm == "ask_user" and (_qb := _question_block(tid, args, res)):
                    # The question card IS the UI for this call — but only for
                    # a call that actually parked or returned a receipt;
                    # _question_block returns None for an error result, which
                    # falls through to the ordinary tool bubble below.
                    step.append(_qb)
                elif nm in ARTIFACT_TOOL_NAMES or nm in RENDER_TOOL_NAMES:
                    pass  # silent / already handled above
                else:
                    failed = tid in failed_tools
                    receipt = receipts.get(tid)
                    preview = {}
                    if nm in ("edit_file", "write_file", "bash", *BROWSER_TOOL_NAMES, *snapshot_tools):
                        result = matched_results.get((message_index, tid))
                        if result and result.name and result.name != nm:
                            result = None
                        res = _tool_content_str(result.content) if result else ""
                        failed = bool(result and result.status == "error")
                        receipt = message_evidence(result)
                        if nm in snapshot_tools and (info := summary(result)):
                            preview["snapshot"] = info
                    if nm in ("edit_file", "write_file"):
                        # Only legacy results without an action artifact may
                        # use the old display strings. Never infer evidence.
                        show_preview = receipt.get("verified") is True
                        if result and result.artifact is None:
                            first_line = res.partition("\n")[0].rstrip("\r")
                            if nm == "edit_file":
                                show_preview = first_line in ("ok", "Edited.")
                            else:
                                show_preview = first_line.startswith("wrote ")
                        if not failed and show_preview:
                            preview = _replay_edit_diff(nm, args, project_slug, session_id)
                    step.append({
                        "kind": "tool", "id": tid, "name": nm, "content": res,
                        "pending": (
                            live_inflight
                            and message_index == last_tool_call_index
                            and tid not in results
                        ),
                        "argsPreview": _tool_args_preview(nm, args),
                        **({"failed": True} if failed else {}),
                        **({"evidence": receipt} if receipt else {}),
                        **({"backgroundTaskId": background_tools[tid]} if tid in background_tools else {}),
                        **({"mcpApp": app_results[tid]} if tid in app_results else {}),
                        **preview,
                    })
                    # Fallback path for code-generated images: if the turn ended
                    # before agent_node could lift the bash marker into
                    # additional_kwargs (crash/interrupt), the persisted
                    # ToolMessage still carries it — surface the pictures here.
                    for blk in _gen_image_blocks(
                        parse_images_marker(raw_results.get(tid, "")),
                        project_slug, session_id, acc_imgs,
                    ):
                        acc_img_blocks.append(blk)
            # Durable anchor: agent_node lifts this turn's bash-generated image
            # paths into additional_kwargs["ginno_images"] (survives microcompact,
            # which clears old ToolMessage bodies). Resolve them to image blocks.
            gi = (getattr(m, "additional_kwargs", None) or {}).get("ginno_images")
            if isinstance(gi, list):
                for blk in _gen_image_blocks(gi, project_slug, session_id, acc_imgs):
                    acc_img_blocks.append(blk)
            acc.extend(step)
        # ToolMessage: folded into the tool blocks above
    # A steer band no assistant step ever followed (the transcript ends on it):
    # render it as its own full-width row rather than dropping the user's words.
    for group in pending_bands:
        ui.append({"id": None, "role": "user", "blocks": group})
    pending_bands.clear()
    flush_assistant()
    if context_out is not None:
        context_out["ref_map"] = ref_map
        context_out["glm_seen"] = glm_seen
    return ui
