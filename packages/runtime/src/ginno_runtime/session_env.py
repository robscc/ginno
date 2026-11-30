"""The session-level environment admitted to the bash subprocess."""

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
