"""Multica environment admitted to bash, with a private overlay for a live turn."""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Annotated

from pydantic import Field, StringConstraints, TypeAdapter, ValidationError

META_KEY = "env_passthrough"
NAMES_KEY = "env_passthrough_keys"
ALLOWED_KEYS = frozenset({
    "MULTICA_TASK_ID",
    "MULTICA_SERVER_URL",
    "MULTICA_DAEMON_PORT",
    "MULTICA_WORKSPACE_ID",
    "MULTICA_AGENT_NAME",
    "MULTICA_AGENT_ID",
    "MULTICA_TASK_SLOT",
})

SessionEnv = Annotated[
    dict[str, Annotated[str, StringConstraints(strict=True, max_length=1024, pattern=r"^[\x20-\x7E]*$")]],
    Field(max_length=16, json_schema_extra={"propertyNames": {"enum": sorted(ALLOWED_KEYS)}}),
]
_ENV_ADAPTER = TypeAdapter(SessionEnv)


def allowed_env(values: dict[str, str] | None) -> dict[str, str]:
    """Recheck saved metadata before binding it to a shell."""
    if not values:
        return {}
    try:
        env = _ENV_ADAPTER.validate_python(values)
    except ValidationError:
        return {}
    return env if env.keys() <= ALLOWED_KEYS else {}


TURN_ENV_FIELD = "multica_env"
TURN_ENV_KEYS = ALLOWED_KEYS | {
    "MULTICA_CLI_PATH",
    "MULTICA_TASK_CONFIG_ROOT",
    "MULTICA_TASK_WORKSPACES_ROOT",
    "MULTICA_AUTOPILOT_ID",
    "MULTICA_AUTOPILOT_RUN_ID",
    "MULTICA_QUICK_CREATE_TASK_ID",
    "MULTICA_QUICK_CREATE_ATTACHMENT_IDS",
    "MULTICA_QUICK_CREATE_DEFAULT_ASSIGNEE_TYPE",
    "MULTICA_QUICK_CREATE_DEFAULT_ASSIGNEE_ID",
    "TMPDIR", "TMP", "TEMP",
    "MULTICA_TOKEN",
}
_TURN_VALUE = re.compile(r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]*")
_TASK_TOKEN = re.compile(r"mat_[A-Za-z0-9_-]{1,512}")


def parse_turn_env(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or raw.keys() - TURN_ENV_KEYS:
        raise ValueError("Invalid Multica turn environment keys")
    for value in raw.values():
        if not isinstance(value, str) or not _TURN_VALUE.fullmatch(value) or len(value.encode()) > 4096:
            raise ValueError("Invalid Multica turn environment value")
    token = raw.get("MULTICA_TOKEN")
    if token is not None and (not _TASK_TOKEN.fullmatch(token) or not raw.get("MULTICA_TASK_ID")):
        raise ValueError("Invalid Multica task credential")
    return raw.copy()


@dataclass
class TurnEnvironment:
    session_id: str
    owner: object | None = field(repr=False)
    values: dict[str, str] = field(repr=False)


_active: dict[str, TurnEnvironment] = {}
_current: ContextVar[TurnEnvironment | None] = ContextVar("multica_turn_env", default=None)


def active_turn_env(session_id: str) -> TurnEnvironment | None:
    return _active.get(session_id)


def begin_turn_env(session_id: str, owner: object, values: dict[str, str] | None) -> TurnEnvironment | None:
    end_turn_env(_active.get(session_id))
    if values is None:
        return None
    env = TurnEnvironment(session_id, owner, values)
    _active[session_id] = env
    return env


def _revoke(env: TurnEnvironment) -> None:
    env.owner = None
    env.values.clear()


def end_turn_env(env: TurnEnvironment | None) -> None:
    if env is not None and _active.get(env.session_id) is env:
        _active.pop(env.session_id)
        _revoke(env)


def disconnect_turn_env(session_id: str, owner: object) -> None:
    env = _active.get(session_id)
    if env is not None and env.owner is owner:
        # A parked turn can still be resumed by the desktop. Keep the revoked
        # scope so that a resumed command cannot fall back to a personal profile.
        _revoke(env)


@contextmanager
def use_turn_env(env: TurnEnvironment | None):
    token = _current.set(env)
    try:
        yield
    finally:
        _current.reset(token)


def current_turn_env(session_id: str) -> dict[str, str] | None:
    env = _current.get()
    if env is None or env.session_id != session_id:
        return None
    values = env.values.copy()
    if env.owner is None:
        raise PermissionError("The Multica task connection is closed; its shell environment has expired")
    # A missing credential must not inherit an owner token from the sidecar.
    return {"MULTICA_TOKEN": "", **values}
