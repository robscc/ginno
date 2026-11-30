"""Session environment validation and bash output redaction."""

from io import StringIO

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from ginno_runtime.api.sessions.crud import CreateSessionRequest, create_session
from ginno_runtime.session_env import allowed_env
from ginno_runtime.tools.builtin import _output_chunks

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
