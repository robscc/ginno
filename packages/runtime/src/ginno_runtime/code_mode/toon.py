"""TOON (Token-Oriented Object Notation) tabular encoding for uniform rows.

``rtk``'s ``toon`` method (engine/src/methods/toon.rs) wins on uniform arrays
of flat objects and loses on nested or non-uniform data, so it is shape
gated: gate -> encode -> compare against the minified JSON -> keep the
smaller. This module is the encoder half; ``compact.compact_result`` is the
gate and the comparison, and only reaches for it when the JSON does not fit.

Reference: toon-format/spec ``SPEC.md`` — tabular root form (§9.3), strings
and keys (§7), canonical numbers (§2). Only the gated shape is encoded: a
list of at least two objects sharing one flat key set whose values are all
scalars. Nested-uniform columns (§9.3) are deliberately left out.

Contract:

* Lossless: every row and every key is emitted, and a conforming reader
  reconstructs the exact value (the round-trip tests pin this), including
  type fidelity — number-like, boolean-like and empty strings stay strings.
* Deterministic: stdlib only, no clock, no randomness; the same rows always
  produce the same text.
* The comma is the active delimiter (the spec and rtk default): inside the
  JSON envelope every tab would cost a two-character escape, so the comma
  measures smaller; a cell quotes only when the spec requires it.
* A truncated window keeps the table readable: the header states the rows
  actually present, and the gap is a ``#`` comment line (decoders drop
  comment lines without ending the table), mirroring the ``_omitted`` marker
  of the JSON ladder.
"""

from __future__ import annotations

import re
from decimal import Decimal

DELIMITER = ","
ROW_INDENT = "  "
MIN_ROWS = 2

_NUMERIC_LIKE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?$", re.IGNORECASE)
_UNQUOTED_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_QUOTE_TRIGGERS = frozenset(':\\"[]{}')
_BOM = "\ufeff"


def uniform_rows(value) -> list[str] | None:
    """Field names in the first row's order when ``value`` is the gated shape.

    ``None`` for anything else: fewer than two rows, a non-object row, an
    empty object, differing key sets, a non-string key, or any non-scalar
    value (lists, dicts) — those shapes keep the JSON representation.
    """
    if not isinstance(value, list) or len(value) < MIN_ROWS:
        return None
    first = value[0]
    if not isinstance(first, dict) or not first or not all(isinstance(k, str) for k in first):
        return None
    keys = list(first)
    for row in value:
        if not isinstance(row, dict) or len(row) != len(keys):
            return None
        for key in keys:
            if key not in row:
                return None
            item = row[key]
            if item is not None and not isinstance(item, (str, int, float)):
                return None
    return keys


def encode_rows(rows: list[dict], keys: list[str], keep: int | None = None) -> tuple[str, tuple[int, int] | None]:
    """Encode ``rows`` as a root tabular array; return ``(text, window)``.

    ``window`` is ``None`` when every row is emitted, else ``(head, tail)``:
    whole head and tail rows are kept (one fifth of the window is the tail,
    matching the JSON ladder's ``_split``) and the gap becomes one ``#`` line;
    the header then states the number of rows actually present, so the table
    still reads as valid TOON to any conforming reader.
    """
    n = len(rows)
    window = None
    body = rows
    if keep is not None and n > keep:
        tail = max(1, keep // 5)
        head = keep - tail
        window = (head, tail)
        body = [*rows[:head], None, *rows[n - tail:]]  # type: ignore[list-item]
    present = sum(window) if window else n
    omitted = n - present
    header = f"[{present}]{{{DELIMITER.join(encode_key(k) for k in keys)}}}:"
    lines = [header]
    for row in body:
        if row is None:
            lines.append(f"{ROW_INDENT}# [{omitted} rows omitted]")
        else:
            lines.append(ROW_INDENT + DELIMITER.join(encode_value(row[k]) for k in keys))
    return "\n".join(lines), window


def encode_key(key: str) -> str:
    """Keys are unquoted when identifier-like, quoted and escaped otherwise (§7.3)."""
    return key if _UNQUOTED_KEY.match(key) else _quote(key)


def encode_value(value) -> str:
    """One primitive cell (§7.2): quote only when the spec requires it."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return encode_number(value)
    text = value
    if (
        text == ""
        or text[0] in " \t"
        or text[-1] in " \t"
        or text in ("true", "false", "null")
        or text[0] in "-#"
        or text[0] == _BOM
        or _NUMERIC_LIKE.match(text)
        or any(ch in _QUOTE_TRIGGERS or ord(ch) < 0x20 or ch == DELIMITER for ch in text)
    ):
        return _quote(text)
    return text


def encode_number(value: float) -> str:
    """Canonical form (§2): fewest digits that round-trip, plain decimal in
    [1e-6, 1e21), exponent notation with an explicit sign outside it."""
    if value == 0:
        return "0"
    text = repr(value)
    if "e" not in text:
        return text[:-2] if text.endswith(".0") else text
    if 1e-6 <= abs(value) < 1e21:
        plain = format(Decimal(text), "f")
        return plain.rstrip("0").rstrip(".") if "." in plain else plain
    mantissa, exponent = text.split("e")
    return f"{mantissa}e{int(exponent):+d}"


def _quote(text: str) -> str:
    out = ['"']
    for ch in text:
        escape = _ESCAPES.get(ch)
        if escape is not None:
            out.append(escape)
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)
