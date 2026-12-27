"""Shim event sync and contact handling for the delegated-chat service.

Split out of ``coordinator.py`` (structural refactor, no behavior change).
``DelegatedChatService`` inherits this mixin; the class keeps living in
``coordinator.py``.
"""

from __future__ import annotations

import asyncio

from .coordinator_support import DelegatedChatError, _id


class _ShimSyncMixin:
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
