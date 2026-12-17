"""Owner-facing "time to follow up" reminders for delegated chat.

A mandate may carry `followup_reminder = {"remind_after": seconds, "reminded_at": ..., ...}`.
Once the delegate (or the owner) has sent a message that the peer has not answered for
`remind_after` seconds, one `followup_reminder` event is written to the mandate journal and the
owner is notified. The reminder only ever addresses the owner: nothing here touches the shim,
the outbox or a turn, so no message can reach the contact from this module.
"""

import asyncio
import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

TEXT = "对方尚未回复，该跟进了"
MIN_REMIND_AFTER = 60
MAX_REMIND_AFTER = 30 * 86400
IDLE_SLEEP = 300.0
OUTGOING = ("outgoing", "self")
ANSWER = ("incoming", "outgoing", "self")


def _epoch(value):
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except (TypeError, ValueError):
        return None


def awaiting_reply(events):
    """`(seq, at)` of the latest outgoing message that no later message answered, else `None`.

    An `incoming` after it means the peer replied; a later `outgoing`/`self` supersedes it.
    """
    latest = None
    for event in events:
        if event["kind"] in OUTGOING:
            latest = (event["seq"], _epoch(event.get("at")))
        elif event["kind"] == "incoming":
            latest = None
    return latest if latest and latest[1] is not None else None


def pending(state, events):
    """True while a fired reminder still awaits the owner's attention (nothing new since it)."""
    config = state.get("followup_reminder")
    if not config or config.get("reminded_at") is None or state["terminal"]:
        return False
    return not any(event["seq"] > config["reminded_out_seq"] and event["kind"] in ANSWER for event in events)


def view(state, events):
    config = state.get("followup_reminder")
    if not config:
        return None
    return {"remind_after": config["remind_after"], "reminded_at": config.get("reminded_at_iso"),
            "pending": pending(state, events)}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat() if isinstance(epoch, (int, float)) else None


class Followup:
    """One scan loop per service, armed only while at least one mandate has a pending reminder."""

    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.task = None

    def _candidate(self, state, now):
        config = state.get("followup_reminder")
        if (not config or config.get("reminded_at") is not None or state["terminal"] or state.get("owner_retired")):
            return None
        sent = awaiting_reply(self.store.events(state["id"]))
        if sent is None:
            return None
        return sent[1] + config["remind_after"]

    def scan(self):
        """Remind every due mandate; return seconds until the next due time, or `None` if nothing is armed."""
        now = self.service.clock.now()
        next_due = None
        for state in self.store.held():
            try:
                due = self._candidate(state, now)
            except Exception:
                log.exception("delegated follow-up scan failed mandate=%s", state.get("id"))
                continue
            if due is None:
                continue
            if due <= now:
                self._remind(state["id"])
                continue
            next_due = due if next_due is None else min(next_due, due)
        return None if next_due is None else max(0.0, next_due - now)

    def _remind(self, mandate_id):
        now = self.service.clock.now()
        with self.store.transaction():
            state = self.store.get(mandate_id)
            if state is None or self._candidate(state, now) is None or self._candidate(state, now) > now:
                return
            sent = awaiting_reply(self.store.events(mandate_id))
            state["followup_reminder"].update(
                reminded_at=now, reminded_at_iso=_iso(now), reminded_out_seq=sent[0], reminded_in_seq=state["in_seq"])
            self.service._event(state, "followup_reminder", TEXT, report=False, ref="followup")
            self.store.save(state)
        self.service._changed(state)

    def configure(self, state, remind_after):
        """`None` disables; a number of seconds (re)arms a fresh single reminder."""
        if remind_after is None:
            state.pop("followup_reminder", None)
        else:
            state["followup_reminder"] = {"remind_after": remind_after, "reminded_at": None}
        # Drop a loop that is sleeping towards the previous setting; `_schedule` re-arms if needed.
        task, self.task = self.task, None
        if task is not None:
            task.cancel()

    def arm(self):
        if not self.service._started or self.task is not None:
            return
        now = self.service.clock.now()
        try:
            if not any(self._candidate(state, now) is not None for state in self.store.held()):
                return
        except Exception:
            log.exception("delegated follow-up arm failed")
            return
        self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        try:
            while self.service._started and self.task is asyncio.current_task():
                delay = self.scan()
                if delay is None:
                    return
                # A due time that just passed or a zero-delay clock still yields; never spin.
                await self.service.clock.sleep(max(min(delay, IDLE_SLEEP), 0.05))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("delegated follow-up worker failed")
        finally:
            if self.task is asyncio.current_task():
                self.task = None

    async def close(self):
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
