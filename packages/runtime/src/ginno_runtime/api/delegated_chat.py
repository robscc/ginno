"""Desktop REST API for owner-scoped delegated chat."""

import asyncio
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from ..delegated_chat import DelegatedChatError
from ..delegated_chat import runtime
from ..delegated_chat.connector_contract import (
    ConnectionTest,
    ConnectorAuthorization,
    ConnectorConfig,
    ConnectorProblem,
    ConnectorsView,
    ConnectorView,
    InstallConnector,
    UpdateConnector,
    InstallView,
)
from ..delegated_chat.connector_git import ConnectorError
from ..delegated_chat.coordinator import (
    MAX_CONTACTS,
    MAX_DRAFT_PARTS,
    MAX_OWNER_TEXT,
    DelegatedBindingInUse,
    DelegatedChatRefused,
)
from ..delegated_chat import followup as followup_reminder
from ..delegated_chat.feedback_contract import Command as FeedbackCommand
from ..delegated_chat.feedback_contract import FeedbackPolicy, FeedbackView
from ..delegated_chat import voice_prefs
from ..delegated_chat.shim import ShimError

if TYPE_CHECKING:
    from ..delegated_chat.shim import ShimPool

Text = Annotated[str, StringConstraints(min_length=1)]
Mode = Literal["review", "auto", "full_auto"]
Parts = Annotated[list[Text], Field(min_length=1, max_length=MAX_DRAFT_PARTS)]


def _desktop_only(request: Request):
    if not runtime.desktop_origin(request.headers.get("origin")):
        raise HTTPException(403, "Delegated chat requires a local desktop client")


class _ConnectorRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        if not self.path.startswith("/api/delegated-chat/plugins"):
            return handle

        async def safe_handler(request: Request):
            headers = {"Cache-Control": "no-store"}
            try:
                if request.method in {"POST", "PUT"} and (
                    request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"
                ):
                    raise ConnectorError("JSON_REQUIRED", 415)
                response = await handle(request)
            except RequestValidationError:
                # Validation failures can otherwise echo the supplied token or embedded URL credentials.
                return JSONResponse({"code": "INVALID_REQUEST"}, status_code=422, headers=headers)
            except ConnectorError as exc:
                return JSONResponse({"code": exc.code}, status_code=exc.status, headers=headers)
            except (OSError, ShimError):
                return JSONResponse({"code": "CONNECTOR_UNAVAILABLE"}, status_code=503, headers=headers)
            response.headers.update(headers)
            return response

        return safe_handler


router = APIRouter(
    prefix="/api/delegated-chat",
    route_class=_ConnectorRoute,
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
    message_count: Annotated[int, Field(strict=True, ge=1, le=MAX_DRAFT_PARTS)] | None = Field(
        None, exclude_if=lambda value: value is None,
    )


class ContactTarget(BaseModel):
    """An independent conversation on the same instance. Adding a contact never authorizes broadcast."""

    model_config = ConfigDict(extra="forbid")

    binding_ref: Text


class CreateMandate(_Mutation):
    instance_id: Text
    binding_ref: Text
    contacts: Annotated[list[ContactTarget], Field(min_length=1, max_length=MAX_CONTACTS)] | None = None
    goal: Text
    scope: str
    mode: Mode = "review"
    profile: Profile | None = None
    resources: list[Text] = Field(default_factory=list)
    expires_at: AwareDatetime | None = None
    replace_token: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None
    feedback: FeedbackPolicy | None = None
    # P2 ⑬：结案联动本地 TODO/日程，默认关闭
    close_linkage: bool = False


class FollowUp(BaseModel):
    """结案后续事项（显式给出，不做 NLP 抽取）：``due`` 为 YYYY-MM-DD 或本地 YYYY-MM-DDTHH:MM。"""
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    due: Annotated[str, StringConstraints(max_length=32)] = ""


class CloseLinkageResult(BaseModel):
    todo: dict[str, str] | None = None
    schedule: dict[str, str] | None = None
    skipped_schedule: str | None = None


class FeedbackAction(_Mutation):
    command: FeedbackCommand


class BindingConflict(BaseModel):
    code: Literal["BINDING_IN_USE"]
    message: str
    same_session: bool
    replace_token: str | None


class MandateAction(_Mutation):
    action: Literal[
        "start", "approve", "guide", "guide_from_session", "edit", "regenerate", "set_profile", "preview",
        "distill", "take_over", "resume", "end", "set_mode", "verify_delivery", "authorize_automatic",
        "owner_send", "owner_interject", "owner_decide", "set_followup",
    ]
    expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None
    draft_id: Text | None = None
    recipient_ref: Text | None = Field(default=None, description="Required for multi-contact start, approve, edit, guide, owner_send, owner_interject and verify_delivery")
    source_message_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    text: str | None = None
    decision_id: Annotated[str, StringConstraints(min_length=1, max_length=160)] | None = None
    option_id: Annotated[str, StringConstraints(min_length=1, max_length=32)] | None = None
    parts: Parts | None = None
    profile: Profile | None = None
    mode: Mode | None = None
    save_as: Literal["contact", "default"] | None = None
    trial: str | None = None
    samples: str | None = None
    send_key: Text | None = None
    verification: Literal["sent", "not_sent"] | None = None
    remind_after: Annotated[int, Field(strict=True, ge=followup_reminder.MIN_REMIND_AFTER,
                                         le=followup_reminder.MAX_REMIND_AFTER)] | None = None
    follow_ups: Annotated[list[FollowUp], Field(max_length=5)] | None = None


class Draft(BaseModel):
    contact: int | None = Field(default=None, exclude_if=lambda value: value is None)
    recipient_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    id: str
    turn_id: str | None = None
    text: str
    revision: int
    reason: str
    evidence: list[str]
    approved: bool
    parts: Parts | None = None
    sent_parts: int = 0


class Event(BaseModel):
    contact: int | None = Field(default=None, exclude_if=lambda value: value is None)
    model_config = ConfigDict(extra="allow")

    seq: int
    kind: str
    text: str
    at: str | None = None


class PendingDelivery(BaseModel):
    send_key: str
    text: str


class ContactStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_ref: str
    account_label: str
    peer_label: str
    delivery_status: Literal["idle", "dispatching", "unknown", "accepted", "failed_before_accept",
                             "owner_verified_sent", "owner_verified_not_sent"]


class ContactThread(ContactStatus):
    """Per-contact delivery state; position 0 is the primary binding of the mandate."""

    sending: bool
    pending_delivery: PendingDelivery | None = None


class DecisionOption(BaseModel):
    """One selectable answer of a pending decision; `label` is the exact instruction sent when chosen."""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    consequence: str


class DecisionQuote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    text: str


class PendingDecision(BaseModel):
    """The single question awaiting the owner. `null` once answered from any surface.

    `source=delegate` questions come from the delegated model (`ask_owner`) and may carry
    plan/proposal/recommendation/options; `source=session` questions come from the owning
    session's assessment and only carry free text. Older records lack the structured fields.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    source: Literal["delegate", "session"]
    question: str
    refs: list[str]
    plan: str | None = None
    proposal: str | None = None
    recommendation: str | None = None
    options: list[DecisionOption]
    quotes: list[DecisionQuote]


class FollowupView(BaseModel):
    """Owner-only reminder ("remind me if the peer has not replied N seconds after my last message").

    It never sends anything to the contact. `pending` stays true from the reminder until a new
    incoming/outgoing/owner message arrives on the mandate or it is closed.
    """

    model_config = ConfigDict(extra="forbid")

    remind_after: int
    reminded_at: str | None = None
    pending: bool = False


class ProgressStep(BaseModel):
    """Semantic key only; the frontend owns the translated label."""

    model_config = ConfigDict(extra="forbid")

    key: Literal["open", "peer_reply", "decision", "finish"]
    state: Literal["done", "todo", "blocked"]


class Progress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    steps: list[ProgressStep]
    latest_reply: str | None


Phase = Literal[
    "preparing", "ready", "running", "waiting", "settling", "review", "decision", "taken",
    "unknown", "closing", "finished", "expired", "error",
]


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
    phase: Phase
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
    can_authorize_automatic: bool = False
    automatic_authorized: bool = False
    feedback: FeedbackView | None = None
    pending_decision: PendingDecision | None = None
    can_owner_send: bool = False
    created_at: str | None = None
    progress: Progress = Field(default_factory=lambda: Progress(steps=[], latest_reply=None))
    contacts: list[ContactThread] | None = Field(default=None, exclude_if=lambda value: value is None)
    active_recipient_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    followup: FollowupView | None = Field(default=None, exclude_if=lambda value: value is None)
    close_linkage: bool = False
    close_linkage_result: CloseLinkageResult | None = None


class _Mandates(BaseModel):
    mandates: list[Snapshot]


InboxBucket = Literal["action", "active", "done"]


class InboxMessage(BaseModel):
    contact: int | None = Field(default=None, exclude_if=lambda value: value is None)
    model_config = ConfigDict(extra="forbid")

    author: Literal["peer", "owner", "delegate"]
    text: str
    at: str | None = None


class InboxItem(BaseModel):
    """One mandate in the cross-session inbox; `bucket` is the server's classification.

    `needs_action` lists why the owner is expected: decision | verify_send | confirm_opening | review_draft.
    `degraded` marks an entry whose detail could not be read (fields may be partial, never wrong on purpose).
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    session_id: str
    instance_id: str
    account_label: str
    peer_label: str
    goal: str
    phase: Phase
    contacts: list[ContactStatus] | None = Field(default=None, exclude_if=lambda value: value is None)
    active_recipient_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    bucket: InboxBucket
    needs_action: list[str]
    has_pending_decision: bool
    pending_delivery: PendingDelivery | None
    last_message: InboxMessage | None
    summary: str | None
    created_at: str | None
    degraded: bool


class _Inbox(BaseModel):
    items: list[InboxItem]
    hidden: int = Field(ge=0, description="Mandates of this project not visible to this owner")


class InboxQuery(_Host):
    session_id: Text | None = None
    bucket: InboxBucket | None = None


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


class ContactAccount(_Host):
    instance_id: Text


class ContactSelection(ContactAccount):
    contact_ref: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class _Authorization(BaseModel):
    authorized: bool


class Contact(BaseModel):
    instance_id: str
    contact_ref: str
    account_label: str
    peer_label: str
    detail: str | None = None
    cached: bool | None = None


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


async def _call(operation: Awaitable, *, contact_pool: "ShimPool | None" = None):
    from ..delegated_chat.turns import TurnError

    try:
        return await operation
    except DelegatedBindingInUse as error:
        raise HTTPException(409, BindingConflict(
            code="BINDING_IN_USE", message=str(error), same_session=error.same_session,
            replace_token=error.replace_token,
        ).model_dump()) from error
    except DelegatedChatRefused as error:
        raise HTTPException(error.status_code, {"code": error.code, "message": str(error)}) from error
    except DelegatedChatError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except ShimError as error:
        if contact_pool is not None and error.code == "AUTH_REQUIRED":
            instance_id = error.instance_id
            detail = {"code": "CONTACT_AUTH_REQUIRED", "message": "Delegated chat account requires reauthorization"}
            if instance_id and contact_pool.capabilities(instance_id).get("contact_authorization"):
                detail["instance_id"] = instance_id
            raise HTTPException(401, detail) from error
        if contact_pool is not None and error.code == "DWS_NETWORK_UNAVAILABLE":
            raise HTTPException(503, {"code": "CONTACT_NETWORK_UNAVAILABLE", "message": "Chat gateway is unreachable"}) from error
        if contact_pool is not None and error.code in {"DWS_TIMEOUT", "TIMEOUT"}:
            raise HTTPException(504, "Delegated chat contact request timed out") from error
        if error.code == "AUTHORIZATION_IN_PROGRESS":
            raise HTTPException(409, "Chat account authorization is already in progress") from error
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


@router.post("/contacts/search", response_model=_Contacts, response_model_exclude_unset=True, responses={
    401: {"description": "Chat account requires reauthorization"},
    404: {"description": "Owner session or shim not found"}, 503: {"description": "Contact search unavailable"},
    504: {"description": "Contact search timed out"},
})
async def search_contacts(body: ContactQuery):
    _owner(body.project_slug, body.session_id)
    pool = _service("Shim not found").shim
    contacts = await _call(pool.discover_contacts(body.query), contact_pool=pool)
    return {"contacts": contacts}


@router.post("/contacts/bind", response_model=Binding, responses={
    401: {"description": "Chat account requires reauthorization"},
    404: {"description": "Owner session or shim not found"}, 409: {"description": "Contact selection expired"},
    503: {"description": "Contact selection unavailable"},
    504: {"description": "Contact verification timed out"},
})
async def bind_contact(body: ContactSelection):
    _owner(body.project_slug, body.session_id)
    pool = _service("Shim not found").shim
    return await _call(pool.bind_contact(body.instance_id, body.contact_ref), contact_pool=pool)


@router.post("/contacts/authorize", response_model=_Authorization, responses={
    404: {"description": "Owner session or shim not found"},
    409: {"description": "Authorization already in progress"},
    503: {"description": "Authorization unavailable or unsuccessful"},
})
async def authorize_contacts(body: ContactAccount):
    _owner(body.project_slug, body.session_id)
    pool = _service("Shim not found").shim
    result = await _call(pool.request(body.instance_id, "contacts.authorize", {}))
    if result.get("authorized") is not True:
        raise HTTPException(503, "Chat account authorization did not complete")
    return {"authorized": True}


@router.get("", response_model=_Mandates, responses={404: {"description": "Owner session not found"}})
async def list_mandates(host: Annotated[_Host, Query()]):
    _owner(host.project_slug, host.session_id)
    instance = runtime.service()
    return {"mandates": await _call(instance.list(**host.model_dump())) if instance else []}


@router.post("", response_model=Snapshot, responses={
    400: {"description": "Invalid mandate"}, 404: {"description": "Owner or binding not found"},
    409: {"description": "Request or binding conflict", "model": BindingConflict}, 503: {"description": "Shim unavailable"},
})
async def create_mandate(body: CreateMandate):
    _owner(body.project_slug, body.session_id)
    return await _call(_service("Binding not found").create(**body.model_dump(mode="json")))


def _connector_errors(*statuses: int) -> dict:
    return {status: {"model": ConnectorProblem} for status in statuses}


@router.get("/plugins", response_model=ConnectorsView, responses=_connector_errors(503))
async def list_plugins():
    return {"plugins": await runtime.connectors().list()}


@router.post("/plugins/installations", response_model=InstallView, status_code=202,
             responses=_connector_errors(409, 415, 422, 429, 503))
async def install_plugin(body: InstallConnector):
    return runtime.connectors().install(body.url)


@router.get("/plugins/installations/{job_id}", response_model=InstallView, responses=_connector_errors(404))
async def plugin_installation(job_id: str):
    return runtime.connectors().job(job_id)


@router.post("/plugins/{plugin_id}/updates", response_model=InstallView, status_code=202,
             responses=_connector_errors(404, 409, 415, 422, 429, 503))
async def update_plugin(plugin_id: str, body: UpdateConnector):
    return runtime.connectors().update(plugin_id, body.revision)


@router.post("/plugins/{plugin_id}/test", response_model=ConnectionTest,
             responses=_connector_errors(404, 409, 415, 422, 503))
async def test_plugin_connection(plugin_id: str, body: ConnectorConfig):
    return await runtime.connectors().test(plugin_id, body)


@router.post("/plugins/{plugin_id}/authorize", response_model=ConnectorAuthorization,
             responses=_connector_errors(404, 409, 415, 422, 503))
async def authorize_plugin_account(plugin_id: str, body: ConnectorConfig):
    return await runtime.connectors().authorize(plugin_id, body)


@router.put("/plugins/{plugin_id}/config", response_model=ConnectorView,
            responses=_connector_errors(404, 409, 415, 422, 503))
async def save_plugin_config(plugin_id: str, body: ConnectorConfig):
    return await runtime.connectors().save(plugin_id, body)


@router.get("/inbox", response_model=_Inbox, responses={
    404: {"description": "Project or owner session not found"},
})
async def inbox(query: Annotated[InboxQuery, Query()]):
    if not runtime.project_accessible(query.project_slug):
        raise HTTPException(404, "Project not found")
    if query.session_id is not None:
        _owner(query.project_slug, query.session_id)
    instance = runtime.service()
    rows = await _call(instance.inbox(query.project_slug, bucket=query.bucket)) if instance else {"items": [], "hidden": 0}
    return {"items": rows["items"], "hidden": rows["hidden"]}


class _VoicePrefEntry(BaseModel):
    tone_text: str
    updated_at: str


class _VoicePrefs(BaseModel):
    prefs: dict[str, _VoicePrefEntry]


class _VoicePrefUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tone_text: str = ""


class _VoicePrefView(BaseModel):
    contact_key: str
    tone_text: str | None = None
    updated_at: str | None = None


ContactKey = Annotated[str, StringConstraints(pattern=r"^[^/\s]{1,512}$")]


@router.get("/voice-prefs", response_model=_VoicePrefs)
async def list_voice_prefs():
    try:
        return {"prefs": await asyncio.to_thread(voice_prefs.store().list)}
    except (OSError, ValueError):
        raise HTTPException(503, "Voice preferences unavailable") from None


@router.put("/voice-prefs/{contact_key}", response_model=_VoicePrefView, responses={
    422: {"description": "Invalid contact key or tone text"},
    503: {"description": "Voice preferences unavailable"},
})
async def set_voice_pref(contact_key: ContactKey, body: _VoicePrefUpdate):
    try:
        entry = await asyncio.to_thread(voice_prefs.store().set, contact_key, body.tone_text)
    except ValueError:
        raise HTTPException(422, "Invalid tone text") from None
    except OSError:
        raise HTTPException(503, "Voice preferences unavailable") from None
    return {"contact_key": contact_key, **(entry or {"tone_text": None, "updated_at": None})}


@router.get("/{mandate_id}", response_model=Snapshot, responses={404: {"description": "Mandate not found"}})
async def get_mandate(mandate_id: str, host: Annotated[_Host, Query()]):
    _owner(host.project_slug, host.session_id)
    return await _call(_service("Mandate not found").get(mandate_id, **host.model_dump()))


@router.post("/{mandate_id}/actions", response_model=Snapshot | _Trial, responses={
    400: {"description": "Invalid action (set_followup: remind_after in seconds, 60..2592000; null clears)"},
    404: {"description": "Mandate not found"},
    409: {"description": "Request, version, or draft conflict; owner_send/owner_interject refusals carry "
                         "{code: NOT_TAKEN_OVER | SEND_IN_PROGRESS | CHANNEL_NOT_READY, message}"},
    502: {"description": "Trial failed"},
})
async def mandate_action(mandate_id: str, body: MandateAction):
    _owner(body.project_slug, body.session_id)
    if body.action in ("start", "approve", "edit") and (body.expected_revision is None or not body.draft_id):
        raise HTTPException(400, "The current revision and draft_id are required")
    if body.action in ("owner_send", "owner_interject") and (not body.text or not body.text.strip()):
        raise HTTPException(400, "text is required")
    if body.action in ("owner_send", "owner_interject") and len(body.text) > MAX_OWNER_TEXT:
        raise HTTPException(400, f"text must not exceed {MAX_OWNER_TEXT} characters")
    if body.action == "owner_decide" and (bool(body.option_id) == bool(body.text) or body.decision_id is None):
        raise HTTPException(400, "owner_decide requires decision_id and either option_id or text")
    return await _call(_service("Mandate not found").action(mandate_id, **body.model_dump(mode="json")))


@router.post("/{mandate_id}/feedback", response_model=Snapshot, responses={
    400: {"description": "Invalid feedback action"}, 404: {"description": "Mandate not found"},
    409: {"description": "Feedback has changed"},
})
async def mandate_feedback(mandate_id: str, body: FeedbackAction):
    _owner(body.project_slug, body.session_id)
    return await _call(_service("Mandate not found").feedback_action(mandate_id,
        project_slug=body.project_slug, session_id=body.session_id, request_id=body.request_id, command=body.command))
