"""Concurrent saves from independent settings windows."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from ginno_runtime import subagent_types as st

pytestmark = pytest.mark.api
URL = "/api/subagent_types"


def _read(client):
    return next(t for t in client.get(URL).json() if t["name"] == "researcher")


def test_concurrent_type_save(client):
    initial = _read(client)["revision"]
    assert initial
    ready = Barrier(2, timeout=10)
    edits = [dict(description=v, model=v, tools_allow=[v], body=v) for v in ("first", "second")]

    def save(edit):
        peer = TestClient(client.app)
        try:
            ready.wait()
            return peer.put(f"{URL}/researcher", json={**edit, "expected_revision": initial})
        finally:
            peer.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, edits))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    saved = results[winner].json()["type"]
    assert saved["revision"] != initial
    assert (
        saved
        == _read(client)
        == dict(name="researcher", revision=saved["revision"], **edits[winner])
    )
    conflict = results[1 - winner].json()
    assert conflict["code"] == "SUBAGENT_TYPE_REVISION_CONFLICT"
    assert conflict["current_revision"] == saved["revision"]
    url = f"{URL}/researcher"
    updated = client.put(
        url, json={"expected_revision": saved["revision"], "body": "again"}
    ).json()["type"]
    assert updated["body"] == "again"
    assert updated["revision"] != saved["revision"]
    legacy = client.put(url, json={"tools_allow": []}).json()["type"]
    assert legacy == _read(client) == {**updated, "tools_allow": [], "revision": legacy["revision"]}


def test_disk_revision_includes_unparsed_bytes(client):
    path = st.subagents_dir() / "researcher.md"
    path.write_bytes(b"---\r\nname: researcher\r\n# a\r\n---\r\ntext")
    initial = _read(client)
    stat = path.stat()
    changed = path.read_bytes().replace(b"# a", b"# b")
    path.write_bytes(changed)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    data = {"expected_revision": initial["revision"], "body": "stale"}
    assert client.put(f"{URL}/researcher", json=data).status_code == 409
    assert path.read_bytes() == changed
    assert _read(client)["revision"] != initial["revision"]
    path.unlink()
    assert client.put(f"{URL}/researcher", json=data).status_code == 409
    assert not path.exists()
