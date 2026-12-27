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

from .coordinator_support import (  # noqa: F401  (re-export: moved errors/constants/helpers)
    DEFAULT_FINISH_GRACE_SECONDS,
    MAX_CONTACTS,
    MAX_DECISION_OPTIONS,
    MAX_DECISION_TEXT,
    MAX_DRAFT_PARTS,
    MAX_OWNER_TEXT,
    DelegatedBindingInUse,
    DelegatedChatConflict,
    DelegatedChatError,
    DelegatedChatNotFound,
    DelegatedChatRefused,
    SystemClock,
    _contact_refs,
    _contact_thread,
    _draft_content,
    _draft_hash,
    _expiry,
    _fingerprint,
    _id,
    _iso,
    _mode,
    _needs_action,
    _profile,
    _progress,
    _text,
    draft_requires_review,
    logger,
    valid_parts,
)
from .coordinator_owner import _OwnerActionsMixin
from .coordinator_sync import _ShimSyncMixin
from .coordinator_delivery import _DeliveryMixin


class DelegatedChatService(_OwnerActionsMixin, _ShimSyncMixin, _DeliveryMixin):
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
