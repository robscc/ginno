import asyncio
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from ginno_runtime import paths
from ginno_runtime.api.messages_ui import _messages_to_ui
from ginno_runtime.api.stream.stages.toolloop import _updates_tools
from ginno_runtime.browser import relay
from ginno_runtime.checkpointer import FileCheckpointer
from ginno_runtime.graph import build_graph
from ginno_runtime.testing.fake_model import ScriptedChatModel, script, script_tool_call
from ginno_runtime.tools import browser_tools, tasks
from ginno_runtime.tools import read_snapshot as snap

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    monkeypatch.setattr(browser_tools, "authorize", AsyncMock(return_value=SimpleNamespace(before_send=None)))


def tree():
    return [f'  [ref_{i}] button "private-item-{i:04d} 详情"' for i in range(300)]


def reconstruct(text, patch):
    rows = snap._rows(text)
    order = list(rows)
    for op, ref, *args in patch:
        if op in ("-", ">"):
            order.remove(ref)
        if op in ("+", ">"):
            anchor = args[0]
            order.insert(0 if anchor is None else order.index(anchor) + 1, ref)
        if op in ("+", "~"):
            rows[ref] = args[-1]
    return "\n".join(rows[r] for r in order)


def test_dom_permutations():
    lines = tree()[:6]
    old = "\n".join(lines[:5])
    for perm in itertools.permutations(lines, 5):
        new = "\n".join(perm)
        assert reconstruct(old, snap._dom_patch(old, snap._rows(new))) == new


def reader(sid="s"):
    return next(t for t in browser_tools.build_browser_tools(sid) if t.name == "browser_read_page")


async def test_page_scope_budget_and_reconstruction(monkeypatch, isolated_home):
    state = SimpleNamespace(connected=True, ws=object(), connected_at=1)
    monkeypatch.setattr(browser_tools, "relay_state", lambda: state)
    lines = tree()
    block = dict(type="text", text="\n".join(lines), truncated=False, pageKey="a")
    invoke = AsyncMock(return_value={"content": [block]})
    monkeypatch.setattr(browser_tools, "invoke_tool", invoke)
    tool = reader()
    args = {"tabId": 9}
    assert await tool.ainvoke(args) == block["text"]
    base = json.loads(await tool.ainvoke(dict(args, snapshot=True)))
    lines[5] = '    [ref_5] button "renamed"'
    del lines[1]
    lines.insert(7, "[ref_888] group")
    lines.insert(0, lines.pop(12))
    block["text"] = "\n".join(lines)
    query = dict(args, since=base["snapshot_id"])
    delta = await tool.ainvoke(query)
    full = await tool.ainvoke(dict(query, snapshot=True))
    patch = json.loads(delta)
    assert patch["base"] == query["since"]
    assert {op[0] for op in patch["patch"]} == set("-+>" + "~")
    assert reconstruct(base["text"], patch["patch"]) == json.loads(full)["text"] == block["text"]
    print("DOM full/delta", len(full.encode()), len(delta.encode()))
    assert len(delta.encode()) < len(full.encode()) // 10
    for change in [
        dict(tabId=8),
        dict(depth=3),
        dict(filter="interactive"),
        dict(ref_id="ref_5"),
        dict(max_chars=20000),
        dict(since="missing"),
    ]:
        assert json.loads(await tool.ainvoke(query | change))["mode"] == "reset"
    assert json.loads(await reader("other").ainvoke(query))["mode"] == "reset"
    block["pageKey"] = "b"
    assert json.loads(await tool.ainvoke(query))["mode"] == "reset"
    block["pageKey"] = "a"
    state.ws = object()
    assert json.loads(await tool.ainvoke(query))["mode"] == "reset"
    block["truncated"] = True
    assert await tool.ainvoke(query) == snap.NARROW
    block["truncated"] = False
    for bad in ["[ref_1] x\n[ref_1] y", "[ref_1] " + "中" * 6000, "[error] broken"]:
        block["text"] = bad
        assert await tool.ainvoke(query) == snap.NARROW
    block.pop("pageKey")
    assert await tool.ainvoke(query) == snap.NARROW


async def test_profile_navigation(monkeypatch, isolated_home):
    tab = SimpleNamespace(session_id="abc")
    frame = dict(loaderId="one", url="https://example.test")
    tab.cmd = AsyncMock(return_value={"frameTree": {"frame": frame}})
    backend = SimpleNamespace(
        tabs={1: tab},
        _tab=AsyncMock(return_value=tab),
        read_page=AsyncMock(return_value={"tree": "\n".join(tree()), "truncated": False}),
    )
    monkeypatch.setattr(browser_tools, "get_profile_backend", lambda: backend)
    monkeypatch.setattr(browser_tools, "relay_state", lambda: SimpleNamespace(connected=False))
    monkeypatch.setattr(
        browser_tools,
        "load_browser_config",
        lambda: SimpleNamespace(enabled=True, fallback_profile_mode="auto"),
    )
    read = reader().ainvoke
    base = json.loads(await read(dict(tabId=1, snapshot=True)))
    query = dict(tabId=1, since=base["snapshot_id"])
    assert json.loads(await read(query))["mode"] == "delta"
    frame["loaderId"] = "two"
    assert json.loads(await read(query))["mode"] == "reset"
    tab.cmd.side_effect = [
        {"frameTree": {"frame": frame}},
        {"frameTree": {"frame": dict(frame, url="new")}},
    ]
    assert await read(query) == snap.NARROW


def test_bounded(monkeypatch):
    monkeypatch.setattr(snap, "CAPACITY", 2)
    monkeypatch.setattr(snap, "_cache", snap.OrderedDict())
    monkeypatch.setattr(snap, "time", SimpleNamespace(monotonic=lambda: 1))
    page = snap.Page("\n".join(tree()), ("tab",), False)
    ids = [snap.page("s", {}, page, None)[1].snapshot_id for _ in range(3)]
    assert list(snap._cache) == ids[1:]
    monkeypatch.setattr(snap.time, "monotonic", lambda: 1 + snap.TTL)
    assert snap.page("s", {}, page, ids[-1])[1].mode == "reset"
    assert len(snap._cache) == 1


def spool(monkeypatch):
    record = dict(origin_session="s", status="running", started_at=2)
    monkeypatch.setattr(tasks, "get_registry", lambda: SimpleNamespace(try_get=lambda tid: record))
    tasks.task_store.append_log(
        "t", "".join(f"private-line-{i:04d} " + "x" * 30 + "\n" for i in range(9000))
    )
    return tasks.build_task_tools(session_id="s")[2]


def test_real_log_window(monkeypatch, isolated_home):
    read = spool(monkeypatch).invoke
    args = dict(task_id="t", tail=300)
    base = json.loads(read(dict(args, snapshot=True)))
    assert base["text"] == read(args)
    query = dict(args, since=base["snapshot_id"])
    tasks.task_store.append_log("t", "new一\nnew二\n")
    delta = read(query)
    full = read(dict(query, snapshot=True))
    patch = json.loads(delta)["patch"]
    assert patch == {"drop": 2, "append": ["new一", "new二"]}
    assert (
        "\n".join(base["text"].split("\n")[patch["drop"] :] + patch["append"])
        == read(args)
        == json.loads(full)["text"]
    )
    print("LOG full/delta", len(full.encode()), len(delta.encode()))
    assert len(delta.encode()) < len(full.encode()) // 10
    assert json.loads(read(dict(query, tail=299)))["mode"] == "reset"
    assert read(dict(query, full=True)) == snap.NARROW
    assert read(dict(query, tail=10000)) == snap.NARROW
    assert "private" not in tasks.build_task_tools(session_id="other")[2].invoke(query)
    path = tasks.task_store.log_path("t")
    path.write_text("new\n" * 100)
    assert json.loads(read(query))["mode"] == "reset"
    query["since"] = json.loads(read(query))["snapshot_id"]
    replacement = path.with_suffix(".tmp")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    assert json.loads(read(query))["mode"] == "reset"
    assert read(dict(query, task_id="no_file")) == snap.NARROW


class Recorder(ScriptedChatModel):
    results: list = []

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if isinstance(messages[-1], ToolMessage):
            self.results.append(messages[-1].content)
        return super()._generate(messages, stop, run_manager, **kwargs)


@pytest.mark.parametrize("browser", [True, False])
async def test_graph_transport(monkeypatch, isolated_home, browser, caplog):
    paths.ensure_layout()
    if browser:
        tool = reader()
        # 本用例只验证快照传输：直接注入的 browser_* 工具不受「仅经技能激活」的
        # 惰性族门控（permission 现在在 bypass 下也执行角色白名单判定）。
        monkeypatch.setattr("ginno_runtime.graph_prompts._LAZY_TOOL_PREFIXES", ())
        args = dict(tabId=42)
        state = relay.RelayState()
        monkeypatch.setattr(relay, "_state", state)
        monkeypatch.setattr(relay, "_report_status", lambda *a, **kw: None)
        queue = asyncio.Queue()
        ready = asyncio.Event()

        async def send(raw):
            req = json.loads(raw)
            if req.get("method") == "tools/invoke":
                assert req["params"]["arguments"]["snapshot"] is True
                block = dict(type="text", text="\n".join(tree()), pageKey="p", truncated=False)
                await queue.put(json.dumps(dict(id=req["id"], result=dict(content=[block]))))

        async def receive():
            ready.set()
            return await queue.get()

        ws = SimpleNamespace(accept=AsyncMock(), send_text=send, receive_text=receive)
        endpoint = asyncio.create_task(relay.extension_endpoint(ws))
        await ready.wait()
    else:
        tool = spool(monkeypatch)
        args = dict(task_id="t", tail=300)
    try:
        model = Recorder(scripts=[])
        graph = build_graph(
            model=model, project_slug="p", workspace=str(isolated_home), all_tools=[tool]
        )
        cfg = {"configurable": {"thread_id": "s", "project_slug": "p", "agent_id": "dev"}}
        opts = {"snapshot": True}
        for mode in ["full", "delta"]:
            model.scripts.extend(
                [script(tool_calls=[script_tool_call(tool.name, args | opts)]), script(text="ok")]
            )
            await graph.ainvoke(
                dict(
                    messages=[HumanMessage(content="read")],
                    workspace=str(isolated_home),
                    project_slug="p",
                    agent_id="dev",
                    active_skills=[],
                    pending_tool_calls=[],
                ),
                config=cfg,
            )
            body = json.loads(model.results[-1])
            assert body["mode"] == mode
            opts = {"since": body["snapshot_id"]}
        stored = (
            FileCheckpointer(project_slug="p")
            .get_tuple(cfg)
            .checkpoint["channel_values"]["messages"]
        )
        assert "private-" not in str(stored) + caplog.text
        result = [m for m in stored if isinstance(m, ToolMessage)][-1]
        assert snap.summary(result)["mode"] == "delta"
        assert snap.summary(result)["sent_bytes"] == len(model.results[-1].encode())
        assert snap.summary(result)["full_bytes"] == len(model.results[0].encode())
        assert json.loads(snap.for_model([result], "s")[0].content)["mode"] == "reset"
        assert "private-" not in str(snap.for_model(stored, "other"))
        rows = _messages_to_ui(stored, None)
        blocks = [b for row in rows for b in row["blocks"] if b["kind"] == "tool"]
        ctx = SimpleNamespace(
            session_id="s",
            special_ids={},
            safe_send=AsyncMock(),
            emit=lambda name, data: (name, data),
            slug="p",
            tool_args_by_id={},
            ui_turn_id="u",
        )
        await _updates_tools(ctx, dict(messages=[result]))
        event, payload = ctx.safe_send.await_args.args[0]
        assert event == "tool.end"
        assert payload["snapshot"] == blocks[-1]["snapshot"] == snap.summary(result)
        assert "private-" not in str(payload) + str(blocks)
        forged = result.model_copy(
            update={"artifact": {"ginno_snapshot": dict(payload["snapshot"], text="untrusted")}}
        )
        assert not snap.summary(forged)
        # A provider may reuse the same call ID. Plain text cannot inherit a receipt.
        request = AIMessage(
            content="", tool_calls=[script_tool_call(tool.name, args, result.tool_call_id)]
        )
        fake = result.model_copy(update={"artifact": None, "content": model.results[-1]})
        replay = _messages_to_ui([request, result, request, fake], None)
        pair = [b for row in replay for b in row["blocks"] if b["kind"] == "tool"]
        assert pair[0]["snapshot"] == payload["snapshot"] and "snapshot" not in pair[1]
        assert pair[0]["content"] != pair[1]["content"]
        assert not snap.summary(
            result.model_copy(update={"content": model.results[-1], "artifact": None})
        )
    finally:
        if browser:
            endpoint.cancel()
            state._worker.cancel()
            await asyncio.gather(endpoint, state._worker, return_exceptions=True)


def test_log_full_header_and_partial_reset(monkeypatch, isolated_home):
    read = spool(monkeypatch).invoke
    path = tasks.task_store.log_path("t")
    path.write_text("test-1234567890\n" * 100)
    args = dict(task_id="t", full=True)
    base = json.loads(read(dict(args, snapshot=True)))
    assert base["text"] == read(args)
    tasks.task_store.append_log("t", "tail\n")
    patch = json.loads(read(dict(args, since=base["snapshot_id"])))["patch"]
    assert "\n".join(
        [patch["header"], *base["text"].split("\n")[1 + patch["drop"] :], *patch["append"]]
    ) == read(args)
    path.write_text("[... log truncated (head dropped) ...]\nrest")
    assert read(dict(args, snapshot=True)) == snap.NARROW


async def test_nonblocking_admission_and_budget(monkeypatch, isolated_home):
    payload = snap.Page("\n".join(tree()), ("tab",), False)
    started, finish = asyncio.Event(), asyncio.Event()

    async def dispatch(name, args, *, owner):
        started.set()
        await finish.wait()
        return payload

    monkeypatch.setattr(browser_tools, "_dispatch", dispatch)
    tool = reader()
    monkeypatch.setattr(snap, "slots", snap.threading.BoundedSemaphore(1))
    call = script_tool_call(tool.name, dict(tabId=1, snapshot=True))
    first = asyncio.create_task(tool.ainvoke(call))
    await started.wait()
    try:
        assert (await tool.ainvoke(call)).content.startswith("[error]")
        assert "busy" in spool(monkeypatch).invoke(dict(task_id="t", snapshot=True))
    finally:
        finish.set()
    result = await first
    assert isinstance(result.artifact, snap.Receipt)
    assert snap.persist(result, "s", 100, []) == (snap.NARROW, None)
    call = script_tool_call(tool.name, dict(tabId=1, since=result.artifact.snapshot_id))
    fresh = await tool.ainvoke(call)
    assert fresh.artifact.mode == "delta"
    content, info = snap.persist(fresh, "s", 20000, [])
    assert info["mode"] == "reset" and info["reason"] == "history"
    stored = fresh.model_copy(update={"content": content, "artifact": {"ginno_snapshot": info}})
    assert json.loads(snap.for_model([stored], "s")[0].content)["text"] == payload.text


def test_reset_diagnostics_and_wire_bytes():
    body = "\n".join(tree()[:10])
    _, full = snap._reply("s", "browser_read_page", [1], body, None)
    for scope, text, base, reason in (
        ([1], body, "0" * 32, "baseline"),
        ([2], body, full.snapshot_id, "scope"),
        ([1], tree()[0], full.snapshot_id, "size"),
    ):
        wire, info = snap._reply("s", "browser_read_page", scope, text, base)
        assert info.mode == "reset" and info.reason == reason
        assert info.full_bytes == info.sent_bytes == len(wire.encode())
    _, old = snap._reply("s", "bg_logs", [1], "hello", None)
    _, reset = snap._reply("s", "bg_logs", [1], "world", old.snapshot_id)
    assert reset.reason == "continuity"
