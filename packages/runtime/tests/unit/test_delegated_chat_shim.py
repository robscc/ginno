import asyncio
import json
import logging
import os
import signal
import sqlite3
import sys
from pathlib import Path

import pytest

from ginno_runtime.delegated_chat.shim import MAX_FRAME_BYTES, ShimError, ShimPool

pytestmark = pytest.mark.unit
MOCK_SHIM = Path(__file__).resolve().parents[4] / "integrations/delegated-chat/mock_shim.py"
BINDING = "demo:chat-01"


def config(tmp_path, *entries):
    path = tmp_path / "delegated-chat-shims.json"
    path.write_text(json.dumps({"instances": [
        {"instance_id": name, "command": sys.executable, "args": [str(arg) for arg in args]}
        for name, args in entries
    ]}), encoding="utf-8")
    return path


async def noop(*args):
    pass


async def receive(queue):
    return await asyncio.wait_for(queue.get(), 5)


@pytest.mark.asyncio
async def test_mock_shim_replay_ack_exact_send_and_lookup(tmp_path):
    db = tmp_path / "mock.sqlite3"
    frames = asyncio.Queue()
    acked = []

    async def on_event(instance_id, frame):
        assert instance_id == "mock"
        if "cursor" in frame:
            acked.append((await call("sync.ack", cursor=frame["cursor"]))["acked"])
        frames.put_nowait(frame)

    pool = ShimPool(config(tmp_path, ("mock", (MOCK_SHIM, "--db", db))), on_event, noop)

    async def call(method, **params):
        return await pool.request("mock", method, {"binding_ref": BINDING, **params})

    try:
        await pool.start()
        assert await pool.list_bindings() == [{
            "instance_id": "mock", "binding_ref": BINDING, "account_label": "演示账号",
            "peer_label": "王宁", "capabilities": {
                "typing": True, "replay": True, "send_lookup": True,
                "send_idempotency": True, "self_events": True,
            },
        }]
        assert await call("sync.head") == {"cursor": 0}
        await call("mock.inbound", event_id="first", text="第一条")
        assert await call("sync.open", after=0) == {"head": 1}
        await call("mock.typing", active=True)
        await call("mock.inbound", event_id="second", text="第二条")
        await call("mock.inbound", event_id="second", text="第二条")
        await call("mock.inbound", event_id="third", text="第三条")
        text = "  评审 16:00，竹厅。\n第二行  "
        assert await call("send.submit", send_key="one", text=text, _mock_lose_response=True) == {
            "state": "unknown",
        }
        accepted = {"state": "accepted", "remote_id": "1"}
        assert await call("send.lookup", send_key="one") == accepted
        assert await call("send.submit", send_key="one", text=text) == accepted
        with pytest.raises(ShimError, match="^KEY_CONFLICT$"):
            await call("send.submit", send_key="one", text=text.strip())
        with pytest.raises(ShimError, match="^UNKNOWN_BINDING$"):
            await call("send.submit", binding_ref="wrong", send_key="one", text=text)
        seen = [await receive(frames) for _ in range(7)]
        assert [frame["name"] for frame in seen] == [
            "message", "sync.ready", "typing", "message", "message", "send.receipt", "message",
        ]
        assert [frame["event_id"] for frame in seen if "cursor" in frame] == [
            "in:first", "in:second", "in:third", "ack:1", "echo:1",
        ]
        assert seen[6]["data"] == {
            "author": "self_echo", "text": text, "send_key": "one", "remote_id": "1",
        }
        assert acked == [1, 2, 3, 4, 5]
        assert await call("sync.head") == {"cursor": 5}
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT send_key, binding_ref, text FROM mock_remote").fetchall() == [
                ("one", BINDING, text),
            ]
    finally:
        await pool.close()


_CHILD_HEADER = '''
import json
import os
import sys


def emit(obj):
    print(json.dumps(obj, separators=(",", ":")), flush=True)


def reply(req, **result):
    emit({"type": "response", "id": req["id"], "ok": True, "result": result})


requests = map(json.loads, sys.stdin.buffer)
hello = next(requests)
assert hello["method"] == "hello"
assert hello["params"] == {"versions": [1]}
'''


def fixture(tmp_path, body):
    path = tmp_path / "shim fixture.py"
    path.write_text(_CHILD_HEADER + body, encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_out_of_order_responses_cancel_timeout_and_stderr(tmp_path, caplog):
    path = fixture(tmp_path, '''
os.write(2, b"secret-test-token" * 65536)
assert sys.argv[1] == "one argument; $(not a shell)"
reply(hello, version=1, capabilities={})
pending = []
for req in requests:
    if req["method"] == "pair":
        pending.append(req)
        if len(pending) == 2:
            for old in reversed(pending):
                reply(old, **old["params"])
            pending.clear()
    elif req["method"] == "hold":
        pending.append(req)
    elif req["method"] == "barrier":
        reply(req, held=len(pending))
    elif req["method"] == "release":
        for old in pending:
            reply(old, delayed=True)
        reply(req, released=len(pending))
        pending.clear()
''')
    pool = ShimPool(config(tmp_path, ("a", (path, "one argument; $(not a shell)"))), noop, noop,
                    request_timeout=0.5)
    caplog.set_level(logging.WARNING)
    try:
        await pool.start()
        assert pool.capabilities("a") == dict.fromkeys(
            ("typing", "replay", "send_lookup", "send_idempotency", "self_events"), False,
        )
        assert await asyncio.gather(*(
            pool.request("a", "pair", {"binding_ref": ref}) for ref in ("first", "second")
        )) == [{"binding_ref": "first"}, {"binding_ref": "second"}]
        timed_out = asyncio.create_task(pool.request("a", "hold", {}))
        cancelled = asyncio.create_task(pool.request("a", "hold", {}))
        barrier = asyncio.create_task(pool.request("a", "barrier", {}))
        assert await barrier == {"held": 2}
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(ShimError, match="^TIMEOUT$"):
            await timed_out
        assert await pool.request("a", "release", {}) == {"released": 2}
        assert await pool.request("a", "barrier", {}) == {"held": 0}
        with pytest.raises(ShimError, match="^UNSUPPORTED$"):
            await pool.request("a", "send.lookup", {"binding_ref": "first", "send_key": "one"})
    finally:
        await pool.close()
    assert "secret-test-token" not in caplog.text


@pytest.mark.asyncio
async def test_event_workers_serialize_only_their_own_binding(tmp_path):
    path = fixture(tmp_path, '''
reply(hello, version=1, capabilities={})
for req in requests:
    binding = req["params"]["binding_ref"]
    if req["method"] == "sync.open":
        reply(req, head=0)
        emit({"type": "event", "binding_ref": binding, "name": "sync.ready", "data": {"through": 0}})
        for cursor in (1, 2):
            emit({"type": "event", "binding_ref": binding, "name": "message", "cursor": cursor,
                  "event_id": str(cursor), "data": {"author": "peer", "text": "text"}})
''')
    observed = asyncio.Queue()
    release = asyncio.Event()

    async def on_event(_, frame):
        item = (frame["binding_ref"], frame.get("cursor", 0))
        observed.put_nowait(item)
        if item == ("slow", 1):
            await release.wait()

    pool = ShimPool(config(tmp_path, ("a", (path,))), on_event, noop)
    try:
        await pool.start()
        await pool.request("a", "sync.open", {"binding_ref": "slow", "after": 0})
        assert [await receive(observed) for _ in range(2)] == [("slow", 0), ("slow", 1)]
        await pool.request("a", "sync.open", {"binding_ref": "fast", "after": 0})
        assert [await receive(observed) for _ in range(3)] == [("fast", i) for i in range(3)]
        assert observed.empty()
        release.set()
        assert await receive(observed) == ("slow", 2)
    finally:
        await pool.close()


@pytest.mark.parametrize(("kind", "code"), [
    ("origin", "INVALID_FRAME"), ("result_binding", "INVALID_FRAME"),
    ("event_binding", "INVALID_FRAME"), ("event_data_origin", "INVALID_FRAME"),
    ("event_cursor", "INVALID_FRAME"), ("duplicate", "INVALID_FRAME"),
    ("invalid_utf8", "INVALID_FRAME"), ("split_eof", "INVALID_FRAME"),
    ("oversized", "FRAME_TOO_LARGE"),
])
@pytest.mark.asyncio
async def test_invalid_frames_do_not_cross_origins(tmp_path, kind, code):
    path = fixture(tmp_path, '''
reply(hello, version=1, capabilities={})
opening = next(requests)
reply(opening, head=0)
req = next(requests)
kind = sys.argv[1]
if kind == "origin":
    emit({"type": "response", "id": req["id"], "ok": True, "result": {}, "instance_id": "other"})
elif kind == "result_binding":
    reply(req, binding_ref="other")
elif kind.startswith("event_"):
    frame = {"type": "event", "name": "message", "binding_ref": "a", "cursor": 1,
             "event_id": "one", "data": {"author": "peer", "text": "spoofed"}}
    if kind == "event_binding":
        frame["binding_ref"] = "other"
    elif kind == "event_data_origin":
        frame["data"]["instance_id"] = "other"
    else:
        frame["cursor"] = True
    emit(frame)
elif kind == "duplicate":
    print('{"type":"event","binding_ref":"other","binding_ref":"a"}', flush=True)
elif kind == "invalid_utf8":
    os.write(1, bytes((255, 10)))
elif kind == "split_eof":
    os.write(1, b'{"type":"response"}')
else:
    os.write(1, b"x" * (256 * 1024) + b"\\n")
''')
    frames, disconnect = asyncio.Queue(), asyncio.Queue()

    async def on_event(_, frame):
        frames.put_nowait(frame)

    pool = ShimPool(config(tmp_path, ("a", (path, kind))), on_event, disconnect.put, retry_delay=2)
    try:
        await pool.start()
        await pool.request("a", "sync.open", {"binding_ref": "a", "after": 0})
        with pytest.raises(ShimError, match=f"^{code}$"):
            await pool.request("a", "probe", {"binding_ref": "a"})
        assert await receive(disconnect) == "a"
        assert frames.empty()
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_frame_exact_limit_and_split_writes(tmp_path):
    path = fixture(tmp_path, '''
reply(hello, version=1, capabilities={})
for req in requests:
    frame = {"type": "response", "id": req["id"], "ok": True, "result": {"text": ""}}
    overhead = len(json.dumps(frame, separators=(",", ":")).encode()) + 1
    frame["result"]["text"] = "x" * (256 * 1024 - overhead)
    raw = (json.dumps(frame, separators=(",", ":")) + "\\n").encode()
    assert len(raw) == 256 * 1024
    for offset in range(0, len(raw), 12345):
        sys.stdout.buffer.write(raw[offset:offset + 12345])
        sys.stdout.buffer.flush()
''')
    pool = ShimPool(config(tmp_path, ("a", (path,))), noop, noop)
    try:
        await pool.start()
        with pytest.raises(ShimError, match="^FRAME_TOO_LARGE$"):
            await pool.request("a", "probe", {"text": "汉" * MAX_FRAME_BYTES})
        result = await pool.request("a", "probe", {})
        assert len(result["text"]) == MAX_FRAME_BYTES - 91
        assert set(result["text"]) == {"x"}
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_restart_real_mock_reopens_from_last_ack(tmp_path):
    db = tmp_path / "restart.sqlite3"
    wrapper = tmp_path / "shim wrapper.py"
    pid_file = tmp_path / "shim.pid"
    wrapper.write_text('''
import os
import pathlib
import sys

pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))
os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
''', encoding="utf-8")
    frames, disconnect, recovery = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
    cursor = 0

    async def call(method, **params):
        return await pool.request("mock", method, {"binding_ref": BINDING, **params})

    async def on_event(_, frame):
        nonlocal cursor
        if "cursor" in frame:
            cursor = (await call("sync.ack", cursor=frame["cursor"]))["acked"]
        frames.put_nowait(frame)

    async def on_reconnect(instance_id):
        assert pool.capabilities(instance_id)["replay"] is True
        recovery.put_nowait(await call("sync.open", after=cursor))

    pool = ShimPool(config(tmp_path, ("mock", (wrapper, pid_file, MOCK_SHIM, "--db", db))),
                    on_event, disconnect.put, on_reconnect=on_reconnect, retry_delay=0.01)
    try:
        await pool.start()
        first_pid = int(pid_file.read_text())
        await call("sync.open", after=0)
        assert (await receive(frames))["name"] == "sync.ready"
        await call("mock.inbound", event_id="before", text="重启前")
        assert (await receive(frames))["event_id"] == "in:before"
        os.kill(first_pid, signal.SIGKILL)
        assert await receive(disconnect) == "mock"
        assert await receive(recovery) == {"head": 1}
        assert (await receive(frames))["data"] == {"through": 1}
        second_pid = int(pid_file.read_text())
        assert second_pid != first_pid
        await call("mock.inbound", event_id="after", text="重启后")
        assert (await receive(frames))["event_id"] == "in:after"
        assert cursor == 2
    finally:
        await pool.close()
    with pytest.raises(ProcessLookupError):
        os.kill(second_pid, 0)
    assert disconnect.empty()


@pytest.mark.asyncio
async def test_version_rejected_then_renegotiated(tmp_path, caplog):
    path = fixture(tmp_path, '''
from pathlib import Path

marker = Path(sys.argv[1])
if marker.exists():
    with open(sys.argv[2]) as gate:
        assert gate.read(5) == "ready"
    version = 1
else:
    marker.touch()
    version = 2
reply(hello, version=version, capabilities={"replay": True})
for req in requests:
    reply(req, bindings=[])
''')
    connected = asyncio.Queue()
    permit = tmp_path / "permit-version-1"
    os.mkfifo(permit)
    pool = ShimPool(config(tmp_path, ("a", (path, tmp_path / "marker", permit))), noop, noop,
                    on_reconnect=connected.put, retry_delay=0.01)
    try:
        await pool.start()
        assert "INCOMPATIBLE_VERSION" in caplog.text
        assert pool.capabilities("a") == {}
        with pytest.raises(ShimError, match="^NOT_READY$"):
            await pool.request("a", "bindings.list", {})
        # Keep the first failed negotiation observable until the test permits v1.
        fd = os.open(permit, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(fd, b"ready")
            assert await receive(connected) == "a"
        finally:
            os.close(fd)
        assert pool.capabilities("a")["replay"] is True
        assert await pool.request("a", "bindings.list", {}) == {"bindings": []}
    finally:
        await pool.close()


def test_uvloop_can_restart_a_shim_that_exits_before_hello(tmp_path, monkeypatch):
    uvloop = pytest.importorskip("uvloop")
    marker = tmp_path / "first-attempt"
    script = tmp_path / "exit_before_hello.py"
    script.write_text('''
import json
import sys
from pathlib import Path

marker = Path(sys.argv[1])
if not marker.exists():
    marker.touch()
    sys.exit(1)
for line in sys.stdin:
    request = json.loads(line)
    result = ({"version": 1, "capabilities": {"contact_discovery": True}}
              if request["method"] == "hello" else {"bindings": []})
    print(json.dumps({"type": "response", "id": request["id"], "ok": True, "result": result}), flush=True)
''', encoding="utf-8")
    original_spawn = asyncio.create_subprocess_exec
    calls = 0

    async def spawn(*args, **kwargs):
        nonlocal calls
        calls += 1
        first = calls == 1
        child = await original_spawn(*args, **kwargs)
        if first:
            await child.wait()
            assert child.stdin.is_closing()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def run():
        connected = asyncio.Queue()
        pool = ShimPool(config(tmp_path, ("a", (script, marker))), noop, noop,
                        on_reconnect=connected.put, retry_delay=0.01)
        try:
            await pool.start()
            assert await receive(connected) == "a"
            assert pool.contact_sources() == ["a"]
            assert calls == 2
        finally:
            await pool.close()

    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        runner.run(run())


@pytest.mark.asyncio
async def test_refresh_relaunches_one_supervisor_and_notifies_the_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("GINNO_HOME", str(tmp_path / "outer-home"))
    path = fixture(tmp_path, '''
reply(hello, version=1, capabilities={"contact_discovery": True})
for req in requests:
    reply(req, bindings=[{"binding_ref": "one", "peer_label": os.environ["GINNO_HOME"], "account_label": "test"}])
''')
    connected = asyncio.Queue()
    pool = ShimPool(config(tmp_path, ("a", (path,))), noop, noop, on_reconnect=connected.put)
    try:
        await pool.start()
        first = pool._instances["a"].supervisor
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        first_read, second_read = await asyncio.gather(pool.list_bindings(), pool.list_bindings())
        assert first_read == second_read
        assert [item["peer_label"] for item in first_read] == [str(tmp_path.resolve())]
        assert await receive(connected) == "a"
        assert connected.empty()
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_close_releases_pending_and_reaps_child(tmp_path):
    path = fixture(tmp_path, '''
reply(hello, version=1, capabilities={})
seen = 0
for req in requests:
    if req["method"] == "hold":
        seen += 1
    else:
        reply(req, seen=seen, pid=os.getpid())
''')
    disconnect = asyncio.Queue()
    pool = ShimPool(config(tmp_path, ("a", (path,))), noop, disconnect.put)
    try:
        await pool.start()
        pending = asyncio.create_task(pool.request("a", "hold", {}))
        info = await asyncio.create_task(pool.request("a", "probe", {}))
        assert info["seen"] == 1
        await asyncio.gather(pool.close(), pool.close())
        with pytest.raises(ShimError, match="^DISCONNECTED$"):
            await pending
        with pytest.raises(ProcessLookupError):
            os.kill(info["pid"], 0)
        assert disconnect.empty()
        assert await pool.list_bindings() == []
        await pool.start()
        assert (await pool.request("a", "probe", {}))["seen"] == 0
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_missing_empty_and_invalid_config(tmp_path):
    pool = ShimPool(tmp_path / "delegated-chat-shims.json", noop, noop)
    for _ in range(2):
        await pool.start()
        assert await pool.list_bindings() == []
        await pool.close()
        config(tmp_path)
    config(tmp_path, ("same", ()), ("same", ()))
    with pytest.raises(ShimError, match="^INVALID_CONFIG$"):
        await pool.start()
    path = config(tmp_path)
    path.write_text('{"instances":[{"instance_id":"a","command":"relative","args":[]}]}')
    with pytest.raises(ShimError, match="^INVALID_CONFIG$"):
        await pool.start()


@pytest.mark.asyncio
async def test_replay_burst_does_not_block_ack_requests(tmp_path):
    db = tmp_path / "burst.sqlite3"
    seen = asyncio.Queue()

    async def call(method, **params):
        return await pool.request("mock", method, {"binding_ref": BINDING, **params})

    async def on_event(_, frame):
        if frame["name"] == "sync.ready":
            seen.put_nowait(frame["data"]["through"])
        else:
            response = await call("sync.ack", cursor=frame["cursor"])
            seen.put_nowait(response["acked"])

    pool = ShimPool(config(tmp_path, ("mock", (MOCK_SHIM, "--db", db))), on_event, noop)
    try:
        await pool.start()
        for index in range(96):
            await call("mock.inbound", event_id=str(index), text="等待补读")
        assert await call("sync.open", after=0) == {"head": 96}
        assert [await receive(seen) for _ in range(97)] == [*range(1, 97), 96]
        assert seen.empty()
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_close_cancellation_still_reaps_uncooperative_child(tmp_path):
    path = fixture(tmp_path, '''
import signal

signal.signal(signal.SIGTERM, signal.SIG_IGN)
reply(hello, version=1, capabilities={})
reply(next(requests), pid=os.getpid())
for req in requests:
    pass
while True:
    signal.pause()
''')
    pool = ShimPool(config(tmp_path, ("a", (path,))), noop, noop)
    try:
        await pool.start()
        pid = (await pool.request("a", "probe", {}))["pid"]
        closing = asyncio.create_task(pool.close())
        await asyncio.sleep(0)
        assert not pool.capabilities("a")
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await pool.close()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        await pool.close()
