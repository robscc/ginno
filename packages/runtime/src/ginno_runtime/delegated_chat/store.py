"""Single-runtime SQLite ledger for delegated chat.

A mandate's mutable state is a single aggregate. Its journal, protocol inbox,
request outcomes and immutable delivery envelopes have independent keys.
"""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class DelegatedChatStore:
    def __init__(self, path: str | Path):
        self.path = path
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS mandates (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, session TEXT NOT NULL,
                instance TEXT NOT NULL, binding TEXT NOT NULL, held INTEGER NOT NULL,
                value TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS held_binding ON mandates(instance, binding)
                WHERE held = 1;
            CREATE INDEX IF NOT EXISTS owner_mandates ON mandates(project, session);
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, mandate TEXT NOT NULL, value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS mandate_events ON events(mandate, seq);
            CREATE TABLE IF NOT EXISTS inbox (
                instance TEXT NOT NULL, binding TEXT NOT NULL, event_id TEXT NOT NULL,
                mandate TEXT NOT NULL, cursor INTEGER NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY(instance, binding, event_id), UNIQUE(mandate, binding, cursor)
            );
            CREATE TABLE IF NOT EXISTS requests (
                namespace TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                result TEXT NOT NULL, PRIMARY KEY(namespace, id)
            );
            CREATE TABLE IF NOT EXISTS profiles (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, mandate TEXT NOT NULL, value TEXT NOT NULL, approval TEXT
            );
            CREATE TABLE IF NOT EXISTS outbox (
                send_key TEXT PRIMARY KEY, mandate TEXT NOT NULL, value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS mandate_outbox ON outbox(mandate);
            CREATE TABLE IF NOT EXISTS feedback_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE,
                mandate TEXT NOT NULL, state TEXT NOT NULL, value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS feedback_mandate ON feedback_events(mandate, seq);
            CREATE INDEX IF NOT EXISTS feedback_pending ON feedback_events(state, seq);
        """)
        self._migrate_inbox()

    def _migrate_inbox(self):
        """Ledgers from before multi-contact mandates deduplicated cursors per mandate alone.

        Additional contacts of one mandate number their cursors independently, so the uniqueness
        moves to (mandate, binding, cursor). The rebuild keeps every stored frame.
        """
        unique = [row[1] for row in self.db.execute("PRAGMA index_list(inbox)") if row[3] == "u"]
        columns = [row[2] for row in self.db.execute(f"PRAGMA index_info({unique[0]})")] if len(unique) == 1 else []
        if columns == ["mandate", "cursor"]:
            with self.transaction():
                self.db.execute("ALTER TABLE inbox RENAME TO inbox_legacy")
                self.db.execute("""
                    CREATE TABLE inbox (
                        instance TEXT NOT NULL, binding TEXT NOT NULL, event_id TEXT NOT NULL,
                        mandate TEXT NOT NULL, cursor INTEGER NOT NULL, value TEXT NOT NULL,
                        PRIMARY KEY(instance, binding, event_id), UNIQUE(mandate, binding, cursor)
                    )
                """)
                self.db.execute("INSERT INTO inbox SELECT * FROM inbox_legacy")
                self.db.execute("DROP TABLE inbox_legacy")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def close(self):
        self.db.close()

    def insert(self, state):
        self.db.execute(
            "INSERT INTO mandates VALUES (?, ?, ?, ?, ?, 1, ?)",
            (state["id"], state["project_slug"], state["session_id"], state["instance_id"],
             state["binding_ref"], _encode(state)),
        )

    def save(self, state):
        # A retired owner has no remaining path to approve or verify a send.
        # Keep its immutable outbox envelope, but let a new owner acquire the binding.
        held = not state.get("owner_retired") and (not state["terminal"] or state["active_send"] is not None)
        self.db.execute("UPDATE mandates SET value=?, held=? WHERE id=?",
                        (_encode(state), held, state["id"]))

    def _one(self, sql, args):
        row = self.db.execute(sql, args).fetchone()
        return json.loads(row[0]) if row else None

    def get(self, mandate_id):
        return self._one("SELECT value FROM mandates WHERE id=?", (mandate_id,))

    def bound(self, instance, binding):
        return self._one("SELECT value FROM mandates WHERE instance=? AND binding=? AND held=1",
                         (instance, binding))

    def held(self):
        rows = self.db.execute("SELECT value FROM mandates WHERE held=1")
        return [json.loads(row[0]) for row in rows]

    def list(self, project, session):
        rows = self.db.execute("SELECT value FROM mandates WHERE project=? AND session=? ORDER BY rowid",
                               (project, session))
        return [json.loads(row[0]) for row in rows]

    def event(self, mandate, kind, text, **details):
        return self.db.execute("INSERT INTO events(mandate, value) VALUES (?, ?)",
                               (mandate, _encode({"kind": kind, "text": text, **details}))).lastrowid

    def list_project(self, project):
        """Every mandate of one project across owner sessions; unreadable rows are skipped."""
        rows = self.db.execute("SELECT value FROM mandates WHERE project=? ORDER BY rowid", (project,))
        states = []
        for (value,) in rows:
            try:
                state = json.loads(value)
            except (TypeError, ValueError):
                continue
            if isinstance(state, dict):
                states.append(state)
        return states

    def events(self, mandate, after=0):
        rows = self.db.execute("SELECT seq, value FROM events WHERE mandate=? AND seq>? ORDER BY seq",
                               (mandate, after))
        return [{"seq": seq, **json.loads(value)} for seq, value in rows]

    def add_feedback(self, mandate, key, value, state="pending"):
        return self.db.execute("INSERT OR IGNORE INTO feedback_events(key, mandate, state, value) VALUES (?, ?, ?, ?)",
                               (key, mandate, state, _encode(value))).rowcount == 1

    def update_feedback(self, key, state, value):
        self.db.execute("UPDATE feedback_events SET state=?, value=? WHERE key=?", (state, _encode(value), key))

    def feedback(self, mandate, *, states=None, limit=50, reverse=False):
        condition = " AND state IN (" + ",".join("?" for _ in states) + ")" if states else ""
        order = "DESC" if reverse else "ASC"
        rows = self.db.execute(
            f"SELECT key, state, value FROM feedback_events WHERE mandate=?{condition} ORDER BY seq {order} LIMIT ?",
            (mandate, *(states or ()), limit),
        )
        return [{**json.loads(value), "id": key, "state": state} for key, state, value in rows]

    def feedback_event(self, mandate, key):
        row = self.db.execute("SELECT state, value FROM feedback_events WHERE mandate=? AND key=?", (mandate, key)).fetchone()
        return {**json.loads(row[1]), "id": key, "state": row[0]} if row else None

    def pending_feedback(self):
        return [row[0] for row in self.db.execute(
            "SELECT DISTINCT mandate FROM feedback_events WHERE state IN ('pending', 'queued', 'running')")]

    def record_frame(self, state, frame):
        self.db.execute(
            "INSERT OR IGNORE INTO inbox VALUES (?, ?, ?, ?, ?, ?)",
            (state["instance_id"], state["binding_ref"], frame["event_id"],
             state["id"], frame["cursor"], _encode(frame)),
        )

    def contiguous(self, state):
        # Binding is part of the key: a mandate's additional contacts keep independent cursor spaces.
        rows = self.db.execute("SELECT cursor, value FROM inbox WHERE mandate=? AND binding=? AND cursor>? ORDER BY cursor",
                               (state["id"], state["binding_ref"], state["cursor"]))
        expected = state["cursor"] + 1
        for cursor, value in rows:
            if cursor != expected:
                break
            yield cursor, json.loads(value)
            expected += 1

    def has_gap(self, state):
        return self.db.execute("SELECT 1 FROM inbox WHERE mandate=? AND binding=? AND cursor>? LIMIT 1",
                               (state["id"], state["binding_ref"], state["cursor"])).fetchone() is not None

    def request(self, namespace, key):
        row = self.db.execute("SELECT fingerprint, result FROM requests WHERE namespace=? AND id=?",
                              (namespace, key)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def save_request(self, namespace, key, fingerprint, result):
        self.db.execute("INSERT INTO requests VALUES (?, ?, ?, ?)",
                        (namespace, key, fingerprint, _encode(result)))

    def profile(self, key):
        return self._one("SELECT value FROM profiles WHERE key=?", (key,))

    def save_profile(self, key, profile):
        self.db.execute("INSERT INTO profiles VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, _encode(profile)))

    def add_draft(self, mandate, draft):
        self.db.execute("INSERT INTO drafts(id, mandate, value) VALUES (?, ?, ?)",
                        (draft["id"], mandate, _encode(draft)))

    def approve_draft(self, mandate, draft, approval):
        # The insert also covers a draft persisted by an older coordinator.
        self.db.execute("INSERT INTO drafts VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE "
                        "SET approval=coalesce(drafts.approval, excluded.approval)",
                        (draft["id"], mandate, _encode(dict(draft, approved=False)), _encode(approval)))

    def delivery_statuses(self, mandate):
        # Immutable envelopes are inserted in dispatch order. A late echo only updates its row.
        return self.db.execute("SELECT send_key, json_extract(value, '$.binding_ref'), json_extract(value, '$.state') "
                               "FROM outbox WHERE mandate=? ORDER BY rowid", (mandate,))

    def delivery_by_remote(self, mandate, remote_id):
        return self._one("SELECT value FROM outbox WHERE mandate=? AND json_extract(value, '$.remote_id')=?",
                         (mandate, remote_id))

    def delivery(self, key):
        return self._one("SELECT value FROM outbox WHERE send_key=?", (key,))

    def add_delivery(self, delivery):
        self.db.execute("INSERT INTO outbox VALUES (?, ?, ?)",
                        (delivery["send_key"], delivery["mandate_id"], _encode(delivery)))

    def save_delivery(self, delivery):
        self.db.execute("UPDATE outbox SET value=? WHERE send_key=?",
                        (_encode(delivery), delivery["send_key"]))
