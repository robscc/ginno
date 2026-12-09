"""Session environment validation and bash output redaction."""

from io import StringIO

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from ginno_runtime import paths, session_env, session_meta
from ginno_runtime.api.sessions.crud import (
    CreateSessionRequest,
    VerifySessionEnvRequest,
    create_session,
    verify_session_env,
)
from ginno_runtime.session_env import ALLOWED_KEYS, META_KEY, allowed_env
from ginno_runtime.tools.shell_tool import _output_chunks

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("name", ["MULTICA_EXTRA", "PATH", "LD_PRELOAD", "multica_task_id"])
async def test_unlisted_env_key_rejected_before_session_creation(name):
    request = CreateSessionRequest(project_slug="default", workspace="", env_passthrough={name: "fixture-value"})
    with pytest.raises(HTTPException) as error:
        await create_session(request)
    assert error.value.status_code == 422
    assert error.value.detail["code"] == "env_key_not_allowed"
    assert error.value.detail["issues"] == [{"code": "env_key_not_allowed", "field": name}]
    assert "fixture-value" not in str(error.value.detail)
    assert "fixture-value" not in repr(request)


@pytest.mark.parametrize("value", ["one\ntwo", "one\rtwo", "tabs\tbad", "nul\x00", "del\x7f", "中文", "x" * 1025, 19])
def test_invalid_env_value_is_rejected(value):
    with pytest.raises(ValidationError) as error:
        CreateSessionRequest(project_slug="default", workspace="", env_passthrough={"MULTICA_TASK_ID": value})
    assert error.value.errors(include_input=False)[0]["loc"] == ("env_passthrough", "MULTICA_TASK_ID")


def test_session_env_bounds_and_saved_key_revalidation():
    with pytest.raises(ValidationError) as error:
        CreateSessionRequest(project_slug="default", workspace="", env_passthrough={f"VAR_{i}": "a" for i in range(17)})
    assert error.value.errors(include_input=False)[0]["type"] == "too_long"
    values = {"MULTICA_TASK_ID": " ~" * 512, "MULTICA_TASK_SLOT": ""}
    request = CreateSessionRequest(project_slug="default", workspace="", env_passthrough=values)
    assert request.env_passthrough == values
    assert allowed_env(request.env_passthrough) == values
    assert allowed_env({**values, "LD_PRELOAD": "bad"}) == {}
    assert allowed_env({"MULTICA_TASK_ID": "bad\nvalue"}) == {}


def test_shell_redaction_masks_complete_values_across_pipe_reads():
    value = "task-$literal.123"
    prefix = "x" * (8192 - 5)
    text = prefix + value + "\n" + value + "\na"
    assert "".join(_output_chunks(StringIO(text), (value, "a"))) == (
        prefix + "[redacted]\n[redacted]\n[redacted]"
    )


def test_disconnected_turn_revokes_its_environment_before_a_parked_resume():
    owner, observer = object(), object()
    values = {"MULTICA_TASK_ID": "fixture", "MULTICA_TOKEN": "mat_fixture_token"}
    env = session_env.begin_turn_env("multica-test", owner, values.copy())
    try:
        session_env.disconnect_turn_env("multica-test", observer)
        with session_env.use_turn_env(env):
            assert session_env.current_turn_env("multica-test") == values
            assert session_env.current_turn_env("ordinary") is None
        session_env.disconnect_turn_env("multica-test", owner)
        assert session_env.active_turn_env("multica-test") is env
        assert env.values == {}
        with session_env.use_turn_env(env):
            with pytest.raises(PermissionError, match="shell environment has expired"):
                session_env.current_turn_env("multica-test")
    finally:
        session_env.end_turn_env(env)
    assert session_env.active_turn_env("multica-test") is None


async def test_env_resume_can_change_every_allowlisted_variable():
    previous = {key: f"original-{key.lower()}" for key in ALLOWED_KEYS}
    incoming = {key: f"current-{key.lower()}" for key in ALLOWED_KEYS}
    session_meta._session_meta_upsert("default", {"id": "existing", "updated": 15, META_KEY: previous})

    result = await verify_session_env("existing", VerifySessionEnvRequest(env_passthrough=incoming))

    assert result.model_dump() == {"ok": True, "updated": sorted(incoming)}
    saved, _ = session_meta._find_meta("existing")
    assert saved[META_KEY] == incoming
    assert saved["updated"] == 15


async def test_env_resume_first_binding_and_noop_do_not_rewrite_unnecessarily():
    session_meta._session_meta_upsert("default", {"id": "legacy"})
    index = paths.session_index_path("default")
    before = index.stat()
    result = await verify_session_env("legacy", VerifySessionEnvRequest(env_passthrough={}))
    assert result.updated == []
    assert index.stat().st_ino == before.st_ino
    assert META_KEY not in session_meta._find_meta("legacy")[0]

    env = {"MULTICA_TASK_ID": "first-task", "MULTICA_TASK_SLOT": ""}
    result = await verify_session_env("legacy", VerifySessionEnvRequest(env_passthrough=env))
    assert result.updated == sorted(env)
    assert session_meta.load_session_env("default", "legacy") == env
    bound = index.stat()
    result = await verify_session_env("legacy", VerifySessionEnvRequest(env_passthrough=env))
    assert result.updated == []
    assert index.stat().st_ino == bound.st_ino

    result = await verify_session_env("legacy", VerifySessionEnvRequest(env_passthrough={"MULTICA_TASK_ID": "first-task"}))
    assert result.updated == ["MULTICA_TASK_SLOT"]
    assert session_meta.load_session_env("default", "legacy") == {"MULTICA_TASK_ID": "first-task"}
