import json
import os
import stat

import pytest

from ginno_runtime import paths, subagent_exchange as ex

pytestmark = pytest.mark.unit
ERROR = (OSError, ex.ExchangeError)


@pytest.fixture
def parent(tmp_path):
    assert paths.home() == tmp_path.resolve()
    root = paths.session_files_dir("sandbox", "parent")
    root.mkdir(parents=True, exist_ok=True)
    (root / "private").write_text("private")
    (root / "data").mkdir()
    (root / "data/a").write_text("original")
    return root


def prepare(attempt="try1", child="child", **kwargs):
    return ex.prepare(
        slug="sandbox",
        parent_session_id="parent",
        child_session_id=child,
        attempt_id=attempt,
        **kwargs,
    )


def test_snapshot_and_delivery(parent):
    a = prepare(inputs=["data/a"], plan_id="p", item_id="i")
    snapshot = a.input_dir / "data/a"
    assert not snapshot.samefile(parent / "data/a")
    (parent / "data/a").write_text("new")
    assert snapshot.read_text() == "original"
    for node in (snapshot, snapshot.parent, a.input_dir):
        assert not stat.S_IMODE(node.stat().st_mode) & 0o222
    assert not (a.input_dir / "private").exists()
    (a.child / "secret").write_text("secret")
    (a.output_dir / "deep").mkdir()
    result = a.output_dir / "deep/result"
    result.write_text("ok")
    d = ex.collect(a, success=True)
    result.write_text("changed")
    assert [f.path for f in ex.verify(d)] == ["deep/result"]
    assert d.manifest_path == parent / "collaboration/plan-p/item-i/try1/manifest.json"
    assert json.loads(d.manifest_path.read_text())["files"][0]["size"] == 2
    b = prepare("try2", "next", dependencies=[(d, "deep/result")])
    assert (b.input_dir / "deep/result").read_text() == "ok"
    assert not (b.input_dir / "data/a").exists()
    with pytest.raises(ex.ExchangeError):
        prepare("try3", dependencies=[(d, "secret")])
    with pytest.raises(ex.ExchangeError):
        prepare("try4", inputs=[str(d.manifest_path.relative_to(parent))])
    with pytest.raises(ex.ExchangeError):
        ex.prepare(
            slug="sandbox",
            parent_session_id="other",
            child_session_id="next",
            attempt_id="x",
            dependencies=[(d, "deep/result")],
        )


@pytest.mark.parametrize(
    "name", ["", "..", "../private", "/tmp/a", "a//b", "a/../b", "a/./b", "a\\b", "C:/x", "a\0b"]
)
def test_paths(parent, name):
    for kwargs in ({"inputs": [name]}, {"expected_outputs": [{"path": name}]}):
        with pytest.raises(ex.ExchangeError):
            prepare(**kwargs)
    with pytest.raises(ex.ExchangeError):
        prepare(name)


@pytest.mark.parametrize("kind", ["symlink", "dirlink", "hardlink", "fifo"])
@pytest.mark.parametrize("direction", ["input", "auto", "expected"])
def test_unsafe(parent, kind, direction):
    if direction == "input":
        root = parent
    else:
        a = prepare(
            expected_outputs=[{"path": "bad/x", "required": False}]
            if direction == "expected"
            else None
        )
        root = a.output_dir
    bad = root / "bad"
    if kind == "dirlink":
        bad.symlink_to(parent / "data")
    else:
        bad.mkdir()
        leaf = bad / "x"
        if kind == "symlink":
            leaf.symlink_to(parent / "private")
        elif kind == "hardlink":
            os.link(parent / "private", leaf)
        else:
            os.mkfifo(leaf)
    with pytest.raises(ERROR):
        if direction == "input":
            prepare(inputs=["bad/x"])
        else:
            ex.collect(a, success=True)
    assert not (parent / "collaboration").exists()


@pytest.mark.parametrize("where", ["parent", "child", "output_dir", "input_dir"])
def test_replaced_directory(parent, where):
    a = prepare()
    root = getattr(a, where)
    root.rename(root.with_name("moved"))
    root.mkdir()
    with pytest.raises(ERROR):
        ex.collect(a, success=True)


def test_redirect_destination(parent, tmp_path):
    a = prepare()
    outside = tmp_path / "outside"
    outside.mkdir()
    (parent / "collaboration").symlink_to(outside)
    with pytest.raises(OSError):
        ex.collect(a, success=True)
    assert not list(outside.iterdir())


def test_expected(parent):
    a = prepare(
        expected_outputs=[{"path": "ok", "required": True}, {"path": "missing", "required": False}]
    )
    (a.output_dir / "ok").write_text("result")
    (a.output_dir / "extra").write_text("ignore")
    assert [f.path for f in ex.verify(ex.collect(a, success=True))] == ["ok"]
    b = prepare("empty", expected_outputs=[])
    (b.output_dir / "extra").write_text("ignore")
    assert ex.verify(ex.collect(b, success=True)) == ()


@pytest.mark.parametrize("mode", ["failed", "missing", "empty", "tampered"])
def test_failure_consumes_attempt(parent, mode):
    a = prepare(inputs=["data/a"], expected_outputs=[{"path": "ok"}])
    if mode != "missing":
        (a.output_dir / "ok").write_text("" if mode == "empty" else "ok")
    if mode == "tampered":
        snap = a.input_dir / "data/a"
        snap.chmod(0o600)
        snap.write_text("modified")
    if mode == "failed":
        assert ex.collect(a, success=False) is None
    else:
        with pytest.raises(ERROR):
            ex.collect(a, success=True)
    with pytest.raises(ex.ExchangeError, match="already collected"):
        ex.collect(a, success=True)
    with pytest.raises(FileExistsError):
        prepare()
    assert not a.destination.exists()
    assert ex.verify(ex.collect(prepare("retry"), success=True)) == ()


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_TOTAL_BYTES", "MAX_FILES"])
def test_limits(parent, monkeypatch, limit):
    monkeypatch.setattr(ex, limit, 1 if limit == "MAX_FILES" else 3)
    with pytest.raises(ex.ExchangeError):
        prepare(inputs=["private", "data/a"])
    a = prepare("next")
    for name in ["x", "y"]:
        (a.output_dir / name).write_text("abcd" if limit == "MAX_FILE_BYTES" else "ab")
    with pytest.raises(ex.ExchangeError):
        ex.collect(a, success=True)
    assert not a.destination.exists()


def test_conflicts(parent):
    for names in [["x", "X"], ["x", "x/y"], ["x", "x"]]:
        with pytest.raises(ex.ExchangeError):
            prepare(inputs=names)
    with pytest.raises(ex.ExchangeError):
        prepare(child="parent")
    a = prepare(item_id="i")
    d = ex.collect(a, success=True)
    with pytest.raises(ex.ExchangeError, match="already collected"):
        ex.collect(a, success=True)
    b = prepare(child="other", item_id="i")
    with pytest.raises(FileExistsError):
        ex.collect(b, success=True)
    assert ex.verify(d) == ()


@pytest.mark.parametrize("name", ["manifest.json", "files/result"])
def test_tamper(parent, name):
    a = prepare()
    (a.output_dir / "result").write_text("ok")
    d = ex.collect(a, success=True)
    target = a.destination / name
    target.chmod(0o600)
    target.write_text("no")
    with pytest.raises(ex.ExchangeError):
        ex.verify(d)
    with pytest.raises(ex.ExchangeError):
        prepare("next", dependencies=[(d, "result")])
    assert not (a.child / "exchange/next/inputs/result").exists()


def test_parent_swapped_during_read(parent, monkeypatch):
    a = prepare()
    nested = a.output_dir / "nested"
    nested.mkdir()
    (nested / "result").write_text("ok")
    original = os.open

    def swap(name, flags, *args, **kwargs):
        fd = original(name, flags, *args, **kwargs)
        if name == "result":
            nested.rename(a.output_dir / "moved")
            nested.symlink_to(parent)
        return fd

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(ERROR):
        ex.collect(a, success=True)
    assert not a.destination.exists()


def test_changed_between_scan_and_copy(parent, monkeypatch):
    a = prepare()
    output = a.output_dir / "report"
    output.write_text("original")
    original = ex._transfer

    def change(*args, **kwargs):
        file = original(*args, **kwargs)
        if file.path == "report" and len(args) == 3:
            output.write_text("modified")
        return file

    monkeypatch.setattr(ex, "_transfer", change)
    with pytest.raises(ex.ExchangeError):
        ex.collect(a, success=True)
    assert not a.destination.exists()


def test_failed_verification_removes_staged_files_only(parent, monkeypatch):
    old = ex.collect(prepare(), success=True)
    attempt = prepare("retry")
    (attempt.output_dir / "nested").mkdir()
    (attempt.output_dir / "nested/result").write_text("data")

    def reject(receipt):
        assert receipt.manifest_path.exists()
        raise ex.ExchangeError("verification failed")

    monkeypatch.setattr(ex, "verify", reject)
    with pytest.raises(ex.ExchangeError, match="verification failed"):
        ex.collect(attempt, success=True)
    assert not attempt.destination.exists()
    assert old.manifest_path.exists()


@pytest.mark.parametrize("name", ["", "files", "files/report"])
def test_rollback_rejects_replacement(parent, name):
    a = prepare()
    (a.output_dir / "report").write_text("data")
    d = ex.collect(a, success=True)
    target = a.destination / name
    target.rename(target.with_name("saved"))
    target.mkdir()
    (target / "keep").write_text("other")
    with pytest.raises(ERROR):
        ex.discard(d)
    assert (target / "keep").read_text() == "other"


def test_collect_consumes_once_with_clear_error(parent):
    """重复 collect：清楚报 already collected，而不是裸露的 FileExistsError。"""
    a = prepare("once1")
    (a.output_dir / "r").write_text("ok")
    d = ex.collect(a, success=True)
    assert d is not None
    with pytest.raises(ex.ExchangeError, match="already collected"):
        ex.collect(a, success=True)


def test_collect_failure_still_consumes_once(parent):
    """失败路径同样占掉 consumed 标记（单次消费语义，包括失败）。"""
    a = prepare("once2")
    assert ex.collect(a, success=False) is None
    with pytest.raises(ex.ExchangeError, match="already collected"):
        ex.collect(a, success=False)
