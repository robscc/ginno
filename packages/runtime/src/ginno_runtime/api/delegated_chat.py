"""Desktop REST API for owner-scoped delegated chat."""

from collections.abc import Awaitable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from ..delegated_chat import DelegatedChatError
from ..delegated_chat import runtime

Text = Annotated[str, StringConstraints(min_length=1)]
Mode = Literal["review", "auto"]


def _desktop_only(request: Request):
    if not runtime.desktop_origin(request.headers.get("origin")):
        raise HTTPException(403, "Delegated chat requires a local desktop client")


router = APIRouter(
    prefix="/api/delegated-chat",
    dependencies=[Depends(_desktop_only)],
    responses={403: {"description": "Desktop origin required"}},
)


class _Host(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_slug: Text
    session_id: Text


class _Mutation(_Host):
    request_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    traits: str
    samples: str


class CreateMandate(_Mutation):
    instance_id: Text
    binding_ref: Text
    goal: Text
    scope: str
    mode: Mode = "review"
    profile: Profile | None = None
    resources: list[Text] = Field(default_factory=list)
    expires_at: AwareDatetime | None = None


class MandateAction(_Mutation):
    action: Literal[
        "start", "approve", "guide", "guide_from_session", "edit", "regenerate", "set_profile", "preview",
        "distill", "take_over", "resume", "end", "set_mode", "verify_delivery",
    ]
    expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None
    draft_id: Text | None = None
    source_message_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    text: str | None = None
    profile: Profile | None = None
    mode: Mode | None = None
    save_as: Literal["contact", "default"] | None = None
    trial: str | None = None
    samples: str | None = None
    send_key: Text | None = None
    verification: Literal["sent", "not_sent"] | None = None


class Draft(BaseModel):
    id: str
    turn_id: str | None = None
    text: str
    revision: int
    reason: str
    evidence: list[str]
    approved: bool


class Event(BaseModel):
    model_config = ConfigDict(extra="allow")

    seq: int
    kind: str
    text: str


class PendingDelivery(BaseModel):
    send_key: str
    text: str


class Snapshot(_Host):
    id: str
    instance_id: str
    binding_ref: str
    account_label: str
    peer_label: str
    goal: str
    scope: str
    mode: Mode
    profile: Profile | None
    resources: list[str]
    expires_at: AwareDatetime | None
    phase: Literal[
        "preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken",
        "unknown", "finished", "expired", "error",
    ]
    revision: int
    draft: Draft | None
    question: str | None
    summary: str | None
    events: list[Event]
    wait_reason: Literal["typing", "silence", "receipt"] | None
    started: bool
    pause_reason: str | None
    pending_delivery: PendingDelivery | None
    active_turn_id: str | None = None
    requires_confirmation: bool = False


class _Mandates(BaseModel):
    mandates: list[Snapshot]


class Binding(BaseModel):
    instance_id: str
    binding_ref: str
    account_label: str
    peer_label: str
    capabilities: dict[str, bool]


class _Bindings(BaseModel):
    bindings: list[Binding]
    contact_discovery: bool | None = None


class ContactQuery(_Host):
    query: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""


class ContactSelection(_Host):
    instance_id: Text
    contact_ref: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class Contact(BaseModel):
    instance_id: str
    contact_ref: str
    account_label: str
    peer_label: str
    detail: str | None = None


class _Contacts(BaseModel):
    contacts: list[Contact]


class _Trial(BaseModel):
    text: str


def _owner(project_slug, session_id):
    if runtime.owner_identity(project_slug, session_id) is None:
        raise HTTPException(404, "Owner session not found")


def _service(detail):
    instance = runtime.service()
    if instance is None:
        raise HTTPException(404, detail)
    return instance


async def _call(operation: Awaitable):
    from ..delegated_chat.shim import ShimError
    from ..delegated_chat.turns import TurnError

    try:
        return await operation
    except DelegatedChatError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except ShimError as error:
        if error.code == "CONTACT_EXPIRED":
            raise HTTPException(409, "Delegated contact selection expired") from error
        if error.code == "CONTACT_UNVERIFIED":
            raise HTTPException(422, "Could not verify a direct chat for the selected contact") from error
        raise HTTPException(503, "Delegated chat shim unavailable") from error
    except TurnError as error:
        raise HTTPException(502, "Delegated chat trial failed") from error


@router.get("/bindings", response_model=_Bindings, response_model_exclude_none=True)
async def bindings():
    instance = runtime.service()
    rows = await _call(instance.list_bindings()) if instance else []
    return {"bindings": rows, "contact_discovery": True if instance and instance.shim.contact_sources() else None}


@router.post("/contacts/search", response_model=_Contacts, responses={
    404: {"description": "Owner session or shim not found"}, 503: {"description": "Contact search unavailable"},
})
async def search_contacts(body: ContactQuery):
    _owner(body.project_slug, body.session_id)
    contacts = await _call(_service("Shim not found").shim.discover_contacts(body.query))
    return {"contacts": contacts}


@router.post("/contacts/bind", response_model=Binding, responses={
    404: {"description": "Owner session or shim not found"}, 409: {"description": "Contact selection expired"},
    503: {"description": "Contact selection unavailable"},
})
async def bind_contact(body: ContactSelection):
    _owner(body.project_slug, body.session_id)
    return await _call(_service("Shim not found").shim.bind_contact(body.instance_id, body.contact_ref))


@router.get("", response_model=_Mandates, responses={404: {"description": "Owner session not found"}})
async def list_mandates(host: Annotated[_Host, Query()]):
    _owner(host.project_slug, host.session_id)
    instance = runtime.service()
    return {"mandates": await _call(instance.list(**host.model_dump())) if instance else []}


@router.post("", response_model=Snapshot, responses={
    400: {"description": "Invalid mandate"}, 404: {"description": "Owner or binding not found"},
    409: {"description": "Request or binding conflict"}, 503: {"description": "Shim unavailable"},
})
async def create_mandate(body: CreateMandate):
    _owner(body.project_slug, body.session_id)
    return await _call(_service("Binding not found").create(**body.model_dump(mode="json")))


@router.get("/{mandate_id}", response_model=Snapshot, responses={404: {"description": "Mandate not found"}})
async def get_mandate(mandate_id: str, host: Annotated[_Host, Query()]):
    _owner(host.project_slug, host.session_id)
    return await _call(_service("Mandate not found").get(mandate_id, **host.model_dump()))


@router.post("/{mandate_id}/actions", response_model=Snapshot | _Trial, responses={
    400: {"description": "Invalid action"}, 404: {"description": "Mandate not found"},
    409: {"description": "Request, version, or draft conflict"}, 502: {"description": "Trial failed"},
})
async def mandate_action(mandate_id: str, body: MandateAction):
    _owner(body.project_slug, body.session_id)
    if body.action in ("start", "approve", "edit") and (body.expected_revision is None or not body.draft_id):
        raise HTTPException(400, "The current revision and draft_id are required")
    return await _call(_service("Mandate not found").action(mandate_id, **body.model_dump(mode="json")))
