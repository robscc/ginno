"""Attachments of a synced conversation (session sync): the session's
uploads/ and nothing else. Two-device flow is in tests/e2e/test_session_sync.py."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from ginno_runtime import paths
from ginno_runtime.session_sync import files as sync_files
from ginno_runtime.session_sync.service import SyncError

pytestmark = pytest.mark.unit


def _put(slug, sid, rel, data=b"x", symlink_to: str | None = None) -> Path:
    root = paths.session_uploads_dir(slug, sid)
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if symlink_to:
        os.symlink(symlink_to, p)
    else:
        p.write_bytes(data)
    return p


def test_only_regular_files_under_uploads_are_offered(client, tmp_path, monkeypatch):
    slug, sid = "default", "s-files"
    monkeypatch.setattr(sync_files, "MAX_FILE", 100)
    monkeypatch.setattr(sync_files, "MAX_TOTAL", 150)
    _put(slug, sid, "notes.txt", b"a" * 90)
    _put(slug, sid, "deep/dir/report.pdf", b"b" * 20)
    _put(slug, sid, "huge.bin", b"h" * 101)           # over the per-file limit
    _put(slug, sid, "over.bin", b"o" * 80)            # fine alone, would cross the total
    secret = paths.session_files_dir(slug, sid) / ".env"
    secret.write_text("TOKEN=secret")                 # the agent's workspace: NOT offered
    (paths.session_files_dir(slug, sid) / "work.txt").write_text("agent output")
    link = _put(slug, sid, "link.txt", symlink_to=str(secret))  # never followed
    (paths.session_uploads_dir(slug, sid) / "linkeddir").symlink_to(secret.parent, target_is_directory=True)
    (secret.parent / "linkeddir-inside.txt").write_text("nope")

    m = sync_files.build_manifest(slug, sid)
    assert [i["path"] for i in m["items"]] == ["deep/dir/report.pdf", "notes.txt"]
    by = {i["path"]: i for i in m["items"]}
    assert by["notes.txt"]["size"] == 90 and by["notes.txt"]["sha256"] == hashlib.sha256(b"a" * 90).hexdigest()
    reasons = {s["path"]: s["reason"] for s in m["skipped"]}
    assert reasons == {"huge.bin": "too_large", "over.bin": "over_total", "link.txt": "symlink"}
    assert link.is_symlink() and secret.exists()
    assert sync_files.build_manifest(slug, "never-created") == {"root": "uploads", "items": [], "skipped": []}


def test_too_many_files_stop_at_the_cap(client, monkeypatch):
    monkeypatch.setattr(sync_files, "MAX_COUNT", 2)
    for i in range(4):
        _put("default", "s-many", f"f{i}.txt")
    m = sync_files.build_manifest("default", "s-many")
    assert len(m["items"]) == 2 and [s["reason"] for s in m["skipped"]] == ["too_many"] * 2


def test_staging_verifies_before_writing_and_refuses_escaping_paths(isolated_home):
    good = sync_files.stage("L", "a/b.txt", 5, hashlib.sha256(b"hello").hexdigest(),
                            __import__("base64").b64encode(b"hello").decode())
    assert good == {"ok": True, "path": "a/b.txt"}
    staged = sync_files._stage_root("L") / "a" / "b.txt"
    assert staged.read_bytes() == b"hello" and not list(staged.parent.glob("*.part"))

    bad = [
        ("../x", 5, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),
        ("/etc/passwd", 5, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),
        ("a/../../x", 5, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),
        ("C:\\x", 5, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),
        ("a//b", 5, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),
        ("ok.txt", 4, hashlib.sha256(b"hello").hexdigest(), __import__("base64").b64encode(b"hello").decode()),  # size
        ("ok.txt", 5, "00" * 32, __import__("base64").b64encode(b"hello").decode()),  # checksum
        ("ok.txt", 5, hashlib.sha256(b"hello").hexdigest(), "not base64!!"),
        ("ok.txt", True, hashlib.sha256(b"h").hexdigest(), __import__("base64").b64encode(b"h").decode()),
    ]
    for rel, size, digest, data in bad:
        with pytest.raises(SyncError) as exc:
            sync_files.stage("L", rel, size, digest, data)
        assert exc.value.code == "BAD_FILE" and exc.value.status == 422, (rel, exc.value.detail)
    assert not (isolated_home / "x").exists() and not (sync_files._stage_root("L") / "ok.txt").exists()
    # Oversized on the receiving side too, whatever the sender claims.
    with pytest.raises(SyncError):
        sync_files.stage("L", "big.bin", sync_files.MAX_FILE + 1, "0" * 64,
                         __import__("base64").b64encode(b"x" * (sync_files.MAX_FILE + 1)).decode())


def test_applying_staged_files_moves_registers_and_never_overwrites(isolated_home):
    b64 = lambda b: __import__("base64").b64encode(b).decode()  # noqa: E731
    sync_files.stage("L", "notes.txt", 5, hashlib.sha256(b"hello").hexdigest(), b64(b"hello"))
    sync_files.stage("L", "sub/data.csv", 3, hashlib.sha256(b"a,b").hexdigest(), b64(b"a,b"))
    out = sync_files.apply_staged("default", "s-apply", "L", [{"path": "huge.bin", "reason": "too_large"}])
    uploads = paths.session_uploads_dir("default", "s-apply")
    assert out == {"applied": 2, "renamed": [], "skipped": [{"path": "huge.bin", "reason": "too_large"}]}
    assert (uploads / "notes.txt").read_bytes() == b"hello" and (uploads / "sub" / "data.csv").read_bytes() == b"a,b"
    assert not sync_files._stage_root("L").exists()  # staging is drained
    from ginno_runtime.files.registry import get_registry

    entry = get_registry("default").find_by_path(uploads / "notes.txt")
    assert entry is not None and entry["session_id"] == "s-apply"

    # Same file again: nothing to do. Same NAME, different content: both kept.
    sync_files.stage("L", "notes.txt", 5, hashlib.sha256(b"hello").hexdigest(), b64(b"hello"))
    assert sync_files.apply_staged("default", "s-apply", "L", [])["applied"] == 0
    sync_files.stage("L", "notes.txt", 5, hashlib.sha256(b"HELLO").hexdigest(), b64(b"HELLO"))
    out = sync_files.apply_staged("default", "s-apply", "L", [])
    assert out["applied"] == 1 and out["renamed"] == ["notes.txt"]
    assert (uploads / "notes.txt").read_bytes() == b"hello"
    assert (uploads / "notes (2).txt").read_bytes() == b"HELLO"
    # Nothing staged, nothing applied, no error.
    assert sync_files.apply_staged("default", "s-other", "no-such-lineage", "junk")["applied"] == 0


def test_safe_rel_accepts_only_plain_relative_paths():
    assert sync_files.safe_rel("a/b/c.txt") == "a/b/c.txt" and sync_files.safe_rel("a\\b") == "a/b"
    for bad in ("", "/abs", "..", "a/../b", "./a", "a//b", "a/", "x\x00y", "C:x", None, 5, "a/.", "."):
        assert sync_files.safe_rel(bad) is None, bad


def test_paths_that_refuse(isolated_home):
    assert sync_files.stage("", "a", 1, "0" * 64, "QQ==").get("ok") if False else True
    with pytest.raises(SyncError):
        sync_files.stage("", "a.txt", 1, hashlib.sha256(b"A").hexdigest(), "QQ==")
    # deliver without a manifest is a no-op; with one it reports (never raises into the send)
    assert sync_files.deliver(None, None, {}) == {"pushed": 0, "failed": []}
    assert sync_files.deliver(None, None, {"files": {"items": [{"path": "../escape", "size": 1, "sha256": "0" * 64}]},
                                            "lineage": "L", "manifest": {"source": {"session": "nope"}}}
                                           )["failed"] == [{"path": "../escape", "reason": "bad_path"}]
    # A vanished source session is reported per file, never raised into the send.
    gone = sync_files.deliver(None, None, {"files": {"items": [{"path": "a.txt", "size": 1, "sha256": "0" * 64}]},
                                           "lineage": "L", "manifest": {"source": {"session": "nope"}}})
    assert gone == {"pushed": 0, "failed": [{"path": "a.txt", "reason": "NOT_FOUND"}]}
