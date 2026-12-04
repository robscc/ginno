"""Deterministic, LLM-free compaction of oversized Code Mode results (no Monty)."""

import json

import pytest

from ginno_runtime.code_mode import compact
from ginno_runtime.code_mode.compact import ENVELOPE_KEY, compact_result
from ginno_runtime.code_mode.contract import MAX_RESULT
from ginno_runtime.code_mode.store import encode

pytestmark = pytest.mark.unit

BUDGET = MAX_RESULT  # 16 KiB, the same byte budget the runner enforces


def grep_lines(count=600, files=40):
    return "\n".join(
        f"packages/runtime/src/ginno_runtime/module_{i % files:02d}/file.py:{i + 1}:import os"
        for i in range(count)
    )


def unpack(text):
    assert text is not None
    assert len(text.encode()) <= BUDGET
    return json.loads(text)


def test_value_that_fits_is_returned_byte_identical():
    value = {"ok": True, "items": list(range(50))}
    assert compact_result(value, BUDGET) == encode(value)


def test_lone_long_string_keeps_head_and_tail_and_states_the_loss():
    text = "HEAD\n" + "".join(f"line {i:05d} of the log\n" for i in range(2500)) + "TAIL\n"
    out = unpack(compact_result(text, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["original_bytes"] == len(encode(text).encode()) > BUDGET  # measured like the limit: encoded bytes
    assert meta["tier"] == "strings" and meta["methods"] == [] and meta["truncated_strings"] == 1
    assert body.startswith("HEAD\nline 00000 of the log\n") and body.endswith("TAIL\n")
    head, rest = body.split("\n...[", 1)
    tail = rest.rsplit("]...\n", 1)[1]
    assert rest.startswith(f"{meta['omitted_chars']} chars omitted")
    # every declared omission is real: kept + omitted == original
    assert len(head) + len(tail) + meta["omitted_chars"] == len(text)
    # the budget is filled, not abandoned at the floor (a 60 KB string keeps > 10 KB)
    assert len(body) > 10_000


def test_repeated_lines_collapse_losslessly_and_avoid_any_truncation():
    text = "Compiling ginno-runtime\n" * 3000
    out = unpack(compact_result(text, BUDGET))
    assert out[ENVELOPE_KEY]["tier"] == "text" and out[ENVELOPE_KEY]["methods"] == ["dedup"]
    assert out["result"] == "Compiling ginno-runtime [x3000]\n"  # trailing blank line kept


def test_list_of_records_keeps_whole_head_and_tail_items():
    lines = grep_lines(600).split("\n")
    out = unpack(compact_result(lines, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "items" and meta["omitted_items"] == 600 - sum(meta["kept"])
    head, tail = meta["kept"]
    assert body[:head] == lines[:head]  # whole, untruncated records
    assert body[head] == {"_omitted": meta["omitted_items"]}
    assert body[head + 1:] == lines[600 - tail:]
    assert "truncated_strings" not in meta


def test_dict_keeps_every_key_and_shrinks_values_first():
    value = {f"src/pkg/mod_{i:02d}.py": "".join(f"{n:04d} " + "x" * 300 + "\n" for n in range(40)) for i in range(30)}
    out = unpack(compact_result(value, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "strings" and "omitted_items" not in meta
    assert list(body) == list(value)  # all 30 paths survive
    assert meta["truncated_strings"] == 30
    assert all(v.startswith("0000 xxx") and " chars omitted]" in v for v in body.values())


def test_huge_items_keep_all_items_with_short_strings():
    value = ["y" * 20000 for _ in range(10)]
    out = unpack(compact_result(value, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "strings" and len(body) == 10
    assert all(v.startswith("y" * meta["string_limit"]) for v in body)


def test_too_many_entries_fall_back_to_head_tail_with_short_strings():
    value = {f"src/module_{i // 10:03d}/deeply/nested/package/file_{i:04d}.py": "ok" for i in range(500)}
    out = unpack(compact_result(value, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "items+strings"
    head, tail = meta["kept"]
    assert list(body)[:head] == list(value)[:head]
    assert list(body)[head] == "_omitted" and body["_omitted"] == 500 - head - tail
    assert list(body)[head + 1:] == list(value)[500 - tail:]
    assert sum(meta["kept"]) > 100  # still hundreds of paths visible, not a token 1+1


def test_text_chain_alone_makes_bash_output_fit_and_reports_it():
    value = {"exit_code": 1, "stdout": "test_a PASSED\n" * 2000 + "FAILED test_z\n", "stderr": "", "timed_out": False}
    out = unpack(compact_result(value, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "text" and meta["methods"] == ["dedup"]
    assert body == {"exit_code": 1, "stdout": "test_a PASSED [x2000]\nFAILED test_z\n", "stderr": "", "timed_out": False}


def test_ansi_and_progress_frames_are_stripped():
    raw = "\x1b[32mOK\x1b[0m " + "".join(f"Downloading item {i}\r" for i in range(200)) + "done\n" + ("x" * 200 + "\n") * 100
    out = unpack(compact_result(raw, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["methods"][:2] == ["ansi", "progress"] and meta["tier"] == "text"
    assert "\x1b" not in body and "\r" not in body
    assert body.startswith("done\n") and "Downloading" not in body


def test_progress_stripping_is_linear_and_keeps_crlf_lines():
    import time

    crlf = "line one\r\nline two\r\n"
    assert compact._strip_progress(crlf) == "line one\nline two\n"
    lone = "x" * 200_000  # the quadratic regex variant took > 1 s on 17 KB
    started = time.perf_counter()
    assert compact._strip_progress(lone) is lone
    assert time.perf_counter() - started < 0.05


def test_grep_hits_are_grouped_by_file_before_any_truncation():
    text = grep_lines(400, files=25)
    out = unpack(compact_result(text, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "text" and meta["methods"] == ["grep-group"]
    assert body.startswith("[400 matches in 25 files, grouped by file]\npackages/runtime/src/ginno_runtime/module_00/file.py\n  1: import os\n")
    assert body.count("packages/runtime/src/ginno_runtime/") == 25  # each path written once
    assert body.count("\n  ") == 400  # every hit survives


def test_prose_with_colons_is_not_mistaken_for_grep_hits():
    text = "\n".join(f"note {i}: see https://example.com/{i}: done" for i in range(100))
    assert compact._grep_group(text) is None


def test_long_base64_blobs_are_elided():
    blob = "QmFzZTY0" * 40  # 320 alphanumeric chars with mixed case and digits
    text = "data: " + blob + "\n" + "".join(f"line {i}\n" for i in range(3000))
    out = unpack(compact_result(text, BUDGET))
    assert "blob-elide" in out[ENVELOPE_KEY]["methods"]
    assert "<base64 320 chars>" in out["result"] and blob not in out["result"]


def test_single_class_runs_are_not_mistaken_for_base64():
    assert compact._b64_blob(compact._B64.match("x" * 5000)) == "x" * 5000
    assert compact._b64_blob(compact._B64.match("QmFzZTY0" * 40)) == "<base64 320 chars>"
    assert compact._hex_blob(compact._HEX.match("a" * 17000)) == "a" * 17000  # "a" is a hex glyph
    assert compact._hex_blob(compact._HEX.match("0f" * 80)) == "<hex 160 chars>"


def test_char_budget_is_honoured_too():
    out = compact_result({"k": "x" * 17000}, BUDGET, max_chars=1000)
    assert out is not None and len(out) <= 1000 and len(out.encode()) <= BUDGET
    assert 700 < len(json.loads(out)["result"]["k"]) < 1000  # envelope overhead is ~200 chars


def test_output_is_deterministic():
    value = grep_lines(700).split("\n")
    assert compact_result(value, BUDGET) == compact_result(value, BUDGET)


def test_ambiguous_envelope_and_unshrinkable_values_return_none():
    assert compact_result({ENVELOPE_KEY: "x" * 20000, "a": 1}, BUDGET) is None
    assert compact_result({"k" * 20000: 1}, BUDGET) is None  # keys are never cut
    assert compact_result("x" * 100, 10) is None  # not even the floor fits


def test_nested_structures_and_scalars_survive_untouched_inside_kept_items():
    value = [{"id": i, "flags": [True, None], "score": 1.5, "name": f"item-{i}"} for i in range(400)]
    out = unpack(compact_result(value, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    head, tail = meta["kept"]
    assert meta["tier"] == "items"
    assert body[0] == {"id": 0, "flags": [True, None], "score": 1.5, "name": "item-0"}
    assert body[head] == {"_omitted": 400 - head - tail}
    assert body[-1] == {"id": 399, "flags": [True, None], "score": 1.5, "name": "item-399"}


def test_user_omitted_key_does_not_collide_with_the_marker():
    value = {f"src/mod_{i:03d}/pkg/file_{i:04d}.py": "ok" for i in range(500)}
    value["_omitted"] = "user data"
    out = unpack(compact_result(value, BUDGET))
    body = out[ENVELOPE_KEY], out["result"]
    result = body[1]
    assert "_omitted_" in result and isinstance(result["_omitted_"], int)
    assert result.get("_omitted") == "user data" or "_omitted" not in result


# ---------- toon tier: rtk's shape gate (gate -> encode -> compare -> keep smaller) ----------

import re  # noqa: E402

from ginno_runtime.code_mode.toon import encode_rows  # noqa: E402

_INT = r"-?(?:0|[1-9][0-9]*)"
_NUM = rf"{_INT}(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"


def _split_cells(text):
    """Split on the comma delimiter, but never inside a quoted token."""
    cells, start, quoted, i = [], 0, False, 0
    while i < len(text):
        ch = text[i]
        if ch == '"':
            quoted = not quoted
        elif ch == "\\":
            i += 1
        elif ch == "," and not quoted:
            cells.append(text[start:i])
            start = i + 1
        i += 1
    cells.append(text[start:])
    return cells


def _decode_toon_table(text):
    """Reader for the exact root tabular form compact emits: header, depth-1
    rows, `#` lines dropped. Quoted tokens use the JSON-compatible escapes."""
    header, *rest = text.split("\n")
    match = re.match(r"^\[(\d+)\]\{(.*)\}:$", header)
    assert match, header
    keys = [json.loads(k) if k.startswith('"') else k for k in _split_cells(match.group(2))]
    rows = []
    for line in rest:
        assert line.startswith("  ") and line.strip(), line
        body = line[2:]
        if body.startswith("#"):
            continue
        cells = _split_cells(body)
        assert len(cells) == len(keys), line
        row = {}
        for key, cell in zip(keys, cells):
            if cell.startswith('"'):
                row[key] = json.loads(cell)
            elif cell in ("true", "false", "null"):
                row[key] = {"true": True, "false": False, "null": None}[cell]
            elif re.match(_NUM, cell):
                row[key] = float(cell) if any(c in cell for c in ".eE") else int(cell)
            else:
                row[key] = cell
        rows.append(row)
    assert len(rows) == int(match.group(1)), "header count must equal the rows present"
    return rows


def _records(count):
    return [
        {"path": f"src/m{i // 40:02d}/f{i:04d}.py", "line": i + 1, "ok": i % 3 != 0,
         "note": None if i % 5 else f"note {i}"}
        for i in range(count)
    ]


def test_uniform_rows_come_back_as_a_lossless_toon_table():
    rows = _records(400)
    raw = encode(rows)
    assert len(raw.encode()) > BUDGET
    out = unpack(compact_result(rows, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "toon" and meta["methods"] == ["toon"] and meta["format"] == "toon"
    assert (meta["rows"], meta["columns"]) == (400, 4) and "omitted_rows" not in meta
    assert _decode_toon_table(body) == rows  # lossless: every row, every key
    assert len(body.encode()) < len(raw.encode())  # never worse than the JSON


def test_oversized_table_keeps_a_window_and_beats_the_json_items_tier(monkeypatch):
    rows = [
        {"path": f"packages/runtime/src/ginno_runtime/module_{i // 40:02d}/deeply/nested/file_{i:04d}.py",
         "line": i + 1, "text": "import os  # a fairly long trailing comment to widen the row"}
        for i in range(600)
    ]
    out = unpack(compact_result(rows, BUDGET))
    meta, body = out[ENVELOPE_KEY], out["result"]
    assert meta["tier"] == "toon" and meta["omitted_rows"] == 600 - sum(meta["kept"])
    head, tail = meta["kept"]
    assert f"  # [{meta['omitted_rows']} rows omitted]" in body
    assert _decode_toon_table(body) == rows[:head] + rows[600 - tail:]  # whole rows, gap stated

    monkeypatch.setattr(compact, "uniform_rows", lambda value: None)  # JSON ladder only
    json_meta = unpack(compact_result(rows, BUDGET))[ENVELOPE_KEY]
    kept_json = sum(json_meta["kept"]) if "kept" in json_meta else 0
    assert sum(meta["kept"]) > kept_json  # same budget, more whole rows visible


def test_toon_round_trip_keeps_scalar_types_and_quotes_only_when_required():
    rows = [
        {"k": "plain", "s": "has: colon", "n": "42", "b": "true", "e": "", "l": " lead", "t": "x\ty",
         "q": 'say "hi"\\', "cjk": "中文，带逗号", "neg": "-x", "hash": "#tag", "num-like": "+1.5e3", "": "empty key"},
        {"k": "second", "s": "a,b", "n": "-05", "b": "false", "e": "null", "l": "trail ", "t": "line\nbreak",
         "q": "[bracket]", "cjk": "emoji 🚀 ok", "neg": "normal", "hash": "true", "num-like": "1e-6", "": "x"},
    ]
    text, window = encode_rows(rows, list(rows[0]))
    assert window is None  # every row present
    assert _decode_toon_table(text) == rows  # number-like / boolean-like / empty strings stay strings
    header, first, second = text.split("\n")
    assert header == '[2]{k,s,n,b,e,l,t,q,cjk,neg,hash,"num-like",""}:'
    cells = _split_cells(first[2:])
    assert cells[:4] == ["plain", '"has: colon"', '"42"', '"true"']
    assert cells[4:8] == ['""', '" lead"', '"x\\ty"', '"say \\"hi\\"\\\\"']
    assert cells[8:11] == ["中文，带逗号", '"-x"', '"#tag"']  # a fullwidth comma and CJK stay unquoted
    assert _split_cells(second[2:])[1:4] == ['"a,b"', '"-05"', '"false"']  # an ASCII comma quotes the cell


def test_toon_numbers_are_canonical_and_round_trip():
    rows = [
        {"a": 2.0, "b": 1e-6, "c": 1e21, "d": 1e-7, "e": -0.0, "f": 10 ** 30, "g": 0.1 + 0.2, "h": 1.5, "i": True, "j": None},
        {"a": -3, "b": 1.5e18, "c": 5e-7, "d": 123.456, "e": 0, "f": -10 ** 25, "g": 1e21 - 1, "h": 100.0, "i": False, "j": None},
    ]
    text, _ = encode_rows(rows, list(rows[0]))
    assert _decode_toon_table(text) == rows
    first = _split_cells(text.split("\n")[1][2:])
    assert first[:7] == ["2", "0.000001", "1e+21", "1e-7", "0", "1000000000000000000000000000000", "0.30000000000000004"]
    assert first[7:] == ["1.5", "true", "null"]
    second = _split_cells(text.split("\n")[2][2:])
    assert second[:4] == ["-3", "1500000000000000000", "5e-7", "123.456"]  # 1.5e18 -> plain decimal, exactly representable
    assert second[7:] == ["100", "false", "null"]


@pytest.mark.parametrize(
    "value",
    [
        [{"a": 1}],                                  # too few rows
        [{"a": 1}, {"a": 2, "b": 3}],                # differing key sets
        [{"a": 1}, {"a": {"x": 1}}],                 # nested value
        [{"a": 1}, {}],                              # empty object
        [{"a": 1}, {"a": [1, 2]}],                   # list value
        {"a": 1},                                    # not a list
        [{"a": 1}, {"a": 2.5}],                      # fine, but fits anyway -> byte-identical
    ],
)
def test_shapes_outside_the_gate_never_use_toon(value):
    gated = value == [{"a": 1}, {"a": 2.5}]  # the one in-shape case (fits, so untouched)
    assert (compact.uniform_rows(value) is not None) is gated
    assert compact_result(value, BUDGET) == encode(value)  # nothing oversized: byte-identical


def test_oversized_non_uniform_lists_stay_on_the_json_ladder():
    mixed_keys = [{"id": i, **({"a": "x" * 40} if i % 2 else {"b": "x" * 40})} for i in range(800)]
    nested = [{"id": i, "tags": [i, i + 1]} for i in range(3000)]
    for value in (mixed_keys, nested):
        assert compact.uniform_rows(value) is None
        assert unpack(compact_result(value, BUDGET))[ENVELOPE_KEY]["tier"] != "toon"


def test_toon_output_is_deterministic_and_honours_the_char_budget():
    rows = _records(400)
    assert compact_result(rows, BUDGET) == compact_result(rows, BUDGET)
    out = compact_result(rows, BUDGET, 3000)
    assert out is not None and len(out) <= 3000
    meta = json.loads(out)[ENVELOPE_KEY]
    assert meta["tier"] == "toon" and meta["omitted_rows"] == 400 - sum(meta["kept"])
