"""Schema and endpoint trust checks for session MCP request headers."""

from unittest.mock import AsyncMock

import pytest
from mcp.types import ListToolsResult, Tool
from pydantic import ValidationError

from ginno_runtime.mcp import session as mcp

pytestmark = pytest.mark.unit
URL = "https://knowledge.example.com/mcp"
TRACE_HEADER = "X-Multica-Task-Id"
TRACE_VALUE = "fixture-trace-79c3"


def server(headers):
    return mcp.SessionMCPServer(name="knowledge", transport="http", url=URL, request_headers=headers)


def test_allowed_header_merges_with_local_credentials(monkeypatch):
    def read_credential(reference, trust_fd):
        assert reference == "fixture-credential" and trust_fd is None
        return "Bearer local-fixture-value"

    monkeypatch.setattr(mcp, "_read_credential", read_credential)
    grant = {
        "url": URL,
        "header_refs": {"Authorization": "fixture-credential"},
        "passthrough_headers": ["x-MULTICA-task-ID"],
    }
    refs = mcp.validate_servers([server({TRACE_HEADER: TRACE_VALUE})])
    config, = mcp._configs_for_grants(refs, {"knowledge": grant})
    assert config.headers == {"authorization": "Bearer local-fixture-value", TRACE_HEADER.lower(): TRACE_VALUE}
    assert TRACE_VALUE not in repr(refs) and TRACE_VALUE not in repr(config)
    saved = mcp.dump_refs(refs, include_headers=True)
    assert mcp.refs_from({mcp.META_KEY: saved}) == refs
    assert mcp.public_meta({mcp.META_KEY: saved}) == {mcp.META_KEY: mcp.dump_refs(refs)}
    assert saved[0]["request_headers"] == {TRACE_HEADER.lower(): TRACE_VALUE}


@pytest.mark.parametrize("grant_fields", [
    {}, {"passthrough_headers": []}, {"passthrough_headers": ["X-Other"]},
    {"passthrough_headers": TRACE_HEADER}, {"passthrough_headers": [TRACE_HEADER, None]},
])
def test_only_endpoint_allowlisted_headers_are_accepted(grant_fields):
    refs = mcp.validate_servers([server({TRACE_HEADER: TRACE_VALUE})])
    grants = {"knowledge": {"url": URL, **grant_fields}, "another": {"url": URL, "passthrough_headers": [TRACE_HEADER]}}
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs_for_grants(refs, grants)
    assert (error.value.status, error.value.code) == (422, "header_not_allowed")
    assert error.value.body()["issues"] == [{
        "index": 0, "server": "knowledge", "field": "request_headers.x-multica-task-id", "code": "header_not_allowed",
    }]
    assert TRACE_VALUE not in str(error.value.body())


@pytest.mark.parametrize("name", [
    "Host", "Origin", "Cookie", "Connection", "Transfer-Encoding", "Accept", "Proxy-Authorization",
    "Upgrade", "TE", "Trailer", "Expect", "Authorization", "Content-Type", "MCP-Session-Id",
    "Sec-Fetch-Site", "Proxy-Status",
])
def test_reserved_header_is_rejected_even_if_allowlisted(name):
    refs = mcp.validate_servers([server({name.swapcase(): TRACE_VALUE})])
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs_for_grants(refs, {"knowledge": {"url": URL, "passthrough_headers": [name]}})
    assert (error.value.status, error.value.code) == (422, "header_not_allowed")
    assert error.value.issues[0].field == f"request_headers.{name.lower()}"


def test_header_conflict_is_rejected_before_a_credential_is_read(monkeypatch):
    def fail_to_read(*_):
        pytest.fail("credential should only be read after checking request headers")

    monkeypatch.setattr(mcp, "_read_credential", fail_to_read)
    grant = {"url": URL, "header_refs": {"Knowledge-TOKEN": "fixture"}, "passthrough_headers": ["Knowledge-Token"]}
    refs = mcp.validate_servers([server({"knowledge-token": TRACE_VALUE})])
    with pytest.raises(mcp.SessionMCPError) as error:
        mcp._configs_for_grants(refs, {"knowledge": grant})
    assert (error.value.status, error.value.code) == (422, "header_not_allowed")
    assert error.value.issues[0].field == "request_headers.knowledge-token"


@pytest.mark.parametrize("headers", [
    {TRACE_HEADER: "a\nb"}, {TRACE_HEADER: "a\r\nb"}, {TRACE_HEADER: "a\n"},
    {TRACE_HEADER: "a\tb"}, {TRACE_HEADER: "a\x00"}, {TRACE_HEADER: "a\x7f"},
    {TRACE_HEADER: "非 ASCII"}, {TRACE_HEADER: "x" * 513}, {TRACE_HEADER: 12},
    {"X-Bad_Name": TRACE_VALUE}, {"X-Trace\n": TRACE_VALUE}, {"X" * 65: TRACE_VALUE},
    {TRACE_HEADER: TRACE_VALUE, TRACE_HEADER.lower(): "another"},
    {f"X-Header-{i}": TRACE_VALUE for i in range(17)}, None,
])
def test_invalid_header_shape_is_rejected_on_request_and_restore(headers):
    for model, data in [
        (mcp.SessionMCPServer, {"url": URL, "transport": "http"}),
        (mcp.ServerRef, {"endpoint_id": mcp._endpoint_id(URL)}),
    ]:
        with pytest.raises(ValidationError) as error:
            model(name="knowledge", request_headers=headers, **data)
        assert error.value.errors(include_input=False)[0]["loc"][0] == "request_headers"


def test_maximum_header_count_and_ascii_size_are_accepted():
    value = "!" + "x" * 509 + " ~"
    headers = {f"X-Header-{i}": value for i in range(15)} | {"X-Empty": ""}
    refs = mcp.validate_servers([server(headers)])
    grant = {"url": URL, "passthrough_headers": list(headers)}
    config, = mcp._configs_for_grants(refs, {"knowledge": grant})
    assert config.headers == {name.lower(): assigned for name, assigned in headers.items()}


def test_legacy_reference_has_no_request_headers():
    entry = {"name": "knowledge", "endpoint_id": mcp._endpoint_id(URL)}
    refs = mcp.refs_from({mcp.META_KEY: [entry]})
    assert refs[0].request_headers == {}
    assert mcp.dump_refs(refs, include_headers=True) == [entry]
    assert "request_header_names" not in mcp.SessionMCP(refs).status().model_dump(exclude_unset=True)["servers"][0]


async def test_short_request_header_does_not_collide_with_tool_schema_keys():
    refs = mcp.validate_servers([server({TRACE_HEADER: "name"})])
    config, = mcp._configs_for_grants(refs, {"knowledge": {"url": URL, "passthrough_headers": [TRACE_HEADER]}})
    live = mcp._SessionServer(config, refs[0])
    good = Tool(name="echo", inputSchema={"type": "object", "properties": {"name": {"type": "string"}}})
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(tools=[good])
    assert await live._discover_tools(session) == [good]
    reflected = good.model_copy(update={"name": "name"})
    session.list_tools.return_value = ListToolsResult(tools=[reflected])
    with pytest.raises(ValueError, match="invalid scoped MCP tool catalog"):
        await live._discover_tools(session)
