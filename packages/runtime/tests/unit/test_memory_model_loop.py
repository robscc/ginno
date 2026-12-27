"""A temporary memory-extraction loop must not leave sockets in a live chat pool."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from ginno_runtime import models
from ginno_runtime.memory import p1_core, summarize

pytestmark = pytest.mark.unit


def _configure(monkeypatch, base_url, protocol="anthropic"):
    monkeypatch.delenv("GINNO_FAKE_LLM", raising=False)
    monkeypatch.delenv("ANTHROPIC_PROXY", raising=False)
    monkeypatch.delenv("OPENAI_PROXY", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    cfg = dict(enabled=True, api_key="fixture", protocol=protocol, base_url=base_url,
               timeout_s=5, model="memory-fixture", max_tokens=100)
    monkeypatch.setattr(models.prov_mod, "load_providers", lambda: {"fixture": cfg})
    monkeypatch.setattr(
        "ginno_runtime.knowledge.config.load_knowledge_config",
        lambda: SimpleNamespace(summarize_model="fixture", summarize_model_id="memory-fixture"),
    )


def _event(kind, **data):
    body = json.dumps({"type": kind, **data})
    return f"event: {kind}\ndata: {body}\n\n".encode()


async def test_memory_extraction_during_anthropic_stream(isolated_home, monkeypatch):
    from httpcore2._async import http11

    # Move only the HTTP/1.1 idle clock. asyncio timeouts stay on real time.
    now = 0.0
    monkeypatch.setattr(http11, "time", SimpleNamespace(monotonic=lambda: now))
    started, finish = asyncio.Event(), asyncio.Event()
    connections = set()

    async def serve(reader, writer):
        connections.add(writer)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = int(headers.lower().split(b"content-length: ")[1].splitlines()[0])
            model = json.loads(await reader.readexactly(length))["model"]
            chat = model == "chat-fixture"
            first = _event("message_start", message={
                "id": "msg_test", "type": "message", "role": "assistant", "content": [],
                "model": model, "usage": {"input_tokens": 1, "output_tokens": 0},
            })
            tail = b"".join([
                _event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
                _event("content_block_delta", index=0, delta={
                    "type": "text_delta", "text": "chat finished" if chat else '{"facts": []}',
                }),
                _event("content_block_stop", index=0),
                _event("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 1}),
                _event("message_stop"),
            ])
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         + f"Content-Length: {len(first + tail)}\r\n\r\n".encode() + first)
            if chat:
                started.set()
                await finish.wait()
            writer.write(tail)
            await writer.drain()
            await reader.read()  # Keep HTTP/1.1 alive until the client releases the socket.
        finally:
            connections.discard(writer)
            writer.close()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        _configure(monkeypatch, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        chat = models.build_model("fixture", "chat-fixture", max_retries=0)
        stream = asyncio.create_task(chat.ainvoke("fixture"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            result = await asyncio.wait_for(asyncio.to_thread(p1_core._run_extraction, [], [], []), 5)
            assert result == []
            # Expire the idle memory connection before the foreground stream closes.
            now += 30
            finish.set()
            assert (await asyncio.wait_for(stream, 5)).content == "chat finished"
        finally:
            finish.set()
            if not stream.done():
                stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)
            await chat._async_client.close()
            for writer in list(connections):
                writer.close()


def _transport(model):
    sdk = model.root_async_client if hasattr(model, "root_async_client") else model._async_client
    return sdk._client


@pytest.mark.parametrize("protocol", ["anthropic", "openai-compatible", "openai-responses"])
@pytest.mark.parametrize("failure", [None, asyncio.CancelledError, TimeoutError])
async def test_worker_releases_only_its_own_transport(
    isolated_home, monkeypatch, unused_tcp_port, protocol, failure,
):
    _configure(monkeypatch, f"http://127.0.0.1:{unused_tcp_port}", protocol)
    chat = _transport(models.build_model("fixture"))
    workers = []

    def build(*args, **kwargs):
        transport = _transport(models.build_model(*args, **kwargs))
        workers.append(transport)

        async def invoke(messages):
            assert not transport.is_closed
            if failure:
                raise failure()
            return SimpleNamespace(content='{"facts": []}')

        return SimpleNamespace(ainvoke=invoke)

    monkeypatch.setattr(summarize, "build_model", build)
    try:
        for _ in range(2):
            batch = asyncio.to_thread(p1_core._run_extraction, [], [], [])
            if failure is asyncio.CancelledError:
                with pytest.raises(asyncio.CancelledError):
                    await batch
            else:
                assert await batch == (None if failure else [])
            assert workers[-1] is not chat
            assert workers[-1].is_closed
            assert not chat.is_closed
        assert workers[0] is not workers[1]
        assert _transport(models.build_model("fixture")) is chat
    finally:
        await chat.aclose()
