"""Exercise the Responses connection's image tool against Magpie's wire shape."""

import base64
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path

import httpx
import pytest

from ginno_runtime import paths, providers, server_shared, usage_store
from ginno_runtime.files import get_registry
from ginno_runtime.files.images import parse_images_marker
from ginno_runtime.files.registry import reset_registries
from ginno_runtime.models import build_model
from ginno_runtime.tools.image_tools import build_image_tools
from ginno_runtime.usage import last_chat_input_tokens, last_turn_growth_tokens

pytestmark = pytest.mark.unit

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c626001000000ffff030000060005"
    "57bfabd40000000049454e44ae426082"
)


@pytest.fixture(autouse=True)
def isolate_file_registry():
    reset_registries()
    yield
    reset_registries()


@pytest.fixture
def responses_model(monkeypatch):
    monkeypatch.delenv("GINNO_FAKE_LLM", raising=False)

    def build(**fields):
        cfg = providers.normalize_config({
            "id": "magpie", "protocol": "openai-responses", "enabled": True,
            "default_model": "codex/chat", "api_key": "magpie-test",
            "base_url": "http://127.0.0.1:3425/v1", "timeout_s": 30,
            **fields,
        })
        monkeypatch.setattr(providers, "load_providers", lambda: {"magpie": cfg})
        model = build_model("magpie", session_id="image-session")
        monkeypatch.setitem(server_shared._SESSIONS, "image-session", {
            "model": model, "model_provider": "magpie", "model_name": "codex/chat",
        })
        return model

    return build


async def test_image_tool_uses_same_connection_and_saves_registry_entry(responses_model):
    model = responses_model(enable_image_generation=True)
    requests = []

    def endpoint(request):
        requests.append(request)
        return httpx.Response(200, json={
            "created": 1,
            "model": "codex/gpt-image-2",
            "usage": {"input_tokens": 32, "output_tokens": 648, "total_tokens": 680},
            "data": [{"b64_json": base64.b64encode(PNG).decode(), "mime_type": "image/png"}],
        })

    usage_store.record(
        session_id="image-session", turn_id="image-turn", provider="magpie",
        model="codex/chat", input_tokens=280, output_tokens=11,
    )
    generate, = build_image_tools("default", "image-session")
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as transport:
        model.root_async_client._client = transport
        result = await generate.ainvoke(
            {"prompt": "A blue circle"}, config={"configurable": {"turn_id": "image-turn", "agent_id": "dev"}},
        )
    request, = requests
    assert str(request.url) == "http://127.0.0.1:3425/v1/images/generations"
    assert request.headers["Authorization"] == "Bearer magpie-test"
    assert request.headers["x-session-id"] == "image-session"
    assert request.headers["X-Hybrid-Session-Id"] == request.headers["x-session-id"]
    assert json.loads(request.content) == {"model": "gpt-image-2", "prompt": "A blue circle", "n": 1}
    assert request.extensions["timeout"]["read"] == 300
    path = Path(parse_images_marker(result)[0])
    assert path.suffix == ".png" and path.read_bytes() == PNG
    file, = get_registry("default").list_session("image-session")
    assert file["path"] == str(path) and file["kind"] == "image"
    row, = usage_store.query_requests(session_id="image-session", source="image_generation")["rows"]
    assert {key: row[key] for key in (
        "provider", "model", "project_slug", "session_id", "agent_id", "turn_id", "input_tokens", "output_tokens",
    )} == {
        "provider": "magpie", "model": "codex/gpt-image-2", "project_slug": "default",
        "session_id": "image-session", "agent_id": "dev", "turn_id": "image-turn",
        "input_tokens": 32, "output_tokens": 648,
    }
    total = usage_store.session_totals("image-session")
    assert (total["input_tokens"], total["output_tokens"], total["calls"]) == (312, 659, 2)
    assert last_chat_input_tokens("image-session") == 280
    assert last_turn_growth_tokens("image-session") == 11


async def test_disabled_tool_rejects_a_stale_call_before_network(responses_model):
    model = responses_model()
    assert model.image_generation_model == ""
    generate, = build_image_tools("default", "image-session")

    def no_request(_):
        pytest.fail("image request made with the switch off")

    async with httpx.AsyncClient(transport=httpx.MockTransport(no_request)) as transport:
        model.root_async_client._client = transport
        with pytest.raises(ValueError, match="开启生图|Enable image generation"):
            await generate.ainvoke({"prompt": "A blue circle"})


@pytest.mark.parametrize("invalid", [{"url": "https://example.test/image.png"}, {"b64_json": "@@invalid"}])
async def test_bad_image_payload_creates_no_file(responses_model, invalid):
    model = responses_model(enable_image_generation=True)
    generate, = build_image_tools("default", "image-session")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "created": 1, "data": [invalid],
        "usage": {"input_tokens": 15, "output_tokens": 500, "total_tokens": 515},
    }))
    async with httpx.AsyncClient(transport=transport) as client:
        model.root_async_client._client = client
        with pytest.raises(ValueError, match="Base64 图片|base64 image"):
            await generate.ainvoke({"prompt": "A blue circle"})
    assert get_registry("default").list_session("image-session") == []
    row, = usage_store.query_requests(session_id="image-session", source="image_generation")["rows"]
    assert (row["model"], row["input_tokens"], row["output_tokens"]) == ("gpt-image-2", 15, 500)


@pytest.mark.parametrize("usage", [None, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}])
async def test_unreported_image_tokens_do_not_create_a_usage_row(responses_model, usage):
    model = responses_model(enable_image_generation=True)
    generate, = build_image_tools("default", "image-session")
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "created": 1, "data": [{"b64_json": base64.b64encode(PNG).decode()}], "usage": usage,
    }))
    async with httpx.AsyncClient(transport=transport) as client:
        model.root_async_client._client = client
        result = await generate.ainvoke({"prompt": "A blue circle"})
    assert parse_images_marker(result)
    assert usage_store.query_requests(session_id="image-session")["total"] == 0


async def test_server_failure_sends_only_one_generation_request(responses_model):
    import openai

    model = responses_model(enable_image_generation=True, image_generation_model="codex/gpt-image-2")
    requests = []

    def endpoint(request):
        requests.append(json.loads(request.content))
        return httpx.Response(502, json={"error": {"message": "upstream unavailable"}})

    generate, = build_image_tools("default", "image-session")
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        model.root_async_client._client = client
        with pytest.raises(openai.APIStatusError, match="upstream unavailable"):
            await generate.ainvoke({"prompt": "An orange circle"})
    assert requests == [{"model": "codex/gpt-image-2", "prompt": "An orange circle", "n": 1}]
    assert usage_store.query_requests(session_id="image-session")["total"] == 0


@pytest.mark.parametrize("selection", ["first", "latest", "id", "name"])
async def test_reference_edit_uploads_selected_original_and_records_usage(responses_model, selection):
    model = responses_model(enable_image_generation=True, image_generation_model="codex/gpt-image-2")
    registry = get_registry("default")
    folder = paths.session_files_dir("default", "image-session") / "generated"
    folder.mkdir(parents=True)
    originals = [folder / f"generated-{i:032x}.png" for i in (1, 2)]
    for i, path in enumerate(originals):
        path.write_bytes(PNG + bytes([i]))
    entries = [registry.register(path.name, path, kind="image", session_id="image-session") for path in originals]
    reset_registries()  # A previous process generated and persisted these files.
    selector = {"first": "1", "latest": "latest", "id": entries[0]["id"], "name": originals[0].name}[selection]
    chosen = originals[1 if selection == "latest" else 0]
    source = chosen.read_bytes()
    requests = []

    def endpoint(request):
        requests.append(request)
        return httpx.Response(200, json={
            "created": 1, "model": "codex/gpt-image-2",
            "usage": {"input_tokens": 53, "output_tokens": 237, "total_tokens": 290},
            "data": [{"b64_json": base64.b64encode(PNG).decode()}],
        })

    generate, = build_image_tools("default", "image-session")
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        model.root_async_client._client = client
        result = await generate.ainvoke({"prompt": "Keep the design, make the background white", "reference_image": selector})
    request, = requests
    assert request.url.path == "/v1/images/edits"
    assert request.headers["x-session-id"] == "image-session"
    assert request.headers["X-Hybrid-Session-Id"] == request.headers["x-session-id"]
    assert request.headers["authorization"] == "Bearer magpie-test"
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content,
    )
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert parts["model"].get_content() == "codex/gpt-image-2"
    assert parts["prompt"].get_content() == "Keep the design, make the background white"
    assert parts["n"].get_content() == "1"
    assert parts["image"].get_filename() == chosen.name
    assert parts["image"].get_content_type() == "image/png"
    assert parts["image"].get_payload(decode=True) == source
    edited = Path(parse_images_marker(result)[0])
    assert edited not in originals and edited.read_bytes() == PNG
    assert chosen.read_bytes() == source
    row, = usage_store.query_requests(session_id="image-session", source="image_generation")["rows"]
    assert (row["input_tokens"], row["output_tokens"]) == (53, 237)


@pytest.mark.parametrize("condition", ["missing", "foreign", "symlink", "bad-format", "oversized", "raw-path"])
async def test_invalid_reference_does_not_fall_back_to_generation(responses_model, monkeypatch, condition):
    model = responses_model(enable_image_generation=True)
    owner = "foreign-session" if condition == "foreign" else "image-session"
    folder = paths.session_files_dir("default", owner) / "generated"
    folder.mkdir(parents=True)
    name = f"generated-{1:032x}.png"
    path = folder / name
    path.write_bytes(b"not an image" if condition == "bad-format" else PNG)
    ledger = get_registry("default").register(name, path, kind="image", session_id=owner)
    if condition in {"missing", "symlink"}:
        path.unlink()
    if condition == "symlink":
        other = folder.parent / "other.png"
        other.write_bytes(PNG)
        path.symlink_to(other)
    if condition == "oversized":
        monkeypatch.setattr("ginno_runtime.tools.image_tools._MAX_REFERENCE_BYTES", 8)

    def unexpected_request(_request):
        pytest.fail("An invalid reference must not send an image request")

    generate, = build_image_tools("default", "image-session")
    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
        model.root_async_client._client = client
        with pytest.raises(ValueError, match="[Rr]eference|original image|参考"):
            await generate.ainvoke({
                "prompt": "White background", "reference_image": str(path) if condition == "raw-path" else ledger["id"],
            })
    assert usage_store.query_requests(session_id="image-session", source="image_generation")["total"] == 0
