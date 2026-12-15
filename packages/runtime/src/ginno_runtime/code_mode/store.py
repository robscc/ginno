"""Private Code Mode ledger. All state transitions use short SQLite transactions."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import uuid4

from ginno_runtime import paths

from .monty_worker import ENGINE_TAG

APPROVAL_TTL = 24 * 60 * 60
MAX_SNAPSHOT = 16 * 1024 * 1024

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cm_session (
    session_id TEXT PRIMARY KEY, generation TEXT NOT NULL, scope_hash TEXT NOT NULL,
    engine_tag TEXT NOT NULL, idle BLOB, idle_digest TEXT
);
CREATE TABLE IF NOT EXISTS cm_run (
    run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES cm_session ON DELETE CASCADE,
    assistant_message_id TEXT NOT NULL, outer_call_id TEXT NOT NULL, origin_turn_id TEXT NOT NULL,
    code TEXT NOT NULL, effective_code TEXT NOT NULL, generation TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'running', status TEXT NOT NULL DEFAULT 'running',
    revision INTEGER NOT NULL DEFAULT 1, inner_count INTEGER NOT NULL DEFAULT 0,
    active_s REAL NOT NULL DEFAULT 0, timeout_s INTEGER NOT NULL,
    suspended BLOB, suspended_digest TEXT, content TEXT,
    UNIQUE(session_id, assistant_message_id, outer_call_id)
);
CREATE INDEX IF NOT EXISTS cm_run_history ON cm_run(session_id, outer_call_id);
CREATE TABLE IF NOT EXISTS cm_step (
    run_id TEXT NOT NULL REFERENCES cm_run ON DELETE CASCADE, sequence INTEGER NOT NULL,
    name TEXT NOT NULL, status TEXT NOT NULL, vm_call_id INTEGER,
    request_hash TEXT NOT NULL, effective_hash TEXT NOT NULL, target_hash TEXT, args TEXT,
    args_preview TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}', receipt TEXT,
    PRIMARY KEY (run_id, sequence)
);
CREATE TABLE IF NOT EXISTS cm_approval (
    approval_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    generation TEXT NOT NULL, args_hash TEXT NOT NULL,
    expires_at REAL NOT NULL, decision TEXT,
    UNIQUE (run_id, sequence),
    FOREIGN KEY (run_id, sequence) REFERENCES cm_step ON DELETE CASCADE
);
"""


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def fingerprint(value: bytes) -> str:
    return sha256(value).hexdigest()


def args_hash(args: dict) -> str:
    return fingerprint(json.dumps(args, sort_keys=True, allow_nan=False).encode())


def safe_snapshot(blob: bytes | None, digest: str | None) -> bytes | None:
    if blob is not None and (len(blob) > MAX_SNAPSHOT or fingerprint(blob) != digest):
        raise ValueError("Invalid Code Mode snapshot")
    return blob


def _state_dir(project_slug: str) -> Path:
    if not project_slug or project_slug in (".", "..") or Path(project_slug).name != project_slug:
        raise ValueError("Invalid Code Mode project slug")
    return paths.project_dir(project_slug) / paths.CODE_MODE_STATE_DIR


def private_dir(project_slug: str) -> Path:
    directory = _state_dir(project_slug)
    expected = paths.home().resolve() / "projects" / project_slug / paths.CODE_MODE_STATE_DIR
    if directory.parent.resolve() != expected.parent:
        raise OSError("Invalid Code Mode project directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or directory.resolve() != expected
    ):
        raise OSError("Invalid Code Mode state directory")
    directory.chmod(0o700)
    return directory


def private_fd(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("Invalid Code Mode state file")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def connection(project_slug: str, *, create: bool = False, write: bool = False) -> Iterator:
    path = _state_dir(project_slug) / "state.sqlite3"
    if not create and not path.exists():
        yield None
        return
    private_dir(project_slug)
    os.close(private_fd(path))
    db = sqlite3.connect(path, isolation_level=None, timeout=3)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        if write:
            db.execute("PRAGMA secure_delete = ON")
        if create:
            db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


# The sequence-zero step records the outer permission/hook decision. Its status
# survives settlement and distinguishes historical hook results from pure cells.
_PURE_PYTHON = """CASE WHEN status = 'success' AND inner_count = 0 THEN NOT EXISTS (
    SELECT 1 FROM cm_step WHERE cm_step.run_id = cm_run.run_id AND sequence = 0 AND status = 'takeover'
) ELSE 0 END AS pure_python"""


def _header(run) -> dict:
    return {
        "runId": run["run_id"],
        "revision": run["revision"],
        "innerCount": run["inner_count"],
        "detailAvailable": True,
        "status": run["status"],
        **({"purePython": True} if run["pure_python"] else {}),
    }


def terminal(run) -> dict:
    return {
        "phase": "terminal",
        "run_id": run["run_id"],
        "content": run["content"],
        "status": "success" if run["status"] == "success" else "error",
        "header": _header(run),
    }


def step_detail(run, step) -> dict:
    from ..tools.action_evidence import REJECTED, UNKNOWN, public_evidence

    stored = json.loads(step["details"])
    fields = (
        "outputPreview",
        "previewTruncated",
        "dataPartial",
        "exitCode",
        "timedOut",
        "stdoutPreview",
        "stderrPreview",
    )
    public = {field: stored[field] for field in fields if field in stored}
    if evidence := public_evidence(stored.get("evidence")):
        public["evidence"] = evidence
    elif step["name"] == "write_file" and step["status"] == "unknown":
        # A host crash may leave no receipt. Never infer success from the current file.
        public["evidence"] = UNKNOWN.public()
    elif step["name"] == "write_file" and step["status"] == "denied":
        public["evidence"] = REJECTED.public()
    if isinstance(diff := stored.get("diff"), dict):
        public["diff"] = {
            key: diff[key]
            for key in ("op", "path", "text", "added", "removed", "truncated")
            if key in diff
        }
    return {
        "innerCallId": f"{run['run_id']}/{step['sequence']}",
        "sequence": step["sequence"],
        "name": step["name"],
        "status": step["status"],
        "argsPreview": step["args_preview"],
        **public,
    }


def approval_payload(run, step, gate) -> dict:
    return {
        "kind": "permission_request",
        "tool": step["name"],
        "args": json.loads(step["args"]),
        "runId": run["run_id"],
        "parentToolCallId": run["outer_call_id"],
        "innerCallId": f"{run['run_id']}/{step['sequence']}",
        "approvalId": gate["approval_id"],
    }


def resolve_approval(project_slug: str, session_id: str, payload: dict) -> tuple[str, float | None]:
    """Atomically inspect or answer the exact gate, including a terminal run awaiting graph resume."""
    decision = payload.get("decision")
    run_id, approval_id = payload.get("runId"), payload.get("approvalId")
    if decision not in (None, "allow", "deny") or not isinstance(run_id, str) or not isinstance(approval_id, str):
        return "stale", None
    with connection(project_slug, write=True) as db:
        if db is None:
            return "stale", None
        gate = db.execute(
            """
            SELECT a.*, r.outer_call_id, r.phase FROM cm_approval a
            JOIN cm_run r USING (run_id) JOIN cm_session c USING (session_id)
            JOIN cm_step s ON s.run_id = a.run_id AND s.sequence = a.sequence
            WHERE a.approval_id = ? AND r.run_id = ? AND r.session_id = ?
              AND (r.phase = 'terminal' OR (r.phase = 'waiting_approval' AND s.status = 'waiting_approval'
                   AND a.generation = r.generation AND r.generation = c.generation
                   AND a.args_hash = s.effective_hash))
            """, (approval_id, run_id, session_id),
        ).fetchone()
        if (gate is None or payload.get("parentToolCallId") != gate["outer_call_id"]
                or payload.get("innerCallId") != f"{run_id}/{gate['sequence']}"):
            return "stale", None
        if gate["phase"] == "terminal":
            return "terminal", None
        if gate["decision"] is not None:
            return gate["decision"], None  # A timely decision survives a late reconnect.
        if gate["expires_at"] <= time.time():
            Ledger(project_slug, session_id, run_id).finish(db, error_content("approval_expired"), "error")
            return "terminal", None
        if decision is None:
            return "waiting", gate["expires_at"]
        db.execute("UPDATE cm_approval SET decision = ? WHERE approval_id = ?", (decision, approval_id))
        return decision, None


def accept_approval(project_slug: str, session_id: str, payload: dict) -> bool:
    decision = payload.get("decision")
    return decision in ("allow", "deny") and resolve_approval(project_slug, session_id, payload)[0] == decision


def run_details(project_slug: str, session_id: str, run_id: str) -> dict | None:
    with connection(project_slug) as db:
        if db is None:
            return None
        run = db.execute(
            f"SELECT *, {_PURE_PYTHON} FROM cm_run WHERE session_id = ? AND run_id = ?",
            (session_id, run_id),
        ).fetchone()
        if run is None:
            return None
        steps = db.execute(
            "SELECT * FROM cm_step WHERE run_id = ? AND sequence > 0 ORDER BY sequence", (run_id,)
        )
        result = {
            **_header(run),
            "parentToolCallId": run["outer_call_id"],
            "code": run["code"],
            "innerCalls": [step_detail(run, step) for step in steps],
        }
        if run["effective_code"] != run["code"]:
            result["effectiveCode"] = run["effective_code"]
        if run["phase"] == "terminal":
            result["result" if run["status"] == "success" else "error"] = run["content"]
        return result


def run_headers(
    project_slug: str, session_id: str, outer_call_ids: Iterable[str]
) -> dict[str, dict]:
    ids = list(dict.fromkeys(outer_call_ids))
    if not ids:
        return {}
    headers = {}
    with connection(project_slug) as db:
        if db is None:
            return headers
        for offset in range(0, len(ids), 500):
            batch = ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in batch)
            for run in db.execute(
                f"""
                SELECT run_id, outer_call_id, revision, inner_count, status, {_PURE_PYTHON} FROM cm_run
                WHERE session_id = ? AND outer_call_id IN ({placeholders}) ORDER BY rowid
            """,
                (session_id, *batch),
            ):
                headers[run["outer_call_id"]] = _header(run)
    return headers


def delete_session_runs(project_slug: str, session_id: str) -> None:
    with connection(project_slug, write=True) as db:
        if db is not None:
            db.execute("DELETE FROM cm_session WHERE session_id = ?", (session_id,))
    from .runner import _cancel_active

    _cancel_active(project_slug, session_id)


def cancel_pending_run(project_slug: str, session_id: str, run_id: str) -> bool:
    """Revoke a parked run when its graph interrupt is discarded by Stop."""
    ledger = Ledger(project_slug, session_id, run_id)
    with connection(project_slug, write=True) as db:
        run = ledger.current(db) if db else None
        if run is None or run["phase"] != "waiting_approval":
            return False
        ledger.finish(db, error_content("cancelled"), "error")
        return True


def _retire_generation(db, session_id: str, code: str) -> None:
    db.execute(
        """
        UPDATE cm_step SET status = CASE WHEN status IN ('consulting', 'executing') THEN 'unknown'
                                         WHEN status IN ('ok', 'denied', 'failed', 'unknown') THEN status
                                         ELSE 'stopped' END,
            args = NULL, receipt = NULL
        WHERE run_id IN (SELECT run_id FROM cm_run WHERE session_id = ? AND phase != 'terminal')
    """,
        (session_id,),
    )
    db.execute(
        """
        UPDATE cm_run SET phase = 'terminal', status = 'error', revision = revision + 1,
            content = CASE WHEN EXISTS (SELECT 1 FROM cm_step s WHERE s.run_id = cm_run.run_id
                                         AND s.status = 'unknown') THEN ? ELSE ? END,
            suspended = NULL, suspended_digest = NULL
        WHERE session_id = ? AND phase != 'terminal'
    """,
        (error_content("execution_uncertain"), error_content(code), session_id),
    )
    db.execute(
        "UPDATE cm_session SET idle = NULL, idle_digest = NULL WHERE session_id = ?", (session_id,)
    )


_ERRORS = {
    "executor_unavailable": "The pinned Code Mode worker is unavailable. Saved variables and pending approvals were invalidated.",
    "execution_uncertain": "A host operation may have run. Verify the target file or command outcome before taking further action.",
    "scope_changed": "Code Mode authorization changed and saved variables were reset. Reload only currently permitted data.",
    "snapshot_incompatible": "The saved interpreter state is incompatible. Variables were reset.",
    "session_busy": "This session already has a Code Mode cell awaiting completion.",
    "approval_expired": "Approval expired before this operation could run.",
    "cancelled": "Code Mode execution was stopped.",
}


def error_content(code: str, message: str | None = None) -> str:
    return encode({"error": code, "message": message or _ERRORS.get(code, code)})


class Ledger:
    def __init__(self, project_slug: str, session_id: str, run_id: str):
        self.project_slug = project_slug
        self.session_id = session_id
        self.run_id = run_id

    def open_run(
        self, assistant_id, outer_id, turn_id, code, effective_code, scope_hash, timeout_s=120, *, authority_hash=None
    ):
        scope_key = f"{scope_hash}:{authority_hash}" if authority_hash is not None else scope_hash
        with connection(self.project_slug, create=True, write=True) as db:
            session = db.execute(
                "SELECT * FROM cm_session WHERE session_id = ?", (self.session_id,)
            ).fetchone()
            reset = None
            if session is None:
                db.execute(
                    "INSERT INTO cm_session(session_id, generation, scope_hash, engine_tag) VALUES (?, ?, ?, ?)",
                    (self.session_id, uuid4().hex, scope_key, ENGINE_TAG),
                )
            else:
                old_scope, _, old_authority = session["scope_hash"].partition(":")
                same_engine = session["engine_tag"] == ENGINE_TAG
                if old_scope != scope_hash or not same_engine:
                    reset = "scope_changed" if old_scope != scope_hash else "snapshot_incompatible"
                    _retire_generation(db, self.session_id, reset)
                    db.execute(
                        "UPDATE cm_session SET generation = ?, scope_hash = ?, engine_tag = ? WHERE session_id = ?",
                        (uuid4().hex, scope_key, ENGINE_TAG, self.session_id),
                    )
                    # A task environment change retires the heap and pending approvals.
                    # A new invocation can start empty under the same authorization.
                    if same_engine and authority_hash is not None and old_authority == authority_hash:
                        reset = None
                elif authority_hash is not None and not old_authority:
                    # Backfill the split key of a legacy row with the same full scope.
                    db.execute("UPDATE cm_session SET scope_hash = ? WHERE session_id = ?", (scope_key, self.session_id))
            session = db.execute(
                "SELECT * FROM cm_session WHERE session_id = ?", (self.session_id,)
            ).fetchone()
            run = self.current(db)
            if run is None:
                # The driver holds the interprocess session lock throughout execution.
                # Only parked approvals legitimately outlive it. A new call supersedes
                # an abandoned running cell; a retry of the original ID resumes above.
                for orphan in db.execute(
                    "SELECT run_id FROM cm_run WHERE session_id = ? AND phase = 'running'",
                    (self.session_id,),
                ).fetchall():
                    Ledger(self.project_slug, self.session_id, orphan["run_id"]).finish(
                        db, error_content("cancelled"), "error"
                    )
                expired = db.execute(
                    """
                    SELECT r.run_id FROM cm_run r JOIN cm_approval a USING (run_id)
                    JOIN cm_step s ON s.run_id = a.run_id AND s.sequence = a.sequence
                    WHERE r.session_id = ? AND r.phase = 'waiting_approval'
                      AND s.status = 'waiting_approval' AND a.decision IS NULL AND a.expires_at <= ?
                """,
                    (self.session_id, time.time()),
                ).fetchone()
                if expired:
                    expired_ledger = Ledger(self.project_slug, self.session_id, expired["run_id"])
                    expired_ledger.finish(db, error_content("approval_expired"), "error")
                busy = db.execute(
                    "SELECT 1 FROM cm_run WHERE session_id = ? AND phase != 'terminal'",
                    (self.session_id,),
                ).fetchone()
                db.execute(
                    """
                    INSERT INTO cm_run(run_id,session_id,assistant_message_id,outer_call_id,origin_turn_id,
                                       code,effective_code,generation,timeout_s) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                    (
                        self.run_id,
                        self.session_id,
                        assistant_id,
                        outer_id,
                        turn_id,
                        code,
                        effective_code,
                        session["generation"],
                        timeout_s,
                    ),
                )
                # Surface a reset once before accepting another cell against the empty heap.
                if busy or reset:
                    self.finish(db, error_content("session_busy" if busy else reset), "error")
                run = self.current(db)
            return run, session

    def disable(self):
        with connection(self.project_slug, write=True) as db:
            if db is None:
                return None
            _retire_generation(db, self.session_id, "executor_unavailable")
            db.execute(
                "UPDATE cm_session SET generation = ? WHERE session_id = ?",
                (uuid4().hex, self.session_id),
            )
            return self.current(db)

    def current(self, db):
        return db.execute(
            f"SELECT *, {_PURE_PYTHON} FROM cm_run WHERE run_id = ? AND session_id = ?",
            (self.run_id, self.session_id),
        ).fetchone()

    @contextmanager
    def mutate(self):
        with connection(self.project_slug, write=True) as db:
            run = self.current(db) if db else None
            if run is None or run["phase"] == "terminal":
                raise RuntimeError("Code Mode run no longer active")
            yield db, run

    def update(self, db, **columns):
        fields = ",".join(f"{key} = ?" for key in columns)
        db.execute(
            f"UPDATE cm_run SET {fields}, revision = revision + 1 WHERE run_id = ?",
            (*columns.values(), self.run_id),
        )
        return self.current(db)

    def step(self, db, sequence):
        return db.execute(
            "SELECT * FROM cm_step WHERE run_id = ? AND sequence = ?", (self.run_id, sequence)
        ).fetchone()

    def set_step(self, db, sequence, **columns):
        fields = ",".join(f"{key} = ?" for key in columns)
        db.execute(
            f"UPDATE cm_step SET {fields} WHERE run_id = ? AND sequence = ?",
            (*columns.values(), self.run_id, sequence),
        )
        return self.step(db, sequence)

    def finish(self, db, content, status, *, idle=None):
        if db.execute(
            "SELECT 1 FROM cm_step WHERE run_id = ? AND status IN ('consulting','executing')",
            (self.run_id,),
        ).fetchone():
            content, status = error_content("execution_uncertain"), "error"
        if idle is not None:
            db.execute(
                "UPDATE cm_session SET idle = ?, idle_digest = ? WHERE session_id = ?",
                (idle, fingerprint(idle), self.session_id),
            )
        db.execute(
            """
            UPDATE cm_step SET args = NULL, receipt = NULL,
                status = CASE WHEN status IN ('consulting', 'executing') THEN 'unknown'
                              WHEN status IN ('requested', 'authorized', 'waiting_approval') THEN 'stopped'
                              ELSE status END WHERE run_id = ?
        """,
            (self.run_id,),
        )
        return self.update(
            db,
            phase="terminal",
            status=status,
            content=content,
            suspended=None,
            suspended_digest=None,
        )
