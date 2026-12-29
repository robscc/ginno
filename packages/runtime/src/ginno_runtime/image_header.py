"""Image dimension sniffing from the file header (zero dependencies).

``tokens.py`` charges image blocks by their real pixel area (see
``VISUAL_PIXELS_PER_TOKEN``), so it needs ``(width, height)`` for PNG / JPEG /
GIF / WebP without decoding the whole image. Parsing stops after the first
few hundred bytes the header needs; nothing is ever decoded or written.

Sources of the image bytes handled here (mirroring the block shapes the
provider adapters produce):

* OpenAI style ``{"type": "image_url", "image_url": {"url": "data:...;base64,..."}}``
* Anthropic style ``{"type": "image", "source": {"type": "base64", "data": "..."}}``
  (also ``source.type == "url"`` with a data URL)
* blocks carrying raw base64 in ``data`` (``{"type": "image", "data": "..."}``)

Remote URLs and local file paths are intentionally NOT fetched/read here —
this module only inspects bytes already present in the message/payload.
Anything unparseable returns ``None`` and the caller falls back to the fixed
constant.
"""

from __future__ import annotations

import base64
from typing import Any

# Enough base64 characters to cover any realistic image header (JPEG SOF can
# sit behind EXIF/ICC segments tens of KB in; 256K chars ≈ 192 KB decoded).
_HEADER_B64_CHARS = 256 * 1024
# Sanity ceiling for header dimensions (rejects corrupt / hostile headers).
_MAX_DIMENSION = 65535

_SOF_MARKERS = frozenset(
    (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
)


def _valid(w: int, h: int) -> tuple[int, int] | None:
    if 0 < w <= _MAX_DIMENSION and 0 < h <= _MAX_DIMENSION:
        return (w, h)
    return None


def _png(data: bytes) -> tuple[int, int] | None:
    # 8-byte signature + IHDR chunk header (len 4, type 4) + width/height 4+4.
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    w = int.from_bytes(data[16:20], "big")
    h = int.from_bytes(data[20:24], "big")
    return _valid(w, h)


def _gif(data: bytes) -> tuple[int, int] | None:
    if len(data) < 10 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    w = int.from_bytes(data[6:8], "little")
    h = int.from_bytes(data[8:10], "little")
    return _valid(w, h)


def _jpeg(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i + 1 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue  # standalone markers (no length field)
        if marker == 0xDA:
            return None  # start of scan: no SOF seen
        if i + 2 > n:
            return None
        seg_len = int.from_bytes(data[i : i + 2], "big")
        if seg_len < 2:
            return None
        if marker in _SOF_MARKERS:
            # segment payload: precision(1) height(2) width(2)
            if i + 7 > n:
                return None
            h = int.from_bytes(data[i + 3 : i + 5], "big")
            w = int.from_bytes(data[i + 5 : i + 7], "big")
            return _valid(w, h)
        i += seg_len
    return None


def _webp(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    fourcc = data[12:16]
    payload = data[20:]
    if fourcc == b"VP8 ":
        # lossy: frame tag(3) start code(3) width(2) height(2), 14-bit dims
        if len(payload) < 10 or payload[3:6] != b"\x9d\x01\x2a":
            return None
        w = int.from_bytes(payload[6:8], "little") & 0x3FFF
        h = int.from_bytes(payload[8:10], "little") & 0x3FFF
        return _valid(w, h)
    if fourcc == b"VP8L":
        # lossless: signature 0x2f then 4 bytes packing (w-1):14, (h-1):14
        if len(payload) < 5 or payload[0] != 0x2F:
            return None
        bits = int.from_bytes(payload[1:5], "little")
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return _valid(w, h)
    if fourcc == b"VP8X":
        # extended: flags(1)+reserved(3), canvas w-1 (3 LE), h-1 (3 LE)
        if len(payload) < 10:
            return None
        w = int.from_bytes(payload[4:7], "little") + 1
        h = int.from_bytes(payload[7:10], "little") + 1
        return _valid(w, h)
    return None


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """``(width, height)`` from PNG/JPEG/GIF/WebP header bytes, else None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
        return None
    b = bytes(data)
    return _png(b) or _gif(b) or _jpeg(b) or _webp(b)


def _decode_b64_prefix(s: str) -> bytes:
    text = "".join(s.split())  # data URLs in the wild may carry line breaks
    n = min(len(text), _HEADER_B64_CHARS)
    n -= n % 4
    if n <= 0:
        return b""
    try:
        return base64.b64decode(text[:n], validate=False)
    except Exception:  # noqa: BLE001 — malformed base64 just falls back
        return b""


def _bytes_from_url(url: Any) -> bytes | None:
    if not isinstance(url, str):
        return None
    if not url.startswith("data:"):
        return None  # remote/local paths are not fetched
    head, sep, body = url[5:].partition(",")
    if not sep:
        return None
    if ";base64" not in head:
        return None
    return _decode_b64_prefix(body)


def dimensions_from_image_block(block: Any) -> tuple[int, int] | None:
    """``(width, height)`` for one provider image block, else None.

    Handles OpenAI ``image_url`` and Anthropic ``image``/``source`` shapes plus
    a raw base64 ``data`` field. Anything else → None (caller uses fallback).
    """
    if not isinstance(block, dict):
        return None
    btype = block.get("type")
    if btype not in ("image_url", "image"):
        return None
    raw: bytes | None = None
    iu = block.get("image_url")
    if isinstance(iu, dict):
        raw = _bytes_from_url(iu.get("url"))
    elif isinstance(iu, str):
        raw = _bytes_from_url(iu)
    if raw is None:
        src = block.get("source")
        if isinstance(src, dict):
            if src.get("type") == "url":
                raw = _bytes_from_url(src.get("url"))
            elif src.get("data"):
                raw = _decode_b64_prefix(str(src.get("data")))
        elif isinstance(src, str):
            raw = _bytes_from_url(src)
    if raw is None and isinstance(block.get("data"), str):
        raw = _decode_b64_prefix(block["data"])
    if raw is None:
        return None
    return image_dimensions(raw)
