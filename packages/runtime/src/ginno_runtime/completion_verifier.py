"""Completion verifier: turn a turn's tool receipts into done / failed / unknown.

The model's final prose is a claim, not evidence.  This module reads the
runtime's own tool receipts (the same records the stream emitted as
``tool.end``) and the final text, then returns a small verdict the UI can show
next to the turn:

* ``failed``  — at least one tool receipt failed (non-zero exit, error, denied)
* ``unknown`` — the prose claims completion/tests passed, but the receipts do
  not contain the matching evidence (or the turn made a claim with no tools)
* ``done``    — no failed receipts and no unsupported claim

The verifier is intentionally conservative and deterministic: it never calls a
model and never parses arbitrary prose for proof beyond recognising a small set
of claim phrases.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_TEST_CMD = re.compile(
    r"\b(pytest|vitest|jest|mocha|unittest|cargo\s+test|go\s+test|"
    r"npm\s+test|pnpm\s+test|yarn\s+test|bun\s+test|make\s+test|"
    r"ruff\s+check|tsc\s+--noEmit|cargo\s+(?:check|clippy)|mypy)\b",
    re.IGNORECASE,
)
_EXIT = re.compile(r"^\[exit\s+(-?\d+)\]", re.MULTILINE)
_CLAIM_TESTS = re.compile(
    r"(?:测试|tests?|pytest|vitest|cargo\s+test|test\s+suite).{0,16}"
    r"(?:通过|passed|pass|全绿|green|成功)|all\s+tests?\s+pass",
    re.IGNORECASE,
)
_CLAIM_DONE = re.compile(
    r"已完成|完成了|搞定|已修复|已实现|已上线|已提交|已生成|已保存|已写入|"
    r"\bfixed\b|\bimplemented\b|\bcompleted\b|\bcreated\b|\bsaved\b",
    re.IGNORECASE,
)
_CLAIM_ARTIFACT = re.compile(
    r"已生成|已保存|已写入|已创建|\bcreated\b|\bsaved\b|\bwritten\b",
    re.IGNORECASE,
)


def _exit_code(content: str) -> int | None:
    if content.startswith("[timeout"):
        return None
    match = _EXIT.search(content or "")
    return int(match.group(1)) if match else None


def _command(record: dict[str, Any]) -> str:
    args = record.get("args")
    if isinstance(args, dict):
        value = args.get("command")
        if isinstance(value, str):
            return value
    return ""


def _record_ok(record: dict[str, Any]) -> bool:
    if record.get("failed"):
        return False
    content = str(record.get("content") or "")
    code = _exit_code(content)
    if code is not None and code != 0:
        return False
    evidence = record.get("evidence")
    if isinstance(evidence, dict):
        if evidence.get("dispatched") is False:
            return False
        if evidence.get("verified") is False:
            return False
    return True


def verify_completion(final_text: str, tools: Iterable[dict[str, Any]] | None) -> dict[str, Any]:
    """Return ``{status, claims, evidence, conflicts, summary}`` for one turn."""
    records = [dict(item) for item in (tools or []) if isinstance(item, dict)]
    text = final_text or ""
    claims: list[str] = []
    if _CLAIM_TESTS.search(text):
        claims.append("tests_passed")
    if _CLAIM_DONE.search(text):
        claims.append("done")
    if _CLAIM_ARTIFACT.search(text):
        claims.append("artifact")

    evidence: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for record in records:
        name = str(record.get("name") or "")
        content = str(record.get("content") or "")
        command = _command(record)
        ok = _record_ok(record)
        item = {
            "kind": "tool",
            "name": name,
            "ok": ok,
            "exit_code": _exit_code(content),
        }
        if command:
            item["command"] = command[:300]
        evidence.append(item)
        if not ok:
            failures.append(item)

    validation = [
        item for item in evidence
        if item["ok"] and item["name"] == "bash" and _TEST_CMD.search(item.get("command", ""))
    ]
    writes = [
        item for item in evidence
        if item["ok"] and (
            item["name"] in ("write_file", "edit_file")
            or (item["name"] == "bash" and re.search(
                r"(?:^|\s)(?:tee|cp|mv|mkdir|touch|install)\b|>", item.get("command", "")))
        )
    ]

    conflicts: list[str] = []
    if failures:
        status = "failed"
        conflicts.append(f"{len(failures)} 个工具回执失败")
    elif "tests_passed" in claims and not validation:
        status = "unknown"
        conflicts.append("回复声称测试/校验通过，但没有成功的测试或校验命令回执")
    elif "done" in claims and not records:
        status = "unknown"
        conflicts.append("回复声称完成，但本回合没有任何工具回执")
    elif "artifact" in claims and not writes:
        status = "unknown"
        conflicts.append("回复声称已生成/保存产物，但没有写入或命令回执")
    else:
        status = "done"

    summary = {
        "done": "证据与回复一致",
        "failed": "存在失败的工具回执",
        "unknown": "证据不足，需用户确认",
    }[status]
    return {
        "status": status,
        "claims": claims,
        "evidence": evidence[:24],
        "conflicts": conflicts,
        "summary": summary,
    }
