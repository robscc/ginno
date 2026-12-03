import sqlite3

import pytest

from ginno_runtime.delegated_chat import DelegatedChatStore

pytestmark = pytest.mark.unit


def mandate(key):
    return {"id": key, "project_slug": "project", "session_id": "session", "instance_id": "shim",
            "binding_ref": "account:chat", "cursor": 0, "terminal": None, "active_send": None}


def test_binding_uniqueness_retains_terminal_dispatch_until_reconciled(tmp_path):
    store = DelegatedChatStore(tmp_path / "store.sqlite3")
    try:
        first, second = mandate("first"), mandate("second")
        with store.transaction():
            store.insert(first)
        with pytest.raises(sqlite3.IntegrityError), store.transaction():
            store.insert(second)
        with store.transaction():
            first.update(terminal="finished", active_send="possibly-sent")
            store.save(first)
        with pytest.raises(sqlite3.IntegrityError), store.transaction():
            store.insert(second)
        with store.transaction():
            first["active_send"] = None
            store.save(first)
            store.insert(second)
        assert store.bound("shim", "account:chat") == second
        assert store.list("project", "session") == [first, second]
    finally:
        store.close()


def test_inbox_draft_and_journal_updates_rollback_together(tmp_path):
    store = DelegatedChatStore(tmp_path / "store.sqlite3")
    state = mandate("first")
    frame = {"event_id": "one", "cursor": 1}
    try:
        with store.transaction():
            store.insert(state)
        with pytest.raises(RuntimeError, match="abort"), store.transaction():
            store.record_frame(state, frame)
            store.save(dict(state, cursor=1))
            store.event(state["id"], "incoming", "问题", external_id="one")
            store.add_draft(state["id"], {"id": "draft-one", "text": "答复"})
            raise RuntimeError("abort")
        saved = store.get(state["id"])
        assert saved["cursor"] == 0
        assert list(store.contiguous(saved)) == []
        assert not store.has_gap(saved)
        assert store.events(state["id"]) == []
        with store.transaction():
            store.record_frame(saved, frame)
            store.add_draft(state["id"], {"id": "draft-one", "text": "答复"})
        assert list(store.contiguous(saved)) == [(1, frame)]
    finally:
        store.close()
