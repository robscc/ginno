"""A CLI assistant envelope can cover several accounted model requests."""

import json
import runpy
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_benchmark_counts_requests_and_cache_from_the_session_ledger(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "code_mode_real_bench.py"
    parse_stream = runpy.run_path(str(script))["parse_stream"]
    session = "measured-session"
    usage = [
        {"session_id": session, "source": "exec", "input_tokens": n,
         "output_tokens": n // 10, "cache_read_tokens": n // 2,
         "cache_creation_tokens": 7}
        for n in (100, 200, 300)
    ]
    usage += [
        {**usage[0], "session_id": "unrelated"},
        {**usage[0], "source": "context_baseline"},
    ]
    (tmp_path / "requests-2026-12-01.jsonl").write_text(
        "\n".join(json.dumps(row) for row in usage) + "\n", encoding="utf-8",
    )
    stream = "\n".join(json.dumps(event) for event in [
        {"type": "assistant", "message": {
            "usage": {"input_tokens": 300, "output_tokens": 30},
            "content": [{"type": "tool_use", "name": "repl"}],
        }},
        {"type": "result", "session_id": session, "duration_ms": 1234, "is_error": False},
    ])
    result = parse_stream(stream, "code-mode", 0, tmp_path)
    assert result == {
        "case": "code-mode", "rc": 0, "succeeded": True, "duration_ms": 1234,
        "tool_calls": 1, "tool_names": ["repl"], "repl_used": True,
        "accounted_requests": 3, "input_tokens": 600, "output_tokens": 60,
        "cache_read_tokens": 300, "cache_creation_tokens": 21,
    }
