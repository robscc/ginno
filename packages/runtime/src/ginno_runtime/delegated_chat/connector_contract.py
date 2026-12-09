"""Versioned manifest and desktop request models for managed connectors."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator, model_validator

PluginId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
FieldId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Value = Annotated[str, StringConstraints(max_length=4096)]
Mode = Literal["review", "auto"]
Phase = Literal["waiting", "running", "passed", "failed"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ConnectorField(Contract):
    id: FieldId
    label: Label
    secret: bool = False
    required: bool = True
    auto_fill: bool = False

    @model_validator(mode="after")
    def public_optional_default(self) -> "ConnectorField":
        if self.auto_fill and (self.secret or self.required):
            raise ValueError("only optional public fields can be filled by the connector")
        return self


class ConnectorManifest(Contract):
    manifest_version: Literal[1]
    protocol_version: Literal[1]
    id: PluginId
    name: Label
    entry: Annotated[str, StringConstraints(max_length=240)]
    auto_reply: bool = False
    auto_start: bool = False
    calendar_read: bool = False
    contact_discovery: bool = False
    fields: list[ConnectorField] = Field(default_factory=list, max_length=24)

    @field_validator("manifest_version", "protocol_version", mode="before")
    @classmethod
    def integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("version must be an integer")
        return value

    @field_validator("entry")
    @classmethod
    def safe_entry(cls, value: str) -> str:
        if not value.endswith(".py") or not all(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in value.split("/")
        ):
            raise ValueError("invalid entry path")
        return value

    @field_validator("fields")
    @classmethod
    def unique_fields(cls, fields: list[ConnectorField]) -> list[ConnectorField]:
        if len({field.id for field in fields}) != len(fields):
            raise ValueError("duplicate config field")
        return fields


class InstallConnector(Contract):
    url: Annotated[str, StringConstraints(min_length=1, max_length=512)]


class UpdateConnector(Contract):
    revision: Annotated[int, Field(ge=0)]


class ConnectorConfig(Contract):
    revision: Annotated[int, Field(ge=0)]
    mode: Mode = "review"
    values: dict[FieldId, Value] = Field(default_factory=dict, max_length=24)
    secrets: dict[FieldId, SecretStr | None] = Field(default_factory=dict, max_length=24)


class ConnectorView(Contract):
    manifest: ConnectorManifest
    url: str
    commit: str
    revision: int
    instance_id: str | None
    status: Literal["unconfigured", "online", "offline"]
    mode: Mode
    values: dict[str, str]
    secret_fields_set: list[str]


class ConnectorsView(Contract):
    plugins: list[ConnectorView]


class InstallView(Contract):
    id: str
    url: str
    state: Literal["running", "succeeded", "failed"] = "running"
    stages: dict[Literal["clone", "manifest", "protocol"], Phase] = Field(
        default_factory=lambda: dict.fromkeys(("clone", "manifest", "protocol"), "waiting")
    )
    plugin_id: str | None = None
    error: str | None = None


class ConnectorProblem(Contract):
    code: str


class ConnectionTest(Contract):
    ok: bool
    stages: dict[Literal["account_binding", "history_read"], Phase] = Field(
        default_factory=lambda: dict.fromkeys(("account_binding", "history_read"), "waiting")
    )
    error: str | None = None


class ConnectorAuthorization(Contract):
    connection: ConnectionTest
    resolved_values: dict[FieldId, Value]
