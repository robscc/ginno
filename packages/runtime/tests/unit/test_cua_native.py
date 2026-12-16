import asyncio
import json
import sys
from dataclasses import replace

import pytest

from ginno_runtime import cua_native as native

pytestmark = pytest.mark.asyncio

WINDOW = {
    "generation": "w1",
    "bounds": [1, 2, 30, 40],
    "app": dict(bundle="test.app", signer="leaf", cdhash="code", pid="42", birth="10"),
}


class Fake:
    pid = 12

    def __init__(self):
        self.calls = []
        self.closed = 0
        self.fault = None
        self.active = 0

    async def close(self):
        self.closed += 1

    async def exchange(self, frame):
        self.active += 1
        assert self.active == 1
        await asyncio.sleep(0)
        self.active -= 1
        req = json.loads(frame)
        method = req["method"]
        self.calls.append(method)
        result = {
            "select": {"windows": [WINDOW]},
            "authorize": WINDOW,
            "observe": {"nodes": [{"role": "AXButton", "ref": "a"}]},
            "prepare": {"ticket": "one", "op": "click", "ref": "a"},
            "dispatch": {"ticket": "one", "status": "dispatched"},
            "release": {"released": True},
            "cancel": {"cancelled": True},
            "preflight": {"ax": False, "screen": False},
        }[method]
        if method == "dispatch":
            assert req["ticket"] == "one" and "action" not in req
        reply = dict(pid=self.pid, id=req["id"], result=result)
        if self.fault:
            return self.fault(reply)
        return json.dumps(reply).encode() + b"\n"


async def session():
    client = native.NativeClient(enabled=True)
    pipe = Fake()
    client._pipe = pipe
    state = [True]
    (w,) = await client.select(42)
    await client.authorize(w, frozenset({"observe", "act"}), allowed=lambda *_: state[0])
    return client, pipe, state


async def test_disabled_and_non_macos(monkeypatch):
    with pytest.raises(native.Denied, match="DISABLED"):
        await native.NativeClient().preflight()
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(native.Denied, match="UNSUPPORTED"):
        await native.NativeClient(enabled=True).preflight()


async def test_signature_requirement(monkeypatch):
    async def spawn(*args, **kwargs):
        assert args[4] == '=identifier "io.ginno.desktop.ax"'
        raise OSError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError):
        await native._verify(native.Path("unused"), "io.ginno.desktop.ax")


async def test_scope_and_identity():
    async with native.NativeClient(enabled=True) as client:
        client._pipe = pipe = Fake()
        assert await client.preflight() == {"ax": False, "screen": False}
        (w,) = await client.select(42)
        for changed in (
            replace(w, signer="other"),
            replace(w, generation="w2"),
            replace(w, pid="43"),
        ):
            with pytest.raises(native.Denied):
                await client.authorize(changed, frozenset({"observe"}), allowed=lambda *_: True)
        with pytest.raises(native.Denied):
            await client.observe()
        assert pipe.calls == ["preflight", "select"]
    assert pipe.closed == 1


async def test_serialized_and_scoped():
    c, pipe, _ = await session()
    async with c:
        results = await asyncio.gather(c.observe(), c.observe())
        assert results[0]["nodes"][0]["ref"] == "a"
        with pytest.raises(native.Denied):
            await c.capture()
        with pytest.raises(native.Denied):
            await c.act("fill", "a", text="abc", prepare=None)
        assert pipe.calls == ["select", "authorize", "observe", "observe"]


@pytest.mark.parametrize("approved", [False, True])
async def test_prepare(approved):
    c, pipe, _ = await session()

    async def decide(event):
        assert event.op == "click" and event.ref == "a" and event.ticket == "one"
        return approved

    async with c:
        result = await c.act("click", "a", prepare=decide)
        assert result.status == ("dispatched" if approved else "cancelled")
        assert pipe.calls[2:] == ["prepare", "dispatch" if approved else "cancel"]


async def test_revoked_at_prepare():
    c, pipe, state = await session()

    async def revoke(_):
        state[0] = False
        return True

    with pytest.raises(native.Denied):
        await c.act("click", "a", prepare=revoke)
    assert pipe.closed == 1 and "dispatch" not in pipe.calls


def timeout(_):
    raise TimeoutError


@pytest.mark.parametrize(
    "fault",
    [
        timeout,
        lambda _: b"",
        lambda _: b"x" * (native._LIMIT + 1),
        lambda d: json.dumps(dict(d, pid=777)).encode() + b"\n",
        lambda d: json.dumps(dict(d, id="other")).encode() + b"\n",
        lambda d: (
            json.dumps(dict(d, result=dict(ticket="old", status="dispatched"))).encode() + b"\n"
        ),
    ],
)
async def test_unknown_never_replayed(fault):
    c, pipe, _ = await session()

    async def disconnect(_):
        pipe.fault = fault
        return True

    assert await c.act("click", "a", prepare=disconnect) == native.Receipt("one", "unknown")
    with pytest.raises(native.Denied):
        await c.observe()
    assert pipe.calls.count("dispatch") == pipe.closed == 1


async def test_cancel_in_flight():
    c, pipe, _ = await session()
    waiting = asyncio.Event()

    async def pause(_):
        waiting.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(c.act("click", "a", prepare=pause))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pipe.closed == 1 and "dispatch" not in pipe.calls


async def test_native_revalidation_failure_is_not_dispatch():
    c, pipe, _ = await session()

    async def changed(_):
        pipe.fault = lambda d: (
            json.dumps(dict(pid=d["pid"], id=d["id"], error="WINDOW_CHANGED")).encode() + b"\n"
        )
        return True

    with pytest.raises(native.Denied, match="WINDOW_CHANGED"):
        await c.act("click", "a", prepare=changed)
    assert pipe.closed == 1


async def test_release():
    c, pipe, _ = await session()
    async with c:
        await c.release()
        with pytest.raises(native.Denied):
            await c.observe()
        assert pipe.calls[-1] == "release"


async def test_private_pipe_end_to_end():
    # An ordinary isolated interpreter exercises the real subprocess transport.
    child = """import sys, os, json
for line in sys.stdin.buffer:
    r = json.loads(line)
    assert r['method'] == 'preflight'
    print(json.dumps(dict(id=r['id'],pid=os.getpid(),result=dict(ax=False,screen=False))),flush=True)
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        child,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    async with native.NativeClient(enabled=True) as c:
        c._pipe = native._Pipe(proc)
        assert await c.preflight() == {"ax": False, "screen": False}
    assert proc.returncode is not None


async def test_other_session_cannot_interleave_dispatch():
    first, _, _ = await session()
    second, pipe, _ = await session()

    async def nested(_):
        with pytest.raises(native.Denied, match="INPUT_BUSY"):
            await second.act("click", "a", prepare=nested)
        return False

    async with first, second:
        await first.act("click", "a", prepare=nested)
        assert pipe.calls == ["select", "authorize"]


async def test_oversized_subprocess_reaped():
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        "import sys; sys.stdin.readline(); sys.stdout.buffer.write(b'x'*1000000)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        limit=512,
    )
    async with native.NativeClient(enabled=True) as c:
        c._pipe = native._Pipe(proc)
        with pytest.raises(native.Denied, match="IPC_FAILED"):
            await asyncio.wait_for(c.preflight(), 3)
    assert proc.returncode is not None


async def test_close_during_read():
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        "import sys; sys.stdin.readline(); print('ready',file=sys.stderr,flush=True); sys.stdin.read()",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with native.NativeClient(enabled=True) as c:
        c._pipe = native._Pipe(proc)
        request = asyncio.create_task(c.preflight())
        assert await asyncio.wait_for(proc.stderr.readline(), 3) == b"ready\n"
        await c.close()
        with pytest.raises(native.Denied):
            await request
    assert proc.returncode is not None
