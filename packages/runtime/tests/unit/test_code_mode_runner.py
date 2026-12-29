"""Deterministic ledger and worker integration using an isolated Ginno home."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from ginno_runtime import paths
from ginno_runtime.code_mode import runner, store
from ginno_runtime.tools.builtin import build_builtin_tools
from ginno_runtime.tools.native_result import NativeToolResult, invoke_native

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name != "posix", reason="POSIX worker fencing"),
]


async def allow(name, args):
    return {"decision": "allow", "args": args}


async def ask(name, args):
    return {"decision": "ask", "args": args}


async def unexpected(*args):
    pytest.fail("unexpected host callback")


def cell(code, **kwargs):
    return runner.drive(
        **{
            "project_slug": "project",
            "session_id": "session",
            "assistant_message_id": "ai",
            "outer_call_id": "outer",
            "origin_turn_id": "turn",
            "timeout_s": 30,
            "allowed_names": ["read_file", "write_file", "bash"],
            "scope_hash": "scope",
            "authorize": allow,
            "invoke": unexpected,
            "code": code,
            **kwargs,
        }
    )


def approve(result, decision="allow", **kwargs):
    return store.accept_approval(
        "project", "session", {**result["approval"], "decision": decision, **kwargs}
    )


def details(result):
    return store.run_details("project", "session", result["run_id"])


async def test_pure_cells_retain_heap_and_history_without_host_calls():
    first = await cell("x = [11, 13]\nsum(x)", authorize=unexpected)
    assert json.loads(first["content"]) == 24
    second = await cell("x[1] - x[0]", outer_call_id="next", authorize=unexpected)
    assert json.loads(second["content"]) == 2
    assert details(second)["innerCalls"] == []
    assert second["header"]["purePython"] is True and details(second)["purePython"] is True
    assert not store.run_details("project", "other-session", first["run_id"])
    assert store.run_headers("project", "session", ["outer", "next", "outer"]) == {
        "outer": first["header"],
        "next": second["header"],
    }
    data = store.private_dir("project")
    assert paths.is_code_mode_private_path(data.resolve() / "state.sqlite3")
    assert not paths.is_code_mode_private_path(data.parent.resolve() / "sessions")
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in data.iterdir())
    store.delete_session_runs("project", "session")
    assert details(first) is None
    assert store.run_headers("project", "session", ["outer"]) == {}


async def test_assignment_before_python_error_survives():
    failed = await cell("value = 42\n1 / 0")
    assert json.loads(failed["content"])["error"] == "python_error"
    next_cell = await cell("value", outer_call_id="next")
    assert json.loads(next_cell["content"]) == 42


async def test_thread_pool_import_reports_the_restriction_before_calling_any_tool():
    result = await cell(
        'from concurrent.futures import ThreadPoolExecutor\n'
        'tool("read_file", {"path": "unused.txt"})',
        authorize=unexpected,
    )
    receipt = json.loads(result["content"])
    assert receipt["error"] == "python_error"
    assert receipt["message"].startswith("ImportError:")
    assert "concurrent.futures" in receipt["message"] and "ThreadPoolExecutor" in receipt["message"]
    assert details(result)["innerCount"] == 0


@pytest.mark.parametrize("module", ["difflib", "subprocess", "shutil", "glob", "urllib.request"])
async def test_rejected_import_identifies_module_without_thread_pool_advice(module):
    result = await cell(f'import {module}\ntool("read_file", {{"path": "unused.txt"}})', authorize=unexpected)
    receipt = json.loads(result["content"])
    assert receipt["error"] == "python_error"
    assert receipt["message"].startswith("ImportError:")
    assert repr(module.split(".")[0]) in receipt["message"]
    assert "ThreadPoolExecutor" not in receipt["message"]
    assert "concurrent.futures" not in receipt["message"]
    assert details(result)["innerCount"] == 0


async def test_globals_reports_the_restriction_after_one_read():
    calls = []

    async def invoke(name, args, _budget):
        calls.append((name, args["path"]))
        return NativeToolResult("data", "data")

    result = await cell(
        'text = tool("read_file", {"path": "first.txt"})\n'
        'globals()["saved"] = text\n'
        'tool("read_file", {"path": "second.txt"})',
        invoke=invoke,
    )
    receipt = json.loads(result["content"])
    assert receipt["error"] == "python_error"
    assert receipt["message"].startswith("NameError:")
    assert "globals()" in receipt["message"] and "dictionary" in receipt["message"]
    assert details(result)["innerCount"] == 1
    assert calls == [("read_file", "first.txt")]


async def test_oversized_result_after_four_reads_is_compacted_and_keeps_the_data_for_a_zero_read_summary():
    calls = []
    text = "结" * 1_500
    filenames = ["a.txt", "b.txt", "c.txt", "d.txt"]

    async def invoke(name, args, _budget):
        calls.append((name, args["path"]))
        return NativeToolResult(text, text)

    source = 'data = {path: tool("read_file", {"path": path}) for path in ' + repr(filenames) + '}\ndata'
    compacted = await cell(source, invoke=invoke)
    assert compacted["status"] == "success"
    assert compacted["header"]["innerCount"] == 4
    assert await cell(source, authorize=unexpected) == compacted
    assert [step["status"] for step in details(compacted)["innerCalls"]] == ["ok"] * 4
    receipt = json.loads(compacted["content"])
    assert set(receipt) == {"_ginno_truncated", "result"}
    meta = receipt["_ginno_truncated"]
    assert meta["tier"] == "strings" and meta["original_bytes"] > 16 * 1024
    assert list(receipt["result"]) == filenames  # every path survives, only the bodies shrink
    assert all(v.endswith("]") and v.startswith("结" * 1000) for v in receipt["result"].values())
    assert len(compacted["content"].encode()) <= 16 * 1024
    assert compacted["content"] == details(compacted)["result"]
    summary = await cell('{name: len(text) for name, text in data.items()}', outer_call_id="summary", authorize=unexpected)
    assert summary["status"] == "success"
    assert json.loads(summary["content"]) == dict.fromkeys(filenames, len(text))
    assert details(summary)["innerCalls"] == []
    assert calls == [("read_file", path) for path in filenames]


async def test_oversized_single_string_keeps_head_and_the_full_variable():
    result = await cell('data = "a" * 17000\ndata', outer_call_id="lone")
    assert result["status"] == "success"
    receipt = json.loads(result["content"])
    assert receipt["_ginno_truncated"]["truncated_strings"] == 1
    body = receipt["result"]
    assert body.startswith("a" * 1000) and "...[+" in body
    kept = len(body.split("...[+", 1)[0])
    assert kept + int(body.split("[+", 1)[1].split(" ", 1)[0]) == 17000  # the stated loss is exact
    assert json.loads((await cell("len(data)", authorize=unexpected))["content"]) == 17000


async def test_oversized_snapshot_keeps_previous_variables_and_reports_the_result_limit(monkeypatch):
    first = await cell("kept = 7\nkept")
    assert first["status"] == "success"
    with monkeypatch.context() as limits:
        limits.setattr(runner, "MAX_SNAPSHOT", 1)
        failed = await cell('kept = 8\n"x" * 17000', outer_call_id="oversized")
    receipt = json.loads(failed["content"])
    assert receipt["error"] == "result_too_large" and "saved" not in receipt["message"]
    final = await cell("kept", outer_call_id="original", authorize=unexpected)
    assert json.loads(final["content"]) == 7


async def test_scope_change_while_dumping_oversized_result_discards_new_snapshot(monkeypatch):
    from pydantic_monty import AsyncMontySession

    valid = True
    dump = AsyncMontySession.dump

    async def revoke_during_dump(vm):
        nonlocal valid
        snapshot = await dump(vm)
        valid = False
        return snapshot

    with monkeypatch.context() as worker:
        worker.setattr(AsyncMontySession, "dump", revoke_during_dump)
        failed = await cell('data = "x" * 17000\ndata', scope_check=lambda: valid)
    assert json.loads(failed["content"])["error"] == "scope_changed"
    with store.connection("project") as db:
        assert db.execute("SELECT idle FROM cm_session WHERE session_id = 'session'").fetchone()["idle"] is None


async def test_duplicate_competing_stale_and_expired_approvals():
    code = 'tool("read_file", {"path":"first"})\ntool("read_file", {"path":"second"})'
    calls = []

    async def invoke(name, args, _budget):
        calls.append((name, args["path"]))
        return NativeToolResult("receipt", "receipt")

    first = await cell(code, authorize=ask, invoke=invoke)
    assert calls == []
    for wrong in (
        {"runId": "old"},
        {"approvalId": "old"},
        {"innerCallId": "old"},
        {"parentToolCallId": "old"},
    ):
        assert not approve(first, **wrong)
    assert not approve(first, "other")
    assert first == await cell(code, authorize=ask, invoke=invoke)
    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(lambda _: approve(first), [1, 2])) == [True, True]
    assert not approve(first, "deny")
    second = await cell(code, authorize=ask, invoke=invoke)
    assert calls == [("read_file", "first")]
    assert first["approval"]["innerCallId"] != second["approval"]["innerCallId"]
    assert not approve(first)
    with store.connection("project", write=True) as db:
        db.execute(
            "UPDATE cm_approval SET expires_at = 1 WHERE approval_id = ?",
            (second["approval"]["approvalId"],),
        )
    assert not approve(second)
    result = await cell(code, authorize=ask, invoke=invoke)
    assert json.loads(result["content"])["error"] == "approval_expired"
    assert calls == [("read_file", "first")]


async def test_pure_result_replayed_without_executor_does_not_advertise_execution(monkeypatch):
    result = await cell("40 + 2")
    assert result["header"]["purePython"] is True
    monkeypatch.setattr(runner, "executor_available", lambda: False)
    replayed = await cell("40 + 2", authorize=unexpected)
    assert replayed["status"] == "error"
    assert json.loads(replayed["content"])["error"] == "executor_unavailable"
    assert "purePython" not in replayed["header"]


async def test_scope_changes_revoke_heap_and_parked_approval():
    await cell("secret = 91\nsecret")
    code = 'tool("read_file", {"path":"protected"})'
    parked = await cell(code, outer_call_id="parked", authorize=ask)
    changed = await cell("secret", outer_call_id="reset", scope_hash="revoked")
    assert json.loads(changed["content"])["error"] == "scope_changed"
    assert not approve(parked)
    result = await cell("secret", outer_call_id="check", scope_hash="revoked")
    assert json.loads(result["content"])["error"] == "python_error"
    assert details(parked)["innerCalls"][0]["status"] == "stopped"


async def test_task_environment_change_starts_empty_and_revokes_previous_approval():
    await cell("prior_task = 91", scope_hash="task-a")
    migrated = await cell("prior_task", outer_call_id="migrate", scope_hash="task-a", authority_hash="same-permissions")
    assert json.loads(migrated["content"]) == 91
    code = 'tool("read_file", {"path":"protected"})'
    parked = await cell(code, outer_call_id="parked", authorize=ask,
                        scope_hash="task-a", authority_hash="same-permissions")

    new_task = await cell("40 + 2", outer_call_id="fresh", scope_hash="task-b", authority_hash="same-permissions")
    assert new_task["status"] == "success" and json.loads(new_task["content"]) == 42
    assert not approve(parked)
    assert details(parked)["innerCalls"][0]["status"] == "stopped"
    empty = await cell("prior_task", outer_call_id="verify", scope_hash="task-b", authority_hash="same-permissions")
    assert json.loads(empty["content"])["error"] == "python_error"
    changed = await cell("40 + 2", outer_call_id="changed", scope_hash="task-c", authority_hash="different-permissions")
    assert json.loads(changed["content"])["error"] == "scope_changed"


async def test_executor_loss_retires_stored_approval_and_heap(monkeypatch):
    await cell("secret = 91\nsecret")
    code = 'tool("read_file", {"path":"protected"})'
    parked = await cell(code, outer_call_id="parked", authorize=ask)
    with monkeypatch.context() as disabled:
        disabled.setattr(runner, "executor_available", lambda: False)
        unavailable = await cell(code, outer_call_id="parked", authorize=unexpected)
        assert json.loads(unavailable["content"])["error"] == "executor_unavailable"
    assert not approve(parked)
    result = await cell("secret", outer_call_id="next")
    assert json.loads(result["content"])["error"] == "python_error"


async def test_target_changes_after_approval_and_stop_parked():
    target = 10

    def operation_scope(name, args):
        return [name, args["path"], target]

    code = 'tool("write_file", {"path":"report.txt", "content":"text"})'
    waiting = await cell(code, authorize=ask, operation_scope=operation_scope)
    assert approve(waiting)
    target = 11
    result = await cell(code, operation_scope=operation_scope, authorize=unexpected)
    assert json.loads(result["content"])["error"] == "operation_scope_changed"
    waiting = await cell(code, outer_call_id="stop", authorize=ask)
    assert store.cancel_pending_run("project", "session", waiting["run_id"])
    assert not approve(waiting)
    result = await cell(code, outer_call_id="stop", authorize=unexpected)
    assert json.loads(result["content"])["error"] == "cancelled"


async def test_outer_wait_and_rewrite_preserve_original_source():
    async def outer(args):
        return {"decision": "ask", "args": {**args, "code": "4 * 3"}}

    parked = await cell("0", outer_authorize=outer, authorize=unexpected)
    assert parked["approval"]["innerCallId"].endswith("/0")
    assert details(parked)["innerCount"] == 0
    assert approve(parked)
    result = await cell("0", outer_authorize=unexpected, authorize=unexpected)
    assert json.loads(result["content"]) == 12
    assert details(result)["code"] == "0"
    assert details(result)["effectiveCode"] == "4 * 3"


async def test_outer_takeover_with_code_key_is_returned_without_running_it():
    value = {"code": "0 / 0"}

    async def outer(args):
        return {"decision": "takeover", "args": args, "value": value}

    result = await cell("0 / 0", outer_authorize=outer, authorize=unexpected)
    assert json.loads(result["content"]) == value
    assert result["status"] == "success"
    assert "purePython" not in result["header"]
    assert "purePython" not in details(result)
    assert "purePython" not in store.run_headers("project", "session", ["outer"])["outer"]
    assert await cell("0 / 0", outer_authorize=unexpected, authorize=unexpected) == result


async def test_budget_terminal_and_denial_catchable():
    calls = []

    async def invoke(name, args, _budget):
        calls.append(name)
        return NativeToolResult("value", "display")

    code = 'for i in range(40):\n    tool("read_file", {"path":"fixture.txt"})\n"unreachable"'
    result = await cell(code, invoke=invoke)
    assert json.loads(result["content"])["error"] == "budget_exceeded"
    assert calls == ["read_file"] * 32
    result = await cell('"a" * 17000', outer_call_id="large")
    assert json.loads(result["content"])["_ginno_truncated"]["original_bytes"] > 17000
    result = await cell(
        'try:\n    tool("bash", {})\nexcept PermissionError:\n    x = "denied"\nx',
        outer_call_id="deny",
        allowed_names=["read_file"],
        authorize=unexpected,
    )
    # A catalog change clears the previous generation before a new cell can start.
    assert json.loads(result["content"])["error"] == "scope_changed"
    result = await cell(
        'try:\n    tool("bash", {})\nexcept PermissionError:\n    x = "denied"\nx',
        outer_call_id="catch",
        allowed_names=["read_file"],
        authorize=unexpected,
    )
    assert json.loads(result["content"]) == "denied"
    assert details(result)["innerCalls"][0]["status"] == "denied"


async def test_cancellation_during_invoke_fences_later_steps():
    entered = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    async def invoke(name, args, _budget):
        calls.append(name)
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    code = 'tool("bash", {"command":"true"})\ntool("write_file", {})'
    task = asyncio.create_task(cell(code, invoke=invoke))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    result = await cell(code, authorize=unexpected)
    assert json.loads(result["content"])["error"] == "execution_uncertain"
    assert details(result)["innerCalls"][0]["status"] == "unknown"
    assert calls == ["bash"]


_WRITE = r'saved = tool("write_file", {"path":"result.txt", "content":"结果\n"})'
_WRITE_BASH = (
    _WRITE
    + '\nchecked = tool("bash", {"command":"wc -c < result.txt"})\n[saved["bytes_written"], int(checked["stdout"])]'
)


async def _child(workspace, crash):
    tools = {tool.name: tool for tool in build_builtin_tools(workspace=str(workspace))}

    async def invoke(name, args, budget):
        with (workspace / "invocations.log").open("a") as log:
            log.write(name + "\n")
        native = await invoke_native(tools[name], args, budget)
        if crash == "claimed" or (crash == "claimed_bash" and name == "bash"):
            os._exit(73)
        return native

    async def emit(event, payload):
        if crash == "receipt" and event == "repl.inner.end" and payload["name"] == "write_file":
            assert payload["status"] == "ok"
            os._exit(74)

    async def authorize(name, args):
        return await (ask if name == "bash" else allow)(name, args)

    return await cell(_WRITE_BASH, authorize=authorize, invoke=invoke, emit=emit)


def _host(workspace, crash="none"):
    completed = subprocess.run(
        [sys.executable, __file__, str(workspace), crash],
        text=True,
        capture_output=True,
        timeout=15,
    )
    if crash == "none":
        assert completed.returncode == 0, completed.stderr
        return json.loads(completed.stdout)
    assert completed.returncode == {"claimed": 73, "claimed_bash": 73, "receipt": 74}[crash], (
        completed.stderr
    )


@pytest.mark.parametrize("crash", ["receipt", "claimed"])
def test_real_native_write_and_multi_process_recovery(tmp_path, crash):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _host(workspace, crash)
    result = _host(workspace)
    assert (workspace / "result.txt").read_text() == "结果\n"
    assert (workspace / "invocations.log").read_text().splitlines() == ["write_file"]
    if crash == "claimed":
        assert json.loads(result["content"])["error"] == "execution_uncertain"
        assert details(result)["innerCalls"][0]["status"] == "unknown"
        assert details(result)["innerCalls"][0]["evidence"] == {
            "dispatched": None, "verified": None, "code": "OUTCOME_UNKNOWN",
        }
        assert result == _host(workspace)
        assert (workspace / "invocations.log").read_text().splitlines() == ["write_file"]
        return
    assert result["phase"] == "waiting_approval"
    assert approve(result) and approve(result)
    completed = _host(workspace)
    assert json.loads(completed["content"]) == [7, 7]
    assert [step["name"] for step in details(completed)["innerCalls"]] == ["write_file", "bash"]
    assert (workspace / "invocations.log").read_text().splitlines() == ["write_file", "bash"]
    with store.connection("project") as db:
        assert all(
            row[0] is None and row[1] is None
            for row in db.execute("SELECT receipt, args FROM cm_step")
        )


def test_claimed_bash_with_missing_receipt_is_not_restarted(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    waiting = _host(workspace)
    assert approve(waiting)
    _host(workspace, "claimed_bash")
    completed = _host(workspace)
    assert json.loads(completed["content"])["error"] == "execution_uncertain"
    assert [step["status"] for step in details(completed)["innerCalls"]] == ["ok", "unknown"]
    assert (workspace / "invocations.log").read_text().splitlines() == ["write_file", "bash"]


@pytest.mark.parametrize("crash,expected", [("claimed", "execution_uncertain"), ("receipt", "cancelled")])
async def test_new_cell_after_host_exit_retires_only_abandoned_run(tmp_path, crash, expected):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _host(workspace, crash)
    result = await cell("40 + 2", outer_call_id="fresh")
    assert result["content"] == "42"
    old = _host(workspace)
    assert json.loads(old["content"])["error"] == expected
    assert (workspace / "invocations.log").read_text().splitlines() == ["write_file"]
    assert details(old)["innerCalls"][0]["status"] == ("unknown" if crash == "claimed" else "ok")


async def test_new_cell_leaves_current_approval_answerable():
    parked = await cell('tool("read_file", {"path":"fixture"})', authorize=ask)
    fresh = await cell("42", outer_call_id="fresh")
    assert json.loads(fresh["content"])["error"] == "session_busy"
    assert approve(parked, "deny")
    assert details(parked)["status"] == "waiting_approval"


if __name__ == "__main__":
    result = asyncio.run(_child(Path(sys.argv[1]), sys.argv[2]))
    print(json.dumps(result), flush=True)
    # The worker and event loop have closed. End this short-lived fixture after
    # delivering its receipt to the parent. PyO3 has a race between its result
    # delivery thread and CPython finalization (pyo3-async-runtimes#93).
    os._exit(0)
