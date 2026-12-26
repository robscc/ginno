"""Process-local reducer provenance. Never proof of unchanged message bytes."""

from __future__ import annotations

from typing import NamedTuple

from langchain_core.messages import BaseMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages


class Revision(NamedTuple):
    scope: object
    version: object


class _Sequence(list):
    # No references to ancestors or messages beyond this list. JsonPlus encodes
    # only list elements. Copy/pickle and replay deliberately lose provenance.
    __slots__ = ("revision", "changes")
    revision: Revision
    changes: tuple[tuple[Revision, str], ...]

    def __reduce__(self):
        return list, (list(self),)


def revision(messages) -> Revision | None:
    return getattr(messages, "revision", None) if type(messages) is _Sequence else None


def changes_since(messages, parent: Revision | None) -> tuple[str, ...]:
    current = revision(messages)
    if not current or not parent or current.scope is not parent.scope:
        return ("UNKNOWN",)
    if current == parent:
        return ()
    for index, (before, _) in enumerate(messages.changes):
        if before == parent:
            return tuple(op for _, op in messages.changes[index:])
    return ("UNKNOWN",)


def _classify(left, right, merged):
    if not isinstance(left, list):
        return "UNKNOWN"
    updates = right if isinstance(right, list) else [right]
    if not all(isinstance(m, BaseMessage) for m in updates):
        return "UNKNOWN"
    removed = [m for m in updates if isinstance(m, RemoveMessage)]
    if any(m.id == REMOVE_ALL_MESSAGES for m in removed):
        return "RESET"
    if removed:
        return "DELETE" if len(removed) == len(updates) else "REBUILD"
    # Official merge only appends or replaces in this case. Duplicate ids
    # within a batch also count as replacements, even for identical objects.
    return "APPEND" if len(merged) == len(left) + len(updates) else "REPLACE"


def tracked_add_messages(left, right):
    merged = _Sequence(add_messages(left, right))
    before = revision(left) or Revision(object(), object())
    merged.revision = Revision(before.scope, object())
    prior = left.changes if revision(left) else ()
    merged.changes = (*prior[-15:], (before, _classify(left, right, merged)))
    return merged
