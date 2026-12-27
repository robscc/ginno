"""Shared constants, errors and record helpers for the delegated-chat coordinator.

Split out of ``coordinator.py`` (structural refactor, no behavior change). Every
name here is re-exported from ``ginno_runtime.delegated_chat.coordinator`` so
existing callers and tests keep importing it from there.
"""

import asyncio
import hashlib
import json
import logging
import math
import time
from datetime import datetime, timezone
from uuid import uuid4

from . import followup

logger = logging.getLogger("ginno_runtime.delegated_chat.coordinator")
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
