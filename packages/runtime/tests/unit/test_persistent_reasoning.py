import asyncio
import json

import httpx
import openai
import pytest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from ginno_runtime import providers, server_shared
from ginno_runtime.graph import _ainvoke_rate_limited
from ginno_runtime.models import build_model
from ginno_runtime.reasoning_mode import persistent_chat
from ginno_runtime.service_tier import snapshot

pytestmark = pytest.mark.unit
MODEL = "codex/gpt-6.3-astra"
SID = "local-session"


@pytest.fixture
def model(monkeypatch):
    cfg = dict(
        enabled=True,
        protocol="openai-responses",
        api_key="dummy",
        base_url="https://gateway.invalid/v1",
        model=MODEL,
        model_tags={MODEL: {"tag": "codex"}},
    )
    monkeypatch.setattr(providers, "load_providers", lambda: {"p": cfg})
    item = build_model("p", MODEL, session_id=SID)
    session = dict(
        model=item,
        model_provider="p",
        model_name=MODEL,
        service_tier="priority",
        reasoning_mode="persistent",
        thinking_effort="auto",
    )
    monkeypatch.setitem(server_shared._SESSIONS, SID, session)
    assert persistent_chat(SID, item) and not persistent_chat("other", item)
    return item


def install(model, handle):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    sdk = openai.AsyncOpenAI(
        api_key="dummy", base_url="https://gateway.invalid/v1", http_client=client, max_retries=0
    )
    model.root_async_client = sdk
    model.async_client = sdk.chat.completions
    return client


def stream(n, calls=(), expired=False):
    response = dict(
        id=f"resp_{n}",
        object="response",
        created_at=0,
        model=MODEL,
        output=[],
        status="in_progress",
    )
    events = [dict(type="response.created", response=response)]
    output = []
    if n in (1, 4, 5):
        output.append(
            dict(
                type="reasoning_deadline",
                id="rd_1",
                deadline="2026-12-08T14:00:00Z",
                reason="activated",
            )
        )
        output.extend(
            [
                dict(type="clock_call", id="cc_1", call_id="clock_1"),
                dict(
                    type="clock_call_output",
                    id="cco_1",
                    call_id="clock_1",
                    output="2026-12-07T15:00:00Z",
                ),
            ]
        )
    for call in calls:
        output.append(
            dict(type="function_call", name="lookup", arguments="{}", call_id=call, id=f"fc_{call}")
        )
    for i, item in enumerate(output):
        for kind in ("added", "done"):
            events.append(dict(type=f"response.output_item.{kind}", output_index=i, item=item))
    if not calls and not expired:
        events.append(
            dict(
                type="response.output_text.delta",
                delta="done",
                output_index=len(output),
                content_index=0,
                item_id="msg_1",
                logprobs=[],
            )
        )
    status = "incomplete" if expired else "completed"
    final = {**response, "status": status, "output": output}
    if expired:
        final["incomplete_details"] = {"reason": "reasoning_deadline_exceeded"}
    events.append(dict(type="response." + status, response=final))
    data = "".join(
        "data: " + json.dumps({**event, "sequence_number": i}) + "\n\n"
        for i, event in enumerate(events)
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)


async def test_sdk_stream_and_tool_continuations(model):
    bodies = []

    def handle(request):
        assert request.url.path == "/v1/responses"
        bodies.append(json.loads(request.content))
        return stream(len(bodies), {1: ["a", "b"], 2: ["c"]}.get(len(bodies), []))

    def lookup():
        """Look up a value."""

    bound = model.bind_tools([lookup]).bind(ginno_persistent_session=SID)
    tier = snapshot(server_shared._SESSIONS[SID])
    history = [SystemMessage("rules"), HumanMessage("question")]
    async with install(model, handle):
        for calls in (["a", "b"], ["c"], []):
            result = await _ainvoke_rate_limited(bound, history, turn_service_tier=tier)
            assert [call["id"] for call in result.tool_calls] == calls
            history.append(result)
            history.extend(ToolMessage("value", tool_call_id=call) for call in calls)
        await _ainvoke_rate_limited(bound, [*history, HumanMessage("next")], turn_service_tier=tier)
        await _ainvoke_rate_limited(model.bind(ginno_persistent_session="other"), history[:5])
        await _ainvoke_rate_limited(model, history[:5])
    assert [b.get("previous_response_id") for b in bodies] == [
        None,
        "resp_1",
        "resp_2",
        None,
        None,
        None,
    ]
    for b in bodies[:4]:
        assert b["tools"][-1] == {"type": "clock"} and [x["type"] for x in b["tools"]] == [
            "function",
            "clock",
        ]
        assert b["reasoning"] == {"experimental": {"persistent": {"deadline": "24h"}}}
        assert b["service_tier"] == "priority" and b["stream"]
        assert not set(b).intersection(
            {"reasoning_effort", "background", "ginno_persistent_session"}
        )
    for body, ids in zip(bodies[1:3], (["a", "b"], ["c"]), strict=True):
        assert body["input"][0]["role"] == "system"
        assert [i["call_id"] for i in body["input"][1:]] == ids
        assert all(i["type"] == "function_call_output" for i in body["input"][1:])
    assert bodies[4]["tools"] == [{"type": "clock"}]
    assert "tools" not in bodies[-1] and "reasoning" not in bodies[-1]


@pytest.mark.parametrize("failure", ["unsupported", "expired", "ignored"])
async def test_no_fallback(model, failure):
    bodies = []

    async def handle(request):
        bodies.append(json.loads(request.content))
        if failure == "ignored":
            return stream(2)
        if failure == "expired":
            return stream(1, expired=True)
        return httpx.Response(400, json={"error": {"message": "unsupported clock"}})

    async with install(model, handle):
        with pytest.raises(
            ValueError,
            match={
                "ignored": "reasoning_deadline",
                "expired": "reasoning_deadline_exceeded",
                "unsupported": "持续推理.*unsupported clock",
            }[failure],
        ):
            await _ainvoke_rate_limited(
                model.bind(ginno_persistent_session=SID), [HumanMessage("test")]
            )
    assert len(bodies) == 1 and bodies[0]["tools"] == [{"type": "clock"}]


async def test_cancel_outer_graph_request(model):
    started = asyncio.Event()
    stopped = asyncio.Event()
    requests = []

    async def handle(request):
        requests.append(request)
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    async with install(model, handle):
        task = asyncio.create_task(
            _ainvoke_rate_limited(model.bind(ginno_persistent_session=SID), [HumanMessage("stop")])
        )
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped.is_set() and len(requests) == 1


async def test_agent_graph_rebinds_clock_and_keeps_midturn_instructions(model, isolated_home):
    from langchain_core.tools import tool
    from ginno_runtime.graph import agent_node_factory

    @tool
    def lookup() -> str:
        """Look up a value."""
        return "value"

    bodies = []

    def handle(request):
        bodies.append(json.loads(request.content))
        return stream(len(bodies), ["lookup1"] if len(bodies) == 1 else [])

    node = agent_node_factory(lambda: model, [lookup])
    config = {"configurable": {"thread_id": SID}}
    state = {"messages": [HumanMessage("question")], "project_slug": "default"}
    async with install(model, handle):
        first = await node(state, config)
        state["messages"] += first["messages"] + [
            ToolMessage("value", tool_call_id="lookup1"),
            HumanMessage("more", additional_kwargs={"ginno_steer": {"steer_id": "extra"}}),
        ]
        await node(state, config)
        server_shared._SESSIONS[SID]["reasoning_mode"] = "standard"
        await node({"messages": [HumanMessage("next")]}, config)
    assert len(bodies) == 3
    assert bodies[1]["previous_response_id"] == "resp_1"
    assert (
        bodies[1]["input"][-2]["call_id"] == "lookup1"
        and "more" in bodies[1]["input"][-1]["content"]
    )
    assert [[t["type"] for t in b["tools"]] for b in bodies] == [
        ["function", "clock"],
        ["function", "clock"],
        ["function"],
    ]
    assert "reasoning" not in bodies[2]
