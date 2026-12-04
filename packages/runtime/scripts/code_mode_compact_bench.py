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
from ginno_runtime.code_mode import compact  # noqa: E402
from ginno_runtime.code_mode.compact import ENVELOPE_KEY, compact_result  # noqa: E402
from ginno_runtime.code_mode.store import encode  # noqa: E402
from ginno_runtime.code_mode.toon import encode_rows, uniform_rows  # noqa: E402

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


def real_tokens(text: str) -> int | None:
    """The runtime's own offline counter (o200k_base) when its vocab cache is
    present; None -> fall back to the byte estimate."""
    try:
        from ginno_runtime.token_count import count_tokens

        return count_tokens(text)
    except Exception:  # noqa: BLE001
        return None


def tabular_payloads() -> dict[str, list[dict]]:
    """Realistic same-shaped rows: the only shape the toon gate admits."""
    grep = sh("rg", "-n", "import ", "packages/runtime/src/ginno_runtime", "--glob", "*.py").splitlines()
    log = sh("git", "log", "--format=%h%x09%s", "-2000").splitlines()
    files = sorted((ROOT / "packages/runtime/src/ginno_runtime").rglob("*.py"))
    subjects = ["修复知识库导入与引用", "收尾代聊未知投递", "优化会话订阅面板", "补齐企业微信代理依赖", "整理压缩链测试"]
    return {
        "grep hits {path,line,text} x600": [
            {"path": p, "line": int(n), "text": t} for p, n, t in (line.split(":", 2) for line in grep[:600])
        ],
        "git log {sha,subject} x2000 (CJK)": [
            {"sha": line.split("\t", 1)[0], "subject": line.split("\t", 1)[1]} for line in log if "\t" in line
        ],
        "file table {path,bytes,lines}": [
            {"path": str(p.relative_to(ROOT / "packages/runtime")), "bytes": p.stat().st_size,
             "lines": p.read_text(encoding="utf-8", errors="ignore").count("\n")}
            for p in files
        ],
        "CJK rows {id,title,status,updated} x2000": [
            {"id": f"{i:08x}", "title": f"{subjects[i % 5]}的第 {i // 5 + 1} 批问题与验证",
             "status": ("done", "working", "idle")[i % 3], "updated": 1794000000 + i * 37}
            for i in range(2000)
        ],
        "numeric {id,a,b,c,d} x2000": [
            {"id": i, "a": i * 1.5, "b": -i / 7, "c": i % 97, "d": float(i % 3)} for i in range(2000)
        ],
        "long text {id,text~200} x200": [
            {"id": i, "text": ("结果超限时由宿主压缩而非拒绝；完整值仍留在解释器里供下一单元使用。" * 6)[:200]}
            for i in range(200)
        ],
    }


def toon_report() -> None:
    """JSON vs TOON for gated rows: whole-value size (bytes + real tokens) and
    what each form keeps when the 16 KiB budget forces a choice."""
    import json
    from unittest import mock

    tok = real_tokens("[2]{a,b}:\n  中文，带逗号,x\n")
    counter = real_tokens if tok is not None else tokens
    label = "o200k" if tok is not None else "~bytes/4"
    print(f"\nTOON gate (uniform flat rows) — JSON vs TOON, tokens = {label}")
    print(f"{'payload':40} {'rows':>5} {'JSON B':>8} {'TOON B':>8} {'B ratio':>8} {'JSON tok':>9} {'TOON tok':>9} "
          f"{'tok ratio':>9}  at 16 KiB: JSON ladder -> TOON")
    for name, rows in tabular_payloads().items():
        assert uniform_rows(rows) is not None, name
        as_json, as_toon = encode(rows), encode_rows(rows, list(rows[0]))[0]
        jt, tt = counter(as_json), counter(as_toon)
        with mock.patch.object(compact, "uniform_rows", lambda value: None):
            json_out = compact_result(rows, BUDGET, 20000)
        toon_out = compact_result(rows, BUDGET, 20000)

        def kept(out):
            if out is None:
                return "does not fit"
            if len(out.encode()) == len(as_json.encode()):
                return "fits whole"
            meta = json.loads(out)[ENVELOPE_KEY]
            if "kept" in meta:
                return f"{meta['tier']}: {sum(meta['kept'])}/{len(rows)} whole rows"
            return f"{meta['tier']}: all rows, strings clipped"

        print(f"{name:40} {len(rows):5} {len(as_json.encode()):8,} {len(as_toon.encode()):8,} "
              f"{len(as_json.encode()) / len(as_toon.encode()):7.2f}x {jt:9,} {tt:9,} {jt / tt:8.2f}x  "
              f"{kept(json_out)} -> {kept(toon_out)}")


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
    toon_report()


if __name__ == "__main__":
    main()
