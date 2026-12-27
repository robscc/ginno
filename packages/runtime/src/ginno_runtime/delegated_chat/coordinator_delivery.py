"""Delivery claim / submit / settle for the delegated-chat service.

Split out of ``coordinator.py`` (structural refactor, no behavior change).
``DelegatedChatService`` inherits this mixin; the class keeps living in
``coordinator.py``.
"""

from __future__ import annotations

from .coordinator_support import (
    DelegatedChatConflict,
    DelegatedChatError,
    DelegatedChatNotFound,
    _draft_content,
    _draft_hash,
    _id,
    _profile,
    draft_requires_review,
    logger,
)


class _DeliveryMixin:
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
