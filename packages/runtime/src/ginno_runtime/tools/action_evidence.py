"""Trusted side channel for action receipts. Never parse tool content for evidence."""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ActionEvidence:
    dispatched: bool | None
    verified: bool | None
    code: str
    foreground_changed: bool | None = None

    def with_foreground(self, result: dict) -> ActionEvidence:
        sampled = result.get("foregroundChanged")
        return replace(self, foreground_changed=sampled) if type(sampled) is bool else self

    def public(self) -> dict:
        data = dict(dispatched=self.dispatched, verified=self.verified, code=self.code)
        if type(self.foreground_changed) is bool:
            data["foregroundChanged"] = self.foreground_changed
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
                return item.with_foreground(data).public()
    return {}


def message_evidence(message) -> dict:
    artifact = getattr(message, "artifact", None)
    if isinstance(artifact, dict):
        return public_evidence(artifact.get("ginno_action"))
    return {}
