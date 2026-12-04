"""Deterministic, LLM-free compaction of oversized Code Mode results.

A cell whose final value exceeds ``MAX_RESULT`` used to fail with
``result_too_large`` and hand the summary work back to the model: one more
round trip for a mechanical job. This module shrinks the value on the host
instead, in the spirit of ``rtk``'s method registry: small named transforms
with an explicit loss/recovery contract, composed into chains by detected
format, lossless steps first, capping last.

Text chain (long string values): ``ansi`` -> ``progress`` -> ``dedup`` ->
``grep-group`` -> ``blob-elide``. Structure: as many WHOLE head+tail items as
fit (``items``), else every item with clipped strings (``strings``), else both
(``items+strings``); clipping is ``cap`` (head + tail, omitted count stated).

``toon`` tier (rtk's shape gate, ``toon.py``): a list of same-shaped flat rows
is encoded as a tab-separated TOON table — key names written once — and kept
only when it is smaller than the JSON. Lossless first: the whole table if it
fits; otherwise whole head+tail rows (a ``#`` line states the gap), chosen
over the JSON ``items`` tier only when it keeps more rows.

Contract:

* Values that already fit are returned byte-identical: no envelope, no marker.
* Nothing is invented: every byte is original text or a marker from a fixed
  vocabulary that states what was dropped.
* Every loss is recoverable: the interpreter snapshot keeps the variables, so
  the envelope's ``hint`` tells the model to slice them in the next cell.
* Pure functions over JSON-compatible values, stdlib only, no clock, no
  randomness: the same input and budget always produce the same text.
"""

from __future__ import annotations

import re

from .store import encode
from .toon import encode_rows, uniform_rows

ENVELOPE_KEY = "_ginno_truncated"
OMITTED_KEY = "_omitted"
MIN_STRING = 24
WHOLE_ITEMS_MIN = 8
TEXT_CHAIN_MIN = 40
_HINT = "Variables are saved; return a narrower slice next cell."

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_GREP_LINE = re.compile(r"^(.*?):(\d+):(.*)$")
_B64 = re.compile(r"[A-Za-z0-9+/]{120,}={0,2}")
_HEX = re.compile(r"\b[0-9a-fA-F]{120,}\b")


def _b64_blob(match: re.Match) -> str:
    """Elide only real base64: a run of one character class is prose, not a blob."""
    run = match.group()
    if not (any(c.isupper() for c in run) and any(c.islower() for c in run) and any(c.isdigit() for c in run)):
        return run
    return f"<base64 {len(run)} chars>"


def compact_result(value, max_bytes: int, max_chars: int = 0) -> str | None:
    """Return tool content for ``value`` fitting both budgets, or ``None``.

    ``max_chars`` of 0 means no character limit. ``None`` means even the
    smallest honest form does not fit; the caller then reports the limit.
    """
    text = encode(value)
    if _fits(text, max_bytes, max_chars):
        return text
    if isinstance(value, dict) and ENVELOPE_KEY in value or max_bytes <= 0:
        return None
    original_bytes = len(text.encode())
    methods: list[str] = []
    value = _prepare(value, methods)

    def probe(keep, limit, tier, prepared=None):
        stats: dict = {}
        body = prepared if prepared is not None else _render(value, keep, limit, stats)
        meta = {"original_bytes": original_bytes, "tier": tier, "methods": methods}
        if limit is not None:
            meta["string_limit"] = limit
        meta.update(stats)
        meta["hint"] = _HINT
        out = encode({ENVELOPE_KEY: meta, "result": body})
        return out if _fits(out, max_bytes, max_chars) else None

    def toon_probe(keep):
        """TOON table for the gated shape. Whole table only when smaller than the
        JSON (never worse); a window states the rows it kept and dropped."""
        body, window = encode_rows(value, keys, keep)
        if window is None and not len(body.encode()) < original_bytes:
            return None
        meta = {
            "original_bytes": original_bytes,
            "tier": "toon",
            "methods": [*methods, "toon"],
            "format": "toon",
            "rows": len(value),
            "columns": len(keys),
        }
        if window is not None:
            meta.update({"kept": list(window), "omitted_rows": len(value) - sum(window), "hint": _HINT})
        out = encode({ENVELOPE_KEY: meta, "result": body})
        return out if _fits(out, max_bytes, max_chars) else None

    if methods and (out := probe(None, None, "text", prepared=value)) is not None:
        return out
    n = len(value) if isinstance(value, (list, dict)) else 0
    keeps = list(range(2, n + 1))

    keys = uniform_rows(value)
    if keys is not None:
        if (out := toon_probe(None)) is not None:
            return out
    whole = None
    if isinstance(value, list) and n > 2:
        whole = _largest(keeps, lambda k: probe(k, None, "items"))
        if keys is not None:
            # Two lossy candidates: keep whichever keeps more whole rows.
            tabular = _largest(keeps, toon_probe)
            if tabular is not None and (whole is None or tabular > whole):
                return toon_probe(tabular)
        if whole is not None and whole >= WHOLE_ITEMS_MIN:
            return probe(whole, None, "items")
    longest = max((len(s) for s in _strings(value)), default=0)
    ladder = sorted({len(s) for s in _strings(value) if len(s) > MIN_STRING} | _ladder(MIN_STRING, longest))
    limit = _largest(ladder, lambda size: probe(None, size, "strings"), refine=True)
    if limit is not None:
        return probe(None, limit, "strings")
    both = _largest(keeps, lambda k: probe(k, MIN_STRING, "items+strings"))
    if both is not None:
        return probe(both, MIN_STRING, "items+strings")
    return probe(None, MIN_STRING, "strings")


def _ladder(low: int, high: int) -> set[int]:
    """Geometric rungs so a lone string is not cut to the floor (24 -> 48 -> ...)."""
    rungs = set()
    while low <= high:
        rungs.add(low)
        low *= 2
    return rungs


def _fits(text: str, max_bytes: int, max_chars: int) -> bool:
    return len(text.encode()) <= max_bytes and (max_chars <= 0 or len(text) <= max_chars)


def _largest(candidates, probe, refine=False):
    """Largest candidate for which ``probe`` returns non-None (monotone probe).

    ``refine`` binary-searches the integers between the best rung and the next
    one, so a ladder of rungs still fills the budget closely.
    """
    if not candidates:
        return None
    low, high, best = 0, len(candidates) - 1, None
    while low <= high:
        mid = (low + high) // 2
        if probe(candidates[mid]) is not None:
            best = candidates[mid]
            low = mid + 1
        else:
            high = mid - 1
    if refine and best is not None and best + 1 < candidates[-1]:
        return _largest(list(range(best + 1, candidates[-1])), probe) or best
    return best


def _prepare(value, methods):
    """Apply the text chain to every string value (dict keys stay intact)."""
    if isinstance(value, str):
        return _text_chain(value, methods) if len(value) >= TEXT_CHAIN_MIN else value
    if isinstance(value, list):
        return [_prepare(item, methods) for item in value]
    if isinstance(value, dict):
        return {key: _prepare(item, methods) for key, item in value.items()}
    return value


def _text_chain(text: str, methods: list[str]) -> str:
    for name, step in (
        ("ansi", lambda s: _ANSI.sub("", s)),
        ("progress", _strip_progress),
        ("dedup", _dedup_lines),
        ("grep-group", _grep_group),
        ("blob-elide", _blob_elide),
    ):
        out = step(text)
        if out is None or out == text:
            continue
        if name not in methods:
            methods.append(name)
        text = out
    return text


def _dedup_lines(text: str) -> str:
    """Collapse runs of identical lines (``line [xN]``) and blank-line runs."""
    lines = text.split("\n")
    out: list[str] = []
    changed = False
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        count = j - i
        if not lines[i].strip() and count >= 2:
            out.append("")
            changed = True
        elif count >= 3:
            out.append(f"{lines[i]} [x{count}]")
            changed = True
        else:
            out.extend(lines[i:j])
        i = j
    return "\n".join(out) if changed else text


def _grep_group(text: str) -> str | None:
    """Re-emit ``path:line:text`` hit lines grouped by file (prefix written once).

    Requires every non-empty line to be a hit and at least 20 hits, so prose
    that merely contains colons never qualifies. Reconstruction is obvious.
    """
    hits: list[tuple[str, str, str]] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        match = _GREP_LINE.match(line)
        if match is None:
            return None
        hits.append(match.groups())
    if len(hits) < 20:
        return None
    groups: dict[str, list[str]] = {}
    for path, number, body in hits:
        groups.setdefault(path, []).append(f"{number}: {body.rstrip()}")
    out = [f"[{len(hits)} matches in {len(groups)} files, grouped by file]"]
    for path, lines in groups.items():
        out.append(path)
        out.extend(f"  {line}" for line in lines)
    return "\n".join(out)


def _strip_progress(text: str) -> str:
    """Keep only the last frame of ``\\r``-overwritten progress lines (pip/uv/docker).

    Linear by construction: a regex ``[^\\r\\n]+\\r(?!\\n)`` backtracks from every
    start of a long CR-free line (quadratic on a 17 KB single-line string).
    CRLF is normalized to LF first so Windows text keeps its line breaks.
    """
    if "\r" not in text:
        return text
    lines = text.replace("\r\n", "\n").split("\n")
    return "\n".join(line.rsplit("\r", 1)[1] if "\r" in line else line for line in lines)


def _blob_elide(text: str) -> str:
    text = _B64.sub(_b64_blob, text)
    return _HEX.sub(_hex_blob, text)


def _hex_blob(match: re.Match) -> str:
    run = match.group()
    if not (any(c.isdigit() for c in run) and any(c.isalpha() for c in run)):
        return run
    return f"<hex {len(run)} chars>"


def _clip(text: str, limit: int, stats: dict) -> str:
    """``cap``: keep head (+ tail for multi-line text), state the omitted count."""
    n = len(text)
    if n <= limit:
        return text
    stats["truncated_strings"] = stats.get("truncated_strings", 0) + 1
    if limit >= 80 and text.count("\n") >= 3:
        head = text[: limit * 3 // 4].rstrip("\n")
        tail = text[n - (limit - limit * 3 // 4):].lstrip("\n")
        omitted = n - len(head) - len(tail)
        stats["omitted_chars"] = stats.get("omitted_chars", 0) + omitted
        return f"{head}\n...[{omitted} chars omitted]...\n{tail}"
    omitted = n - limit
    stats["omitted_chars"] = stats.get("omitted_chars", 0) + omitted
    return f"{text[:limit]}...[+{omitted} chars]"


def _split(n: int, keep: int) -> tuple[int, int]:
    tail = max(1, keep // 5)
    return keep - tail, tail


def _render(value, keep, limit, stats: dict, depth: int = 0):
    if isinstance(value, str):
        return value if limit is None else _clip(value, limit, stats)
    if isinstance(value, list):
        if keep is not None and len(value) > keep:
            head, tail = _split(len(value), keep)
            stats["omitted_items"] = stats.get("omitted_items", 0) + len(value) - keep
            if depth == 0:
                stats["kept"] = [head, tail]
            return (
                [_render(item, keep, limit, stats, depth + 1) for item in value[:head]]
                + [{OMITTED_KEY: len(value) - keep}]
                + [_render(item, keep, limit, stats, depth + 1) for item in value[len(value) - tail:]]
            )
        return [_render(item, keep, limit, stats, depth + 1) for item in value]
    if isinstance(value, dict):
        if keep is not None and len(value) > keep:
            items = list(value.items())
            head, tail = _split(len(items), keep)
            omitted = len(items) - keep
            stats["omitted_items"] = stats.get("omitted_items", 0) + omitted
            if depth == 0:
                stats["kept"] = [head, tail]
            marker = OMITTED_KEY if OMITTED_KEY not in value else OMITTED_KEY + "_"
            out = {key: _render(item, keep, limit, stats, depth + 1) for key, item in items[:head]}
            out[marker] = omitted
            out.update((key, _render(item, keep, limit, stats, depth + 1)) for key, item in items[len(items) - tail:])
            return out
        return {key: _render(item, keep, limit, stats, depth + 1) for key, item in value.items()}
    return value


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
