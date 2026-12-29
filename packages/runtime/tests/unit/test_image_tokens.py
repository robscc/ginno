"""Image token accounting (2026-12-29): header parser + resolution-based estimate.

Covers:
* zero-dependency dimension sniffing for PNG / JPEG / GIF / WebP (VP8, VP8L,
  VP8X) from just the header bytes, and None on garbage;
* provider block shapes (OpenAI image_url data URL / Anthropic base64 source /
  raw data field) → dimensions; remote URLs & corrupt base64 → fallback;
* ``estimate_message_tokens`` / ``estimate_messages_tokens`` charge image
  blocks by ``ceil(w*h / VISUAL_PIXELS_PER_TOKEN)`` (never 0) and only bill
  the last IMAGE_KEEP_TURNS turns (mirroring strip_old_images);
* ``image_token_summary`` returns the panel accounting.
"""

from __future__ import annotations

import base64
import struct

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import image_header
from ginno_runtime.tokens import (
    IMAGE_FALLBACK_TOKENS,
    VISUAL_PIXELS_PER_TOKEN,
    estimate_image_tokens,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_text_tokens,
    image_token_summary,
)

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# header fixtures (minimal headers — no real pixel data needed)
# --------------------------------------------------------------------------- #
def _png(w: int, h: int) -> bytes:
    ihdr = struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00" * 8


def _gif(w: int, h: int, version: bytes = b"GIF89a") -> bytes:
    return version + struct.pack("<HH", w, h) + b"\x00\x00\x00"


def _jpeg(w: int, h: int, *, with_app0: bool = True) -> bytes:
    out = b"\xff\xd8"
    if with_app0:
        app0 = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        out += b"\xff\xe0" + struct.pack(">H", len(app0) + 2) + app0
    sof = b"\x08" + struct.pack(">HH", h, w) + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    out += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    return out + b"\xff\xda" + b"\x00\x02"


def _webp_vp8(w: int, h: int) -> bytes:
    payload = b"\x10\x02\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", w, h) + b"\x00" * 8
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8 " + struct.pack("<I", len(payload)) + payload


def _webp_vp8l(w: int, h: int) -> bytes:
    bits = (w - 1) | ((h - 1) << 14)
    payload = b"\x2f" + struct.pack("<I", bits) + b"\x00" * 8
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload


def _webp_vp8x(w: int, h: int) -> bytes:
    payload = b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


def _data_url(raw: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def _img_block(raw: bytes, w: int, h: int) -> dict:
    """OpenAI-style image block whose data URL says (w,h) via a PNG header."""
    return {"type": "image_url", "image_url": {"url": _data_url(_png(w, h))}}


# --------------------------------------------------------------------------- #
# header parser
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw,expected",
    [
        (_png(800, 600), (800, 600)),
        (_png(3840, 2160), (3840, 2160)),
        (_gif(320, 240), (320, 240)),
        (_gif(64, 32, b"GIF87a"), (64, 32)),
        (_jpeg(1024, 768), (1024, 768)),
        (_jpeg(4000, 3000, with_app0=False), (4000, 3000)),
        (_webp_vp8(640, 480), (640, 480)),
        (_webp_vp8l(128, 96), (128, 96)),
        (_webp_vp8x(2560, 1440), (2560, 1440)),
    ],
)
def test_header_parser_reads_dimensions_for_four_formats(raw, expected):
    assert image_header.image_dimensions(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [b"", b"\x89PNG", b"GIF8", b"\xff\xd8\xff", b"RIFF\x00\x00\x00\x00WEBP", b"not an image", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32],
)
def test_header_parser_returns_none_on_garbage(raw):
    assert image_header.image_dimensions(raw) is None


def test_dimensions_from_provider_blocks_and_fallbacks():
    png_url = _data_url(_png(1000, 500))
    assert image_header.dimensions_from_image_block(
        {"type": "image_url", "image_url": {"url": png_url}}
    ) == (1000, 500)
    # Anthropic base64 source
    assert image_header.dimensions_from_image_block(
        {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.b64encode(_jpeg(600, 400)).decode(),
            },
        }
    ) == (600, 400)
    # Anthropic url source carrying a data URL
    assert image_header.dimensions_from_image_block(
        {"type": "image", "source": {"type": "url", "url": _data_url(_gif(48, 48))}}
    ) == (48, 48)
    # raw data field
    assert image_header.dimensions_from_image_block(
        {"type": "image", "data": base64.b64encode(_webp_vp8x(300, 200)).decode()}
    ) == (300, 200)
    # remote URL / corrupt base64 / wrong shape / missing → None (fallback)
    assert image_header.dimensions_from_image_block(
        {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}}
    ) is None
    assert image_header.dimensions_from_image_block(
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!!"}}
    ) is None
    assert image_header.dimensions_from_image_block({"type": "text", "text": "hi"}) is None
    assert image_header.dimensions_from_image_block(None) is None


# --------------------------------------------------------------------------- #
# token formula + message/messages integration
# --------------------------------------------------------------------------- #
def test_estimate_image_tokens_uses_patch_grid_formula():
    assert VISUAL_PIXELS_PER_TOKEN == 750
    assert estimate_image_tokens(100, 100) == 14  # ceil(10000/750)
    assert estimate_image_tokens(1500, 1500) == 3000
    assert estimate_image_tokens(1, 1) == 1
    assert estimate_image_tokens(0, 0) == IMAGE_FALLBACK_TOKENS
    # small thumbnail != 4K screenshot (old behaviour: both 0)
    assert estimate_image_tokens(100, 100) < estimate_image_tokens(3840, 2160)
    assert estimate_image_tokens(3840, 2160) == -(-3840 * 2160 // 750)


def test_estimate_message_tokens_bills_image_blocks_by_resolution():
    small = HumanMessage(content=[{"type": "text", "text": "看看"}, _img_block(b"", 100, 100)])
    big = HumanMessage(content=[{"type": "text", "text": "看看"}, _img_block(b"", 3840, 2160)])
    base = 4 + estimate_text_tokens("看看")
    assert estimate_message_tokens(small) == base + 14
    assert estimate_message_tokens(big) == base + -(-3840 * 2160 // 750)
    assert estimate_message_tokens(big) > estimate_message_tokens(small)

    # unparseable block → fixed fallback, never 0
    broken = HumanMessage(
        content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    )
    assert estimate_message_tokens(broken) == 4 + IMAGE_FALLBACK_TOKENS
    # include_images=False skips image billing (model-bound copy already stripped)
    assert estimate_message_tokens(small, include_images=False) == base


def test_estimate_messages_tokens_only_bills_last_two_turns_images():
    def turn(w: int, h: int, *, midturn: bool = False) -> HumanMessage:
        m = HumanMessage(content=[{"type": "text", "text": "看图"}, _img_block(b"", w, h)])
        if midturn:
            m.additional_kwargs["ginno_steer"] = {"steer_id": "s1"}
        return m

    t1 = turn(1000, 1000)
    a1 = AIMessage(content="ok")
    t2 = turn(1000, 1000)
    a2 = AIMessage(content="ok")
    t3 = turn(1000, 1000)
    # 3 user turns → only turns 2 & 3 are in the keep window (IMAGE_KEEP_TURNS=2)
    msgs = [t1, a1, t2, a2, t3]
    per_image = estimate_image_tokens(1000, 1000)
    total = estimate_messages_tokens(msgs)
    # compute the same messages with old image stripped → must match exactly
    stripped = [HumanMessage(content=[{"type": "text", "text": "看图"}]), a1, t2, a2, t3]
    assert total == estimate_messages_tokens(stripped)
    summary = image_token_summary(msgs)
    assert summary["count"] == 2 and summary["byResolution"] == 2 and summary["fallback"] == 0
    assert summary["tokens"] == 2 * per_image
    assert summary["pixelsPerToken"] == VISUAL_PIXELS_PER_TOKEN
    assert summary["fallbackTokens"] == IMAGE_FALLBACK_TOKENS


def test_estimate_messages_counts_tool_images_in_window_and_midturn_not_a_turn():
    img = _img_block(b"", 800, 600)
    t1 = HumanMessage(content=[{"type": "text", "text": "first"}, img])
    t2 = HumanMessage(content=[{"type": "text", "text": "second"}, img])
    # mid-turn injected HumanMessage does not count as a turn boundary
    steered = HumanMessage(content=[{"type": "text", "text": "插话"}, img])
    steered.additional_kwargs["ginno_steer"] = {"steer_id": "s1"}
    tool_img = ToolMessage(content=[{"type": "text", "text": "shot"}, img], tool_call_id="c1")
    # real turns: t1, t2, t3 → keep window starts at t2. The steered message
    # sits after t2 and must NOT count as a turn boundary (counting it would
    # shift the window to start at steered and drop t2's image).
    t3 = HumanMessage(content=[{"type": "text", "text": "third"}, img])
    msgs = [t1, t2, steered, t3, tool_img]
    summary = image_token_summary(msgs)
    # keep window starts at t2 (idx 1: t1's image is stripped); t2, steered,
    # t3 and the tool screenshot all stay → 4 images. Counting the injected
    # message as a turn boundary would start the window at steered instead
    # and silently drop t2's image (count 3).
    assert summary["count"] == 4
    assert summary["tokens"] == 4 * estimate_image_tokens(800, 600)


def test_image_token_summary_reports_fallback_for_unparsed_blocks():
    good = HumanMessage(content=[_img_block(b"", 600, 600)])
    bad = HumanMessage(
        content=[{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]
    )
    summary = image_token_summary([good, bad])
    assert summary["count"] == 2
    assert summary["byResolution"] == 1 and summary["fallback"] == 1
    assert summary["tokens"] == estimate_image_tokens(600, 600) + IMAGE_FALLBACK_TOKENS
