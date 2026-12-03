#!/usr/bin/env python3
"""Measure host-side repl result compaction on REAL repository payloads (no LLM).

Every payload is shaped like what a cell realistically returns when it forgets
to summarize: a grep dump, a dict of file contents, a bash stdout, a pytest
collect listing, a wide path table, a degenerate string. Reports original vs
compacted UTF-8 bytes, cl100k tokens, tier and what was dropped.

复跑：uv run --directory packages/runtime python scripts/code_mode_compact_bench.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "packages/runtime" / "src"))
from ginno_runtime.code_mode.compact import ENVELOPE_KEY, compact_result  # noqa: E402
from ginno_runtime.code_mode.store import encode  # noqa: E402

BUDGET = 16 * 1024


def sh(*cmd: str) -> str:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True).stdout


def tokens(text: str) -> int:
    """Rough cl100k estimate (~4 bytes/token for code/English). The real vocab is not
    downloadable offline here (tests/conftest.py swaps in a byte BPE for the same reason),
    so the byte columns are the ground truth and this one is only for scale."""
    return -(-len(text.encode()) // 4)


def payloads() -> dict[str, object]:
    grep = sh("rg", "-n", "import ", "packages/runtime/src/ginno_runtime", "--glob", "*.py").splitlines()
    files = sorted((ROOT / "packages/runtime/src/ginno_runtime").rglob("*.py"))[:20]
    # pytest --collect-only equivalent without nesting a uv run inside this one:
    # "path::test_name" lines straight from the test definitions.
    collect = [
        f"{path}::{name}("
        for path, name in (
            line.split(":", 2)[::2] for line in sh(
                "rg", "-n", "--no-heading", "-o", r"^(async )?def test_\w+", "packages/runtime/tests/unit", "--glob", "*.py"
            ).splitlines()
        )
    ]
    return {
        "grep dump (str, 1200 hits)": "\n".join(grep[:1200]),
        "grep hits as records (list, 600)": [
            {"path": p, "line": int(n), "text": t} for p, n, t in (l.split(":", 2) for l in grep[:600])
        ],
        "20 files as {path: content}": {str(p.relative_to(ROOT)): p.read_text() for p in files},
        "bash receipt: git log -1500": {
            "exit_code": 0, "stdout": sh("git", "log", "--oneline", "-1500"), "stderr": "", "timed_out": False,
        },
        "bash receipt: pytest-like test ids": {"exit_code": 0, "stdout": "\n".join(collect), "stderr": "", "timed_out": False},
        "path table {deep/path.py: ok} x800": {f"src/module_{i // 50:02d}/deeply/nested/pkg/file_{i:04d}.py": "ok" for i in range(800)},
        'degenerate "x" * 17000': "x" * 17000,
    }


def main() -> None:
    import json
    import time

    rows = []
    for name, value in payloads().items():
        original = encode(value)
        started = time.perf_counter()
        out = compact_result(value, BUDGET, 20000)
        elapsed = time.perf_counter() - started
        assert out is not None, name
        meta = json.loads(out)[ENVELOPE_KEY]
        dropped = {k: v for k, v in meta.items() if k.startswith("omitted") or k == "kept"}
        rows.append((name, len(original.encode()), len(out.encode()), meta["tier"], meta["methods"], dropped, tokens(original), tokens(out), elapsed))

    print(f"{'payload':40} {'orig B':>9} {'new B':>6} {'ratio':>6} {'~orig tok':>9} {'~new tok':>8} {'ms':>6}  tier / methods / dropped")
    for name, ob, nb, tier, methods, dropped, ot, nt, elapsed in rows:
        ratio = f"{ob / nb:5.1f}x" if nb else "   n/a"
        print(f"{name:40} {ob:9,} {nb:6,} {ratio:>6} {ot:9,} {nt:8,} {elapsed * 1000:6.0f}  {tier} {methods} {dropped or ''}")
    under = sum(1 for _, _, nb, *_ in rows if nb <= BUDGET)
    print(f"\n{under}/{len(rows)} payloads fit the 16 KiB budget; nothing was sent to a model.")


if __name__ == "__main__":
    main()
