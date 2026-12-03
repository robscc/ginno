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
