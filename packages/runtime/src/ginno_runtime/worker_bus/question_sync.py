"""Bind trusted relay envelopes to interrupts and settle only their exact replicas."""

from __future__ import annotations

import asyncio
import json
import re

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .. import server_shared as shared
from ..checkpointer import FileCheckpointer
from ..session_meta import _session_slug
from . import relay


def _question_rows(payload: dict) -> list[dict]:
    if payload.get("multi"):
        return payload.get("questions") or []
    return [payload]


def selected_options(payload: dict, value: dict) -> list[dict]:
    """Record exact source labels for a single choice or a completed multi card."""
    questions = _question_rows(payload)
    answers = value.get("answers") or [] if value.get("multi") else [value]
    if len(answers) != len(questions):
        return []
    selections = []
    for question, answer in zip(questions, answers):
        if answer.get("skip"):
            return []
        options = question.get("options") or []
        index = answer.get("option_index")
        label = (
            options[index]
            if type(index) is int and 0 <= index < len(options)
            else str(answer.get("answer") or "").strip()
        )
        if not label or options.count(label) != 1:
            return []
        selections.append(
            {"question": question.get("question", ""), "options": options, "answer": label}
        )
    return selections


def _map_selections(selections: list[dict], question: dict) -> dict | None:
    rows = _question_rows(question)
    if not selections or len(rows) != len(selections):
        return None
    answers = []
    remaining = list(selections)
    for row in rows:
        options = row.get("options") or []
        matches = [s for s in selections if sorted(s["options"]) == sorted(options)]
        if len(matches) > 1:
            matches = [s for s in matches if s["question"] == row.get("question")]
        if len(matches) != 1 or matches[0] not in remaining:
            return None
        match = matches[0]
        remaining.remove(match)
        answer = match["answer"]
        answers.append({"answer": answer, "option_index": options.index(answer)})
    return {"multi": True, "answers": answers} if question.get("multi") else answers[0]


def _legacy_selection(envelope: str, answer: str) -> list[dict]:
    """Older tombstones have just the answer text. Read the original option list
    from the trusted relay message and accept only an exact source option."""
    body = envelope.split("\n\n转达方式：\n", 1)[0].split("\n\nHow to relay:\n", 1)[0]
    _, marker, options_text = body.rpartition("\n选项：\n")
    labels = options_text.splitlines()
    if not marker or not labels or any(not line.startswith("- ") for line in labels):
        return []
    options = [line[2:] for line in labels]
    if options.count(answer) != 1:
        return []
    return [{"question": "", "options": options, "answer": answer}]


def _relay_origin(messages: list, call_id: str) -> tuple[str, str, str, str | None] | None:
    """Find the first ask_user after a single server-injected relay request."""
    found_ask = False
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            asks = [call for call in message.tool_calls if call.get("name") == "ask_user"]
            if not asks:
                continue
            if found_ask or len(asks) != 1 or asks[0].get("id") != call_id:
                return None
            found_ask = True
        elif isinstance(message, HumanMessage):
            if message.additional_kwargs.get(shared.STEER_CONTEXT_KEY):
                continue
            ref = message.additional_kwargs.get("ginno_worker_msg") or {}
            if not found_ask or ref.get("kind") != "question":
                return None
            worker, qid = ref.get("from"), ref.get("qid")
            envelope = message.content
            if (
                not worker
                or not qid
                or not isinstance(envelope, str)
                or not envelope.startswith(f'<ginno_worker_question worker="{worker}" qid="{qid}">')
                or envelope.count("<ginno_worker_question ") != 1
            ):
                return None
            steered = message.additional_kwargs.get("ginno_steer") or {}
            return worker, qid, envelope, steered.get("turn_id") or message.id
    return None


def _subscribers(record: dict) -> list[str]:
    if "subscribers" in record:
        return record["subscribers"]
    found = relay._find_meta(record.get("worker_sid", ""))
    return relay._worker_subscribers(record["worker_sid"], found[0]) if found else []


def resolution(sid: str, source: str, record: dict) -> dict:
    data = {
        "worker_sid": record["worker_sid"],
        "source_qid": source,
        "resolved_at": record["answered_at"],
        "outcome": record.get("outcome", "answered"),
    }
    copy = record.get("copies", {}).get(sid, {})
    if "index" in copy:
        # This row is closed, but the shared interrupt may still need other answers.
        data["closed_row"] = {k: copy[k] for k in ("subscriber_qid", "tool_call_id", "index")}
    if copy.get("done"):
        data.update(subscriber_qid=copy["subscriber_qid"], tool_call_id=copy["tool_call_id"])
    return data


def _refs(kwargs: dict) -> list[dict]:
    refs = kwargs.get("ginno_relay_refs") or [kwargs.get("ginno_worker_msg")]
    return [r for r in refs if isinstance(r, dict) and r.get("kind") == "question"]


def annotate_history(sid: str | None, kwargs: dict, blocks: list[dict]) -> None:
    if not sid or not _refs(kwargs):
        return
    results = []
    for ref in _refs(kwargs):
        source = ref.get("qid")
        record = relay.tombstone_of(source)
        if record and record.get("worker_sid") == ref.get("from") and sid in _subscribers(record):
            results.append(resolution(sid, source, record))
    if kwargs.get("ginno_subagent_result") and _refs(kwargs) and not kwargs.get("ginno_relay_refs"):
        # Recover preceding envelopes from validated old mixed-card bindings.
        for source, record in list(relay._RELAY_TOMBSTONES.items()):
            if "index" in record.get("copies", {}).get(sid, {}):
                header = f'<ginno_worker_question worker="{record["worker_sid"]}" qid="{source}">'
                data = resolution(sid, source, record)
                if data not in results and any(header in b.get("text", "") for b in blocks):
                    results.append(data)
    if results:
        for block in blocks:
            if block.get("kind") in ("text", "steer") and "<ginno_worker_question " in block.get(
                "text", ""
            ):
                block["relay_resolutions"] = results


def _matches(payload: dict, question: dict) -> bool:
    remaining = list(_question_rows(payload))
    for row in _question_rows(question):
        same = [r for r in remaining if r.get("question") and r["question"] == row.get("question")]
        if len(same) != 1:
            options = sorted(row.get("options") or [])
            same = [r for r in remaining if options and sorted(r.get("options") or []) == options]
        if len(same) != 1:
            return False
        remaining.remove(same[0])
    return not remaining


def _origin(messages: list, question: dict):
    call = question["id"]
    source = question.get("relay_qid")
    if not source:
        return _relay_origin(messages, call)
    # Explicit references can select one member of a coalesced injection.
    seen = False
    for m in reversed(messages):
        if isinstance(m, AIMessage):
            for tc in m.tool_calls:
                if tc["name"] == "ask_user" and tc["args"].get("relay_qid") == source:
                    if seen or tc.get("id") != call:
                        return None
                    seen = True
        elif isinstance(m, HumanMessage):
            kw = m.additional_kwargs
            if kw.get(shared.STEER_CONTEXT_KEY):
                continue
            refs = [r for r in _refs(kw) if r.get("qid") == source]
            if not refs and kw.get("ginno_steer") and _refs(kw):
                continue
            if len(refs) != 1 or not seen or not isinstance(m.content, str):
                return None
            worker = refs[0].get("from")
            if m.content.count(f'<ginno_worker_question worker="{worker}" qid="{source}">') != 1:
                return None
            return worker, source, m.content, (kw.get("ginno_steer") or {}).get("turn_id") or m.id
    return None


def _legacy_group(sid: str, messages: list, current: dict) -> list[tuple[str, dict]]:
    """Old coalesced cards: require a bijection from every row to a trusted source."""
    if current.get("relay_qid") or not current.get("multi"):
        return []
    found = False
    refs = []
    turn = None
    for m in reversed(messages):
        if isinstance(m, AIMessage):
            asks = [t for t in m.tool_calls if t.get("name") == "ask_user"]
            if asks:
                if found or len(asks) != 1 or asks[0].get("id") != current["id"]:
                    return []
                found = True
        elif isinstance(m, HumanMessage):
            kw = m.additional_kwargs
            if kw.get(shared.STEER_CONTEXT_KEY):
                continue
            if not found or not _refs(kw) or not isinstance(m.content, str):
                break
            headers = re.findall(
                r'<ginno_worker_question worker="([^"\n]+)" qid="([^"\n]+)">', m.content
            )
            if not headers or len(headers) != m.content.count("<ginno_worker_question "):
                return []
            trusted = [(r.get("from"), r.get("qid")) for r in _refs(kw)]
            # Older batches retained the last ref and all scheduler-stamped child ids.
            if headers != trusted and not (
                trusted == headers[-1:]
                and [w for w, _ in headers] == kw.get("ginno_subagent_result", "").split(",")
            ):
                return []
            refs.extend(headers)
            turn = (kw.get("ginno_steer") or {}).get("turn_id") or m.id
            if not kw.get("ginno_steer"):
                break
    rows = _question_rows(current)
    if len(refs) < 2 or len(refs) != len(rows) or len(set(refs)) != len(refs):
        return []
    group, indices = [], set()
    for worker, source in refs:
        record = relay.tombstone_of(source) or relay.find_pending(source)
        if not record or record.get("worker_sid") != worker or sid not in _subscribers(record):
            return []
        copy = record.get("copies", {}).get(sid)
        if copy and "index" in copy:
            index = copy["index"]
        else:
            matches = [i for i, row in enumerate(rows) if _matches(record.get("payload", {}), row)]
            if len(matches) != 1:
                return []
            index = matches[0]
        identity = {
            "subscriber_qid": current["qid"],
            "tool_call_id": current["id"],
            "turn": turn,
            "index": index,
        }
        if index in indices or (copy and copy != identity):
            return []
        indices.add(index)
        group.append((source, record, identity))
    if any(sid not in r.get("copies", {}) for _, r, _ in group):
        for _, record, identity in group:
            record.setdefault("copies", {})[sid] = identity
        relay._persist_unlocked()
    return [(source, record) for source, record, _ in group]


def _dedicated(messages: list, call: str) -> bool:
    # Only a scheduler-stamped single wake with no other agent actions.
    if len(messages) < 2:
        return False
    human, ai = messages[-2:]
    return (
        isinstance(human, HumanMessage)
        and human.additional_kwargs.get("ginno_relay_only") is True
        and not human.additional_kwargs.get("ginno_steer")
        and isinstance(ai, AIMessage)
        and len(ai.tool_calls) == 1
        and ai.tool_calls[0].get("id") == call
    )


async def _emit(sid: str, source: str, record: dict) -> None:
    try:
        await relay._push_session_event(
            sid, "worker.question_resolved", resolution(sid, source, record), ""
        )
    except Exception:
        shared._log.exception("relay_notify_failed sub=%s source=%s", sid, source)


async def _confirm(sid: str, source: str, record: dict, cp, config: dict, task) -> None:
    from ..channels.ask_relay import retire_mirrored_question

    copy = record["copies"][sid]
    # A mixed turn can spend minutes in the next model call. Check the tool
    # checkpoint independently of that task, then fall back to its final state.
    for delay in (0, 0.02, 0.05, 0.1, 0.2, 0.4, 1, None):
        if delay is None and task and not task.done():
            await asyncio.wait([task])
        elif delay:
            await asyncio.sleep(delay)
        if copy.get("done") or relay.tombstone_of(source) is not record:
            return
        head = await cp.aget_tuple(config)
        messages = head.checkpoint["channel_values"].get("messages", []) if head else []
        latest = next(
            (
                m
                for m in reversed(messages)
                if (isinstance(m, ToolMessage) and m.tool_call_id == copy["tool_call_id"])
                or (
                    isinstance(m, AIMessage)
                    and any(c.get("id") == copy["tool_call_id"] for c in m.tool_calls)
                )
            ),
            None,
        )
        if (
            isinstance(latest, ToolMessage)
            and latest.name == "ask_user"
            and isinstance(latest.content, str)
            and latest.content.startswith("{")
        ):
            try:
                receipt = json.loads(latest.content)
            except ValueError:
                return
            if not isinstance(receipt, dict) or receipt.get("resolved_elsewhere") is not True:
                return
            if any(
                isinstance(v := getattr(i, "value", i), dict)
                and v.get("qid") == copy["subscriber_qid"]
                for i in cp.get_pending_interrupt(config) or []
            ):
                continue
            if copy.get("done"):
                return
            copy["done"] = True
            relay._persist_unlocked()
            await _emit(sid, source, record)
            try:
                await retire_mirrored_question(sid, copy["subscriber_qid"])
            except Exception:
                shared._log.exception("relay_mirror_cleanup_failed sub=%s source=%s", sid, source)
            return
        if not task or task.done():
            return


async def sync_parked_answer(
    session_id: str, question: dict | None = None, *, source_qid: str = "", restore: bool = False
) -> bool:
    """Caller holds subscriber turn lock. Re-read both the interrupt and its origin."""
    from ..api.sessions import _ensure_session
    from ..api.stream.resume import _rebuild_config, resume_question

    sid = session_id
    if not restore and shared._PENDING_KIND.get(sid) != "user_question":
        return False
    if not any(
        sid in _subscribers(r)
        for table in (relay._PENDING_RELAY, relay._RELAY_TOMBSTONES)
        for r in table.values()
    ) or not (slug := _session_slug(sid)):
        return False
    cp = FileCheckpointer(slug)
    config = {"configurable": {"thread_id": sid}}
    pending = cp.get_pending_interrupt(config) or []
    if len(pending) != 1:
        return False
    current = getattr(pending[0], "value", pending[0])
    if (
        not isinstance(current, dict)
        or current.get("kind") != "user_question"
        or current.get("desktop_confirmation")
        or not (call := current.get("id"))
        or not (qid := current.get("qid"))
    ):
        return False
    if question is not None and (question.get("id"), question.get("qid")) != (call, qid):
        return False
    head = await cp.aget_tuple(config)
    if not head:
        return False
    messages = head.checkpoint["channel_values"].get("messages", [])
    group = _legacy_group(sid, messages, current)
    if group:
        if question is not None:
            question["_relay_bound"] = True
        if source_qid and source_qid not in {src for src, _ in group}:
            return False
        if any(not relay.tombstone_of(src) for src, _ in group):
            # A source can finish before the merged card binds its row indices.
            if question is not None or restore:
                for src, bound in group:
                    if relay.tombstone_of(src):
                        await _emit(sid, src, bound)
            return False
        source, record = group[0]
        turn = record["copies"][sid]["turn"]
        selections = [sel for _, r in group for sel in r.get("selections", [])]
        answer = _map_selections(selections, current)
    else:
        origin = _origin(messages, current)
        if not origin:
            return False
        worker, source, envelope, turn = origin
        record = relay.tombstone_of(source) or relay.find_pending(source)
        if (
            not record
            or record.get("worker_sid") != worker
            or sid not in _subscribers(record)
            or (source_qid and source != source_qid)
        ):
            return False
        copies = record.setdefault("copies", {})
        identity = {"subscriber_qid": qid, "tool_call_id": call, "turn": turn}
        selections = record.get("selections")
        if selections is None:
            selections = _legacy_selection(envelope, str(record.get("answer") or ""))
        answer = _map_selections(selections, current)
        if sid in copies:
            if copies[sid] != identity:
                return False
        else:
            if (
                not current.get("relay_qid")
                and not answer
                and not _matches(record.get("payload", {}), current)
            ):
                return False
            if (
                current.get("relay_qid")
                and record.get("payload")
                and len(_question_rows(current)) != len(_question_rows(record["payload"]))
            ):
                return False
            copies[sid] = identity
            relay._persist_unlocked()
        group = [(source, record)]
    if question is not None:
        question["_relay_bound"] = True
    if relay.tombstone_of(source) is None or not (session := _ensure_session(sid)):
        return False
    base = _rebuild_config(session)
    cfg = base["configurable"]
    if turn_id := shared._RUNNING_TURNS.get(sid) or turn:
        cfg["_ui_turn_id"] = turn_id
    cfg["_relay_sources"] = [src for src, _ in group]
    cfg["_relay_target"] = (qid, call)
    if _dedicated(messages, call):
        cfg["_relay_only_call"] = call
    outcomes = {r.get("outcome", "answered") for _, r in group}
    outcome = next(o for o in ("answered", "skipped", "cancelled") if o in outcomes)
    ok = await resume_question(
        sid,
        **(answer if answer and outcome == "answered" else {"relay_closed": outcome}),
        base_config=base,
        session=session,
        expected_qid=qid,
        question_id=call,
        arm_from_checkpoint=restore,
        answered_by="worker_sync",
    )
    if ok:
        for src, r in group:
            shared.spawn_bg(_confirm(sid, src, r, cp, config, shared._TURN_TASKS.get(sid)))
    return ok


async def recover_subscriber(sid: str, source: str = "", *, restore: bool = True) -> bool:
    try:
        async with shared._turn_lock(sid):
            if restore and (slug := _session_slug(sid)):
                for qid, record in list(relay._RELAY_TOMBSTONES.items()):
                    copy = record.get("copies", {}).get(sid)
                    if copy and not copy.get("done"):
                        await _confirm(
                            sid,
                            qid,
                            record,
                            FileCheckpointer(slug),
                            {"configurable": {"thread_id": sid}},
                            None,
                        )
            return await sync_parked_answer(sid, source_qid=source, restore=restore)
    except Exception:
        shared._log.exception("relay_sync_failed source=%s sub=%s", source, sid)
        return False


async def sync_answered_subscribers(qid: str = "", *, restore: bool = False) -> None:
    record = relay.tombstone_of(qid)
    records = [record] if qid else list(relay._RELAY_TOMBSTONES.values())
    subscribers = {sid for r in records if r for sid in _subscribers(r)}

    async def sync(sid):
        if record:
            await _emit(sid, qid, record)
        # Source may resolve after restart but before the subscriber reconnects.
        # Only re-arm an idle session. A live turn binds at publication itself.
        idle = sid not in shared._RUNNING_TURNS and sid not in shared._PENDING_KIND
        if restore or idle or shared._PENDING_KIND.get(sid) == "user_question":
            await recover_subscriber(sid, qid, restore=restore or idle)

    await asyncio.gather(*(sync(sid) for sid in subscribers))


async def reconcile_on_read(sid: str) -> bool:
    records = [r for r in relay._RELAY_TOMBSTONES.values() if sid in _subscribers(r)]
    if (
        records
        and not shared._turn_lock(sid).locked()
        and any(not r.get("copies", {}).get(sid, {}).get("done") for r in records)
    ):
        await recover_subscriber(sid)
    return bool(records)


async def confirm_completed(sid: str, source: str) -> None:
    record = relay.tombstone_of(source)
    if record and sid in record.get("copies", {}) and (slug := _session_slug(sid)):
        await _confirm(
            sid, source, record, FileCheckpointer(slug), {"configurable": {"thread_id": sid}}, None
        )


async def reconcile_source(entry: dict) -> bool:
    """Only remind for the original live checkpoint. Recover a missed commit from its receipt."""
    sid, qid = entry["worker_sid"], entry["qid"]
    if not (slug := _session_slug(sid)):
        return False
    cp = FileCheckpointer(slug)
    config = {"configurable": {"thread_id": sid}}
    async with shared._turn_lock(sid):
        if relay.find_pending(qid) is not entry:
            return False
        for interrupt in cp.get_pending_interrupt(config) or []:
            v = getattr(interrupt, "value", interrupt)
            if isinstance(v, dict) and v.get("kind") == "user_question" and v.get("qid") == qid:
                return not v.get("desktop_confirmation")
        call = entry.get("tool_call_id")
        head = await cp.aget_tuple(config)
        if not call or not head:
            return False
        messages = head.checkpoint["channel_values"].get("messages", [])
        for m in reversed(messages):
            if isinstance(m, AIMessage) and any(t.get("id") == call for t in m.tool_calls):
                break
            if not isinstance(m, ToolMessage) or m.tool_call_id != call or m.name != "ask_user":
                continue
            if m.content == "(interrupted)":
                relay.cancel_question(sid, qid, "stopped")
                break
            receipt = json.loads(m.content)
            if receipt.get("ok"):

                def row(r):
                    return {**r, "skip": r.get("source") == "skipped"}

                value = (
                    {"multi": True, "answers": [row(r) for r in receipt["results"]]}
                    if receipt.get("multi")
                    else row(receipt)
                )
                relay.note_session_resumed(sid, "recovered", value, qid=qid)
            break
    return False


def closed_rows(sid: str, question: dict) -> set[int] | None:
    closed = set()
    for record in relay._RELAY_TOMBSTONES.values():
        copy = record.get("copies", {}).get(sid)
        if copy and (copy["subscriber_qid"], copy["tool_call_id"]) == (
            question.get("qid"),
            question.get("id"),
        ):
            if "index" not in copy:
                return None
            closed.add(copy["index"])
    return None if closed and len(closed) == len(_question_rows(question)) else closed
