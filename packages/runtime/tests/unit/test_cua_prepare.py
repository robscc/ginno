"""Dispatch counts are the oracle, not wording returned by a page or a model."""

import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from ginno_runtime import paths
from ginno_runtime.hooks import prepare
from ginno_runtime.hooks.dispatcher import HookDispatcher, HookResult
from ginno_runtime.tools import builtin, shell_tool
from ginno_runtime.tools.action_evidence import REJECTED, VERIFIED

pytestmark = pytest.mark.unit


@pytest.fixture
def tools(tmp_path):
    (tmp_path / "work").mkdir()
    return {t.name: t for t in builtin.build_builtin_tools(str(tmp_path / "work"))}


def call(name, **args):
    return dict(type="tool_call", name=name, id="c", args=args)


@pytest.mark.parametrize("outcome", ["deny", "error", "permission", "target", "allow", "cancelled"])
async def test_local_gate(tools, tmp_path, monkeypatch, caplog, outcome):
    writes = Mock(wraps=builtin._atomic_write_text)
    monkeypatch.setattr(builtin, "_atomic_write_text", writes)
    target = tmp_path / "work/file"
    target.write_text("before")
    calls = []

    class Listener:
        async def dispatch(self, event, **kwargs):
            calls.append(event)
            if outcome == "error":
                raise RuntimeError("private-error")
            if outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome == "permission":
                paths.settings_path().touch()
            if outcome == "target":
                target.write_text("external")
            return [HookResult(block=outcome == "deny", reason="private-error")]

    with prepare.bind("s", Listener()):
        result = await tools["write_file"].ainvoke(
            call("write_file", path="file", content="private-text")
        )
    assert len(calls) == 1 and calls[0].name == "Prepare"
    assert calls[0].context.keys() == {"tool", "backend", "operation_id"}
    assert "private-" not in str(calls) + caplog.text + str(result.content)
    assert writes.call_count == int(outcome == "allow")
    assert result.artifact == (VERIFIED if outcome == "allow" else REJECTED)
    if outcome != "allow":
        assert "PREPARE_" in result.content


async def test_validation_before_prepare_and_shell_veto(tools, tmp_path, monkeypatch):
    listener = type(
        "Listener", (), {"dispatch": AsyncMock(return_value=[HookResult(block=True)])}
    )()
    with prepare.bind("s", listener):
        await tools["edit_file"].ainvoke(dict(path="missing", old="a", new="b"))
    listener.dispatch.assert_not_awaited()
    (tmp_path / "work/f").write_text("a")
    with prepare.bind("s", listener):
        result = await tools["edit_file"].ainvoke(call("edit_file", path="f", old="a", new="b"))
    assert result.artifact == REJECTED and (tmp_path / "work/f").read_text() == "a"
    popen = Mock(side_effect=AssertionError("unexpected process"))
    monkeypatch.setattr(shell_tool, "subprocess", Mock(Popen=popen))
    with prepare.bind("s", listener):
        text = await tools["bash"].ainvoke({"command": "echo private-shell"})
    assert "PREPARE_DENIED" in text
    assert "private-shell" not in str(listener.dispatch.await_args_list)
    popen.assert_not_called()
    assert listener.dispatch.await_count == 2


async def test_empty_and_real_dispatcher(tools, tmp_path):
    empty = HookDispatcher()
    empty.dispatch = AsyncMock(side_effect=AssertionError())
    with prepare.bind("s", empty):
        await tools["write_file"].ainvoke(dict(path="f", content="a"))
    empty.dispatch.assert_not_awaited()
    for cmd, code in [
        ("printf invalid", "ERROR"),
        ("exit 1", "ERROR"),
        ("printf '%s' '{\"block\":true}'", "DENIED"),
    ]:
        hooks = HookDispatcher({"hooks": {"Prepare": [{"command": cmd}]}})
        with prepare.bind("s", hooks):
            text = await tools["edit_file"].ainvoke(dict(path="f", old="a", new="b"))
        assert f"PREPARE_{code}" in text
        assert (tmp_path / "work/f").read_text() == "a"


async def test_shared_timeout_and_cancellation(tools, tmp_path):
    gate = asyncio.Event()

    class Slow:
        async def dispatch(self, *a, **kw):
            gate.set()
            await asyncio.Event().wait()

    async def run():
        with prepare.bind("s", Slow()):
            return await tools["write_file"].ainvoke(dict(path="f", content="a"))

    started = time.monotonic()
    assert "PREPARE_TIMEOUT" in await run()
    print("prepare timeout seconds", time.monotonic() - started)
    assert prepare.LIMIT == 2 and not (tmp_path / "work/f").exists()
    gate.clear()
    task = asyncio.create_task(run())
    await gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (tmp_path / "work/f").exists()


@pytest.mark.parametrize("name", ["write_file", "edit_file", "bash"])
async def test_readonly_never_prepares_or_dispatches(tmp_path, name):
    root = tmp_path / "mount"
    root.mkdir()
    (root / "file").write_text("original")
    catalog = builtin.build_builtin_tools(
        str(tmp_path / "ws"),
        context_dirs=[{"path": str(root), "access": "ro"}],
        primary_path=str(root),
    )
    tool = next(t for t in catalog if t.name == name)
    listener = type("Listener", (), {"dispatch": AsyncMock(return_value=[])})()
    with prepare.bind("s", listener):
        result = await tool.ainvoke(
            call(
                name,
                **{
                    "write_file": dict(path="file", content="changed"),
                    "edit_file": dict(path="file", old="original", new="changed"),
                    "bash": dict(command="echo changed > file"),
                }[name],
            )
        )
    listener.dispatch.assert_not_awaited()
    assert result.artifact == REJECTED
    assert (root / "file").read_text() == "original"


async def test_symlink_retarget_during_listener(tools, tmp_path):
    root = tmp_path / "work"
    link = root / "link"
    link.symlink_to("first")

    class Retarget:
        async def dispatch(self, *args, **kw):
            link.unlink()
            link.symlink_to("second")
            return []

    with prepare.bind("s", Retarget()):
        result = await tools["write_file"].ainvoke(
            call("write_file", path="link", content="changed")
        )
    assert result.artifact == REJECTED
    assert not (root / "first").exists() and not (root / "second").exists()
