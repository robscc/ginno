"""Trusted side channel for action receipts. Never parse tool content for evidence."""
from __future__ import annotations

from dataclasses import dataclass, field, replace


# A diagnostic refines the outcome without changing its canonical triple.
_REASONS = frozenset((
    "USER_ACTIVE", "WINDOW_CHANGED", "STALE_SNAPSHOT", "CUA_STALE", "CUA_DENIED",
    "CUA_AUTH_REQUIRED", "APP_APPROVAL_UNAVAILABLE", "CUA_IDENTITY_UNAVAILABLE",
    "PREPARE_DENIED", "PREPARE_TIMEOUT", "PREPARE_STALE", "PREPARE_CANCELLED",
    "PREPARE_ERROR", "PREPARE_UNAVAILABLE", "PREPARE_REPLAY", "PREPARE_MOUNT_DENIED",
))


@dataclass(frozen=True)
class ActionEvidence:
    dispatched: bool | None
    verified: bool | None
    code: str
    foreground_changed: bool | None = None

    reason: str | None = field(default=None, compare=False)

    def with_reason(self, code: object) -> ActionEvidence:
        if self.dispatched is not True and isinstance(code, str) and code in _REASONS:
            return replace(self, reason=code)
        return self

    def rejection(self, error: Exception) -> ActionEvidence:
        return self.with_reason(str(error).partition(":")[0].partition(" ")[0])

    def with_foreground(self, result: dict) -> ActionEvidence:
        sampled = result.get("foregroundChanged")
        return replace(self, foreground_changed=sampled) if type(sampled) is bool else self

    def public(self) -> dict:
        data = dict(dispatched=self.dispatched, verified=self.verified, code=self.code)
        if type(self.foreground_changed) is bool:
            data["foregroundChanged"] = self.foreground_changed
        if self.reason:
            data["reason"] = self.reason
        return data


REJECTED = ActionEvidence(False, None, "REJECTED")
DISPATCHED = ActionEvidence(True, None, "DISPATCHED")
UNKNOWN = ActionEvidence(None, None, "OUTCOME_UNKNOWN")
TIMEOUT = ActionEvidence(None, None, "TIMEOUT")
VERIFIED = ActionEvidence(True, True, "VERIFIED")
MISMATCH = ActionEvidence(True, False, "VERIFY_FAILED")
UNVERIFIED = ActionEvidence(True, None, "VERIFY_UNAVAILABLE")


def public_evidence(data: object) -> dict:
    """Allow only canonical triples and an optional sampled boolean on replay."""
    if isinstance(data, dict):
        for item in (REJECTED, DISPATCHED, UNKNOWN, TIMEOUT, VERIFIED, MISMATCH, UNVERIFIED):
            if (data.get("code") == item.code and data.get("dispatched", ...) is item.dispatched
                    and data.get("verified", ...) is item.verified):
                return item.with_foreground(data).with_reason(data.get("reason")).public()
    return {}


def message_evidence(message) -> dict:
    artifact = getattr(message, "artifact", None)
    if isinstance(artifact, dict):
        return public_evidence(artifact.get("ginno_action"))
    return {}
