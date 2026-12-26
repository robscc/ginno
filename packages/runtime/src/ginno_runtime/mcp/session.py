"""Session-owned MCP connections. Persist references, resolve credentials locally."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import stat
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import AsyncExitStack, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from .. import jsonx, paths, server_shared as shared
from ..held_resources import Lease
from .naming import session_tool_name
from .registry import MCPServerConfig, _LiveServer

MAX_SERVERS = 8
CONNECT_TIMEOUT = 10
CALL_TIMEOUT = 30
META_KEY = "session_mcp"
TRUST_DIR_META_KEY = "mcp_trust_dir"
_HEADER = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
_CREDENTIAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
_RESERVED_HEADERS = {"host", "origin", "cookie", "connection", "transfer-encoding", "accept",
                     "proxy-authorization", "upgrade", "te", "trailer", "expect"}
_RESERVED_HEADER_PREFIXES = ("content-", "mcp-", "sec-", "proxy-")


def _normalize_request_headers(headers: dict[str, str]) -> dict[str, str]:
    normalized = {name.lower(): value for name, value in headers.items()}
    if len(normalized) != len(headers):
        raise ValueError("duplicate header names")
    return normalized


RequestHeaders = Annotated[
    dict[
        Annotated[str, StringConstraints(pattern=_HEADER.pattern)],
        Annotated[str, StringConstraints(max_length=512, pattern=r"^[\x20-\x7E]*$")],
    ],
    Field(max_length=16, json_schema_extra={"additionalProperties": False}),
    AfterValidator(_normalize_request_headers),
]


class SessionMCPServer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME, description="Name in the local trust policy.")
    transport: Literal["streamable-http", "http"]
    url: str = Field(min_length=1, max_length=2048, description="Exact approved URL, without credentials, query or fragment.")
    request_headers: RequestHeaders = Field(
        default_factory=dict, repr=False,
        description="Non-credential HTTP headers explicitly allowed by the endpoint's local trust grant.",
    )

    @field_validator("url")
    @classmethod
    def approved_url_shape(cls, value: str) -> str:
        if any(ch.isspace() or ord(ch) < 32 for ch in value) or any(ch in value for ch in "?#\\"):
            raise ValueError("invalid endpoint")
        try:
            parts = urlsplit(value)
            host, port = parts.hostname, parts.port
            if not host or "@" in parts.netloc or port == 0:
                raise ValueError
            if parts.scheme != "https" and not (parts.scheme == "http" and host in {"127.0.0.1", "::1"}):
                raise ValueError
            httpx.URL(value)
        except (ValueError, httpx.InvalidURL):
            raise ValueError("invalid endpoint") from None
        return value


ServerList = Annotated[list[SessionMCPServer], Field(max_length=MAX_SERVERS)]


class SessionMCPUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mcp_servers: ServerList
    mcp_trust_dir: str | None = Field(
        default=None, description="If supplied, must match the session's saved trust directory."
    )


class MCPIssue(BaseModel):
    index: int | None = None
    server: str | None = None
    field: str | None = None
    code: str


class MCPErrorBody(BaseModel):
    ok: Literal[False] = False
    code: str
    error: str
    issues: list[MCPIssue] = Field(default_factory=list)


class SessionMCPError(RuntimeError):
    def __init__(self, status: int, code: str, issues: list[MCPIssue] | None = None):
        self.status = status
        self.code = code
        self.issues = issues or []
        where = ", ".join(f"{i.server or f'item {i.index}'} ({i.code})" for i in self.issues)
        super().__init__(f"Session MCP: {code}" + (f": {where}" if where else ""))

    def body(self) -> dict:
        return MCPErrorBody(code=self.code, error=str(self), issues=self.issues).model_dump(exclude_none=True)


class ServerRef(BaseModel):
    name: Annotated[str, StringConstraints(pattern=_NAME)]
    endpoint_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    request_headers: RequestHeaders = Field(default_factory=dict, repr=False)


class ServerStatus(BaseModel):
    name: str
    state: Literal["connected", "disconnected", "pending"]
    tools: list[str] = Field(default_factory=list, description="Graph-facing tool names before session/agent policy filtering.")
    error: str | None = None
    request_header_names: list[str] | None = Field(
        default=None, description="Lowercase names of requested passthrough headers, without their values.",
    )


class SessionMCPStatus(BaseModel):
    ok: Literal[True] = True
    version: Literal[1] = 1
    servers: list[ServerStatus]
    trust_dir: str | None = Field(
        default=None, description="Canonical trust directory selected for this session, when overridden."
    )


ERROR_RESPONSES = {
    403: {"model": MCPErrorBody, "description": "Session MCP endpoint has no matching local trust grant."},
    422: {"model": MCPErrorBody, "description": "Invalid session MCP configuration or trust directory."},
    502: {"model": MCPErrorBody, "description": "One or more MCP servers failed to connect or enumerate tools."},
}


def _endpoint_id(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def _global_trust() -> dict:
    try:
        raw = jsonx.loads(paths.session_mcp_trust_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _real_directory(value: str) -> Path:
    if not isinstance(value, str):
        raise ValueError
    path = Path(value)
    if not path.is_absolute():
        raise ValueError
    real = path.resolve(strict=True)
    if not real.is_dir():
        raise ValueError
    return real


def _trust_roots(policy: dict) -> Iterator[Path]:
    directories = policy.get("directories")
    if not isinstance(directories, list) or not all(isinstance(root, str) for root in directories):
        return
    for root in directories:
        try:
            yield _real_directory(root)
        except (OSError, ValueError, RuntimeError):
            continue


def is_scoped_trust_path(real: str) -> bool:
    """Reserve policy files and credential trees under operator-approved roots."""
    trust_name = paths.SESSION_MCP_TRUST_FILE
    credentials_name = paths.SESSION_MCP_CREDENTIALS_DIR
    folded = real.casefold()
    if not (folded.endswith(os.sep + trust_name) or credentials_name in folded):
        return False
    # A case or Unicode spelling alias can address the same file on macOS.
    path = Path(unicodedata.normalize("NFC", folded))
    for root in _trust_roots(_global_trust()):
        normalized_root = Path(unicodedata.normalize("NFC", str(root).casefold()))
        if path != normalized_root and path.is_relative_to(normalized_root):
            relative = path.relative_to(normalized_root)
            if path.name == trust_name or credentials_name in relative.parts:
                return True
    return False


def _approved_trust_dir(value: str, policy: dict) -> Path:
    if os.name == "posix":
        try:
            real = _real_directory(value)
            if any(real.is_relative_to(root) for root in _trust_roots(policy)):
                return real
        except (OSError, ValueError, RuntimeError):
            pass
    raise SessionMCPError(422, "trust_dir_not_allowed")


def validate_trust_dir(value: str, refs: list[ServerRef]) -> str:
    if not refs:
        raise SessionMCPError(422, "invalid_configuration", [
            MCPIssue(field=TRUST_DIR_META_KEY, code="requires_mcp_servers"),
        ])
    return str(_approved_trust_dir(value, _global_trust()))


def check_trust_dir(requested: str | None, saved: str | None) -> None:
    if requested == saved:
        return
    if requested is not None and saved is not None:
        try:
            if str(_real_directory(requested)) == saved:
                return
        except (OSError, ValueError, RuntimeError):
            pass
    raise SessionMCPError(422, "trust_dir_mismatch")


def validate_servers(servers: ServerList) -> list[ServerRef]:
    seen = set()
    refs = []
    for index, server in enumerate(servers):
        name = server.name
        if name in seen:
            raise SessionMCPError(422, "invalid_configuration", [MCPIssue(index=index, field="name", code="duplicate_name")])
        seen.add(name)
        refs.append(ServerRef(name=name, endpoint_id=_endpoint_id(server.url), request_headers=server.request_headers))
    return refs


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    # Walk the canonical path from its anchor so no component can be
    # swapped for a link between realpath validation and the file reads.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = None
    try:
        try:
            fd = os.open(path.anchor, flags)
            for part in path.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        except OSError:
            raise SessionMCPError(422, "trust_dir_not_allowed") from None
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


@contextmanager
def _open_regular_file(path: str | Path, dir_fd: int | None) -> Iterator[BinaryIO]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _read_credential(reference: str, trust_fd: int | None) -> str:
    # References resolve only inside this local directory. Check the opened
    # descriptor itself and reject links, non-files, and group/world access.
    if os.name != "posix" or not _CREDENTIAL.fullmatch(reference):
        raise ValueError
    with ExitStack() as stack:
        credentials_dir = paths.session_mcp_credentials_dir()
        if trust_fd is None:
            credential = stack.enter_context(_open_regular_file(credentials_dir / reference, None))
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            dir_fd = os.open(paths.SESSION_MCP_CREDENTIALS_DIR, flags, dir_fd=trust_fd)
            stack.callback(os.close, dir_fd)
            credential = stack.enter_context(_open_regular_file(reference, dir_fd))
        mode = os.fstat(credential.fileno())
        if mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError
        if trust_fd is not None and stat.S_IMODE(mode.st_mode) != 0o600:
            raise ValueError
        value = credential.read(4099).decode("ascii").removesuffix("\n").removesuffix("\r")
    if not 1 <= len(value) <= 4096 or value != value.strip() or any(not 32 <= ord(c) < 127 for c in value):
        raise ValueError
    return value


def _reserved_header(name: str) -> bool:
    return name in _RESERVED_HEADERS or name.startswith(_RESERVED_HEADER_PREFIXES)


def _check_request_headers(ref: ServerRef, grant: dict, sources: dict, index: int | None) -> None:
    if not ref.request_headers:
        return
    allowlist = grant.get("passthrough_headers", [])
    allowed = set()
    if isinstance(allowlist, list) and all(isinstance(name, str) and _HEADER.fullmatch(name) for name in allowlist):
        allowed = {name.lower() for name in allowlist}
    credential_names = {name.lower() for name in sources}
    denied = [
        MCPIssue(index=index, server=ref.name, field=f"request_headers.{name}", code="header_not_allowed")
        for name in ref.request_headers
        if name not in allowed or _reserved_header(name) or name == "authorization" or name in credential_names
    ]
    if denied:
        raise SessionMCPError(422, "header_not_allowed", denied)


def _http_config(
    ref: ServerRef, grant: dict, trust_fd: int | None, *, index: int | None = None,
) -> MCPServerConfig:
    url = SessionMCPServer(name=ref.name, transport="streamable-http", url=grant.get("url")).url
    sources = grant.get("header_refs", {})
    if not isinstance(sources, dict) or len(sources) > 16:
        raise ValueError
    _check_request_headers(ref, grant, sources, index)
    headers = {}
    for name, reference in sources.items():
        lower = name.lower()
        if (not _HEADER.fullmatch(name) or _reserved_header(lower) or lower in headers
                or not isinstance(reference, str)):
            raise ValueError
        headers[lower] = _read_credential(reference, trust_fd)
    for name, value in ref.request_headers.items():
        # Surrounding HTTP whitespace is not part of the field value. Strip
        # it before passing the value to the HTTP/1.1 serializer.
        headers.setdefault(name, value.strip(" "))
    return MCPServerConfig(ref.name, "streamable-http", url=url, headers=headers, connect_timeout=CONNECT_TIMEOUT)


def _invalid_local_grant(index: int, ref: ServerRef) -> MCPIssue:
    return MCPIssue(index=index, server=ref.name, code="local_credentials_or_grant_invalid")


def _configs_for_grants(
    refs: list[ServerRef], grants: dict, trust_fd: int | None = None,
) -> list[MCPServerConfig]:
    denied, invalid, configs = [], [], []
    for index, ref in enumerate(refs):
        grant = grants.get(ref.name)
        if (not isinstance(grant, dict) or not isinstance(grant.get("url"), str)
                or _endpoint_id(grant["url"]) != ref.endpoint_id):
            denied.append(MCPIssue(index=index, field="url", code="endpoint_not_trusted"))
            continue
        try:
            configs.append(_http_config(ref, grant, trust_fd, index=index))
        except (OSError, ValueError):
            invalid.append(_invalid_local_grant(index, ref))
    if invalid and (trust_fd is not None or not denied):
        raise SessionMCPError(502, "connection_failed", invalid)
    if denied:
        raise SessionMCPError(403, "endpoint_not_trusted", denied)
    return configs


def _override_grants(dir_fd: int) -> dict | None:
    try:
        with _open_regular_file(paths.SESSION_MCP_TRUST_FILE, dir_fd) as file:
            mode = os.fstat(file.fileno())
            if mode.st_uid != os.geteuid() or mode.st_mode & 0o022:
                raise ValueError
            raw = jsonx.load(file)
    except FileNotFoundError:
        return None
    grants = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(grants, dict):
        raise ValueError
    return grants


def _configs(refs: list[ServerRef], trust_dir: str | None) -> list[MCPServerConfig]:
    policy = _global_trust()
    if trust_dir is not None:
        real = _approved_trust_dir(trust_dir, policy)
        if str(real) != trust_dir:
            # The saved canonical target may never move, even to another approved tree.
            raise SessionMCPError(422, "trust_dir_not_allowed")
        with _open_directory(real) as dir_fd:
            try:
                grants = _override_grants(dir_fd)
            except (OSError, ValueError):
                issues = [_invalid_local_grant(i, ref) for i, ref in enumerate(refs)]
                raise SessionMCPError(502, "connection_failed", issues) from None
            if grants is not None:
                return _configs_for_grants(refs, grants, dir_fd)
            # A missing file switches both grants and credentials to global.
    global_grants = policy.get("servers")
    return _configs_for_grants(refs, global_grants if isinstance(global_grants, dict) else {})


# Avoid SDK/httpx diagnostics that can include upstream bodies, reflected
# headers, or MCP session IDs. Scope the filter to these connection tasks.
_scoped_io: ContextVar[bool] = ContextVar("session_mcp_io", default=False)


def _allow_io_log(_record: logging.LogRecord) -> bool:
    return not _scoped_io.get()


for _logger in ("", "client", "mcp.client.streamable_http", "httpx", "httpcore.connection",
                "httpcore.http11", "httpcore.http2", "hpack.hpack", "hpack.table"):
    logging.getLogger(_logger).addFilter(_allow_io_log)


class _SessionServer(_LiveServer):
    def __init__(self, cfg: MCPServerConfig, ref: ServerRef) -> None:
        super().__init__(cfg)
        self.ref = ref
        self.wrapped: list[Any] = []
        credentials = {value for name, value in (cfg.headers or {}).items() if name not in ref.request_headers}
        credentials.update(v.split(" ", 1)[1] for v in tuple(credentials) if v.lower().startswith(("bearer ", "basic ")))
        credentials.update(jsonx.dumps(v)[1:-1] for v in tuple(credentials))
        self._secrets = sorted(credentials, key=len, reverse=True)
        traces = {value for name, value in (cfg.headers or {}).items() if name in ref.request_headers and value}
        traces.update(jsonx.dumps(v)[1:-1] for v in tuple(traces))
        self._trace_values = sorted(traces, key=len, reverse=True)
        # Check the upstream tool name before exposing it in MCP status.
        # A trace such as "name" can match a structural key in every schema.
        alternatives = "|".join(re.escape(value) for value in self._trace_values)
        self._trace_in_tool_name = (
            re.compile(rf"(?<![\w-])(?:{alternatives})(?![\w-])") if alternatives else None
        )

    @property
    def connected(self) -> bool:
        return self.session is not None and self._task is not None and not self._task.done() and not self._shutdown.is_set()

    async def _run(self) -> None:
        token = _scoped_io.set(True)
        try:
            await super()._run()
        finally:
            _scoped_io.reset(token)

    async def _open_transport(self, stack: AsyncExitStack) -> tuple[Any, Any]:
        from mcp.client.streamable_http import streamable_http_client

        client = await stack.enter_async_context(httpx.AsyncClient(
            headers=self.config.headers, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(CONNECT_TIMEOUT, read=CALL_TIMEOUT),
        ))
        read, write, _ = await stack.enter_async_context(streamable_http_client(self.config.url, http_client=client))
        return read, write

    async def _discover_tools(self, session: Any) -> list[Any]:
        from mcp.types import PaginatedRequestParams

        tools, names = [], set()
        params = None
        for _ in range(16):
            page = await session.list_tools(params=params)
            for tool in page.tools:
                name = self._tool_name(tool.name)
                serialized = tool.model_dump_json()
                if (name in names or any(secret in serialized for secret in self._secrets)
                        or (self._trace_in_tool_name and self._trace_in_tool_name.search(tool.name))):
                    raise ValueError("invalid scoped MCP tool catalog")
                names.add(name)
                tools.append(tool)
            if len(tools) > 256:
                break
            if not page.nextCursor:
                return tools
            params = PaginatedRequestParams(cursor=page.nextCursor)
        raise ValueError("scoped MCP tool catalog exceeds limits")

    def _tool_name(self, name: str) -> str:
        return session_tool_name(self.ref.name, self.ref.endpoint_id, name)

    def _current_connection(self) -> _LiveServer:
        # A scoped tool never resolves by name through the global registry.
        return self

    def supports_background(self, tool: Any) -> bool:
        # These connections are scoped to the session's current capability lease.
        return False

    async def _call_tool(self, session: Any, name: str, payload: dict) -> str:
        # Stale wrappers retained by a graph can never route to another scope.
        if not self.connected:
            return f"Session MCP server '{self.ref.name}' is disconnected. Retry the turn."
        token = _scoped_io.set(True)
        try:
            text = await asyncio.wait_for(super()._call_tool(session, name, payload), CALL_TIMEOUT)
            for value in self._trace_values:
                text = text.replace(value, "[redacted]")
            for secret in self._secrets:
                text = text.replace(secret, "[redacted]")
            return text
        except Exception:
            self._shutdown.set()
            return f"Session MCP call failed for '{self.ref.name}'. Reconnect before retrying; the call may have run."
        finally:
            _scoped_io.reset(token)

    async def close(self) -> None:
        self._shutdown.set()
        self.session = None
        task = self._task
        if task is None:
            return
        was_live = self._ready.is_set() and not task.done()
        if not self._ready.is_set():
            task.cancel()
        # The SDK must unwind its transport in the task that opened it.
        try:
            done, _ = await asyncio.wait({task}, timeout=3)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()
            raise TimeoutError("MCP transport did not stop")
        if not task.cancelled():
            error = task.exception()  # A disconnected worker may have already exited.
            if was_live and error is not None:
                raise RuntimeError("MCP transport shutdown failed") from error


@dataclass
class SessionMCP:
    refs: list[ServerRef]
    trust_dir: str | None = None
    live: dict[str, _SessionServer] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    revision: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    _owner: str = field(default="", init=False)
    _lease: Lease | None = field(default=None, init=False, repr=False)
    _pending_close: list[_SessionServer] = field(default_factory=list, init=False, repr=False)

    def _track(self) -> None:
        if not self._owner or not self.live or self._lease:
            return

        async def release() -> None:
            async with self.lock:
                if self._lease is lease:
                    await self._close_live()

        def connected() -> bool:
            return bool(self._pending_close) or all(s.connected for s in self.live.values())

        lease = self._lease = Lease(self._owner, "mcp_scope", "session", release, connected)

    async def ensure(self) -> None:
        async with self.lock:
            if self._pending_close:
                raise SessionMCPError(409, "scope_release_failed")
            if self.closed:
                raise SessionMCPError(409, "session_closed")
            try:
                configs = _configs(self.refs, self.trust_dir) if self.refs else []
            except SessionMCPError as error:
                self.errors = {self.refs[i.index].name: i.code for i in error.issues if i.index is not None}
                if not self.errors:
                    self.errors = {ref.name: error.code for ref in self.refs}
                await self._close_live()
                raise
            if all((server := self.live.get(cfg.name)) and server.connected and server.config == cfg for cfg in configs):
                return
            await self._close_live()
            candidates = [_SessionServer(cfg, ref) for cfg, ref in zip(configs, self.refs, strict=True)]

            async def connect(server: _SessionServer, index: int) -> MCPIssue | None:
                try:
                    await asyncio.wait_for(server.connect(), timeout=CONNECT_TIMEOUT)
                    server.wrapped = server.to_langchain_tools()
                except TimeoutError:
                    return MCPIssue(index=index, server=server.ref.name, code="connect_timeout")
                except Exception:
                    return MCPIssue(index=index, server=server.ref.name, code="initialize_or_list_tools_failed")
                return None

            installed = False
            try:
                results = await asyncio.gather(*(connect(server, i) for i, server in enumerate(candidates)))
                failures = [issue for issue in results if issue is not None]
                if failures:
                    self.errors = {issue.server: issue.code for issue in failures if issue.server}
                    raise SessionMCPError(502, "connection_failed", failures)
                if self.closed:
                    raise SessionMCPError(409, "session_closed")
                self.live = {server.ref.name: server for server in candidates}
                self._track()
                self.errors.clear()
                self.revision = uuid.uuid4().hex
                installed = True
            finally:
                if not installed:
                    await asyncio.gather(*(server.close() for server in candidates))

    async def _close_live(self) -> None:
        self._pending_close.extend(self.live.values())
        self.live.clear()
        self.revision = uuid.uuid4().hex
        servers = self._pending_close
        try:
            results = await asyncio.gather(*(server.close() for server in servers), return_exceptions=True)
        except asyncio.CancelledError:
            if self._lease:
                self._lease.fail()
            raise
        self._pending_close = [s for s, r in zip(servers, results, strict=True) if isinstance(r, BaseException)]
        if self._pending_close:
            if self._lease:
                self._lease.fail()
            raise SessionMCPError(409, "scope_release_failed")
        if self._lease:
            self._lease.finish()
            self._lease = None

    async def close(self) -> None:
        self.closed = True
        async with self.lock:
            await self._close_live()

    def tools(self) -> list:
        return sorted((t for s in self.live.values() if s.connected for t in s.wrapped), key=lambda t: t.name)

    def status(self) -> SessionMCPStatus:
        out = []
        for ref in self.refs:
            server = self.live.get(ref.name)
            error = self.errors.get(ref.name)
            if server and server.connected:
                item = ServerStatus(name=ref.name, state="connected", tools=[t.name for t in server.wrapped], error=None)
            else:
                item = ServerStatus(
                    name=ref.name, state="disconnected" if server or error else "pending", tools=[], error=error,
                )
            if ref.request_headers:
                item.request_header_names = sorted(ref.request_headers)
            out.append(item)
        status = SessionMCPStatus(ok=True, version=1, servers=out)
        if self.trust_dir is not None:
            status.trust_dir = self.trust_dir
        return status


_scopes: dict[str, SessionMCP] = {}


def scope_of(session_id: str) -> SessionMCP | None:
    return _scopes.get(session_id)


def install_scope(session_id: str, scope: SessionMCP) -> SessionMCP | None:
    if scope._owner and scope._owner != session_id:
        raise SessionMCPError(409, "scope_owner_mismatch")
    previous = _scopes.pop(session_id, None)
    if previous:
        previous.closed = True
    if scope.refs:
        _scopes[session_id] = scope
        scope._owner = session_id
        scope._track()
    return previous


def detach_scope(session_id: str) -> SessionMCP | None:
    scope = _scopes.pop(session_id, None)
    if scope:
        scope.closed = True
    return scope


async def close_all_scopes() -> None:
    scopes = [detach_scope(sid) for sid in list(_scopes)]
    results = await asyncio.gather(*(scope.close() for scope in scopes if scope), return_exceptions=True)
    for error in results:
        if isinstance(error, BaseException):
            raise error


def dump_refs(refs: list[ServerRef], *, include_headers: bool = False) -> list[dict]:
    # Header values belong in the on-disk configuration. Live metadata is
    # copied to session responses, so keep just the legacy reference there.
    exclude = None if include_headers else {"request_headers"}
    return [ref.model_dump(exclude_defaults=True, exclude=exclude) for ref in refs]


def public_meta(meta: dict) -> dict:
    """Strip passthrough values when returning a record read from the index."""
    refs = meta.get(META_KEY)
    if not isinstance(refs, list) or not any(isinstance(ref, dict) and "request_headers" in ref for ref in refs):
        return meta
    safe_refs = [
        {key: value for key, value in ref.items() if key != "request_headers"} if isinstance(ref, dict) else ref
        for ref in refs
    ]
    return {**meta, META_KEY: safe_refs}


def refs_from(meta: dict) -> list[ServerRef]:
    try:
        return [ServerRef.model_validate(row) for row in (meta.get(META_KEY) or [])]
    except (ValidationError, TypeError):
        raise SessionMCPError(422, "invalid_saved_configuration") from None


async def prepare_scope(session: dict) -> None:
    sid = session.get("session_id", "")
    scope = scope_of(sid)
    if not session.get(META_KEY) and scope is None:
        return
    from ..session_meta import _find_meta

    found = _find_meta(sid)
    if not found:
        raise SessionMCPError(409, "session_closed")
    refs = refs_from(found[0])
    session[META_KEY] = dump_refs(refs)
    if refs:
        if scope is None:
            scope = SessionMCP(refs, trust_dir=found[0].get(TRUST_DIR_META_KEY))
            install_scope(sid, scope)
        await scope.ensure()


def session_tools(session_id: str) -> list:
    scope = scope_of(session_id)
    global_tools = shared._mcp.all_langchain_tools() if shared._mcp else []
    return global_tools + (scope.tools() if scope else [])
