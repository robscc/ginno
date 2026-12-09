"""The delegated chat v1 JSON Lines subprocess host."""

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

MAX_FRAME_BYTES = 256 * 1024
_EXIT_GRACE = 0.5
_CAPABILITIES = ("typing", "replay", "send_lookup", "send_idempotency", "self_events")
_OPTIONAL_CAPABILITIES = (
    "requires_confirmation", "auto_reply_cursor", "auto_start_cursor", "calendar_read",
    "contact_discovery", "contact_authorization", "account_login",
)
_CONTACT_TIMEOUT = 30.0
_CONTACT_AUTHORIZATION_TIMEOUT = 615.0
_SEND_STATES = ("accepted", "failed_before_accept", "unknown")
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class ShimError(Exception):
    """A safe protocol or transport error. A lost send response leaves the outcome unknown."""

    def __init__(self, code: str, *, instance_id: str | None = None):
        self.code = code
        self.instance_id = instance_id
        super().__init__(code)


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("invalid JSON constant")


def _decode(raw: str) -> dict:
    value = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _cursor(value: object, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _origin(frame: dict, instance_id: str, **expected: object) -> None:
    for key, value in {"instance_id": instance_id, **expected}.items():
        if key in frame and frame[key] != value:
            raise ShimError("INVALID_FRAME")


def _binding(entry, instance_id, capabilities):
    fields = ("binding_ref", "account_label", "peer_label")
    if not isinstance(entry, dict) or not all(_nonempty(entry.get(key)) for key in fields):
        raise ShimError("INVALID_FRAME")
    _origin(entry, instance_id)
    return {**{key: entry[key] for key in fields}, "instance_id": instance_id, "capabilities": capabilities}


def _contacts(value, instance_id):
    if not isinstance(value, list) or len(value) > 20:
        raise ShimError("INVALID_FRAME")
    contacts = []
    seen = set()
    for entry in value:
        required = ("contact_ref", "account_label", "peer_label")
        if not isinstance(entry, dict) or not all(_nonempty(entry.get(key)) and len(entry[key]) <= 200 for key in required):
            raise ShimError("INVALID_FRAME")
        _origin(entry, instance_id)
        detail = entry.get("detail")
        if entry["contact_ref"] in seen or detail is not None and (not isinstance(detail, str) or len(detail) > 200):
            raise ShimError("INVALID_FRAME")
        seen.add(entry["contact_ref"])
        contact = {**{key: entry[key] for key in required}, "instance_id": instance_id, "detail": detail}
        if entry.get("cached") is True:
            contact["cached"] = True
        contacts.append(contact)
    return contacts


@dataclass
class _Instance:
    instance_id: str
    argv: tuple[str, ...]
    workdir: Path | None = None
    entry: Path | None = None
    entry_digest: str | None = None
    managed_auto: bool | None = None
    binding_ref: str | None = None
    managed_contact_discovery: bool = False
    managed_auto_start: bool = False
    managed_calendar_read: bool = False
    first_attempt: asyncio.Event = field(default_factory=asyncio.Event)
    connection: "_Connection | None" = None
    supervisor: asyncio.Task | None = None


def _load_instances(path: Path) -> dict[str, _Instance]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ShimError("INVALID_CONFIG") from None
    try:
        entries = _decode(raw)["instances"]
        if not isinstance(entries, list):
            raise ValueError
        instances = {}
        for entry in entries:
            instance_id, command, args = entry["instance_id"], entry["command"], entry["args"]
            if not (
                _nonempty(instance_id)
                and instance_id not in instances
                and isinstance(command, str)
                and Path(command).is_absolute()
                and isinstance(args, list)
                and all(isinstance(arg, str) and "\0" not in arg for arg in [command, *args])
            ):
                raise ValueError
            instances[instance_id] = _Instance(instance_id, (command, *args))
        return instances
    except (KeyError, ValueError, TypeError, RecursionError):
        raise ShimError("INVALID_CONFIG") from None


@dataclass
class _Pending:
    method: str
    origin: dict
    response: asyncio.Future


class _Connection:
    def __init__(self, instance_id: str, proc: asyncio.subprocess.Process, on_event: Callable):
        self.instance_id = instance_id
        self.proc = proc
        self.on_event = on_event
        self.capabilities: dict[str, bool] = {}
        self.pending: dict[str, _Pending] = {}
        self.subscribed: set[str] = set()
        self.queues: dict[str, asyncio.Queue] = {}
        self.workers: list[asyncio.Task] = []
        self.write_lock = asyncio.Lock()
        self.failure: str | None = None
        self.reader = asyncio.create_task(self._read())

    async def request(self, method: str, params: dict, timeout: float) -> dict:
        if self.failure:
            raise ShimError(self.failure)
        rid = uuid.uuid4().hex
        try:
            wire = json.dumps(
                {"type": "request", "id": rid, "method": method, "params": params},
                ensure_ascii=False, separators=(",", ":"), allow_nan=False,
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError, RecursionError):
            raise ShimError("INVALID_ARGUMENT") from None
        if len(wire) > MAX_FRAME_BYTES:
            raise ShimError("FRAME_TOO_LARGE")
        response = asyncio.get_running_loop().create_future()
        origin = {key: params[key] for key in ("binding_ref", "send_key") if key in params}
        sent = False
        drained = False
        try:
            async with asyncio.timeout(timeout):
                async with self.write_lock:
                    if self.failure:
                        raise ShimError(self.failure)
                    # uvloop raises RuntimeError on writes after an early subprocess exit.
                    if self.proc.stdin.is_closing():
                        self.fail("DISCONNECTED")
                        raise ShimError("DISCONNECTED")
                    self.pending[rid] = _Pending(method, origin, response)
                    self.proc.stdin.write(wire)
                    sent = True
                    await self.proc.stdin.drain()
                    drained = True
                return await response
        except TimeoutError:
            if sent and (not drained or method == "sync.open"):
                self.fail("DISCONNECTED")
            raise ShimError("TIMEOUT") from None
        except (ConnectionError, OSError):
            self.fail("DISCONNECTED")
            raise ShimError("DISCONNECTED") from None
        except asyncio.CancelledError:
            if sent and (not drained or method == "sync.open"):
                self.fail("DISCONNECTED")
            raise
        finally:
            self.pending.pop(rid, None)
            if response.done() and not response.cancelled():
                response.exception()
            else:
                response.cancel()

    def fail(self, code: str) -> None:
        if self.failure:
            return
        self.failure = code
        for pending in self.pending.values():
            if not pending.response.done():
                pending.response.set_exception(ShimError(code))
        if asyncio.current_task() is not self.reader:
            self.reader.cancel()

    async def _read(self) -> None:
        code = "DISCONNECTED"
        try:
            while True:
                raw = await self.proc.stdout.readuntil(b"\n")
                frame = _decode(raw.decode("utf-8"))
                _origin(frame, self.instance_id)
                if frame.get("type") == "response":
                    self._response(frame)
                elif frame.get("type") == "event":
                    self._event(frame)
                else:
                    raise ShimError("INVALID_FRAME")
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                code = "INVALID_FRAME"
        except asyncio.LimitOverrunError:
            code = "FRAME_TOO_LARGE"
        except (ValueError, RecursionError):
            code = "INVALID_FRAME"
        except ShimError as exc:
            code = exc.code
        finally:
            self.fail(code)

    def _response(self, frame: dict) -> None:
        rid, ok = frame.get("id"), frame.get("ok")
        payload = frame.get("result" if ok is True else "error")
        if (
            not _nonempty(rid) or type(ok) is not bool or not isinstance(payload, dict)
            or ("error" if ok else "result") in frame
            or (not ok and (
                not isinstance(payload.get("code"), str) or not _ERROR_CODE.fullmatch(payload["code"])
                or not isinstance(payload.get("message"), str)
            ))
        ):
            raise ShimError("INVALID_FRAME")
        pending = self.pending.get(rid)
        if pending is None or pending.response.done():
            return  # A late response cannot satisfy another request.
        _origin(frame, self.instance_id, **pending.origin)
        _origin(payload, self.instance_id, **pending.origin)
        if not ok:
            pending.response.set_exception(ShimError(payload["code"], instance_id=self.instance_id))
            return
        if pending.method == "sync.open":
            if not _cursor(payload.get("head")):
                raise ShimError("INVALID_FRAME")
            self.subscribed.add(pending.origin["binding_ref"])
        elif pending.method in ("sync.head", "sync.ack"):
            key = "cursor" if pending.method == "sync.head" else "acked"
            if not _cursor(payload.get(key)):
                raise ShimError("INVALID_FRAME")
        elif pending.method in ("send.submit", "send.lookup"):
            if payload.get("state") not in _SEND_STATES or (
                "remote_id" in payload and not _nonempty(payload["remote_id"])
            ):
                raise ShimError("INVALID_FRAME")
        pending.response.set_result(payload)

    def _event(self, frame: dict) -> None:
        binding, name, data = frame.get("binding_ref"), frame.get("name"), frame.get("data")
        if (
            not _nonempty(binding) or binding not in self.subscribed
            or not isinstance(data, dict)
        ):
            raise ShimError("INVALID_FRAME")
        _origin(data, self.instance_id, binding_ref=binding)
        if name in ("message", "send.receipt"):
            if not _nonempty(frame.get("event_id")) or not _cursor(frame.get("cursor"), 1):
                raise ShimError("INVALID_FRAME")
            if name == "message":
                author = data.get("author")
                valid = (
                    isinstance(data.get("text"), str)
                    and author in ("peer", "self_manual", "self_echo", "self_unknown")
                    and (author != "self_echo" or any(
                        _nonempty(data.get(key)) for key in ("send_key", "remote_id")
                    ))
                )
            else:
                valid = _nonempty(data.get("send_key")) and data.get("state") in _SEND_STATES
            if any(key in data and not _nonempty(data[key]) for key in ("send_key", "remote_id")):
                valid = False
        else:
            valid = "cursor" not in frame and "event_id" not in frame and (
                (name == "sync.ready" and _cursor(data.get("through")))
                or (name == "typing" and self.capabilities.get("typing", False)
                    and type(data.get("active")) is bool and _cursor(data.get("ttl_ms")))
            )
        if not valid:
            raise ShimError("INVALID_FRAME")
        queue = self.queues.get(binding)
        if queue is None:
            queue = self.queues[binding] = asyncio.Queue()
            self.workers.append(asyncio.create_task(self._dispatch(queue)))
        # Replay can precede every response to an ACK. The reader must keep draining.
        queue.put_nowait(frame)

    async def _dispatch(self, queue: asyncio.Queue) -> None:
        try:
            while not self.failure:
                await self.on_event(self.instance_id, await queue.get())
        except Exception:
            self.fail("EVENT_CALLBACK_FAILED")

    async def close(self) -> None:
        self.fail("DISCONNECTED")
        for task in [self.reader, *self.workers]:
            task.cancel()
        await asyncio.gather(self.reader, *self.workers, return_exceptions=True)
        await _stop_process(self.proc)


async def _discard_stdout(stdout: asyncio.StreamReader) -> None:
    while await stdout.read(MAX_FRAME_BYTES):
        pass


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    proc.stdin.close()
    # A full stdout pipe cannot prevent exit, even if a helper inherited the pipe.
    stopped = asyncio.gather(proc.wait(), _discard_stdout(proc.stdout))
    for force in (False, True):
        try:
            await asyncio.wait_for(asyncio.shield(stopped), _EXIT_GRACE)
            return
        except TimeoutError:
            with suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
                elif force:
                    proc.kill()
                else:
                    proc.terminate()
    await stopped


async def _connect(instance: _Instance, on_event, config_home: Path) -> _Connection:
    if instance.entry is not None:
        if (not instance.entry.is_file() or instance.entry.is_symlink()
                or instance.entry.resolve() != instance.entry
                or instance.entry.stat().st_size > 2 * 1024 * 1024
                or hashlib.sha256(instance.entry.read_bytes()).hexdigest() != instance.entry_digest):
            raise ShimError("ENTRY_CHANGED")
    # Legacy shims keep their existing environment. Managed processes get a private workspace.
    env = {**os.environ, "GINNO_HOME": str(config_home.resolve())}
    if instance.workdir is not None:
        env = {"HOME": str(instance.workdir), "TMPDIR": str(instance.workdir),
               "PATH": os.defpath, "LANG": "C.UTF-8"}
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *instance.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=MAX_FRAME_BYTES - 1,
        cwd=instance.workdir, start_new_session=os.name == "posix", env=env,
    ))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        with suppress(OSError, ValueError):
            await _stop_process(await spawn)
        raise
    return _Connection(instance.instance_id, proc, on_event)


async def _hello(connection: _Connection, timeout: float) -> None:
    hello = await connection.request("hello", {"versions": [1]}, timeout)
    if type(hello.get("version")) is not int or hello["version"] != 1:
        raise ShimError("INCOMPATIBLE_VERSION")
    caps = hello.get("capabilities")
    if not isinstance(caps, dict) or any(type(value) is not bool for value in caps.values()):
        raise ShimError("INVALID_FRAME")
    if connection.failure:
        raise ShimError(connection.failure)
    connection.capabilities = {key: caps.get(key, False) for key in _CAPABILITIES}
    connection.capabilities.update({key: True for key in _OPTIONAL_CAPABILITIES if caps.get(key)})


class ShimPool:
    """Supervise one private stdio connection per configured shim instance."""

    def __init__(
        self,
        config_path: str | Path,
        on_event: Callable[[str, dict], Awaitable[None]],
        on_disconnect: Callable[[str], Awaitable[None]],
        *,
        on_reconnect: Callable[[str], Awaitable[None]] | None = None,
        request_timeout: float = 10.0,
        retry_delay: float = 0.25,
        managed: tuple[_Instance, ...] = (),
    ):
        self._config_path = Path(config_path)
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._on_reconnect = on_reconnect
        self._timeout = request_timeout
        self._retry_delay = retry_delay
        self._managed = managed
        self._instances: dict[str, _Instance] = {}
        self._started = False
        self._lifecycle_lock = asyncio.Lock()
        self._shutdown: asyncio.Future | None = None

    async def replace_managed(self, previous: str | None, instance: _Instance, publish: Callable[[], None]) -> None:
        async with self._lifecycle_lock:
            restart = previous == instance.instance_id
            if not self._started or (instance.instance_id in self._instances and not restart):
                raise ShimError("NOT_READY")
            current = self._instances.get(previous) if previous else None
            if current and current.managed_auto is None:
                raise ShimError("INSTANCE_CONFLICT")
            publish()
            if current:
                self._instances.pop(current.instance_id)
                current.first_attempt.set()
                if current.connection:
                    current.connection.fail("DISCONNECTED")
                current.supervisor.cancel()
                await asyncio.gather(current.supervisor, return_exceptions=True)
                try:
                    await self._on_disconnect(current.instance_id)
                except Exception:
                    log.warning("Retired delegated connector disconnect callback failed")
            self._managed = tuple(item for item in self._managed if item.instance_id != previous) + (instance,)
            self._instances[instance.instance_id] = instance
            self._launch(instance, recovering=restart)
        await instance.first_attempt.wait()

    async def start(self) -> None:
        """Load configuration and wait for each first connection attempt."""
        async with self._lifecycle_lock:
            if self._shutdown is not None:
                await asyncio.shield(self._shutdown)
                self._shutdown = None
            if not self._started:
                self._instances = _load_instances(self._config_path)
                for instance in self._managed:
                    self._instances.setdefault(instance.instance_id, instance)
                for instance in self._instances.values():
                    self._launch(instance)
                self._started = True
            instances = tuple(self._instances.values())
        await asyncio.gather(*(instance.first_attempt.wait() for instance in instances))

    async def close(self) -> None:
        """Close stdin, cancel callbacks, and reap children. Safe to call again."""
        async with self._lifecycle_lock:
            if self._started:
                tasks = []
                for instance in self._instances.values():
                    instance.first_attempt.set()
                    instance.supervisor.cancel()
                    tasks.append(instance.supervisor)
                self._instances = {}
                self._started = False
                self._shutdown = asyncio.gather(*tasks, return_exceptions=True)
            shutdown = self._shutdown
        if shutdown is not None:
            await asyncio.shield(shutdown)

    def capabilities(self, instance_id: str) -> dict[str, bool]:
        instance = self._instances.get(instance_id)
        connection = instance.connection if instance else None
        return dict(connection.capabilities) if connection and not connection.failure else {}

    async def list_bindings(self, *, instance_ids: set[str] | None = None) -> list[dict]:
        """Return online bindings and revive a stopped supervisor on refresh."""
        groups = await self._binding_lists(instance_ids)
        return [binding for group in groups.values() for binding in group]

    async def online_managed_instances(self, instance_ids: set[str]) -> set[str]:
        # An authorized discovery account is online before its first contact is selected.
        return set(await self._binding_lists(instance_ids))

    async def _binding_lists(self, instance_ids: set[str] | None) -> dict[str, list[dict]]:
        async with self._lifecycle_lock:
            instances = tuple(instance for instance in self._instances.values()
                              if instance_ids is None or instance.instance_id in instance_ids)
            for instance in instances:
                supervisor = instance.supervisor
                if supervisor is not None and supervisor.done():
                    if not supervisor.cancelled() and (error := supervisor.exception()) is not None:
                        log.error("Delegated chat shim %r supervisor exited", instance.instance_id, exc_info=error)
                    self._launch(instance, recovering=True)
        await asyncio.gather(*(instance.first_attempt.wait() for instance in instances))
        groups = await asyncio.gather(*(self._bindings(instance) for instance in instances))
        return {instance.instance_id: rows for instance, rows in zip(instances, groups) if rows is not None}

    async def _bindings(self, instance: _Instance) -> list[dict] | None:
        instance_id = instance.instance_id
        try:
            capabilities = self.capabilities(instance_id)
            result = await self.request(instance_id, "bindings.list", {})
            if not isinstance(result.get("bindings"), list):
                raise ShimError("INVALID_FRAME")
            bindings = []
            seen = set()
            for entry in result["bindings"]:
                binding = _binding(entry, instance_id, dict(capabilities))
                if binding["binding_ref"] in seen:
                    raise ShimError("INVALID_FRAME")
                seen.add(binding["binding_ref"])
                bindings.append(binding)
            if (self._instances.get(instance_id) is not instance or (
                instance.binding_ref is not None and seen != {instance.binding_ref}
            )):
                return None
            if not bindings and instance.managed_contact_discovery and not capabilities.get("contact_discovery"):
                return None
            return bindings
        except ShimError:
            return None

    def contact_sources(self) -> list[str]:
        return [key for key in self._instances if self.capabilities(key).get("contact_discovery")]

    async def discover_contacts(self, query: str) -> list[dict]:
        async def discover(instance_id):
            result = await self.request(instance_id, "contacts.list", {"query": query})
            return _contacts(result.get("contacts"), instance_id)

        sources = self.contact_sources()
        if not sources:
            raise ShimError("UNSUPPORTED")
        groups = await asyncio.gather(*(discover(key) for key in sources), return_exceptions=True)
        available = [group for group in groups if isinstance(group, list)]
        if not available:
            unauthorized = [error for error in groups if isinstance(error, ShimError) and error.code == "AUTH_REQUIRED"]
            if len(unauthorized) == 1:
                raise unauthorized[0]
            if unauthorized:
                raise ShimError("AUTH_REQUIRED")
            raise groups[0]
        return [contact for group in available for contact in group]

    async def bind_contact(self, instance_id: str, contact_ref: str) -> dict:
        result = await self.request(instance_id, "contacts.bind", {"contact_ref": contact_ref})
        return _binding(result.get("binding"), instance_id, self.capabilities(instance_id))

    async def request(self, instance_id: str, method: str, params: dict) -> dict:
        """Send exactly one request on the current connection. No implicit retry."""
        if not _nonempty(method) or method == "hello" or not isinstance(params, dict):
            raise ShimError("INVALID_ARGUMENT")
        if (method.startswith(("sync.", "send.", "calendar.")) and not _nonempty(params.get("binding_ref"))) or (
            "instance_id" in params and params["instance_id"] != instance_id
        ):
            raise ShimError("INVALID_ARGUMENT")
        instance = self._instances.get(instance_id)
        if instance is None or instance.connection is None:
            raise ShimError("NOT_READY")
        connection = instance.connection
        if (instance.binding_ref is not None and method.startswith(("sync.", "send.", "calendar."))
                and params["binding_ref"] != instance.binding_ref):
            raise ShimError("UNKNOWN_BINDING")
        if method.startswith("contacts."):
            authorize = method == "contacts.authorize"
            capability = "contact_authorization" if authorize else "contact_discovery"
            if not connection.capabilities.get(capability):
                raise ShimError("UNSUPPORTED")
            timeout = _CONTACT_AUTHORIZATION_TIMEOUT if authorize else _CONTACT_TIMEOUT
            return await connection.request(method, params, timeout)
        if method == "bindings.list" and connection.capabilities.get("contact_discovery"):
            return await connection.request(method, params, _CONTACT_TIMEOUT)
        if method == "calendar.self_busy":
            if not connection.capabilities.get("calendar_read"):
                raise ShimError("UNSUPPORTED")
            return await connection.request(method, params, _CONTACT_TIMEOUT)
        if method == "send.submit":
            cursor_fields = [key for key in ("approved_cursor", "auto_reply_cursor", "auto_start_cursor") if key in params]
            if len(cursor_fields) > 1:
                raise ShimError("INVALID_ARGUMENT")
            if cursor_fields:
                cursor = cursor_fields[0]
                if cursor != "approved_cursor" and not connection.capabilities.get(cursor):
                    raise ShimError("UNSUPPORTED")
                if not _cursor(params[cursor]):
                    raise ShimError("INVALID_ARGUMENT")
            elif instance.managed_auto is not None:
                raise ShimError("INVALID_ARGUMENT")
        if method == "send.lookup" and not connection.capabilities["send_lookup"]:
            raise ShimError("UNSUPPORTED")
        return await connection.request(method, params, self._timeout)

    def _launch(self, instance: _Instance, *, recovering: bool = False) -> None:
        instance.first_attempt.clear()
        instance.supervisor = asyncio.create_task(self._supervise(instance, recovering=recovering))

    async def _supervise(self, instance: _Instance, *, recovering: bool) -> None:
        delay = self._retry_delay
        while True:
            recovered = recovering or instance.first_attempt.is_set()
            online = False
            connection = None
            recovery = None
            reason = "DISCONNECTED"
            try:
                connection = await _connect(instance, self._on_event, self._config_path.parent)
                await _hello(connection, self._timeout)
                if instance.managed_auto is not None:
                    if not instance.managed_auto:
                        connection.capabilities.pop("auto_reply_cursor", None)
                    for capability, enabled in (("auto_start_cursor", instance.managed_auto_start),
                                                ("calendar_read", instance.managed_calendar_read)):
                        if enabled != bool(connection.capabilities.get(capability)):
                            raise ShimError("INCOMPATIBLE_VERSION")
                    connection.capabilities["requires_confirmation"] = True
                    connection.capabilities.pop("contact_authorization", None)
                    if not instance.managed_contact_discovery:
                        connection.capabilities.pop("contact_discovery", None)
                    elif not connection.capabilities.get("contact_discovery"):
                        raise ShimError("INCOMPATIBLE_VERSION")
                instance.connection = connection
                online = True
                delay = self._retry_delay
                instance.first_attempt.set()
                if recovered and self._on_reconnect is not None:
                    recovery = asyncio.create_task(self._notify_reconnect(connection))
                await asyncio.wait({connection.reader})
                reason = connection.failure or reason
            except (OSError, ValueError):
                reason = "SPAWN_FAILED"
            except ShimError as exc:
                reason = exc.code if exc.code in ("INCOMPATIBLE_VERSION", "TIMEOUT", "INVALID_FRAME", "ENTRY_CHANGED",
                                                  "FRAME_TOO_LARGE", "DISCONNECTED") else "HELLO_FAILED"
            finally:
                instance.connection = None
                try:
                    if connection is not None:
                        cleanup = asyncio.create_task(self._cleanup(connection, recovery))
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            await cleanup
                            raise
                finally:
                    instance.first_attempt.set()
            log.warning("Delegated chat shim %r offline (%s)", instance.instance_id, reason)
            if online:
                try:
                    await self._on_disconnect(instance.instance_id)
                except Exception:
                    log.warning("Delegated chat shim %r disconnect callback failed", instance.instance_id)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5.0)

    async def _cleanup(self, connection: _Connection, recovery: asyncio.Task | None) -> None:
        if recovery is not None:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
        await connection.close()

    async def _notify_reconnect(self, connection: _Connection) -> None:
        try:
            await self._on_reconnect(connection.instance_id)
        except Exception:
            connection.fail("RECOVERY_CALLBACK_FAILED")
