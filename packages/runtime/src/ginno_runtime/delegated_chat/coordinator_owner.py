"""Owner-side actions, timers and delivery review for the delegated-chat service.

Split out of ``coordinator.py`` (structural refactor, no behavior change).
``DelegatedChatService`` inherits this mixin; the class keeps living in
``coordinator.py``.
"""

from __future__ import annotations

import asyncio

from . import followup
from .coordinator_support import (
    MAX_DECISION_TEXT,
    MAX_OWNER_TEXT,
    DelegatedChatConflict,
    DelegatedChatError,
    DelegatedChatNotFound,
    DelegatedChatRefused,
    _draft_content,
    _draft_hash,
    _fingerprint,
    _id,
    _iso,
    _mode,
    _profile,
    _text,
    logger,
)


class _OwnerActionsMixin:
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
