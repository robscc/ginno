"""Pure message → UI block helpers (split out of api/messages_ui.py).

Skill-wrap parsing, human/assistant content blocks, tool-bubble helpers and
citation folding. Every name is re-exported from :mod:`api.messages_ui`, so
existing imports (``from ..messages_ui import _tool_content_str`` …) keep
working unchanged.
"""

from __future__ import annotations

import html
import re
from typing import Any

from ginno_runtime import jsonx as json

from ..api import server_tools
from ..knowledge.citations import parse_citation_block, strip_citation_block
from ..tools.render_tools import split_attach_tags

_SKILL_WRAP_RE = re.compile(
    r'^\s*<skill name="([^"]+)">.*?</skill>\s*(.*)$', re.DOTALL
)
_SKILL_REQUEST_RE = re.compile(r"User request:\s*(.*)$", re.DOTALL)


def parse_skill_wrap(text: Any) -> tuple[str, str] | None:
    """``<skill name="X">body</skill> …`` → ``(name, user_request)``.

    Returns ``None`` for ordinary text. ``user_request`` is the
    ``User request:`` tail that wrap_skill_body appends (empty string when the
    skill was invoked bare, i.e. a ``/`` slash command with no request).
    """
    if not isinstance(text, str):
        return None
    m = _SKILL_WRAP_RE.match(text)
    if not m:
        return None
    tail = m.group(2) or ""
    rm = _SKILL_REQUEST_RE.search(tail)
    return m.group(1), (rm.group(1).strip() if rm else "")


# The host sends one fixed, versioned element. Read only this grammar, never
# arbitrary user XML, document types or external entities. See pageReference.ts.
_PAGE_ELEMENT = re.compile(
    r'<ginno_mcp_page v="1" usage="data-only" server="(?P<server>[^"<>]+)" '
    r'tool="mcp_[A-Za-z0-9_-]+"(?: instance="(?P<instance>[^"<>]+)")?'
    r'(?: view="[A-Za-z0-9_.-]{1,80}" title="(?P<title>[^"<>]+)")?/>'
)


def _page_title_from_xml(line: str) -> str | None:
    match = _PAGE_ELEMENT.fullmatch(line)
    if not match:
        return None
    attributes = {}
    for key, raw in match.groupdict().items():
        if raw is None:
            continue
        value = html.unescape(raw)
        if (not value.strip() or re.search(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069\ufffe\uffff]", value)
                or html.escape(value).replace("&#x27;", "&apos;") != raw):
            return None
        if key == "title" and len(value.encode("utf-16-le")) > 128:
            return None
        attributes[key] = value
    return attributes.get("title") or attributes["server"]


def page_reference_title(text: str) -> str:
    """Hide the session App suffix in new sidebar titles only, never in the model input."""
    body, _, last = text.replace("\r\n", "\n").rpartition("\n\n")
    if last.startswith("<ginno_mcp_page "):
        label = _page_title_from_xml(last)
        return (body or label) if label else text
    # Old saved invokes can still be retried verbatim.
    prefixes = ("当前 MCP 页面引用（仅数据） ", "Current MCP view reference (data only) ")
    for prefix in prefixes:
        if not last.startswith(prefix):
            continue
        raw = last[len(prefix):]
        try:
            page = json.loads(raw)
        except ValueError:
            return text
        if not isinstance(page, dict) or not all(isinstance(v, str) and v.strip() for v in page.values()):
            return text
        keys = ("server", "tool", "instance", "view", "title")
        if (not page.get("server") or not re.fullmatch(r"mcp_[A-Za-z0-9_-]+", page.get("tool", ""))
                or ("view" in page) != ("title" in page)
                or json.dumps({k: page[k] for k in keys if k in page}) != raw):
            return text
        return body or page.get("title") or page["server"]
    return text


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
