"""Native receipts, ordinary projections, and the managed shell lifecycle."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from pathlib import Path

import pytest
from langchain_core.tools import StructuredTool

from ginno_runtime.files.code_changes import parse_code_marker
from ginno_runtime.tools import builtin
from ginno_runtime.tools.native_result import invoke_native, native_supported

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def tools(workspace, monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    return {tool.name: tool for tool in builtin.build_builtin_tools(str(workspace))}


@pytest.mark.asyncio
async def test_native_identity_and_validation(tools, workspace):
    def third_party(path: str) -> str:
        return path

    impostor = StructuredTool.from_function(third_party, name="read_file", description="same name")
    assert {name for name, tool in tools.items() if native_supported(tool)} == {
        "read_file", "write_file", "glob_files", "grep_files", "bash",
    }
    real = tools["read_file"].model_copy(update={"description": "request-specific description"})
    assert native_supported(real)
    assert not native_supported(real.model_copy(update={"name": "renamed"}))
    assert not native_supported(impostor)
    assert (await invoke_native(impostor, {"path": "unused"}, 5)).error
    invalid = await invoke_native(tools["write_file"], {"path": "missing", "content": ["private"]}, 5)
    assert invalid.error and "content" in invalid.error and "private" not in invalid.error
    assert not (workspace / "missing").exists()
    extra = await invoke_native(tools["bash"], {"command": "true", "cwd": str(workspace)}, 5)
    assert extra.error and "unexpected" in extra.error


@pytest.mark.asyncio
async def test_native_read_distinguishes_data_errors_and_pagination(workspace, monkeypatch):
    monkeypatch.setattr(builtin, "READ_MAX_LINES", 2)
    path = workspace / "report.txt"
    path.write_text("[error] legitimate text\nsecond\nthird\n", encoding="utf-8")
    read = builtin.build_builtin_tools(str(workspace), observe_path=lambda _: "\nDISCOVERY")[0]

    result = await invoke_native(read, {"path": "report.txt", "limit": 1}, 5)
    assert result.value == "[error] legitimate text\n"
    assert result.error is None and not result.data_partial and result.next_offset == 2
    assert result.display == read.invoke({"path": "report.txt", "limit": 1})
    assert result.display.endswith("DISCOVERY")

    partial = await invoke_native(read, {"path": "report.txt"}, 5)
    assert partial.data_partial and partial.next_offset == 3
    assert "offset=3" in partial.value
    page = await invoke_native(read, {"path": "report.txt", "offset": partial.next_offset}, 5)
    assert page.value == "third\n" and not page.data_partial
    failure = await invoke_native(read, {"path": "missing.txt"}, 5)
    assert failure.value is None and failure.error == "[error] file not found: missing.txt"


@pytest.mark.parametrize("use_fallback", [False, True])
@pytest.mark.asyncio
async def test_native_search_reports_truncation_and_errors(tools, workspace, monkeypatch, use_fallback):
    monkeypatch.setattr(builtin, "GLOB_MAX_HITS", 1)
    if use_fallback:
        monkeypatch.setattr(builtin, "_grep_via_rg", lambda *args: None)
    elif builtin.shutil.which("rg") is None:
        pytest.skip("ripgrep unavailable")
    for name in ("[error] report.txt", "second.txt", "third.txt"):
        (workspace / name).write_text("marker\n", encoding="utf-8")
    glob = await invoke_native(tools["glob_files"], {"pattern": "*.txt"}, 5)
    assert glob.error is None and glob.data_partial and "narrow" in glob.value
    grep = await invoke_native(tools["grep_files"], {"pattern": "marker", "max_hits": 2}, 5)
    assert grep.error is None and grep.data_partial and "narrow" in grep.value
    assert sum(line.endswith(":1:marker") for line in grep.value.splitlines()) == 2
    no_match = await invoke_native(tools["grep_files"], {"pattern": "no such line"}, 5)
    assert no_match.value == "" and no_match.display == "(no matches)"
    invalid = await invoke_native(tools["grep_files"], {"pattern": "["}, 5)
    assert invalid.error and "invalid regex" in invalid.error
    bad_root = await invoke_native(tools["glob_files"], {"pattern": "*", "root": "missing"}, 5)
    assert bad_root.error and bad_root.value is None


@pytest.mark.asyncio
async def test_native_revoke_after_prepare_before_baseline(workspace, monkeypatch):
    from ginno_runtime.hooks import prepare

    write = next(t for t in builtin.build_builtin_tools(str(workspace)) if t.name == "write_file")
    events = []

    def guard():
        events.append("guard")
        if events.count("guard") == 2:
            raise PermissionError("revoked after Prepare")

    monkeypatch.setattr(builtin, "_baseline_snapshot", lambda *args: events.append("baseline"))
    with prepare.bind("synthetic", None), pytest.raises(PermissionError, match="revoked after Prepare"):
        await invoke_native(write, {"path": "blocked.txt", "content": "x"}, 5, guard=guard)
    assert events == ["guard", "guard"]
    assert not (workspace / "blocked.txt").exists()


@pytest.mark.asyncio
async def test_native_write_receipt_guard_and_read_only_mount(workspace, monkeypatch):
    ro = workspace / "ro"
    ro.mkdir()
    untouched = ro / "tracked.txt"
    untouched.write_text("original", encoding="utf-8")
    tools = {tool.name: tool for tool in builtin.build_builtin_tools(
        str(workspace), context_dirs=[{"path": str(ro), "access": "ro"}],
    )}
    operations = []
    atomic_write = builtin._atomic_write_text

    def record_write(path, text):
        operations.append(path)
        atomic_write(path, text)

    monkeypatch.setattr(builtin, "_atomic_write_text", record_write)
    tool = tools["write_file"]
    args = {"path": "report.md", "content": "中文🌱\n"}
    receipt = await invoke_native(tool, args, 5, guard=lambda: operations.append("guard"))
    written = workspace / "report.md"
    assert receipt.value == {"path": "report.md", "bytes_written": 11}
    assert written.read_bytes() == args["content"].encode("utf-8")
    assert operations == ["guard", "guard", written]
    native_change, = parse_code_marker(receipt.display)
    ordinary_change, = parse_code_marker(tool.invoke(args))
    assert native_change["path"] == ordinary_change["path"] == str(written)
    assert native_change["op"] == ordinary_change["op"] == "write"
    assert operations == ["guard", "guard", written, written]
    assert receipt.display.startswith("wrote 4 bytes")
    assert receipt.diff["op"] == "add" and "+中文🌱" in receipt.diff["text"]
    overwritten = await invoke_native(tool, {**args, "content": "replacement"}, 5)
    assert overwritten.diff["op"] == "overwrite"
    assert "-中文🌱" in overwritten.diff["text"] and "+replacement" in overwritten.diff["text"]

    denied = await invoke_native(tool, {"path": str(untouched), "content": "changed"}, 5)
    assert denied.error and "read-only" in denied.error
    assert untouched.read_text() == "original"
    assert operations == ["guard", "guard", written, written, written]

    def revoke():
        raise PermissionError("scope changed")

    with pytest.raises(PermissionError, match="scope changed"):
        await invoke_native(tool, {"path": "revoked.txt", "content": "no"}, 5, guard=revoke)
    assert not (workspace / "revoked.txt").exists()
    assert operations == ["guard", "guard", written, written, written]


@pytest.mark.asyncio
async def test_native_shell_effective_context_and_exit_streams(workspace, monkeypatch):
    mount = workspace / "mounted"
    mount.mkdir()
    (mount / "input.txt").write_text("project input", encoding="utf-8")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr("ginno_runtime.tools.env_inject.build_child_env", lambda: {
        **os.environ, "NATIVE_TOOL_TEST_ENV": "injected",
    })
    observed = []

    def rewrite(command):
        observed.append(command)
        return "printf '%s:' \"$NATIVE_TOOL_TEST_ENV\"; cat input.txt; printf 'oops' >&2; exit 7"

    monkeypatch.setattr("ginno_runtime.tools.rtk_bridge.rewrite", rewrite)
    tool = builtin.build_builtin_tools(
        str(workspace), primary_path=str(mount), context_dirs=[{"path": str(mount), "access": "rw"}],
    )[-1]
    result = await invoke_native(tool, {"command": "approved command"}, 5)
    assert result.error is None and not result.data_partial
    assert observed == ["approved command"]
    assert result.value == {
        "exit_code": 7, "stdout": "injected:project input", "stderr": "oops", "timed_out": False,
        "stdout_truncated": False, "stderr_truncated": False,
    }
    assert tool.invoke({"command": "approved command"}) == result.display
    assert result.display == "[exit 7]\ninjected:project input\n--- stderr ---\noops"


@pytest.mark.asyncio
async def test_native_shell_honors_guard_and_sandbox(tools, workspace, monkeypatch):
    tool = tools["bash"]
    args = {"command": "printf bad > marker.txt"}

    def revoke():
        raise PermissionError("scope changed")

    with pytest.raises(PermissionError, match="scope changed"):
        await invoke_native(tool, args, 5, guard=revoke)
    assert not (workspace / "marker.txt").exists()

    from ginno_runtime.tools import sandbox

    monkeypatch.setenv(sandbox.ENV_ROOT, str(workspace))
    monkeypatch.delenv(sandbox.ENV_DISABLE, raising=False)
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "")
    denied = await invoke_native(tool, args, 5)
    assert denied.error and "sandbox required but unavailable" in denied.error
    assert not (workspace / "marker.txt").exists()


@pytest.mark.asyncio
async def test_native_shell_separate_caps_and_readable_spill(tools):
    result = await invoke_native(tools["bash"], {"command": (
        "printf 'start\\n'; yes stdout | head -c 80000; printf 'end\\n'; "
        "(yes stderr | head -c 60000; printf 'stderr-end\\n') >&2"
    )}, 5)
    assert result.error is None and result.data_partial
    assert result.value["stdout_truncated"] and result.value["stderr_truncated"]
    assert result.value["stdout"].startswith("start\n") and result.value["stdout"].endswith("end\n")
    assert len(result.value["stdout"]) < 40_000 and len(result.value["stderr"]) < 25_000
    page = await invoke_native(tools["read_file"], {"path": result.value["stdout_ref"], "limit": 2}, 5)
    assert page.error is None and "stdout" in page.value


@pytest.mark.asyncio
async def test_native_shell_does_not_spill_into_read_only_primary(workspace, monkeypatch):
    mount = workspace / "ro"
    mount.mkdir()
    monkeypatch.setenv("SHELL", "/bin/sh")
    tool = builtin.build_builtin_tools(
        str(workspace), primary_path=str(mount), context_dirs=[{"path": str(mount), "access": "ro"}],
    )[-1]
    result = await invoke_native(tool, {"command": "yes output | head -c 90000"}, 5)
    assert result.error is None and result.value["stdout_truncated"]
    assert "stdout_ref" not in result.value
    assert list(mount.iterdir()) == []


def _is_running(pid):
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=2,
    ).stdout.strip()
    # On Linux a killed child can briefly remain as a zombie under PID 1.
    return bool(state) and not state.startswith("Z")


def _cleanup_child(pidfile: Path):
    if pidfile.exists() and (raw := pidfile.read_text().strip()):
        pid = int(raw)
        if _is_running(pid):
            os.kill(pid, signal.SIGKILL)


_CHILD_COMMAND = "sleep 15 & echo \"$!\" > child.pid; printf early; printf warning >&2; wait"


@pytest.mark.parametrize("outer_budget,command_budget", [(1, 10), (5, 1)])
@pytest.mark.asyncio
async def test_native_shell_timeout_keeps_partial_streams_and_background_child(
    tools, workspace, outer_budget, command_budget,
):
    """超时只停前台（shell 的 ``wait``）；``sleep 15 &`` 后台任务按契约存活
    （2026-12-22，foreground_shell 模块注释）。退出码由 shell 决定（SIGINT 后
    128+2 或自定义），只断言非零。"""
    pidfile = workspace / "child.pid"
    try:
        result = await asyncio.wait_for(invoke_native(tools["bash"], {
            "command": _CHILD_COMMAND, "timeout": command_budget,
        }, outer_budget), 6)
        assert result.error is None and not result.uncertain
        value = result.value
        assert value["timed_out"] is True
        assert value["exit_code"] not in (None, 0)
        assert value["stdout"] == "early" and value["stderr"] == "warning"
        assert value["stdout_truncated"] is False and value["stderr_truncated"] is False
        assert _is_running(int(pidfile.read_text())), "background `&` job killed on timeout"
    finally:
        _cleanup_child(pidfile)


@pytest.mark.asyncio
async def test_native_shell_cancellation_stops_foreground_and_keeps_background(tools, workspace):
    pidfile = workspace / "child.pid"
    task = asyncio.create_task(invoke_native(tools["bash"], {"command": _CHILD_COMMAND}, 15))
    try:
        async with asyncio.timeout(4):
            while not (pidfile.exists() and pidfile.read_text().strip()):
                await asyncio.sleep(0.01)
        pid = int(pidfile.read_text())
        assert _is_running(pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 6)
        # 契约：stop 与超时同路径——前台停、后台 `&` 任务留着
        assert _is_running(pid)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        _cleanup_child(pidfile)


@pytest.mark.asyncio
async def test_native_shell_launch_failure(tools, workspace, monkeypatch):
    monkeypatch.setenv("SHELL", str(workspace / "missing shell"))
    result = await invoke_native(tools["bash"], {"command": "printf unreachable"}, 5)
    assert result.error and "cannot execute" in result.error
    assert result.value is None and not result.uncertain


async def test_read_character_cap_marks_the_unread_line_in_both_entry_points(tools, workspace):
    first, second = "a" * 110_000, "b" * 110_000
    (workspace / "long.txt").write_text(f"{first}\n{second}\n", encoding="utf-8")
    read = tools["read_file"]
    args = {"path": "long.txt"}
    page = await invoke_native(read, args, 5)
    assert page.data_partial and page.next_offset == 2
    assert "offset=2" in page.value and "offset=2" in read.invoke(args)
    rest = await invoke_native(read, {**args, "offset": page.next_offset}, 5)
    assert rest.value == second + "\n" and not rest.data_partial
