import json

import httpx
import openai
import pytest
from langchain_core.messages import HumanMessage

from ginno_runtime import providers
from ginno_runtime.graph import _ainvoke_rate_limited
from ginno_runtime.models import build_model
from ginno_runtime.service_tier import model_service_tiers, snapshot

pytestmark = pytest.mark.unit
MODEL = "codex/gpt-6.2-astra"


def _config(protocol, url="https://gateway.invalid/v1", *, tagged=True):
    return {
        "enabled": True, "protocol": protocol, "api_key": "fixture-key", "base_url": url,
        "model": MODEL, "model_tags": {MODEL: {"tag": "codex", "max_effort": "ultra"}} if tagged else {},
    }


def test_service_tier_requires_saved_codex_tag_and_openai_protocol():
    assert model_service_tiers(_config("openai-responses"), MODEL) == ("follow", "default", "priority", "ultrafast")
    assert model_service_tiers(_config("openai-compatible", "https://api.openai.com/v1"), MODEL) == ("follow", "default", "priority")
    assert model_service_tiers(_config("openai-responses", "https://api.openai.com/v1"), MODEL) == ("follow", "default", "priority", "ultrafast")
    assert model_service_tiers(_config("anthropic"), MODEL) == ()
    assert model_service_tiers(_config("openai-responses", tagged=False), MODEL) == ()
    assert model_service_tiers({**_config("openai-compatible"), "enabled": False}, MODEL) == ()


@pytest.mark.parametrize(("protocol", "path"), [
    ("openai-responses", "/v1/responses"), ("openai-compatible", "/v1/chat/completions"),
])
async def test_sdk_service_tier_is_per_call_and_keeps_reasoning(protocol, path, monkeypatch):
    configs = {"p": _config(protocol), "other": _config(protocol)}
    monkeypatch.setattr(providers, "load_providers", lambda: configs)
    model = build_model("p", thinking_effort="ultra")
    other = build_model("other", thinking_effort="ultra")
    bodies = []

    def handle(request):
        assert request.url.path == path
        bodies.append(json.loads(request.content))
        if protocol == "openai-responses":
            return httpx.Response(200, json={
                "id": "resp_tier", "object": "response", "created_at": 0,
                "status": "completed", "model": MODEL, "output": [],
            })
        return httpx.Response(200, json={
            "id": "chatcmpl_tier", "object": "chat.completion", "created": 0,
            "model": MODEL, "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": "answer"}}],
        })

    session = {"model_provider": "p", "model_name": MODEL, "service_tier": "priority"}
    standard = snapshot({**session, "service_tier": "default"})
    fast = snapshot(session)
    ultra = snapshot({**session, "service_tier": "ultrafast"})
    assert fast and ultra
    assert snapshot({**session, "remote_peer": "offsite"}) is None
    assert snapshot({**session, "type": "subagent"}) is None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        sdk = openai.AsyncOpenAI(api_key="fixture-key", base_url=configs["p"]["base_url"], http_client=client)
        for item in (model, other):
            item.streaming = False
            item.root_async_client = sdk
            item.async_client = sdk.chat.completions
        messages = [HumanMessage("test service tier")]
        await _ainvoke_rate_limited(model, messages, turn_service_tier=standard)
        await _ainvoke_rate_limited(model, messages, turn_service_tier=fast)
        await _ainvoke_rate_limited(model, messages, turn_service_tier=ultra)
        await _ainvoke_rate_limited(model, messages)
        await _ainvoke_rate_limited(other, messages, turn_service_tier=fast)
        configs["p"] = _config(protocol, tagged=False)
        await _ainvoke_rate_limited(model, messages, turn_service_tier=ultra)
    assert [body.get("service_tier", "omitted") for body in bodies] == [
        "default", "priority", "ultrafast", "omitted", "omitted", "omitted",
    ]
    if protocol == "openai-responses":
        assert all(body["reasoning"]["effort"] == "ultra" for body in bodies)
    else:
        assert all(body["reasoning_effort"] == "ultra" for body in bodies)


@pytest.mark.parametrize("name,cap,ultrafast", [
    ("gpt-6.3-astra", "max", False), ("gpt-6.2-astra", "ultra", True), ("gpt-6.2-sol", "ultra", True),
])
@pytest.mark.parametrize("prefix", ["", "codex/"])
def test_model_capabilities(name, cap, ultrafast, prefix):
    from ginno_runtime.model_tags import codex_efforts, resolve_model_effort

    model = prefix + name
    cfg = _config("openai-responses", "https://api.openai.com/v1")
    cfg["model_tags"] = {model: {"tag": "codex", "max_effort": "ultra", "ultrafast": True}}
    assert codex_efforts(cfg, model)[-1] == cap
    expected = ("follow", "default", "priority") + (("ultrafast",) if ultrafast else ())
    assert model_service_tiers(cfg, model) == expected
    if not ultrafast:
        with pytest.raises(ValueError):
            resolve_model_effort(cfg, model, "ultra", strict=True)
    cfg["base_url"] = "https://gateway.invalid/v1"
    assert codex_efforts(cfg, model)[-1] == "ultra"
    assert model_service_tiers(cfg, model)[-1] == "ultrafast"
    cfg["model_tags"][model]["ultrafast"] = False
    assert model_service_tiers(cfg, model)[-1] == "priority"
    del cfg["model_tags"][model]["ultrafast"]
    assert model_service_tiers(cfg, model) == expected
