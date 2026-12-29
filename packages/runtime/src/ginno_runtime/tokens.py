"""Token estimation (plan E1).

Local heuristic used for compaction thresholds and budget decisions between
turns. The ground truth is the provider's usage counters (see ``usage.py``);
this module only needs to be *monotonic and cheap*, not exact — Codex uses the
same bytes/4 rule of thumb for its local estimates.

Image blocks are billed by pixel area (``ceil(w*h / VISUAL_PIXELS_PER_TOKEN)``,
header-parsed with zero dependencies in ``image_header``); blocks whose header
cannot be parsed fall back to ``IMAGE_FALLBACK_TOKENS`` instead of counting 0.

CJK text is denser than the latin 4-bytes-per-token average, so CJK characters
count ~1.5 tokens each (conservative side: over-estimating triggers compaction
a little earlier, which is the safe direction).
"""

from __future__ import annotations

from typing import Any

from ginno_runtime import jsonx as json
from ginno_runtime import image_header

_BYTES_PER_TOKEN = 4
_CJK_TOKENS_PER_CHAR = 1.5

# Image budget (2026-12-29): an image block is charged by its real pixel area
# instead of 0. Formula mirrors the provider patch-grid approximation:
#   tokens = ceil(width * height / VISUAL_PIXELS_PER_TOKEN)
# (750 px²/token ≈ Anthropic's published "width*height/750" heuristic; a
# 100×100 thumbnail is 14 tokens, a 3840×2160 screenshot is ~11k).
# Unparseable / non-inline image blocks (remote URL, corrupt base64, unknown
# format) fall back to a fixed constant so the cost is never silently 0.
VISUAL_PIXELS_PER_TOKEN = 750
IMAGE_FALLBACK_TOKENS = 1600


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (
        0x4E00 <= o <= 0x9FFF  # CJK unified ideographs
        or 0x3400 <= o <= 0x4DBF  # extension A
        or 0x3040 <= o <= 0x30FF  # kana
        or 0xAC00 <= o <= 0xD7AF  # hangul
    )


def estimate_text_tokens(text: str) -> int:
    """Cheap token estimate for a text blob. Empty → 0."""
    if not text:
        return 0
    cjk = 0
    latin_chars = 0
    for ch in text:
        if _is_cjk(ch):
            cjk += 1
        else:
            latin_chars += 1
    # latin/other: approximate by char count (close to bytes for ASCII; mild
    # under-count for multi-byte accents is acceptable at this precision).
    return int(cjk * _CJK_TOKENS_PER_CHAR + latin_chars / _BYTES_PER_TOKEN) + 1


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                t = b.get("text") or b.get("thinking") or ""
                if t:
                    parts.append(t)
        return "\n".join(parts)
    return ""


def estimate_image_tokens(width: int, height: int) -> int:
    """Token cost for an image of ``width``×``height`` pixels (>= 1)."""
    pixels = max(0, int(width)) * max(0, int(height))
    if pixels <= 0:
        return IMAGE_FALLBACK_TOKENS
    return max(1, -(-pixels // VISUAL_PIXELS_PER_TOKEN))


def _content_image_stats(content: Any) -> tuple[int, int, int, int]:
    """(tokens, image_count, by_resolution, fallback) for one content list."""
    if not isinstance(content, list):
        return 0, 0, 0, 0
    tokens = 0
    count = 0
    resolved = 0
    fallback = 0
    for b in content:
        if not isinstance(b, dict) or b.get("type") not in ("image_url", "image"):
            continue
        count += 1
        dims = image_header.dimensions_from_image_block(b)
        if dims is not None:
            tokens += estimate_image_tokens(*dims)
            resolved += 1
        else:
            tokens += IMAGE_FALLBACK_TOKENS
            fallback += 1
    return tokens, count, resolved, fallback


def estimate_message_tokens(message: Any, *, include_images: bool = True) -> int:
    """Estimate one LangChain message's token cost (content + tool calls).

    Image blocks in a multimodal content list are charged by pixel area via
    :func:`estimate_image_tokens` (fixed fallback when the header cannot be
    parsed). Pass ``include_images=False`` when the caller knows the image
    was already stripped from the model-bound copy.
    """
    total = 4  # per-message role/format overhead
    content = getattr(message, "content", "")
    total += estimate_text_tokens(_content_text(content))
    if include_images:
        total += _content_image_stats(content)[0]
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        try:
            total += estimate_text_tokens(json.dumps(tool_calls, ensure_ascii=False, default=str))
        except Exception:
            total += 64
    return total


def _image_keep_from(messages: list[Any]) -> int:
    """Index from which images are actually sent to the model.

    Mirrors ``graph_messages.strip_old_images``: only the most recent
    ``IMAGE_KEEP_TURNS`` real user turns keep their image blocks (older ones
    are replaced by a text placeholder before the LLM call, and mid-turn
    injected HumanMessages do not count as turn boundaries). State messages
    keep every image for UI/time-travel, so the estimator must apply the same
    window or it would bill images the model never receives.
    """
    try:
        from .graph_messages import IMAGE_KEEP_TURNS, is_midturn_injected

        keep_turns = int(IMAGE_KEEP_TURNS)
        is_injected = is_midturn_injected
    except Exception:  # noqa: BLE001 — keep the estimator import-light
        keep_turns = 2

        def is_injected(m: Any) -> bool:
            kwargs = getattr(m, "additional_kwargs", None) or {}
            return bool(kwargs.get("ginno_steer") or kwargs.get("ginno_steer_context"))

    human_idx = [
        i
        for i, m in enumerate(messages)
        if getattr(m, "type", "") == "human" and not is_injected(m)
    ]
    if keep_turns <= 0 or not human_idx:
        return len(messages)
    return human_idx[-min(keep_turns, len(human_idx))]


def estimate_messages_tokens(messages: list[Any]) -> int:
    msgs = list(messages or [])
    keep_from = _image_keep_from(msgs)
    return sum(
        estimate_message_tokens(m, include_images=i >= keep_from)
        for i, m in enumerate(msgs)
    )


def image_token_summary(messages: list[Any]) -> dict:
    """Image accounting for the context panel (same window as the estimator).

    Returns ``{count, tokens, byResolution, fallback, fallbackTokens,
    pixelsPerToken}`` over the image blocks the model would actually receive.
    """
    msgs = list(messages or [])
    keep_from = _image_keep_from(msgs)
    tokens = 0
    count = 0
    resolved = 0
    fallback = 0
    for i, m in enumerate(msgs):
        if i < keep_from:
            continue
        t, c, r, f = _content_image_stats(getattr(m, "content", ""))
        tokens += t
        count += c
        resolved += r
        fallback += f
    return {
        "count": count,
        "tokens": tokens,
        "byResolution": resolved,
        "fallback": fallback,
        "fallbackTokens": IMAGE_FALLBACK_TOKENS,
        "pixelsPerToken": VISUAL_PIXELS_PER_TOKEN,
    }
