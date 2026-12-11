#!/usr/bin/env python3
"""Compare Ginno's direct tools and native Code Mode on the same local task.

Use GINNO_EXEC_BASE_URL, GINNO_EXEC_API_KEY and GINNO_EXEC_MODEL to choose the
provider. Each case uses a fresh workspace and settings directory. Token totals
and accounted model requests come from that session's per-request usage ledger.
Unreported provider usage and transport retries are outside this count.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1]
PROMPT = (
    "把 src/retry.py 里 retryPolicy 的 maxAttempts 从 3 改成 5，"
    "然后运行 `python3 check.py` 确认通过。最后简短汇总。"
)
USAGE_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
)


def make_fixture(root: Path) -> None:
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "retry.py").write_text(
        "def retryPolicy():\n    config = {\n        'maxAttempts': 3,\n"
        "        'backoff': 2,\n    }\n    return config\n",
        encoding="utf-8",
    )
    for i in range(int(os.environ.get("CM_NOISE", "12"))):
        (src / f"mod_{i}.py").write_text(
            f"# module {i}\nfrom retry import retryPolicy\n"
            f"def handler_{i}():\n    return retryPolicy()['maxAttempts'] * {i}\n",
            encoding="utf-8",
        )
    (root / "check.py").write_text(
        "import os\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, 'src')\nfrom retry import retryPolicy\n"
        "n = retryPolicy()['maxAttempts']\n"
        "assert n == 5, f'maxAttempts={n}, expected 5'\n"
        "for i in range(int(os.environ.get('CM_CHECKLINES', '30'))):\n"
        "    print(f'check_case_{i} PASSED ' + 'x' * 40)\n"
        "Path('check.ok').write_text(str(n), encoding='utf-8')\n"
        "print('==== ALL CHECKS PASSED ====')\n",
        encoding="utf-8",
    )


def _json_rows(lines):
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            yield row


def read_usage(usage_dir: Path, session_id: str | None) -> dict:
    requests = 0
    totals = dict.fromkeys(USAGE_FIELDS, 0)
    if session_id:
        for log in sorted(usage_dir.glob("requests-*.jsonl")):
            with log.open(encoding="utf-8") as rows:
                for row in _json_rows(rows):
                    if row.get("session_id") != session_id or row.get("source") != "exec":
                        continue
                    requests += 1
                    for field in totals:
                        totals[field] += int(row.get(field) or 0)
    return {"accounted_requests": requests, **totals}


def parse_stream(out: str, name: str, rc: int, usage_dir: Path) -> dict:
    tool_names = []
    session_id = None
    duration = None
    succeeded = False
    for event in _json_rows(out.splitlines()):
        if event.get("type") == "assistant":
            tool_names.extend(
                block.get("name", "") for block in event["message"]["content"]
                if block.get("type") == "tool_use"
            )
        elif event.get("type") == "result":
            session_id = event.get("session_id")
            duration = event.get("duration_ms")
            succeeded = rc == 0 and not event.get("is_error")
    return {
        "case": name,
        "rc": rc,
        "succeeded": succeeded,
        "duration_ms": duration,
        "tool_calls": len(tool_names),
        "tool_names": tool_names,
        "repl_used": "repl" in tool_names,
        **read_usage(usage_dir, session_id),
    }


def run_case(name: str, enabled: bool) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"cm-real-{name}-") as temporary:
        base = Path(temporary)
        workspace = base / "workspace"
        home = base / "runtime"
        home.mkdir(mode=0o700)
        make_fixture(workspace)
        invoke = ["-m", "ginno_runtime"]
        if not enabled:
            # Keep the ordinary graph for this isolated benchmark control.
            invoke = ["-c", (
                "from unittest.mock import patch\n"
                "from ginno_runtime.cli import main\n"
                "with patch('ginno_runtime.code_mode.contract.native_session_enabled', return_value=False):\n"
                "    main()\n"
            )]
        env = {**os.environ}
        for key in ("GINNO_FAKE_LLM", "GINNO_CODE_MODE"):
            env.pop(key, None)
        cmd = [
            sys.executable, *invoke, "exec", "--no-attach",
            "--no-world-state", "--home", str(home), "--cwd", str(workspace),
            "--settle-timeout", "120", "--", PROMPT,
        ]
        proc = subprocess.run(
            cmd, cwd=RUNTIME, env=env, capture_output=True, text=True, timeout=420,
        )
        result = parse_stream(proc.stdout, name, proc.returncode, home / "usage")
        marker = workspace / "check.ok"
        result["verified"] = result["succeeded"] and marker.is_file() and marker.read_text() == "5"
        return result


def main() -> None:
    required = ("GINNO_EXEC_BASE_URL", "GINNO_EXEC_API_KEY", "GINNO_EXEC_MODEL")
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"Missing settings: {', '.join(missing)}")
    from ginno_runtime.code_mode.runner import executor_available

    if not executor_available():
        raise SystemExit("Code Mode executor unavailable")
    report = {
        "model": os.environ["GINNO_EXEC_MODEL"],
        "A": run_case("traditional", False),
        "B": run_case("code-mode", True),
    }
    output = Path(os.environ.get("CM_OUT", "/tmp/code_mode_real_result.json"))
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"明细已存 {output}")


if __name__ == "__main__":
    main()
