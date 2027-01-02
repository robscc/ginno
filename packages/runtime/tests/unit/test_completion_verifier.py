"""Completion verifier: turn receipts + final prose into done/failed/unknown."""
from __future__ import annotations

import pytest

from ginno_runtime.completion_verifier import verify_completion

pytestmark = pytest.mark.unit


def bash(command: str, content: str, *, failed: bool = False):
    return {"name": "bash", "args": {"command": command}, "content": content, "failed": failed}


def test_done_when_tests_pass_with_receipt():
    result = verify_completion(
        "已修复并跑完测试，全部通过。",
        [bash("pytest -q", "[exit 0]\n12 passed")],
    )
    assert result["status"] == "done"
    assert result["conflicts"] == []
    assert result["evidence"][0]["exit_code"] == 0


def test_failed_when_tool_receipt_failed():
    result = verify_completion(
        "已完成。",
        [bash("pytest -q", "[exit 1]\n1 failed")],
    )
    assert result["status"] == "failed"
    assert result["conflicts"]


def test_unknown_when_tests_claimed_without_test_receipt():
    result = verify_completion(
        "测试全部通过，已完成。",
        [bash("ls", "[exit 0]\nREADME.md")],
    )
    assert result["status"] == "unknown"
    assert any("测试" in item for item in result["conflicts"])


def test_unknown_when_done_claimed_without_any_tool():
    result = verify_completion("已完成修复。", [])
    assert result["status"] == "unknown"
    assert result["claims"] == ["done"]


def test_done_for_plain_chat_without_claims():
    result = verify_completion("好的，我来解释一下这个函数。", [])
    assert result["status"] == "done"


def test_unknown_when_artifact_claimed_without_write_receipt():
    result = verify_completion("已生成报告。", [bash("ls", "[exit 0]\nREADME.md")])
    assert result["status"] == "unknown"
    assert any("产物" in item for item in result["conflicts"])


def test_validation_commands_count_as_evidence():
    result = verify_completion(
        "ruff 检查通过。",
        [bash("ruff check .", "[exit 0]\nAll checks passed!")],
    )
    assert result["status"] == "done"
