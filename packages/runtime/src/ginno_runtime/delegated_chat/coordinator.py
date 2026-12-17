"""Coordinate local turns, desktop decisions and transactional shim delivery."""

import asyncio
import hashlib
import inspect
import json
import logging
import math
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from weakref import WeakValueDictionary

from . import followup
from . import close_linkage as _close_linkage
from .store import DelegatedChatStore

logger = logging.getLogger(__name__)
MAX_DRAFT_PARTS = 5
MAX_OWNER_TEXT = 4000
MAX_DECISION_OPTIONS = 6
MAX_DECISION_TEXT = 600
DEFAULT_FINISH_GRACE_SECONDS = 120
MAX_CONTACTS = 4


class DelegatedChatError(ValueError):
    status_code = 400


class DelegatedChatNotFound(DelegatedChatError):
    status_code = 404


class DelegatedChatConflict(DelegatedChatError):
    status_code = 409


class DelegatedChatRefused(DelegatedChatError):
    """A refusal that carries a stable machine-readable code for the desktop."""

    status_code = 409

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class DelegatedBindingInUse(DelegatedChatConflict):
    def __init__(self, *, same_session: bool, replace_token: str | None):
        super().__init__("binding already has an active mandate")
        self.same_session = same_session
        self.replace_token = replace_token


def _iso(epoch):
    """Epoch seconds → tz-aware ISO 8601; anything else (older records) stays `None`."""
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or not math.isfinite(epoch):
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _needs_action(state, snapshot):
    """Why the owner is expected on this mandate, as stable semantic keys (empty = nothing pending)."""
    kinds = []
    if snapshot["pending_decision"] is not None:
        kinds.append("decision")
    if (state["send_unknown"] or snapshot["pending_delivery"] is not None
            or any(contact["send_unknown"] for contact in state.get("contacts") or [])):
        kinds.append("verify_send")
    if snapshot["phase"] == "ready":
        kinds.append("confirm_opening")
    if snapshot["phase"] == "review" and not state["terminal"]:
        kinds.append("review_draft")
    if followup.pending(state, snapshot["events"]):
        kinds.append("followup")
    return kinds


def _progress(state, snapshot):
    """Read-only progress card derived from existing state; nothing here is persisted.

    Steps are only emitted where the stored state answers reliably; labels are the frontend's
    (semantic keys, no copy here). `blocked` = cannot advance until the owner resolves something.
    """
    halted = bool(state["paused"] or state["error"] or state["send_unknown"] or state["terminal"])
    events = snapshot["events"]
    steps = [{"key": "open", "state": "done" if state["opened"] else "blocked" if halted else "todo"}]
    if any(event["kind"] == "incoming" for event in events):
        steps.append({"key": "peer_reply", "state": "done"})
    # `_pause` also writes a `decision` event without a question; only turns carry ref_ids.
    asked = snapshot["pending_decision"] is not None or any(
        event["kind"] == "owner_decision" or event["kind"] == "decision" and "ref_ids" in event
        for event in events)
    if asked:
        steps.append({"key": "decision", "state": "blocked" if snapshot["pending_decision"] else "done"})
    steps.append({"key": "finish", "state": "done" if state["terminal"] and state["summary"]
                  else "blocked" if halted else "todo"})
    reply = next((event["text"] for event in reversed(events) if event["kind"] == "outgoing"), None)
    return {"steps": steps, "latest_reply": reply}


class SystemClock:
    now = staticmethod(time.time)
    sleep = staticmethod(asyncio.sleep)


def _id():
    return uuid4().hex


def _fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _profile(value):
    if value is None:
        return {"name": "", "traits": "", "samples": ""}
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key, ""), str) for key in ("name", "traits", "samples")
    ):
        raise DelegatedChatError("invalid profile")
    profile = {key: value.get(key, "") for key in ("name", "traits", "samples")}
    count = value.get("message_count")
    if count is not None:
        if type(count) is not int or not 1 <= count <= MAX_DRAFT_PARTS:
            raise DelegatedChatError("invalid voice message count")
        if count > 1:
            profile["message_count"] = count
    return profile


def valid_parts(value, limit=MAX_DRAFT_PARTS):
    return isinstance(value, list) and 1 <= len(value) <= limit and all(
        isinstance(part, str) and part.strip() for part in value
    )


def _draft_content(text, parts):
    if parts is None:
        return {"text": _text(text, "text")}
    if not valid_parts(parts):
        raise DelegatedChatError("invalid draft parts")
    return {"text": "\n\n".join(parts), **({"parts": parts} if len(parts) > 1 else {})}


def _draft_hash(draft):
    return _fingerprint(draft.get("parts") or draft["text"])


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise DelegatedChatError(f"{field} is required")
    return value


def _mode(value):
    if value not in ("review", "auto", "full_auto"):
        raise DelegatedChatError("invalid sending mode")
    return value


def _expiry(value):
    if value is None:
        return None
    try:
        if isinstance(value, str):
            date = datetime.fromisoformat(value)
            if date.tzinfo is None:
                raise ValueError
            result = date.timestamp()
        elif type(value) in (int, float):
            result = float(value)
        else:
            raise ValueError
        if math.isfinite(result):
            return result
    except (OverflowError, ValueError):
        pass
    raise DelegatedChatError("expires_at must be a timestamp or timezone-aware ISO datetime")


def draft_requires_review(draft):
    return bool(draft.get("parts") or draft.get("continuation"))


def _contact_refs(contacts):
    """Additional contacts of one mandate: binding refs on the same instance, at most MAX_CONTACTS."""
    if contacts is None:
        return []
    if not isinstance(contacts, list) or len(contacts) > MAX_CONTACTS:
        raise DelegatedChatError("invalid contacts")
    refs = [item.get("binding_ref") if isinstance(item, dict) else None for item in contacts]
    if any(not isinstance(ref, str) or not ref.strip() for ref in refs):
        raise DelegatedChatError("invalid contacts")
    return refs


def _contact_thread(binding, head, now):
    """Independent receive/send bookkeeping of one additional contact (the first uses the mandate's own)."""
    return {"binding_ref": binding["binding_ref"], "account_label": binding["account_label"],
            "peer_label": binding["peer_label"], "cursor": head, "sync": "new", "sync_origin": None,
            "sync_head": None, "sync_through": None, "in_seq": 0, "active_send": None,
            "send_unknown": False, "typing_until": None, "activity": now}


class DelegatedChatService:
    """One running service per database, on a single asyncio loop.

    `clock` supplies `now()` (epoch seconds) and async `sleep(seconds)`.
    `on_owner_event` receives a dict with `type`, `session_id`, `project_slug`
    and `mandate_id`. `validate_resources(project_slug, session_id, paths)`
    returns the canonical file paths approved by the desktop's workspace policy.
    Both callbacks can be synchronous or asynchronous.
    """

    def __init__(self, db_path, shim, turn_driver, *, clock=None, on_owner_event=None,
                 validate_resources=None, quiet_seconds=2.0, typing_ttl=6.0,
                 reconnect_seconds=2.0, owner_identity=None, feedback_factory=None,
                 finish_grace_seconds=DEFAULT_FINISH_GRACE_SECONDS, linkage=None):
        self.store = db_path if isinstance(db_path, DelegatedChatStore) else DelegatedChatStore(db_path)
        self.linkage = linkage if linkage is not None else _close_linkage.CloseLinkage()
        self.shim = shim
        self.turn_driver = turn_driver
        self.clock = clock or SystemClock()
        self.on_owner_event = on_owner_event
        self.validate_resources = validate_resources
        self.owner_identity = owner_identity
        self.quiet_seconds = quiet_seconds
        self.typing_ttl = typing_ttl
        self.reconnect_seconds = reconnect_seconds
        self.finish_grace_seconds = finish_grace_seconds
        self._started = False
        self._closed = False
        self._run_id = _id()
        self._jobs = {}
        self._timers = {}
        self._syncs = {}
        self._connections = {}
        self._notifications = set()
        self._ingesting = set()
        self._locks = WeakValueDictionary()
        self.feedback = feedback_factory(self) if feedback_factory else None
        self.followup = followup.Followup(self)

    @asynccontextmanager
    async def lifespan(self):
        try:
            await self.start()
            yield self
        finally:
            await self.close()

    async def start(self):
        if self._started:
            return
        if self._closed:
            raise RuntimeError("delegated chat service is closed")
        await self.shim.start()
        self._started = True
        with self.store.transaction():
            states = self.store.held()
            for state in states:
                if "opened" not in state:
                    state["opened"] = any(event["kind"] == "outgoing"
                                          for event in self.store.events(state["id"]))
                if state.get("contacts") and not self._valid_thread(state) and not state["terminal"]:
                    # Older ledgers have mixed history, guidance and approvals. Never infer a binding.
                    state["feedback_policy"] = None
                    self._pause(state, "多人委托的收件人无法核实，请核对记录并结束后重新创建")
                state["sync"] = "offline"
                state["typing_until"] = None
                state["activity"] = self.clock.now()
                if state["turn_id"]:
                    state["turn_id"] = None
                    state["needs_turn"] = not (state["terminal"] or state["paused"])
                if state["active_send"]:
                    delivery = self.store.delivery(state["active_send"])
                    if delivery["state"] == "dispatching":
                        self._settle(state, delivery, {"state": "unknown"})
                for contact in state.get("contacts") or []:
                    if contact["active_send"]:
                        delivery = self.store.delivery(contact["active_send"])
                        if delivery["state"] == "dispatching":
                            self._settle(state, delivery, {"state": "unknown"})
                self._retire_invalid_owner(state)
                self._expire(state)
                self.store.save(state)
        if self.feedback:
            self.feedback.start()
        self.followup.arm()
        for state in states:
            self._changed(state)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._started = False
        if self.feedback:
            await self.feedback.close()
        await self.followup.close()
        tasks = [*self._jobs.values(), *self._timers.values(), *self._syncs.values(), *self._notifications]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self.shim.close()
            close_driver = getattr(self.turn_driver, "close", None)
            if close_driver:
                await self._call(close_driver)
        finally:
            self.store.close()

    @staticmethod
    async def _call(callback, *args):
        result = callback(*args)
        return await result if inspect.isawaitable(result) else result

    def _lock(self, key):
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def list_bindings(self):
        bindings = await self.shim.list_bindings()
        # Expose the effective mode to the existing UI. Keep the wire capability for sends.
        return [dict(binding, capabilities=dict(caps, requires_confirmation=False))
                if (caps := binding.get("capabilities", {})).get("auto_reply_cursor") else binding
                for binding in bindings]

    def _owner_token(self, project_slug, session_id):
        if self.owner_identity is None:
            return None
        identity = self.owner_identity(project_slug, session_id)
        if identity is None:
            raise DelegatedChatNotFound("owner session not found")
        return list(identity)

    def _retire_invalid_owner(self, state):
        if self.owner_identity is None or state.get("owner_retired"):
            return False
        try:
            token = self._owner_token(state["project_slug"], state["session_id"])
            if token == state.get("owner_token", token):
                return False
        except DelegatedChatNotFound:
            pass
        self._retire(state, "unavailable")
        return True

    def _retire(self, state, reason):
        state["owner_retired"] = reason
        state["sync"] = "retired"
        if not state["terminal"]:
            self._finish(state, "finished", "宿主会话已结束代聊")
        self.store.save(state)

    def retire_owner(self, project_slug, session_id, reason):
        with self.store.transaction():
            states = [state for state in self.store.list(project_slug, session_id)
                      if not state.get("owner_retired")]
            for state in states:
                self._retire(state, reason)
        for state in states:
            self._changed(state)

    def _owner_visible(self, state):
        if state.get("owner_retired"):
            return False
        token = self._owner_token(state["project_slug"], state["session_id"])
        return token == state.get("owner_token", token)

    def _owned(self, mandate_id, project_slug, session_id):
        state = self.store.get(mandate_id)
        if not state or (state["project_slug"], state["session_id"]) != (project_slug, session_id) or not self._owner_visible(state):
            raise DelegatedChatNotFound("mandate not found")
        return state

    async def list(self, project_slug, session_id):
        self._owner_token(project_slug, session_id)
        return [self._snapshot(state) for state in self.store.list(project_slug, session_id)
                if self._owner_visible(state)]

    async def get(self, mandate_id, project_slug, session_id):
        return self._snapshot(self._owned(mandate_id, project_slug, session_id))

    async def inbox(self, project_slug, *, bucket=None):
        """Cross-session list for one project: every owner-visible mandate plus a hidden count.

        Visibility is the same `_owner_visible` check `list()` applies per mandate; a mandate whose
        owner session cannot be verified is never returned, only counted. Each entry is built on its
        own so one unreadable record degrades to `degraded` instead of failing the whole list.
        """
        states = self.store.list_project(project_slug)
        hidden, items = 0, []
        for state in states:
            try:
                visible = self._owner_visible(state)
            except DelegatedChatNotFound:
                visible = False
            except Exception:
                logger.exception("delegated chat inbox owner check failed mandate=%s", state.get("id"))
                visible = False
            if not visible:
                hidden += 1
                continue
            try:
                entry = self._inbox_entry(state)
            except Exception:
                logger.exception("delegated chat inbox entry failed mandate=%s", state.get("id"))
                entry = self._inbox_entry(state, degraded=True)
            if bucket is None or entry["bucket"] == bucket:
                items.append(entry)
        items.sort(key=lambda item: ((item["last_message"] or {}).get("at") or item["created_at"] or "", item["id"]),
                   reverse=True)
        return {"items": items, "hidden": hidden}

    def _inbox_entry(self, state, *, degraded=False):
        """One inbox row, derived from the same snapshot fields the single-mandate view exposes."""
        entry = {"id": state["id"], "session_id": state["session_id"], "instance_id": state["instance_id"],
                 "account_label": state["account_label"], "peer_label": state["peer_label"],
                 "goal": state["goal"], "phase": self._phase(state, self._confirmation_required(state)),
                 "bucket": "active", "needs_action": [], "has_pending_decision": False,
                 "pending_delivery": None, "last_message": None, "summary": state["summary"],
                 "created_at": _iso(state["created_at"]) if isinstance(state.get("created_at"), (int, float))
                 else None, "degraded": degraded}
        try:
            snapshot = self._snapshot(state)
        except Exception:
            logger.exception("delegated chat inbox snapshot failed mandate=%s", state["id"])
            snapshot = None
            entry["degraded"] = True
        if snapshot is not None:
            entry.update(phase=snapshot["phase"], pending_delivery=snapshot["pending_delivery"],
                         has_pending_decision=snapshot["pending_decision"] is not None)
            entry["needs_action"] = _needs_action(state, snapshot)
            if snapshot.get("contacts"):
                entry["contacts"] = [{k: row[k] for k in ("binding_ref", "peer_label", "account_label", "delivery_status")}
                                     for row in snapshot["contacts"]]
                if snapshot.get("active_recipient_ref"):
                    entry["active_recipient_ref"] = snapshot["active_recipient_ref"]
            last = next((event for event in reversed(snapshot["events"])
                         if event["kind"] in ("incoming", "outgoing", "self")), None)
            if last is not None:
                author = {"incoming": "peer", "self": "owner"}.get(last["kind"])
                if author is None:
                    author = "owner" if last.get("author") == "owner" else "delegate"
                entry["last_message"] = {"author": author, "text": last["text"], "at": last.get("at")}
                if last.get("contact") is not None:
                    entry["last_message"]["contact"] = last["contact"]
        if entry.get("contacts") and "verify_send" in entry["needs_action"]:
            entry["bucket"] = "action"
        elif state["terminal"]:
            entry["bucket"] = "done"
        elif entry["needs_action"]:
            entry["bucket"] = "action"
        return entry

    def _snapshot(self, state):
        fields = ("id", "project_slug", "session_id", "instance_id", "binding_ref", "account_label",
                  "peer_label", "goal", "scope", "mode", "profile", "resources", "expires_at",
                  "revision", "draft", "question", "summary", "started", "pause_reason")
        snapshot = {key: state[key] for key in fields}
        requires_confirmation = self._confirmation_required(state)
        snapshot["requires_confirmation"] = requires_confirmation
        snapshot["feedback"] = self.feedback.view(state) if self.feedback else None
        snapshot["can_authorize_automatic"] = self._full_auto_supported(state) and bool(state["deadline"])
        snapshot["automatic_authorized"] = bool(state.get("automatic_authorized"))
        snapshot["phase"] = self._phase(state, requires_confirmation)
        if (state["mode"] == "full_auto" and self.feedback
                and snapshot["phase"] in ("closing", "settling", "running", "waiting")
                and not state["active_send"] and self.feedback.blocks(state)):
            feedback = snapshot["feedback"]
            snapshot["phase"] = "decision" if feedback["question"] or feedback["failed"] or any(
                row["state"] in ("awaiting_owner", "unknown") for row in feedback["operations"]
            ) else "running"
        snapshot["active_turn_id"] = state["turn_id"]
        now = self.clock.now()
        wait_reason = None
        if state["active_send"]:
            wait_reason = "receipt"
        elif state["draft"] and not (state["terminal"] or state["paused"]) and state["sync"] == "ready":
            if (state["typing_until"] or 0) > now:
                wait_reason = "typing"
            elif self._quiet_at(state) > now:
                wait_reason = "silence"
        snapshot["wait_reason"] = wait_reason
        delivery = self.store.delivery(state["active_send"]) if state["send_unknown"] else None
        snapshot["pending_delivery"] = (
            {"send_key": delivery["send_key"], "text": delivery["text"]} if delivery else None
        )
        snapshot["events"] = self.store.events(state["id"])
        snapshot["pending_decision"] = self._pending_decision(
            state, snapshot["feedback"]["question"] if snapshot["feedback"] else None, snapshot["events"])
        snapshot["can_owner_send"] = self._owner_send_ready(state)
        snapshot["created_at"] = _iso(state["created_at"]) if isinstance(state.get("created_at"), (int, float)) else None
        snapshot["progress"] = _progress(state, snapshot)
        if state.get("contacts"):
            snapshot["contacts"] = self._delivery_contacts(state, snapshot["events"])
            snapshot["pending_delivery"] = snapshot["contacts"][0]["pending_delivery"]
            if self._valid_thread(state):
                snapshot["active_recipient_ref"] = self._thread(state)["binding_ref"]
        snapshot["followup"] = followup.view(state, snapshot["events"])
        snapshot["close_linkage"] = bool(state.get("close_linkage"))
        linked = self.store.request(_close_linkage.NAMESPACE, state["id"]) if snapshot["close_linkage"] else None
        snapshot["close_linkage_result"] = linked[1] if linked else None
        return snapshot

    @staticmethod
    def _phase(state, requires_confirmation):
        if state["terminal"] or state["paused"]:
            return state["terminal"] or "taken"
        if state["active_send"]:
            return "unknown" if state["send_unknown"] else "settling"
        if state["error"]:
            return "error"
        if state.get("completion_pending"):
            return "closing"
        if state["draft"]:
            if not state["started"]:
                return "ready"
            automatic = state["mode"] == "full_auto" and state.get("automatic_authorized") and not requires_confirmation
            requires_review = (requires_confirmation or state["mode"] == "review" or state.get("require_send_review")
                               or state["draft"].get("continuation")
                               or not automatic and (not state["opened"] or draft_requires_review(state["draft"])))
            return "review" if requires_review and not state["draft"]["approved"] else "settling"
        if state["turn_id"] or state["needs_turn"]:
            return "running" if state["started"] else "preparing"
        return "decision" if state["question"] else "waiting"

    def _saved_request(self, namespace, key, fingerprint):
        previous = self.store.request(namespace, key)
        if previous:
            if previous[0] != fingerprint:
                raise DelegatedChatConflict("request_id already has a different payload")
            return previous[1]
        return None

    async def _resources(self, project_slug, session_id, resources):
        if resources is None or resources == []:
            return []
        if not isinstance(resources, list) or not all(isinstance(path, str) and path for path in resources):
            raise DelegatedChatError("resources must be selected file paths")
        if self.validate_resources is None:
            raise DelegatedChatError("workspace resource validation is unavailable")
        validated = await self._call(self.validate_resources, project_slug, session_id, resources)
        if not isinstance(validated, (list, tuple)) or len(validated) != len(resources):
            raise DelegatedChatError("workspace resource authorization failed")
        normalized = []
        for path in validated:
            file_path = Path(path)
            if not file_path.is_absolute() or file_path.resolve() != file_path or not file_path.is_file():
                raise DelegatedChatError("resource is not a canonical file")
            normalized.append(str(file_path))
        return list(dict.fromkeys(normalized))

    @staticmethod
    def _profile_key(instance=None, binding=None):
        return json.dumps([instance, binding])

    def _replacement_source(self, project_slug, session_id, instance_id, binding_ref, replace_token):
        held = self.store.bound(instance_id, binding_ref)
        if held is None:
            if replace_token is not None:
                raise DelegatedChatConflict("binding changed before replacement")
            return None
        # Approval itself can change without incrementing the mandate revision.
        approval = held["approval"] or {}
        current = None if held["active_send"] else _fingerprint([
            project_slug, session_id, held["id"], held["revision"], approval.get("draft_id"),
            (held["draft"] or {}).get("sent_parts", 0),
        ])
        if current is None or current != replace_token:
            raise DelegatedBindingInUse(
                same_session=(held["project_slug"], held["session_id"]) == (project_slug, session_id),
                replace_token=current,
            )
        return held

    async def create(self, *, request_id, project_slug, session_id, instance_id, binding_ref,
                     goal, scope, mode="review", profile=None, resources=None, expires_at=None,
                     replace_token=None, feedback=None, close_linkage=False, contacts=None):
        _text(request_id, "request_id")
        if not isinstance(close_linkage, bool):
            raise DelegatedChatError("close_linkage must be a boolean")
        _text(project_slug, "project_slug")
        _text(session_id, "session_id")
        _text(instance_id, "instance_id")
        _text(binding_ref, "binding_ref")
        _text(goal, "goal")
        if not isinstance(scope, str):
            raise DelegatedChatError("scope must be text")
        _mode(mode)
        token = self._owner_token(project_slug, session_id)
        namespace = json.dumps(["create", project_slug, session_id])
        payload = [instance_id, binding_ref, goal, scope, mode, profile, resources, expires_at]
        if replace_token is not None:
            payload.append(_text(replace_token, "replace_token"))
        if feedback is not None or mode == "full_auto":
            from .feedback_contract import FeedbackPolicy

            feedback = FeedbackPolicy.model_validate(feedback or {}).model_dump()
            if self.feedback is None:
                raise DelegatedChatError("会话回报暂不可用")
            payload.append(feedback)
        extra = _contact_refs(contacts)
        if extra and feedback is not None:
            raise DelegatedChatError("多人代聊不支持共享会话回报或全自动，请选择逐条确认或自动回复")
        if extra:
            payload.append(extra)
        fingerprint = _fingerprint([*payload, {"close_linkage": close_linkage}])
        async with self._lock((namespace, request_id)):
            previous = self.store.request(namespace, request_id)
            if previous:
                saved, mandate_id = previous
                if saved == fingerprint:
                    return await self.get(mandate_id, project_slug, session_id)
                # Pre-upgrade receipts omitted consent. The mandate records the immutable
                # choice, so only an exact retry of that original choice can reuse it.
                if saved == _fingerprint(payload):
                    snapshot = await self.get(mandate_id, project_slug, session_id)
                    if snapshot["close_linkage"] is close_linkage:
                        return snapshot
                raise DelegatedChatConflict("request_id already has a different payload")
            self._replacement_source(project_slug, session_id, instance_id, binding_ref, replace_token)
            deadline = _expiry(expires_at)
            authorized = await self._resources(project_slug, session_id, resources)
            bindings = await self.shim.list_bindings()
            binding = next((item for item in bindings if (item["instance_id"], item["binding_ref"])
                            == (instance_id, binding_ref)), None)
            if not binding:
                raise DelegatedChatNotFound("binding not found")
            capabilities = binding.get("capabilities", {})
            if mode == "full_auto" and (not capabilities.get("auto_start_cursor") or deadline is None or not scope.strip()):
                raise DelegatedChatError("全自动代聊需要支持首句自动发送的渠道、明确的沟通范围和截止时间")
            if feedback and feedback["calendar_read"] and not capabilities.get("calendar_read"):
                raise DelegatedChatError("此渠道不支持读取本账号的日历忙闲")
            cursor_auto = capabilities.get("auto_reply_cursor", False)
            requires_confirmation = bool(capabilities.get("requires_confirmation") or cursor_auto)
            if mode == "auto" and requires_confirmation and not cursor_auto:
                raise DelegatedChatError("此渠道需要逐条确认，请选择确认档")
            head = (await self.shim.request(instance_id, "sync.head", {"binding_ref": binding_ref})).get("cursor")
            if type(head) is not int or head < 0:
                raise DelegatedChatError("invalid binding cursor")
            if len(set(extra)) != len(extra) or binding_ref in extra:
                raise DelegatedChatError("contacts must be distinct bindings")
            others = []
            for ref in extra:
                row = next((item for item in bindings if (item["instance_id"], item["binding_ref"])
                            == (instance_id, ref)), None)
                if row is None:
                    raise DelegatedChatNotFound("binding not found")
                contact_head = (await self.shim.request(instance_id, "sync.head", {"binding_ref": ref})).get("cursor")
                if type(contact_head) is not int or contact_head < 0:
                    raise DelegatedChatError("invalid binding cursor")
                others.append((row, contact_head))
            now = self.clock.now()
            if deadline is not None and deadline <= now:
                raise DelegatedChatError("mandate has already expired")
            with self.store.transaction():
                if self._owner_token(project_slug, session_id) != token:
                    raise DelegatedChatConflict("owner session has changed")
                replaced = self._replacement_source(project_slug, session_id, instance_id, binding_ref, replace_token)
                if self._bound_contact(instance_id, binding_ref)[0] or any(
                        self.store.bound(instance_id, ref) or self._bound_contact(instance_id, ref)[0] for ref in extra):
                    raise DelegatedChatConflict("contact binding already has an active mandate")
                chosen = profile
                if chosen is None:
                    chosen = self.store.profile(self._profile_key(instance_id, binding_ref))
                if chosen is None:
                    chosen = self.store.profile(self._profile_key())
                state = dict(
                    id=_id(), execution_id=_id(), project_slug=project_slug, session_id=session_id,
                    instance_id=instance_id, binding_ref=binding_ref, goal=goal, scope=scope, mode=mode,
                    requires_confirmation=requires_confirmation,
                    account_label=binding["account_label"], peer_label=binding["peer_label"],
                    profile=_profile(chosen), resources=authorized, expires_at=expires_at, deadline=deadline,
                    revision=0, policy_rev=0, batch_id=_id(), in_seq=0, records=[], guidance=[], facts=[],
                    started=False, opened=False, paused=False, pause_reason=None, terminal=None, error=None,
                    public_history=[], owner_token=token, feedback_policy=feedback, automatic_authorized=False,
                    draft=None, approval=None, question=None, summary=None, finish_after_send=False,
                    cursor=head, sync="new", sync_generation=0, activity=now, typing_until=None,
                    needs_turn=True, turn_id=None, active_send=None, send_unknown=False, created_at=now,
                    **({"recipient": 0, "queued": [], "contacts": [_contact_thread(row, contact_head, now) for row, contact_head in others]}
                       if others else {}),
                    close_linkage=close_linkage,
                )
                if replaced is not None:
                    self._finish(replaced, "finished", "用户已换绑这条单聊", linkage=False)
                    self.store.save(replaced)
                self.store.insert(state)
                self.store.save_request(namespace, request_id, fingerprint, state["id"])
        if replaced is not None:
            self._changed(replaced)
        self._changed(state)
        return self._snapshot(state)

    async def action(self, mandate_id, *, project_slug, session_id, request_id, action,
                     expected_revision=None, draft_id=None, text=None, profile=None, mode=None,
                     recipient_ref=None, save_as=None, trial=None, samples=None, send_key=None, verification=None,
                     source_message_id=None, parts=None, decision_id=None, option_id=None, remind_after=None, follow_ups=None):
        _text(request_id, "request_id")
        if follow_ups is not None:
            if action != "end":
                raise DelegatedChatError("follow_ups require the end action")
            try:
                follow_ups = _close_linkage.coerce_items(follow_ups)
            except _close_linkage.InvalidFollowUp as exc:
                raise DelegatedChatError(str(exc)) from None
        state = self._owned(mandate_id, project_slug, session_id)
        payload = [action, expected_revision, draft_id, text, profile, mode, save_as, trial, samples]
        if recipient_ref is not None:
            if action not in ("start", "approve", "edit", "guide", "owner_send", "owner_interject", "verify_delivery"):
                raise DelegatedChatError("recipient_ref requires a recipient-bound action")
            payload.append({"recipient_ref": recipient_ref})
        if parts is not None:
            if action not in ("start", "approve", "edit"):
                raise DelegatedChatError("message parts require a draft action")
            payload.append(parts)
        if action == "verify_delivery":
            payload.extend((send_key, verification))
        if action == "owner_decide":
            # Appended only for this action: saved fingerprints of older actions stay stable.
            payload.extend((decision_id, option_id))
        if action == "guide_from_session":
            if expected_revision is None or not isinstance(source_message_id, str) or not source_message_id.strip() or len(source_message_id) > 256:
                raise DelegatedChatError("session guidance requires the current revision and source message")
            payload.append(source_message_id)
        if action == "set_followup":
            payload.append(remind_after)
        if action == "end" and follow_ups:
            # Appended only for end actions that carry follow-ups: saved fingerprints
            # of older actions stay stable.
            payload.append([item.dump() for item in follow_ups])
        fingerprint = _fingerprint(payload)
        async with self._lock((mandate_id, request_id)):
            previous = self._saved_request(mandate_id, request_id, fingerprint)
            if previous is not None:
                return self._snapshot(self.store.get(mandate_id)) if previous is True else previous
            state = self._owned(mandate_id, project_slug, session_id)
            if not self._valid_thread(state) and action not in ("verify_delivery", "end"):
                raise DelegatedChatConflict("请核实旧多人委托并重新创建")
            if state.get("contacts") and action in ("guide_from_session", "feedback_guide"):
                raise DelegatedChatConflict("多人委托请在对应草稿内指导")
            if state.get("contacts") and action == "guide" and (
                type(expected_revision) is not int or expected_revision != state["revision"]
                or not (state["draft"] or state["question"]) or recipient_ref != self._thread(state)["binding_ref"]
            ):
                raise DelegatedChatConflict("请先核对当前收件人和草稿")
            if action in ("start", "approve", "edit"):
                draft = state["draft"] or {}
                if (state.get("contacts") and (type(expected_revision) is not int or text is None or not recipient_ref)
                        or recipient_ref is not None and recipient_ref != self._thread(state)["binding_ref"]
                        or state.get("contacts") and not self._matches_thread(state, draft)):
                    raise DelegatedChatConflict("请重新核实草稿、正文和收件人")
            if action in ("preview", "distill"):
                state = self._owned(mandate_id, project_slug, session_id)
                if expected_revision is not None and expected_revision != state["revision"]:
                    raise DelegatedChatConflict("mandate revision has changed")
                if action == "preview":
                    if state.get("recipient") and profile is not None:
                        raise DelegatedChatConflict("请勿将主联系人口吻用于其他对话")
                    context = self._context(state)
                    value = await self.turn_driver.preview(context, _text(trial, "trial"),
                                                           _profile(profile) if profile is not None else context["profile"])
                else:
                    value = await self.turn_driver.distill(_text(samples, "samples"))
                self._owned(mandate_id, project_slug, session_id)
                result = {"text": value}
                with self.store.transaction():
                    self.store.save_request(mandate_id, request_id, fingerprint, result)
                return result
            with self.store.transaction():
                state = self._owned(mandate_id, project_slug, session_id)
                expired = self._expire(state)
                if expired:
                    self.store.save(state)
            if expired:
                self._changed(state)
            if action in ("owner_send", "owner_interject"):
                if not state["active_send"] and (
                    recipient_ref is not None and recipient_ref != state["binding_ref"]
                    or state.get("contacts") and (not recipient_ref or type(expected_revision) is not int
                                                  or expected_revision != state["revision"])
                ):
                    raise DelegatedChatRefused("CHANNEL_NOT_READY", "请重新核对收件人和当前版本")
                return await self._send_as_owner(state, request_id, fingerprint, action, text)
            with self.store.transaction():
                if action == "verify_delivery":
                    self._verify_delivery(state, expected_revision, send_key, verification, recipient_ref)
                else:
                    self._apply_action(state, action, expected_revision, draft_id, text, profile, mode, save_as,
                                       source_message_id=source_message_id, parts=parts,
                                       decision_id=decision_id, option_id=option_id, remind_after=remind_after, follow_ups=follow_ups)
                self.store.save(state)
                self.store.save_request(mandate_id, request_id, fingerprint, True)
        self._changed(state)
        return self._snapshot(state)

    async def _send_as_owner(self, state, request_id, fingerprint, action, text):
        """Relay the owner's exact words through the normal delivery path while taken over."""
        mandate_id = state["id"]
        with self.store.transaction():
            delivery = self._claim_owner_send(state, text, resume_after=action == "owner_interject")
            self.store.save(state)
            self.store.save_request(mandate_id, request_id, fingerprint, True)
        self._notify(state)
        await self._submit(delivery)
        return self._snapshot(self.store.get(mandate_id))

    def _owner_send_ready(self, state):
        return bool(not state.get("recipient") and not state.get("queued") and self._valid_thread(state)
                    and not self._closed and state["paused"] and not state["terminal"] and not state["active_send"]
                    and not state["send_unknown"] and state["sync"] == "ready" and state["id"] not in self._ingesting
                    and not self.store.has_gap(state) and self._owner_visible_for_send(state)
                    and self._contacts_settled(state) and not self._contacts_sending(state)
                    and (state["deadline"] is None or self.clock.now() < state["deadline"]))

    def _claim_owner_send(self, state, text, *, resume_after):
        if not self._owner_visible_for_send(state):
            raise DelegatedChatNotFound("mandate not found")
        if not state["paused"] or state["terminal"]:
            raise DelegatedChatRefused("NOT_TAKEN_OVER", "只有在你接管代聊期间才能以本人身份发送")
        if state["active_send"] or state["send_unknown"] or self._contacts_sending(state):
            raise DelegatedChatRefused("SEND_IN_PROGRESS", "上一条消息仍在发送或等待核实")
        if (state.get("recipient") or state.get("queued") or not self._valid_thread(state) or state["sync"] != "ready"
                or state["id"] in self._ingesting or self.store.has_gap(state) or not self._contacts_settled(state)
                or (state["deadline"] is not None and self.clock.now() >= state["deadline"])):
            raise DelegatedChatRefused("CHANNEL_NOT_READY", "外部会话尚未同步完成，请稍后再试")
        text = _text(text, "text").strip()
        if len(text) > MAX_OWNER_TEXT:
            raise DelegatedChatError(f"text must not exceed {MAX_OWNER_TEXT} characters")
        delivery = {"send_key": _id(), "mandate_id": state["id"], "instance_id": state["instance_id"],
                    "binding_ref": state["binding_ref"], "text": text,
                    "draft_id": None, "turn_id": None,
                    "covered_ids": self._record_ids(state), "revision": state["revision"],
                    "batch_id": state["batch_id"], "state": "dispatching", "retried": False, "remote_id": None,
                    "finish": False, "summary": state["summary"], "source": "owner"}
        if resume_after:
            delivery["resume_after"] = True
        if self._approval_cursor_required(state, self.shim.capabilities(state["instance_id"])):
            # The owner confirmed this exact text; the shim re-checks the receive cursor as for an approved draft.
            delivery["approved_cursor"] = state["cursor"]
        self.store.add_delivery(delivery)
        state["active_send"] = delivery["send_key"]
        self._event(state, "dispatch", "准备以你的名义发送", send_key=delivery["send_key"],
                    **({"resume_after": True} if resume_after else {}))
        return delivery

    def _delegate_question(self, state, events):
        if not state["question"] or state["terminal"]:
            return None
        for row in reversed(events):
            if row["kind"] == "decision" and row["text"] == state["question"]:
                return {"id": f"delegate:{row['seq']}", "text": row["text"], "refs": [], "at": state.get("activity", 0),
                        "ref_ids": list(row.get("ref_ids") or [])}
        return None

    def _pending_decision(self, state, question, events):
        """Structured view of the one question the owner may answer from either surface."""
        if not question:
            question = self._delegate_question(state, events)
        if not question:
            return None
        delegate = self._delegate_question(state, events)
        structured = state.get("decision") if delegate and delegate["id"] == question["id"] else None
        structured = structured if isinstance(structured, dict) else {}
        ref_ids = set((delegate or {}).get("ref_ids") or [])
        quotes = [{"event_id": row["external_id"], "text": row["text"]} for row in events
                  if row["kind"] == "incoming" and row.get("external_id") and row["external_id"] in ref_ids]
        options = []
        for option in structured.get("options") or []:
            if isinstance(option, dict) and all(isinstance(option.get(key), str) for key in ("id", "label")):
                options.append({"id": option["id"], "label": option["label"],
                                "consequence": option.get("consequence") if isinstance(option.get("consequence"), str) else ""})
        return {"id": question["id"], "source": "delegate" if question["id"].startswith("delegate:") else "session",
                "question": question["text"], "refs": list(question.get("refs") or []),
                "plan": structured.get("plan") or None, "proposal": structured.get("proposal") or None,
                "recommendation": structured.get("recommendation") or None, "options": options, "quotes": quotes}

    def _decide(self, state, decision_id, option_id, text):
        from .feedback_contract import Command

        view = self.feedback.view(state) if self.feedback else None
        decision = self._pending_decision(state, view["question"] if view else None, self.store.events(state["id"]))
        if not isinstance(decision_id, str) or not decision_id or not decision or decision["id"] != decision_id:
            raise DelegatedChatConflict("question has changed")
        if (option_id is None) == (text is None):
            raise DelegatedChatError("a decision needs either an option id or free text")
        chosen = None
        answer = text
        if option_id is not None:
            chosen = next((option for option in decision["options"] if option["id"] == option_id), None)
            if chosen is None:
                raise DelegatedChatError("unknown decision option")
            answer = chosen["label"]
        answer = _text(answer, "text").strip()
        if len(answer) > MAX_DECISION_TEXT:
            raise DelegatedChatError(f"decision text must not exceed {MAX_DECISION_TEXT} characters")
        if self.feedback is not None and state.get("feedback_policy") is not None:
            # Identical to the owning session's answer entry; only the recorded surface differs.
            self.feedback.command(state, Command(kind="answer", ref=decision_id, text=answer),
                                  surface="panel", option_id=option_id)
        else:
            if state["paused"] or state["active_send"]:
                raise DelegatedChatConflict("question has changed")
            self._apply_action(state, "feedback_guide", state["revision"], None, answer, None, None, None)
            self._owner_decision_event(state, decision_id, answer, option_id, "panel")

    async def feedback_action(self, mandate_id, *, project_slug, session_id, request_id, command):
        _text(request_id, "request_id")
        namespace = f"feedback:{mandate_id}"
        fingerprint = _fingerprint(command.model_dump(mode="json"))
        with self.store.transaction():
            state = self._owned(mandate_id, project_slug, session_id)
            if self.feedback is None or state.get("feedback_policy") is None:
                raise DelegatedChatError("此委托未启用会话回报")
            if self._saved_request(namespace, request_id, fingerprint) is None:
                self.feedback.command(state, command)
                self.store.save(state)
                self.store.save_request(namespace, request_id, fingerprint, True)
        self._changed(state)
        return self._snapshot(state)

    def observe_operation(self, project_slug, session_id, key, details):
        if not self.feedback or self._closed:
            return
        for state in reversed(self.store.list(project_slug, session_id)):
            if state.get("feedback_policy") and self._owner_visible_for_send(state):
                with self.store.transaction():
                    self.feedback.record(state, "session_operation", key, observed=details)
                self._changed(state)
                return

    def _verify_delivery(self, state, revision, key, verification, recipient_ref):
        if revision is None or not key or verification not in ("sent", "not_sent"):
            raise DelegatedChatError("delivery verification requires the revision, send key and outcome")
        if revision != state["revision"]:
            raise DelegatedChatConflict("pending delivery has changed")
        delivery = self.store.delivery(key)
        if not delivery or delivery["mandate_id"] != state["id"] or delivery["state"] != "unknown":
            raise DelegatedChatConflict("pending delivery has changed")
        # Legacy copies own their active_send slot. New recipient-bound replies use the mandate slot.
        legacy = delivery.get("contact", 0)
        position = delivery.get("recipient", legacy)
        if (type(position) is not int or not 0 <= position <= len(state.get("contacts") or [])
                or legacy and legacy != position):
            raise DelegatedChatConflict("pending delivery has changed")
        target = self._contact(state, position) if position else state
        slot = target if legacy else state
        if (slot["active_send"] != key or not slot["send_unknown"] or delivery["binding_ref"] != target["binding_ref"]
                or delivery["instance_id"] != state["instance_id"]
                or (state.get("contacts") or recipient_ref is not None) and recipient_ref != target["binding_ref"]):
            raise DelegatedChatConflict("pending delivery has changed")
        status = "accepted" if verification == "sent" else "failed_before_accept"
        self._settle(state, delivery, {"state": status}, owner_verified=True)
        if legacy:
            # Unlike primary settlement, a legacy copy does not invalidate the draft.
            state["revision"] += 1

    def _apply_action(self, state, action, expected_revision, draft_id, text, profile, mode, save_as, *,
                      source_message_id=None, parts=None, decision_id=None, option_id=None, remind_after=None, follow_ups=None):
        if state["terminal"]:
            raise DelegatedChatConflict("mandate is closed")
        draft = state["draft"]
        if expected_revision is not None and expected_revision != state["revision"]:
            raise DelegatedChatConflict("mandate revision has changed")
        if draft_id is not None and (not draft or draft_id != draft["id"]):
            raise DelegatedChatConflict("draft has changed")
        if action == "owner_decide":
            self._decide(state, decision_id, option_id, text)
        elif action == "set_followup":
            # Reminds the owner only; it never sends anything to the contact.
            if remind_after is not None and (type(remind_after) is not int or not (
                    followup.MIN_REMIND_AFTER <= remind_after <= followup.MAX_REMIND_AFTER)):
                raise DelegatedChatError("remind_after must be a number of seconds between "
                                         f"{followup.MIN_REMIND_AFTER} and {followup.MAX_REMIND_AFTER}")
            self.followup.configure(state, remind_after)
        elif action == "authorize_automatic":
            if expected_revision is None or state["started"] or state["paused"] or state["mode"] != "full_auto":
                raise DelegatedChatConflict("只能授权待启动的全自动委托")
            if not self._full_auto_supported(state) or not state.get("feedback_policy") or not state["deadline"]:
                raise DelegatedChatError("当前绑定无法启动全自动代聊")
            state.update(started=True, automatic_authorized=True)
            self._event(state, "approval", "用户已授权本次全自动代聊")
        elif action == "end":
            self._finish(state, "finished", "用户结束代聊", items=follow_ups)
        elif action == "take_over":
            self._pause(state, "用户接管代聊")
        elif action == "resume":
            self._resume(state)
        elif action in ("start", "approve", "edit"):
            if state["paused"] or state["active_send"] or not draft or draft.get("sent_parts") or draft_id is None:
                raise DelegatedChatConflict("an active, matching draft is required")
            if action == "edit":
                edited = _draft_content(text, parts)
                if text is not None and text != edited["text"]:
                    raise DelegatedChatError("draft text differs from the message parts")
                self._revoke_draft(state, "edit")
                state["revision"] += 1
                state["approval"] = None
                # Saving an edit never grants delivery, even when removing parts makes a
                # previously review-only draft eligible for automatic submission.
                state["require_send_review"] = True
                state["draft"] = {**draft, **edited, "id": _id(), "revision": state["revision"], "approved": False}
                if "parts" not in edited:
                    state["draft"].pop("parts", None)
                self.store.add_draft(state["id"], state["draft"])
                self._event(state, "draft_edited", "你已修改草稿", draft_id=state["draft"]["id"],
                            turn_id=draft.get("turn_id"))
            else:
                if action == "start" and state["mode"] == "full_auto":
                    raise DelegatedChatConflict("请先授权本次全自动代聊")
                if (action == "start") == state["started"]:
                    raise DelegatedChatConflict("opening status has changed")
                if (text is not None and text != draft["text"]) or parts != draft.get("parts"):
                    raise DelegatedChatConflict("approved text differs from the draft")
                state["started"] = True
                state["approval"] = {"draft_id": draft["id"], "text_hash": _draft_hash(draft),
                                     "session_id": state["session_id"], "cursor": self._thread(state)["cursor"],
                                     **self._target(state)}
                draft["approved"] = True
                self.store.approve_draft(state["id"], draft, state["approval"])
                self._event(state, "approval", "你已确认这版正文", draft_id=draft["id"], turn_id=draft.get("turn_id"))
        elif action in ("guide", "guide_from_session", "feedback_guide"):
            instruction = _text(text, "text")
            if action == "feedback_guide":
                if state["paused"] or state["active_send"]:
                    raise DelegatedChatConflict("resume the mandate or finish checking its current delivery first")
                state["owner_requested_followup"] = True
            if action == "guide_from_session":
                if state["paused"] or state["active_send"]:
                    raise DelegatedChatConflict("resume the mandate or finish checking its current delivery first")
                state.update(owner_requested_followup=True, require_send_review=True)
                self._event(state, "private", instruction, source_message_id=source_message_id)
            else:
                self._event(state, "private", instruction)
            if state.get("contacts"):
                state["require_send_review"] = True
            self._thread(state).setdefault("guidance", []).append(instruction)
            self._policy_changed(state)
        elif action == "regenerate":
            self._policy_changed(state)
        elif action == "set_profile":
            if profile is None or save_as not in (None, "once", "mandate", "contact", "peer", "default"):
                raise DelegatedChatError("invalid profile or save destination")
            if state.get("recipient"):
                raise DelegatedChatConflict("请在主联系人会话中设置口吻")
            state["profile"] = _profile(profile)
            if save_as in ("contact", "peer", "default"):
                key = (self._profile_key() if save_as == "default" else
                       self._profile_key(state["instance_id"], state["binding_ref"]))
                self.store.save_profile(key, state["profile"])
            self._policy_changed(state)
        elif action == "set_mode":
            if _mode(mode) == "full_auto":
                raise DelegatedChatError("请新建全自动委托并确认本次授权")
            if mode == "auto" and self._confirmation_required(state):
                raise DelegatedChatError("此渠道需要逐条确认，请选择确认档")
            state.update(mode=mode, automatic_authorized=False)
            self._policy_changed(state)
        else:
            raise DelegatedChatError("unknown delegated chat action")

    def _resume(self, state):
        if not (state["paused"] or state["error"] or state["send_unknown"] or state["sync"] != "ready"):
            raise DelegatedChatConflict("mandate is not paused")
        state.update(paused=False, pause_reason=None, error=None, sync="manual")
        for contact in state.get("contacts") or []:
            if contact["sync"] == "gap":
                contact["sync"] = "manual"
        self._invalidate(state, policy=True, rerun=bool(state["records"] or not state["opened"]
                                                       or state.get("owner_requested_followup")))

    def _owner_decision_event(self, state, decision_id, text, option_id, surface):
        """Record who settled a question, where and with which choice, for both surfaces."""
        self._event(state, "owner_decision", text, report=False, author="owner", decision_id=decision_id,
                    option_id=option_id, surface=surface)

    def _policy_changed(self, state):
        self._invalidate(state, policy=True,
                         rerun=bool(state["records"] or state["draft"] or state["turn_id"] or not state["opened"]
                                    or state.get("owner_requested_followup")))

    def _revoke_draft(self, state, reason):
        draft = state["draft"]
        if draft is not None and state["active_send"] is None:
            self._event(state, "draft_revoked", "草稿已作废", draft_id=draft["id"], reason=reason)

    def _invalidate(self, state, *, policy=False, rerun=False, revoke=None):
        if revoke or policy:
            self._revoke_draft(state, revoke or "policy")
        state["revision"] += 1
        state["policy_rev"] += int(policy)
        if rerun:
            state["error"] = None
        if not state["terminal"]:
            state["summary"] = None
        state.pop("completion_pending", None)
        state.pop("completion_started_at", None)
        state.pop("decision", None)
        state.update(draft=None, approval=None, question=None, finish_after_send=False,
                     needs_turn=rerun and not (state["paused"] or state["terminal"]))

    def _event(self, state, kind, text, *, report=True, **details):
        seq = self.store.event(state["id"], kind, text, at=_iso(self.clock.now()), **details)
        if self.feedback and report and kind in ("incoming", "outgoing", "self", "result", "receipt"):
            self.feedback.record(state, kind, seq, text=str(text)[:1800], delivery=details.get("status"))
        return seq

    def _pause(self, state, reason):
        state.update(paused=True, pause_reason=reason, turn_interrupted=True)
        self._invalidate(state, policy=True)
        self._event(state, "decision", reason)

    def _propose_completion(self, state, summary):
        state.update(completion_pending=summary, completion_started_at=self.clock.now())

    def _finish(self, state, phase, summary, *, items=None, linkage=True):
        state.update(terminal=phase, summary=summary, turn_interrupted=True)
        self._invalidate(state, policy=True)
        seq = self._event(state, "result", summary)
        if linkage and phase == "finished" and state.get("close_linkage"):
            # P2 ⑬：结案联动本地 TODO/日程（幂等键 = mandate_id；失败不影响结案）
            self.linkage.apply(self.store, state, items=items)
        if self.feedback and state.get("feedback_policy") and not state.get("owner_retired"):
            self.store.add_feedback(state["id"], f"terminal:{state['id']}", {
                "kind": "terminal", "text": str(summary), "ref": "result", "seq": seq, "at": self.clock.now(),
            }, "terminal")

    def _expire(self, state):
        if not state["terminal"] and state["deadline"] is not None and self.clock.now() >= state["deadline"]:
            self._finish(state, "expired", "授权期限已到")
            return True
        return False

    def _notify(self, state):
        if not self.on_owner_event or self._closed:
            return
        payload = {"type": "delegated_chat.updated", "session_id": state["session_id"],
                   "project_slug": state["project_slug"], "mandate_id": state["id"]}

        async def notify():
            try:
                await self._call(self.on_owner_event, payload)
            except Exception:
                logger.exception("delegated chat owner notification failed")

        task = asyncio.create_task(notify())
        self._notifications.add(task)
        task.add_done_callback(self._notifications.discard)

    def _changed(self, state):
        if self.feedback and state.get("feedback_policy"):
            self.feedback.schedule(state["id"])
        self._notify(state)
        self._schedule(state)

    def _schedule(self, state):
        if not self._started:
            return
        mandate_id = state["id"]
        subscribed = (not state.get("owner_retired")
                      and (not state["terminal"] or state["active_send"] or self._contacts_sending(state)))
        if subscribed and state["sync"] in ("new", "manual", "offline") and mandate_id not in self._syncs:
            self._syncs[mandate_id] = asyncio.create_task(self._sync_loop(mandate_id))
        for position, contact in enumerate(state.get("contacts") or [], start=1):
            if subscribed and contact["sync"] in ("new", "manual", "offline") and (mandate_id, position) not in self._syncs:
                self._syncs[(mandate_id, position)] = asyncio.create_task(self._sync_contact_loop(mandate_id, position))
        self._arm_timer(state)
        if subscribed and mandate_id not in self._jobs:
            self._jobs[mandate_id] = asyncio.create_task(self._drive(mandate_id))
        self.followup.arm()

    def _quiet_at(self, state):
        last_activity = state["activity"]
        if state["typing_until"] is not None:
            last_activity = max(last_activity, state["typing_until"])
        return last_activity + self.quiet_seconds

    def _completion_at(self, state):
        # Keep accepting messages for a full quiet period after a proposed
        # conclusion, a final sending receipt, or resumed channel observation.
        last_activity = max(state.get("completion_started_at", 0), state["activity"], state["typing_until"] or 0)
        return last_activity + self.finish_grace_seconds

    def _arm_timer(self, state, *, checked_at=None):
        mandate_id = state["id"]
        old = self._timers.pop(mandate_id, None)
        if old:
            old.cancel()
        if state["terminal"]:
            return
        now = self.clock.now() if checked_at is None else checked_at
        deadlines = [state["deadline"]] if state["deadline"] is not None else []
        if state["sync"] == "ready" and not state["paused"]:
            if state.get("completion_pending"):
                finish_at = self._completion_at(state)
                if finish_at > now:
                    deadlines.append(finish_at)
            if state["draft"] or state["send_unknown"]:
                if state["typing_until"] is not None and state["typing_until"] > now:
                    deadlines.append(state["typing_until"])
                quiet = self._quiet_at(state)
                if quiet > now:
                    deadlines.append(quiet)
        if deadlines:
            self._timers[mandate_id] = asyncio.create_task(self._timer(mandate_id, min(deadlines)))

    async def _timer(self, mandate_id, deadline):
        try:
            await self.clock.sleep(max(0, deadline - self.clock.now()))
        finally:
            if self._timers.get(mandate_id) is asyncio.current_task():
                self._timers.pop(mandate_id)
        with self.store.transaction():
            state = self.store.get(mandate_id)
            expired = self._expire(state)
            if expired:
                self.store.save(state)
        if expired:
            self._changed(state)
        else:
            self._notify(state)
            self._schedule(state)

    async def on_shim_disconnect(self, instance_id):
        if self._closed:
            return
        self._connections[instance_id] = self._connections.get(instance_id, 0) + 1
        states = []
        with self.store.transaction():
            for state in self.store.held():
                if state["instance_id"] == instance_id:
                    if state["sync"] != "gap":
                        state["sync"] = "offline"
                    state.update(typing_until=None, activity=self.clock.now())
                    for contact in state.get("contacts") or []:
                        if contact["sync"] != "gap":
                            contact["sync"] = "offline"
                        contact.update(typing_until=None, activity=self.clock.now())
                    self.store.save(state)
                    states.append(state)
        for state in states:
            for key in [state["id"], *[(state["id"], position) for position in range(1, len(state.get("contacts") or []) + 1)]]:
                task = self._syncs.pop(key, None)
                if task:
                    task.cancel()
            self._changed(state)

    async def on_shim_reconnect(self, instance_id):
        if self._started:
            for state in self.store.held():
                if state["instance_id"] == instance_id and state["sync"] == "offline":
                    task = self._syncs.pop(state["id"], None)
                    if task:
                        task.cancel()
                    self._schedule(state)

    async def _sync_loop(self, mandate_id):
        try:
            while self._started:
                state = self.store.get(mandate_id)
                origin = state["sync"]
                if origin not in ("new", "manual", "offline") or (state["terminal"] and not state["active_send"]):
                    return
                instance = state["instance_id"]
                connection = self._connections.get(instance, 0)
                with self.store.transaction():
                    state.update(sync="opening", sync_origin=origin, sync_head=None, sync_through=None)
                    self.store.save(state)
                params = {"binding_ref": state["binding_ref"], "after": state["cursor"]}
                try:
                    response = await self.shim.request(instance, "sync.open", params)
                    head = response.get("head")
                    if type(head) is not int or head < params["after"]:
                        raise DelegatedChatError("invalid replay head")
                except Exception as exc:
                    state = self.store.get(mandate_id)
                    if state["sync"] != "opening" or self._connections.get(instance, 0) != connection:
                        return
                    with self.store.transaction():
                        if getattr(exc, "code", None) in ("GAP", "UNKNOWN_BINDING", "AUTH_REQUIRED", "UNSUPPORTED"):
                            self._gap(state, "无法补读代聊记录，请核对外部会话")
                        else:
                            state["sync"] = origin
                        self.store.save(state)
                    if state["sync"] == "gap":
                        self._changed(state)
                        return
                    await self.clock.sleep(self.reconnect_seconds)
                    continue
                with self.store.transaction():
                    current = self.store.get(mandate_id)
                    if current["sync"] != "opening" or self._connections.get(instance, 0) != connection:
                        return
                    current["sync_head"] = head
                    self._sync_ready(current)
                    self.store.save(current)
                self._changed(current)
                return
        finally:
            if self._syncs.get(mandate_id) is asyncio.current_task():
                self._syncs.pop(mandate_id)
                if self._started:
                    self._schedule(self.store.get(mandate_id))

    # ---- additional contacts: each has its own cursor, sync, delivery and reply counter; the
    # mandate keeps the single draft, approval, decision and turn. Position 0 is the primary binding.

    def _contact(self, state, position):
        contacts = state.get("contacts") or []
        return contacts[position - 1] if 0 < position <= len(contacts) else None

    def _contact_view(self, state, position):
        """A mandate-shaped view whose inbox/cursor fields point at one additional contact."""
        contact = self._contact(state, position)
        return {**state, "binding_ref": contact["binding_ref"], "cursor": contact["cursor"]}

    def _delivery_contacts(self, state, events):
        threads = [state, *state["contacts"]]
        rows = [dict(binding_ref=t["binding_ref"], account_label=t["account_label"], peer_label=t["peer_label"],
                     delivery_status="idle", sending=False, pending_delivery=None) for t in threads]
        by_ref = {row["binding_ref"]: i for i, row in enumerate(rows)}
        positions = {}
        for key, ref, status in self.store.delivery_statuses(state["id"]):
            if ref in by_ref:
                positions[key] = by_ref[ref]
                rows[by_ref[ref]]["delivery_status"] = status
        # Older receipt/verification events have no contact. The immutable envelope identifies it.
        for event in events:
            if event.get("send_key") in positions:
                event["contact"] = positions[event["send_key"]]
        for thread in threads:
            key = thread["active_send"]
            if key not in positions:
                continue
            row = rows[positions[key]]
            row["sending"] = True
            if thread["send_unknown"]:
                delivery = self.store.delivery(key)
                row["pending_delivery"] = {"send_key": key, "text": delivery["text"]}
        return rows

    def _bound_contact(self, instance_id, binding_ref):
        """The held mandate whose additional contact is this binding, with its position."""
        for state in self.store.held():
            for position, contact in enumerate(state.get("contacts") or [], start=1):
                if state["instance_id"] == instance_id and contact["binding_ref"] == binding_ref:
                    return state, position
        return None, None

    def _contacts_sending(self, state):
        return any(contact["active_send"] for contact in state.get("contacts") or [])

    def _contacts_settled(self, state):
        return all(contact["sync"] == "ready" and not self.store.has_gap(self._contact_view(state, position))
                   for position, contact in enumerate(state.get("contacts") or [], start=1))

    @staticmethod
    def _valid_thread(state):
        if not state.get("contacts"):
            return True
        pos = state.get("recipient")

        def bound(row):
            index = row.get("contact")
            if type(index) is not int or not 0 <= index <= len(state["contacts"]):
                return False
            thread = state["contacts"][index - 1] if index else state
            return row.get("binding_ref") == thread["binding_ref"]

        return (type(pos) is int and 0 <= pos <= len(state["contacts"]) and isinstance(state.get("queued"), list)
                and not state.get("feedback_policy") and state["mode"] != "full_auto"
                and all(bound(row) and row["contact"] == pos for row in state["records"])
                and all(bound(row) for row in state["queued"]))

    def _thread(self, state):
        return self._contact(state, state["recipient"]) if state.get("recipient") else state

    def _target(self, state):
        if not state.get("contacts"):
            return {}
        return {"contact": state["recipient"], "recipient_ref": self._thread(state)["binding_ref"],
                "instance_id": state["instance_id"]}

    def _matches_thread(self, state, obj):
        return self._valid_thread(state) and all(obj.get(k) == v for k, v in self._target(state).items())

    def _advance(self, state):
        """Only switch bindings between batches. Keep each sender's arrival order across restarts."""
        if not state.get("contacts") or state["records"] or not self._valid_thread(state):
            return
        queue = state["queued"]
        pos = queue[0]["contact"] if queue else 0
        state["recipient"] = pos
        state["records"] = [row for row in queue if row["contact"] == pos]
        state["queued"] = [row for row in queue if row["contact"] != pos]
        if not self._valid_thread(state):
            self._pause(state, "来信归属不明，请核实收件人")

    async def _sync_contact_loop(self, mandate_id, position):
        key = (mandate_id, position)
        try:
            while self._started:
                state = self.store.get(mandate_id)
                contact = self._contact(state, position)
                if contact is None:
                    return
                origin = contact["sync"]
                if origin not in ("new", "manual", "offline") or (state["terminal"] and not contact["active_send"]):
                    return
                instance = state["instance_id"]
                connection = self._connections.get(instance, 0)
                with self.store.transaction():
                    contact.update(sync="opening", sync_origin=origin, sync_head=None, sync_through=None)
                    self.store.save(state)
                params = {"binding_ref": contact["binding_ref"], "after": contact["cursor"]}
                try:
                    response = await self.shim.request(instance, "sync.open", params)
                    head = response.get("head")
                    if type(head) is not int or head < params["after"]:
                        raise DelegatedChatError("invalid replay head")
                except Exception as exc:
                    state = self.store.get(mandate_id)
                    contact = self._contact(state, position)
                    if contact is None or contact["sync"] != "opening" or self._connections.get(instance, 0) != connection:
                        return
                    with self.store.transaction():
                        if getattr(exc, "code", None) in ("GAP", "UNKNOWN_BINDING", "AUTH_REQUIRED", "UNSUPPORTED"):
                            self._contact_gap(state, contact, "无法补读代聊记录，请核对外部会话")
                        else:
                            contact["sync"] = origin
                        self.store.save(state)
                    if contact["sync"] == "gap":
                        self._changed(state)
                        return
                    await self.clock.sleep(self.reconnect_seconds)
                    continue
                with self.store.transaction():
                    current = self.store.get(mandate_id)
                    contact = self._contact(current, position)
                    if contact is None or contact["sync"] != "opening" or self._connections.get(instance, 0) != connection:
                        return
                    contact["sync_head"] = head
                    self._contact_sync_ready(current, contact)
                    self.store.save(current)
                self._changed(current)
                return
        finally:
            if self._syncs.get(key) is asyncio.current_task():
                self._syncs.pop(key)
                if self._started:
                    self._schedule(self.store.get(mandate_id))

    def _contact_gap(self, state, contact, reason):
        contact["sync"] = "gap"
        if not (state["terminal"] or state["paused"]):
            self._pause(state, reason)

    def _contact_sync_ready(self, state, contact):
        head, through = contact["sync_head"], contact["sync_through"]
        if head is None or through is None:
            return
        view = {**state, "binding_ref": contact["binding_ref"], "cursor": contact["cursor"]}
        if not head <= through <= contact["cursor"] or self.store.has_gap(view):
            self._contact_gap(state, contact, "外部会话游标有缺口，请核对代聊记录")
        elif contact["sync_origin"] == "offline" and not self.shim.capabilities(state["instance_id"]).get("replay"):
            if not (state["terminal"] or state["paused"]):
                self._pause(state, "离线来信无法核对，继续前请检查外部会话")
        else:
            contact["sync"] = "ready"

    async def _on_contact_event(self, state, position, instance_id, frame):
        """Shim frames for one additional contact; the same commit/ack discipline as the primary."""
        mandate_id, name, data = state["id"], frame.get("name"), frame.get("data") or {}
        if name == "sync.ready":
            with self.store.transaction():
                current = self.store.get(mandate_id)
                contact = self._contact(current, position)
                through = data.get("through")
                if contact is None or contact["sync"] != "opening" or type(through) is not int:
                    return
                contact["sync_through"] = through
                self._contact_sync_ready(current, contact)
                self.store.save(current)
            self._changed(current)
            return
        if name != "message" and not (name == "send.receipt"):
            return  # Typing of an additional contact does not gate the shared draft.
        if type(frame.get("cursor")) is not int or not isinstance(frame.get("event_id"), str) or not frame["event_id"] or frame["cursor"] <= 0:
            return
        self._ingesting.add(mandate_id)
        try:
            with self.store.transaction():
                current = self.store.get(mandate_id)
                contact = self._contact(current, position)
                self._expire(current)
                if frame["cursor"] > contact["cursor"]:
                    self.store.record_frame(self._contact_view(current, position), frame)
                    for cursor, incoming in self.store.contiguous(self._contact_view(current, position)):
                        self._receive(current, incoming, position=position)
                        contact["cursor"] = cursor
                    self.store.save(current)
            if contact["cursor"] > 0:
                ack = await self.shim.request(instance_id, "sync.ack", {
                    "binding_ref": contact["binding_ref"], "cursor": contact["cursor"],
                })
                if type(ack.get("acked")) is not int or ack["acked"] < contact["cursor"]:
                    raise DelegatedChatError("shim did not acknowledge committed cursor")
        except asyncio.CancelledError:
            await self.on_shim_disconnect(instance_id)
            raise
        except Exception:
            await self.on_shim_disconnect(instance_id)
            raise
        finally:
            self._ingesting.discard(mandate_id)
            if not self._closed:
                self._changed(self.store.get(mandate_id))

    def _gap(self, state, reason):
        state["sync"] = "gap"
        if not (state["terminal"] or state["paused"]):
            self._pause(state, reason)

    def _sync_ready(self, state):
        head, through = state["sync_head"], state["sync_through"]
        if head is None or through is None:
            return
        if not head <= through <= state["cursor"] or self.store.has_gap(state):
            self._gap(state, "外部会话游标有缺口，请核对代聊记录")
        else:
            state["sync"] = "ready"
            state["sync_generation"] = state.get("sync_generation", 0) + 1
            if state.get("completion_pending"):
                state["activity"] = self.clock.now()
            if state["sync_origin"] == "offline" and not self.shim.capabilities(state["instance_id"]).get("replay"):
                if not (state["terminal"] or state["paused"]):
                    self._pause(state, "离线来信无法核对，继续前请检查外部会话")

    def _reconcile_retired_receipt(self, instance_id, binding, frame):
        # A binding can be used by a new owner while the retired owner's last
        # submission is still ambiguous. Only its exact send key may settle it.
        data = frame.get("data") or {}
        name = frame.get("name")
        if not isinstance(data, dict) or type(frame.get("cursor")) is not int or frame["cursor"] <= 0:
            return
        if name == "send.receipt" and data.get("state") in ("accepted", "failed_before_accept"):
            result = data
        elif name == "message" and data.get("author") == "self_echo":
            result = {"state": "accepted", "remote_id": data.get("remote_id")}
        else:
            return
        key = data.get("send_key")
        delivery = self.store.delivery(key) if isinstance(key, str) and key else None
        if (not delivery or delivery["instance_id"] != instance_id or delivery["binding_ref"] != binding
                or delivery["state"] not in ("dispatching", "unknown")):
            return
        owner = self.store.get(delivery["mandate_id"])
        if owner.get("owner_retired") and owner["active_send"] == key:
            with self.store.transaction():
                self._settle(owner, delivery, result)
                self.store.save(owner)

    async def on_shim_event(self, instance_id, frame):
        binding = frame.get("binding_ref")
        if self._closed or not isinstance(binding, str):
            return
        async with self._lock(("shim", instance_id, binding)):
            self._reconcile_retired_receipt(instance_id, binding, frame)
            state = self.store.bound(instance_id, binding)
            if not state:
                holder, position = self._bound_contact(instance_id, binding)
                if holder is not None:
                    await self._on_contact_event(holder, position, instance_id, frame)
                return
            mandate_id = state["id"]
            name = frame.get("name")
            data = frame.get("data") or {}
            if name in ("typing", "sync.ready"):
                with self.store.transaction():
                    if name == "typing":
                        if not self._typing(state, data):
                            return
                    else:
                        through = data.get("through")
                        if state["sync"] != "opening" or type(through) is not int:
                            return
                        state["sync_through"] = through
                        self._sync_ready(state)
                    self.store.save(state)
                self._changed(state)
                return
            if name not in ("message", "send.receipt") or type(frame.get("cursor")) is not int:
                return
            if not isinstance(frame.get("event_id"), str) or not frame["event_id"] or frame["cursor"] <= 0:
                return
            self._ingesting.add(mandate_id)
            try:
                with self.store.transaction():
                    self._expire(state)
                    if frame["cursor"] > state["cursor"]:
                        self.store.record_frame(state, frame)
                        for cursor, incoming in self.store.contiguous(state):
                            self._receive(state, incoming)
                            state["cursor"] = cursor
                    self.store.save(state)
                if state["cursor"] > 0:
                    ack = await self.shim.request(instance_id, "sync.ack", {
                        "binding_ref": binding, "cursor": state["cursor"],
                    })
                    if type(ack.get("acked")) is not int or ack["acked"] < state["cursor"]:
                        raise DelegatedChatError("shim did not acknowledge committed cursor")
            except asyncio.CancelledError:
                await self.on_shim_disconnect(instance_id)
                raise
            except Exception:
                await self.on_shim_disconnect(instance_id)
                raise
            finally:
                self._ingesting.discard(mandate_id)
                if not self._closed:
                    self._changed(self.store.get(mandate_id))

    def _typing(self, state, data):
        if state["terminal"] or type(data.get("active")) is not bool:
            return False
        now = self.clock.now()
        if data["active"]:
            millis = data.get("ttl_ms")
            ttl = min(self.typing_ttl, millis / 1000) if type(millis) is int and millis > 0 else self.typing_ttl
            state["typing_until"] = now + ttl
        elif state["typing_until"] is not None:
            state["activity"] = max(state["activity"], min(now, state["typing_until"]))
            state["typing_until"] = None
        else:
            return False
        return True

    def _receive(self, state, frame, *, position=0):
        data = frame["data"]
        if frame["name"] == "send.receipt":
            self._observe_receipt(state, data, position)
            return
        author, text = data["author"], data["text"]
        external_id = frame["event_id"]
        # A contact's event ids are namespaced: bindings number their events independently.
        tag = {"contact": position} if state.get("contacts") else {}
        contact = self._contact(state, position) if position else None
        if state.get("contacts"):
            external_id = f"contact{position}:{external_id}"
        if author == "self_echo":
            self._observe_echo(state, data, external_id, **tag)
        elif state["terminal"]:
            return
        elif author in ("self_manual", "self_unknown"):
            self._event(state, "self", text, external_id=external_id, author=author, **tag)
            reason = "检测到本人手动发言" if author == "self_manual" else "检测到来源未确认的本人发言"
            self._pause(state, reason)
        elif author == "peer":
            append = bool(state["draft"] or state["question"] or state["records"] or state.get("completion_pending"))
            self._event(state, "incoming", text, external_id=external_id, author=author, **tag)
            thread = contact if contact is not None else state
            thread["in_seq"] += 1
            record = {"event_id": external_id, "text": text, "author": author, "in_seq": thread["in_seq"], **tag}
            if state.get("contacts"):
                record["binding_ref"] = thread["binding_ref"]
            if contact is not None:
                record["peer"] = contact["peer_label"]
            if state.get("contacts") and position != state.get("recipient"):
                state.setdefault("queued", []).append(record)
                if state.get("completion_pending") and state["records"]:
                    self._pause(state, "结案前收到其他联系人来信，请核实后继续")
                    return
                if (not state["opened"] or state["records"] or state["turn_id"] or state["active_send"]
                        or state["draft"] or state["question"] or state["needs_turn"] or not self._valid_thread(state)):
                    return
                self._advance(state)
            else:
                state["records"].append(record)
            state.update(activity=self.clock.now(), error=None)
            if append and not (state["turn_id"] or state["active_send"] or state["needs_turn"]):
                self._event(state, "append", "收到补充，已安排合并重拟", ref_ids=[external_id])
            self._invalidate(state, rerun=True, revoke="incoming")

    async def _drive(self, mandate_id):
        checked_at = None
        try:
            while self._started:
                checked_at = self.clock.now()
                with self.store.transaction():
                    state = self.store.get(mandate_id)
                    retired = self._retire_invalid_owner(state)
                    if self._expire(state) or retired:
                        self.store.save(state)
                        if self.feedback:
                            self.feedback.schedule(mandate_id)
                        self._notify(state)
                    if (state["sync"] != "ready" or mandate_id in self._ingesting or self.store.has_gap(state)
                            or not self._contacts_settled(state)):
                        return
                    if state["active_send"]:
                        operation = "recover" if state["send_unknown"] else None
                    elif state["terminal"] or state["paused"] or not self._valid_thread(state):
                        return
                    elif conclusion := state.get("completion_pending"):
                        if (self._completion_at(state) <= checked_at
                                and not (state["mode"] == "full_auto" and self.feedback and self.feedback.blocks(state))):
                            self._finish(state, "finished", conclusion)
                            self.store.save(state)
                            self._changed(state)
                        return
                    elif state["needs_turn"] and not state["error"]:
                        state.update(turn_id=_id(), needs_turn=False, turn_interrupted=False)
                        self._event(state, "turn", "开始拟稿", turn_id=state["turn_id"],
                                    ref_ids=self._record_ids(state))
                        self.store.save(state)
                        self._notify(state)
                        operation = "turn"
                    elif self._can_submit(state):
                        delivery = self._claim(state)
                        operation = "submit"
                    else:
                        return
                if operation == "turn":
                    await self._turn(state)
                elif operation == "submit":
                    await self._submit(delivery)
                elif operation == "recover" and await self._recover_delivery(state):
                    continue
                else:
                    return
        finally:
            if self._jobs.get(mandate_id) is asyncio.current_task():
                self._jobs.pop(mandate_id)
            if self._started:
                # Preserve a wake that became due during the send check.
                self._arm_timer(self.store.get(mandate_id), checked_at=checked_at)

    @staticmethod
    def _record_ids(state):
        return [record["event_id"] for record in state["records"]]

    def _context(self, state):
        fields = ("id", "execution_id", "turn_id", "project_slug", "session_id", "goal", "scope", "profile",
                  "resources", "guidance", "records", "revision", "batch_id", "policy_rev", "facts",
                  "instance_id", "binding_ref")
        context = {key: state[key] for key in fields}
        context["opening"] = not state["opened"]
        thread = self._thread(state)
        context["binding_ref"] = thread["binding_ref"]
        for key in ("facts", "guidance", "public_history"):
            context[key] = thread.get(key, [])
        if state.get("contacts"):
            # Binding refs are internal routing keys. Keep them out of model-visible history.
            context["public_history"] = [{k: v for k, v in row.items() if k != "binding_ref"}
                                         for row in context["public_history"]]
        if thread is not state:
            context["execution_id"] += f":{state['recipient']}"
            context["profile"] = _profile(self.store.profile(self._profile_key(state["instance_id"], thread["binding_ref"])))
        if state.get("owner_requested_followup"):
            context["owner_requested_followup"] = True
        return context

    async def _turn(self, starting):
        mandate, turn_id = starting["id"], starting["turn_id"]
        coverage = {(starting["revision"], tuple(self._record_ids(starting)))}

        async def refresh():
            state = self.store.get(mandate)
            if state["turn_id"] != turn_id or state["turn_interrupted"] or state["terminal"] or state["paused"]:
                raise DelegatedChatConflict("delegated turn interrupted")
            coverage.add((state["revision"], tuple(self._record_ids(state))))
            return self._context(state)

        async def emit(kind, text):
            if kind not in ("turn", "tool"):
                return  # Candidate actions are projected only after coverage validation.
            with self.store.transaction():
                state = self.store.get(mandate)
                if state["turn_id"] != turn_id or state["turn_interrupted"] or state["terminal"] or state["paused"]:
                    return
                self._event(state, kind, str(text), turn_id=turn_id)
                if kind == "tool":
                    self._thread(state).setdefault("facts", []).append(str(text))
                    self.store.save(state)
            self._notify(state)

        try:
            result = await self.turn_driver.run(self._context(starting), refresh, emit)
        except Exception:
            result = None
            logger.debug("delegated turn did not produce a candidate", exc_info=True)
        with self.store.transaction():
            state = self.store.get(mandate)
            if state["turn_id"] != turn_id:
                return
            state["turn_id"] = None
            if not (self._expire(state) or state["terminal"] or state["paused"] or state["turn_interrupted"]):
                if state["sync"] != "ready" or self.store.has_gap(state):
                    state["needs_turn"] = True
                else:
                    self._apply_turn(state, turn_id, result, coverage, starting)
            self.store.save(state)
        self._changed(state)

    def _apply_turn(self, state, turn_id, result, coverage, starting):
        if not isinstance(result, dict):
            if state["revision"] != starting["revision"]:
                state["needs_turn"] = True
            else:
                self._turn_error(state, turn_id)
            return
        revision, ids = result.get("covered_revision"), result.get("covered_ids")
        well_formed = (type(revision) is int and isinstance(ids, (list, tuple))
                       and all(isinstance(event_id, str) for event_id in ids))
        if not well_formed or (revision, tuple(ids)) not in coverage:
            self._turn_error(state, turn_id)
            return
        original_ids = set(self._record_ids(starting))
        absorbed = [event_id for event_id in ids if event_id not in original_ids]
        if absorbed:
            self._event(state, "steering", "模型已吸收补充来信", ref_ids=absorbed, turn_id=turn_id)
        if revision != state["revision"] or list(ids) != self._record_ids(state):
            state["needs_turn"] = True
            covered = set(ids)
            self._event(state, "append", "本轮结束时有更新，已安排合并重拟",
                        ref_ids=[event_id for event_id in self._record_ids(state) if event_id not in covered],
                        turn_id=turn_id)
            return
        state["needs_turn"] = False
        action = result.get("action")
        text = result.get("text")
        summary = result.get("summary")
        evidence = result.get("evidence")
        if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
            evidence = []
        facts = result.get("facts")
        if isinstance(facts, list):
            known = self._thread(state).setdefault("facts", [])
            known.extend(item for item in facts if isinstance(item, str) and item not in known)
        if state.get("contacts"):
            evidence = [ref for ref in evidence if ref in ids]
        self._event(state, "turn", "拟稿完成", turn_id=turn_id, ref_ids=list(ids), action=action,
                    revision=revision, evidence=evidence,
                    **({"basis": summary} if action == "reply" and isinstance(summary, str) and summary.strip() else {}))
        parts = result.get("parts")
        if action in ("reply", "finish") and (parts is not None or isinstance(text, str) and text.strip()):
            try:
                content = _draft_content(text, parts)
            except DelegatedChatError:
                self._turn_error(state, turn_id)
                return
            state["draft"] = {**self._target(state), "id": _id(), "turn_id": turn_id, **content, "revision": revision, "approved": False,
                              "reason": "finish" if action == "finish" else "reply", "evidence": evidence,
                              "covered_ids": list(ids), "policy_rev": state["policy_rev"], "batch_id": state["batch_id"]}
            state["finish_after_send"] = action == "finish"
            if action == "finish":
                state["draft"]["summary"] = summary if isinstance(summary, str) and summary.strip() else "代聊完成"
            self.store.add_draft(state["id"], state["draft"])
        elif action == "finish":
            conclusion = summary if isinstance(summary, str) and summary.strip() else "代聊完成"
            if state.get("queued"):
                self._pause(state, "还有其他联系人来信，请核实后继续")
            else:
                self._propose_completion(state, conclusion)
        elif action == "ask_owner" and isinstance(result.get("question"), str) and result["question"].strip():
            state["question"] = result["question"]
            if isinstance(result.get("decision"), dict):
                state["decision"] = result["decision"]
            else:
                state.pop("decision", None)
            seq = self._event(state, "decision", state["question"], ref_ids=evidence or list(ids), turn_id=turn_id)
            if self.feedback:
                self.feedback.record(state, "delegate_question", seq, text=state["question"])
        elif action == "wait" and state.get("contacts") and state["opened"]:
            thread = self._thread(state)
            thread["public_history"] = [*thread.get("public_history", []), *state["records"]][-20:]
            state["records"] = []
            self._advance(state)
            state.update(batch_id=_id(), needs_turn=bool(state["records"]), owner_requested_followup=False,
                         require_send_review=False)
        elif action == "wait" and state.get("contacts"):
            self._pause(state, "尚未确认首句，请核对收件人并恢复代聊")
        elif action != "wait":
            self._turn_error(state, turn_id)

    def _turn_error(self, state, turn_id):
        self._invalidate(state)
        state["error"] = "代聊拟稿失败，请重新拟稿"
        self._event(state, "decision", state["error"], turn_id=turn_id)

    def _owner_visible_for_send(self, state):
        try:
            return self._owner_visible(state)
        except DelegatedChatNotFound:
            return False

    def _can_submit(self, state, *, recovering=False):
        draft = state["draft"]
        if not self._owner_visible_for_send(state):
            return False
        if (state["terminal"] or state["paused"] or not state["started"] or state["error"] or not draft
                or not self._matches_thread(state, draft)
                or (state["opened"] and not state["records"] and not state.get("owner_requested_followup")
                    and not (draft.get("sent_parts") or draft.get("continuation")))
                or state["turn_id"] or state["needs_turn"] or (state["active_send"] and not recovering)
                or state["sync"] != "ready" or state["id"] in self._ingesting or self.store.has_gap(state)
                or not self._contacts_settled(state) or self._contacts_sending(state)
                or (state["deadline"] is not None and self.clock.now() >= state["deadline"])
                or draft["revision"] != state["revision"] or draft["policy_rev"] != state["policy_rev"]
                or draft["covered_ids"] != self._record_ids(state) or draft["batch_id"] != state["batch_id"]
                or self.clock.now() < self._quiet_at(state)):
            return False
        if self._user_approved(state):
            return True
        if state["mode"] == "full_auto":
            return bool(state.get("automatic_authorized") and self._full_auto_supported(state) and self.feedback
                        and not self.feedback.blocks(state) and not state.get("require_send_review")
                        and not draft.get("continuation"))
        return not draft_requires_review(draft) and self._auto_reply_authorized(state)

    def _full_auto_supported(self, state):
        return bool(not state.get("contacts") and self.shim.capabilities(state["instance_id"]).get("auto_start_cursor"))

    def _auto_reply_authorized(self, state):
        return (state["mode"] == "auto" and state["opened"] and not state.get("require_send_review")
                and not self._confirmation_required(state))

    def _confirmation_required(self, state):
        caps = self.shim.capabilities(state["instance_id"])
        if state["mode"] == "full_auto":
            return not caps.get("auto_start_cursor")
        return not caps.get("auto_reply_cursor") and self._approval_cursor_required(state, caps)

    @staticmethod
    def _approval_cursor_required(state, caps):
        return bool(state.get("requires_confirmation") or caps.get("requires_confirmation")
                    or caps.get("auto_reply_cursor") or caps.get("auto_start_cursor"))

    def _user_approved(self, state):
        approval, draft = state["approval"], state["draft"]
        caps = self.shim.capabilities(state["instance_id"])
        return bool(approval and draft and (not self._approval_cursor_required(state, caps)
                                           or type(approval.get("cursor")) is int)
                    and self._matches_thread(state, approval) and approval["draft_id"] == draft["id"]
                    and approval["session_id"] == state["session_id"]
                    and approval["text_hash"] == _draft_hash(draft))

    def _claim(self, state):
        draft = state["draft"]
        thread = self._thread(state)
        parts = draft.get("parts")
        index = draft.get("sent_parts", 0)
        delivery = {"send_key": _id(), "mandate_id": state["id"], "instance_id": state["instance_id"],
                    "binding_ref": thread["binding_ref"], "text": parts[index] if parts else draft["text"],
                    "draft_id": draft["id"],
                    "turn_id": draft.get("turn_id"),
                    "covered_ids": draft["covered_ids"], "revision": state["revision"], "batch_id": state["batch_id"],
                    "state": "dispatching", "retried": False, "remote_id": None,
                    "finish": state["finish_after_send"], "summary": draft.get("summary", state["summary"])}
        if draft_requires_review(draft):
            delivery.update(part_index=index, part_count=len(parts) if parts else 1)
        caps = self.shim.capabilities(state["instance_id"])
        if self._approval_cursor_required(state, caps) and self._user_approved(state):
            # Peer input and any manual message revoke the draft. Only an intact
            # approved series may advance past its own receipts and echoes.
            delivery["approved_cursor"] = thread["cursor"] if index else state["approval"]["cursor"]
        elif state["mode"] == "full_auto":
            delivery["auto_start_cursor"] = thread["cursor"]
        elif caps.get("auto_reply_cursor") and self._auto_reply_authorized(state):
            delivery["auto_reply_cursor"] = thread["cursor"]
        if state.get("contacts"):
            # Legacy fan-out envelopes used `contact` and have a separate settlement path.
            delivery["recipient"] = state["recipient"]
        self.store.add_delivery(delivery)
        state["active_send"] = delivery["send_key"]
        self._event(state, "dispatch", "准备提交发送请求", send_key=delivery["send_key"],
                    draft_id=draft["id"], turn_id=draft.get("turn_id"))
        self.store.save(state)
        self._notify(state)
        return delivery

    @staticmethod
    def _envelope(delivery):
        return {key: delivery[key] for key in ("binding_ref", "send_key")}

    async def _submit(self, delivery):
        params = {**self._envelope(delivery), "text": delivery["text"]}
        for field in ("approved_cursor", "auto_reply_cursor", "auto_start_cursor"):
            if field in delivery:
                params[field] = delivery[field]
        try:
            result = await self.shim.request(delivery["instance_id"], "send.submit", params)
        except Exception:
            result = {"state": "unknown"}
        self._complete_delivery(delivery, result)

    def _complete_delivery(self, delivery, result):
        with self.store.transaction():
            state = self.store.get(delivery["mandate_id"])
            current = self.store.delivery(delivery["send_key"])
            self._expire(state)
            self._settle(state, current, result)
            self.store.save(state)
        self._changed(state)

    async def _recover_delivery(self, state):
        key = state["active_send"]
        delivery = self.store.delivery(key)
        instance = state["instance_id"]
        capabilities = self.shim.capabilities(instance)
        lookup_epoch = (self._run_id, state["sync_generation"])
        if capabilities.get("send_lookup") and delivery.get("lookup_epoch") != list(lookup_epoch):
            with self.store.transaction():
                delivery["lookup_epoch"] = list(lookup_epoch)
                self.store.save_delivery(delivery)
            try:
                result = await self.shim.request(instance, "send.lookup", self._envelope(delivery))
            except Exception:
                result = {"state": "unknown"}
            self._complete_delivery(delivery, result)
            return True
        if (state.get("contacts") or "auto_reply_cursor" in delivery or "auto_start_cursor" in delivery or "part_index" in delivery
                or not capabilities.get("send_idempotency") or delivery["retried"]):
            return False
        with self.store.transaction():
            state = self.store.get(state["id"])
            if (not self._can_submit(state, recovering=True) or state["active_send"] != key
                    or state["draft"]["id"] != delivery["draft_id"] or state["draft"]["text"] != delivery["text"]):
                return False
            delivery.update(state="dispatching", retried=True)
            state["send_unknown"] = False
            self.store.save_delivery(delivery)
            self.store.save(state)
        await self._submit(delivery)
        return True

    def _observe_receipt(self, state, data, position):
        delivery = self.store.delivery(data.get("send_key"))
        if (delivery and delivery["mandate_id"] == state["id"]
                and delivery["binding_ref"] == (self._contact(state, position) or state)["binding_ref"]):
            self._settle(state, delivery, data)

    def _observe_echo(self, state, data, external_id, **tag):
        key, remote_id = data.get("send_key"), data.get("remote_id")
        delivery = self.store.delivery(key) if key else None
        if delivery is not None and delivery["mandate_id"] != state["id"]:
            return
        if delivery is None and remote_id and not tag.get("contact"):
            # Remote ids are unique per binding only; a contact's echo must carry its own send_key.
            delivery = self.store.delivery_by_remote(state["id"], remote_id)
        if delivery and delivery["binding_ref"] == (self._contact(state, tag.get("contact", 0)) or state)["binding_ref"]:
            self._settle(state, delivery, {"state": "accepted", "remote_id": remote_id})
            self._event(state, "receipt", "收到代发回声", report=False, external_id=external_id,
                        send_key=delivery["send_key"], remote_id=remote_id, **tag)

    def _review_remaining(self, state, draft, parts):
        finish = state["finish_after_send"]
        self._invalidate(state)
        remaining = dict(draft)
        remaining.pop("parts", None)
        remaining.pop("sent_parts", None)
        remaining.update(_draft_content(None, parts), id=_id(), revision=state["revision"],
                         approved=False, continuation=True)
        state.update(draft=remaining, finish_after_send=finish)
        self.store.add_draft(state["id"], remaining)
        self._event(state, "decision", "请核对并批准剩余消息")

    def _settle(self, state, delivery, result, *, owner_verified=False):
        status = result.get("state") if isinstance(result, dict) else None
        remote_id = result.get("remote_id") if isinstance(result, dict) else None
        key = delivery["send_key"]
        if delivery.get("contact"):
            return self._settle_contact(state, delivery, result, owner_verified=owner_verified)
        if delivery["state"] in ("accepted", "failed_before_accept", "owner_verified_sent", "owner_verified_not_sent"):
            if (status == "accepted" and delivery["state"] in ("accepted", "owner_verified_sent")
                    and remote_id and not delivery["remote_id"]):
                delivery["remote_id"] = remote_id
                self.store.save_delivery(delivery)
            return
        if state["active_send"] != key:
            return
        tag = {"contact": delivery.get("recipient", 0)} if state.get("contacts") else {}
        draft = state["draft"]
        current = (draft is not None and draft["id"] == delivery["draft_id"] and
                   state["revision"] == delivery["revision"] and not (state["terminal"] or state["paused"]))
        index = delivery.get("part_index", 0)
        more = index + 1 < delivery.get("part_count", 1)
        if status == "accepted":
            recovered = delivery["state"] == "unknown"
            delivery.update(state="owner_verified_sent" if owner_verified else status, remote_id=remote_id)
            answered = []
            if not more:
                covered = set(delivery["covered_ids"])
                answered = [record for record in state["records"] if record["event_id"] in covered]
                state["records"] = [record for record in state["records"] if record["event_id"] not in covered]
            thread = self._thread(state) if self._valid_thread(state) else state
            history = [*thread.get("public_history", []), *answered,
                       {"author": "owner" if delivery.get("source") == "owner" else "delegate",
                        "text": delivery["text"], "send_key": key}]
            thread["public_history"] = history[-20:]
            state.update(active_send=None, send_unknown=False, opened=True)
            if more and current:
                state["activity"] = self.clock.now()
                if owner_verified:
                    self._review_remaining(state, draft, draft["parts"][index + 1:])
                else:
                    draft["sent_parts"] = index + 1
            else:
                state.update(batch_id=_id(), require_send_review=False, owner_requested_followup=False)
                self._advance(state)
                self._invalidate(state, rerun=bool(state["records"]))
            self._event(state, "outgoing", delivery["text"], report=not more or not current or recovered,
                        ref_ids=delivery["covered_ids"], send_key=key,
                        external_id=remote_id, status=delivery["state"], draft_id=delivery["draft_id"],
                        turn_id=delivery.get("turn_id"),
                        **tag,
                        **({"author": "owner"} if delivery.get("source") == "owner" else {}))
            if not more and delivery["finish"] and current and not state["records"]:
                self._propose_completion(state, delivery["summary"])
            if not more and delivery.get("resume_after") and state["paused"] and not state["terminal"]:
                # A one-off interjection: the owner spoke, the delegate carries on.
                self._resume(state)
                self._event(state, "owner_resume", "你已插话，代聊继续", report=False, send_key=key, author="owner")
        elif status == "failed_before_accept":
            delivery["state"] = "owner_verified_not_sent" if owner_verified else status
            state.update(active_send=None, send_unknown=False)
            if current and draft_requires_review(draft):
                self._review_remaining(state, draft, (draft.get("parts") or [draft["text"]])[index:])
                self._event(state, "receipt", "本条未发出，后续消息等待重新确认", send_key=key, status=status, **tag)
            elif owner_verified:
                self._invalidate(state)
                state["require_send_review"] = True
                if not (state["terminal"] or state["paused"]):
                    state["error"] = "你已核实未发送。补发前请重新拟稿并确认正文"
            else:
                self._invalidate(state)
                if not (state["terminal"] or state["paused"]):
                    state["error"] = "外部渠道明确未接受，请重新拟稿或恢复代聊"
                self._event(state, "receipt", "外部渠道明确未接受", send_key=key, status=status, **tag)
        elif delivery["state"] != "unknown":
            delivery["state"] = "unknown"
            state["send_unknown"] = True
            self._event(state, "receipt", "发送结果待核实", send_key=key, status="unknown", **tag)
        if owner_verified:
            sent = status == "accepted"
            self._event(state, "delivery_verified", "你已核实发送" if sent else "你已核实未发送",
                        send_key=key, status="sent" if sent else "not_sent", draft_id=delivery["draft_id"], **tag)
        self.store.save_delivery(delivery)

    def _settle_contact(self, state, delivery, result, *, owner_verified=False, skipped=False):
        """Settle one additional contact's envelope on its own thread; the mandate's draft, history and
        batch are settled by the primary delivery only. Outgoing copies are not re-reported to the session."""
        status = result.get("state") if isinstance(result, dict) else None
        remote_id = result.get("remote_id") if isinstance(result, dict) else None
        contact = self._contact(state, delivery["contact"])
        key = delivery["send_key"]
        if delivery["state"] in ("accepted", "failed_before_accept", "owner_verified_sent", "owner_verified_not_sent"):
            if status == "accepted" and delivery["state"] == "accepted" and remote_id and not delivery["remote_id"]:
                delivery["remote_id"] = remote_id
            return
        if contact is None or contact["active_send"] != key:
            return
        tag = {"contact": delivery["contact"], "send_key": key}
        if status == "accepted":
            delivery.update(state="owner_verified_sent" if owner_verified else status, remote_id=remote_id)
            contact.update(active_send=None, send_unknown=False)
            self._event(state, "outgoing", delivery["text"], report=False, ref_ids=delivery["covered_ids"],
                        draft_id=delivery["draft_id"], turn_id=delivery.get("turn_id"), external_id=remote_id,
                        status=delivery["state"], **tag)
        elif status == "failed_before_accept":
            delivery["state"] = "owner_verified_not_sent" if owner_verified else status
            contact.update(active_send=None, send_unknown=False)
            self._event(state, "receipt", "主会话未发出，已跳过这位联系人" if skipped else "这位联系人的消息未被接受",
                        status=status, **tag)
        elif delivery["state"] != "unknown":
            delivery["state"] = "unknown"
            contact["send_unknown"] = True
            self._event(state, "receipt", "这位联系人的发送结果待核实", status="unknown", **tag)
        if owner_verified:
            self._event(state, "delivery_verified", "你已核实发送" if status == "accepted" else "你已核实未发送",
                        status="sent" if status == "accepted" else "not_sent", **tag)
        self.store.save_delivery(delivery)
