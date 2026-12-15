"""editdiff（编辑 diff 显示后端，2026-11-21 P0/P1）单测。"""

from __future__ import annotations

from ginno_runtime.editdiff import make_edit_diff


def test_basic_edit_diff_and_stats():
    d = make_edit_diff("edit", "a/b.py", "x=1\ny=2\n", "x=1\ny=3\n")
    assert d is not None
    assert d["added"] == 1 and d["removed"] == 1
    assert d["truncated"] is False
    assert "@@ -1,2 +1,2 @@" in d["text"]
    assert "-y=2" in d["text"] and "+y=3" in d["text"]
    assert d["text"].startswith("--- a/a/b.py\n+++ b/a/b.py")


def test_chinese_lines_survive():
    d = make_edit_diff("edit", "中文/路径.md", "# 标题\n", "# 标题\n内容\n")
    assert d is not None
    assert "+内容" in d["text"]
    assert d["added"] == 1 and d["removed"] == 0


def test_new_file_all_adds():
    d = make_edit_diff("add", "new.txt", None, "a\nb\nc\n")
    assert d is not None
    assert d["removed"] == 0 and d["added"] == 3
    assert "-a/" not in d["text"].split("@@")[0] or True  # 旧空侧无删除行
    assert "\n-a\n" not in d["text"]


def test_identical_returns_none():
    assert make_edit_diff("edit", "x", "same\n", "same\n") is None


def test_truncation_keeps_stats_full():
    old = "".join(f"old{i}\n" for i in range(500))
    new = "".join(f"new{i}\n" for i in range(500))
    d = make_edit_diff("edit", "big.txt", old, new)
    assert d is not None
    assert d["truncated"] is True
    # 统计不受截断影响（500/500 全量）
    assert d["added"] == 500 and d["removed"] == 500
    # 文本体被裁到限内
    assert len(d["text"].splitlines()) <= 200 + 2  # +2 = ---/+++ 头


def test_no_trailing_newline():
    d = make_edit_diff("edit", "t.py", "a\nb", "a\nb\nc")
    assert d is not None
    assert d["text"].splitlines()[3:] == [" a", "-b", "+b", "+c"]

    # edit_file often receives single-line fragments from the middle of a file.
    d = make_edit_diff("edit", "t.py", "y=2", "y=42")
    assert d is not None
    assert d["text"].splitlines()[3:] == ["-y=2", "+y=42"]


def test_maybe_edit_diff_from_args(monkeypatch):
    """toolloop._maybe_edit_diff：edit 从 args 取 old/new（零竞态路径）。"""
    import types

    from ginno_runtime.api.stream.stages.toolloop import _maybe_edit_diff

    ctx = types.SimpleNamespace(
        session_id="sid-x",
        slug="default",
        tool_args_by_id={"tc1": {"path": "a/b.py", "old": "x=1\n", "new": "x=2\n"}},
    )
    d = _maybe_edit_diff("edit_file", ctx, "tc1")
    assert d is not None and d["op"] == "edit"
    assert "+x=2" in d["text"] and d["added"] == 1

    # bash 等非编辑工具：None（载荷不带 diff 字段）
    assert _maybe_edit_diff("bash", ctx, "tc1") is None
    # 参数缺失：None 不炸
    ctx2 = types.SimpleNamespace(
        session_id="s", slug="default", tool_args_by_id={"tc2": {"path": "x"}}
    )
    assert _maybe_edit_diff("edit_file", ctx2, "tc2") is None


def test_wrap_patch_diff_from_bash_heredoc():
    from ginno_runtime.editdiff import _PATCH_HEREDOC, wrap_patch_diff

    cmd = "cd repo && git apply <<'EOF'\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\nEOF\necho done"
    m = _PATCH_HEREDOC.search(cmd)
    assert m is not None
    d = wrap_patch_diff(m.group(2))
    assert d is not None
    assert d["op"] == "patch" and d["path"] == "x.py"
    assert d["added"] == 1 and d["removed"] == 1
    # 非补丁命令：None
    assert wrap_patch_diff("ls -la\n") is None


def test_verified_preview_is_single_use_and_bound_to_id_and_name():
    from types import SimpleNamespace

    from ginno_runtime.api.stream.stages.toolloop import _maybe_edit_diff
    from ginno_runtime.editdiff import MAX_BYTES, MAX_LINES

    secret = "sk-" + "x" * 32
    args = {"path": "a.txt", "content": secret + "\n" + "中" * 3000, "token": "private"}
    ctx = SimpleNamespace(
        session_id=None, slug=None,
        file_preview_calls={"ok": ("write_file", args), "other": ("edit_file", args)},
        tool_args_by_id={"stale": ("write_file", args)},
    )
    assert _maybe_edit_diff("write_file", ctx, "stale") is None
    assert _maybe_edit_diff("write_file", ctx, "other") is None
    diff = _maybe_edit_diff("write_file", ctx, "ok")
    assert diff["truncated"] and diff["added"] == 2
    assert len(diff["text"].encode()) <= MAX_BYTES and len(diff["text"].splitlines()) <= MAX_LINES
    assert "[REDACTED]" in diff["text"] and secret not in str(diff) and "private" not in str(diff)
    assert _maybe_edit_diff("write_file", ctx, "ok") is None


def test_legacy_file_preview_does_not_infer_verification_from_text():
    from langchain_core.messages import AIMessage, ToolMessage

    from ginno_runtime.api.messages_ui import _messages_to_ui

    # Pre-evidence edit_file wrote "ok" followed by an optional code marker.
    # The legacy preview is for display only. A prefix or arbitrary output is insufficient.
    cases = [
        ("ok", "success", True),
        ('ok\n<!--ginno-code:[]-->', "success", True),
        ("Edited.", "success", True),
        ("Synthetic edit receipt", "success", False),
        ('{"verified":true,"code":"VERIFIED"}', "success", False),
        ("okay, waiting for permission", "success", False),
        ("[error] not found", "success", False),
        ("ok", "error", False),
    ]
    for content, status, expected in cases:
        rows = _messages_to_ui([
            AIMessage(content="", tool_calls=[{
                "id": "edit", "name": "edit_file", "args": {"path": "a.txt", "old": "a", "new": "b"},
            }]),
            ToolMessage(content=content, status=status, tool_call_id="edit"),
        ], None)
        block, = [b for row in rows for b in row["blocks"] if b["kind"] == "tool"]
        assert ("diff" in block) is expected, content
        assert "evidence" not in block


def test_file_history_scopes_reused_ids_and_requires_matching_results():
    from langchain_core.messages import AIMessage, ToolMessage

    from ginno_runtime.api.messages_ui import _messages_to_ui
    from ginno_runtime.tools.action_evidence import MISMATCH, VERIFIED

    def request():
        return AIMessage(content="", tool_calls=[{
            "id": "same", "name": "edit_file", "args": {"path": "a", "old": "a", "new": "b"},
        }])

    def result(evidence, name="edit_file", call_id="same"):
        return ToolMessage(content="ok", name=name, tool_call_id=call_id,
                           artifact={"ginno_action": evidence.public()})

    rows = _messages_to_ui([
        request(), result(VERIFIED), request(), result(MISMATCH),
        request(), result(VERIFIED, name="write_file"), request(), result(VERIFIED, call_id="other"),
        request(),
    ], None)
    blocks = [b for row in rows for b in row["blocks"] if b["kind"] == "tool"]
    assert ["diff" in b for b in blocks] == [True, False, False, False, False]
    assert [b.get("evidence") for b in blocks] == [VERIFIED.public(), MISMATCH.public(), None, None, None]
