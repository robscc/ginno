"""Agent Studio optimistic updates across independent request loops."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.api


def test_agents_revision_compare_and_save(client):
    url = "/api/agents/dev"
    initial = client.get(url).json()["revision"]
    assert type(initial) is int
    listed = next(row for row in client.get("/api/agents").json() if row["id"] == "dev")
    assert listed["revision"] == initial
    ready = Barrier(2, timeout=10)

    def save(name):
        # One lifespan from the fixture, separate portals so PUT handlers can overlap.
        peer = TestClient(client.app)
        try:
            ready.wait()
            return peer.put(url, json={"name": name, "expected_revision": initial})
        finally:
            peer.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["First", "Second"]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    saved, conflict = results[winner].json(), results[1 - winner].json()
    assert saved["ok"] and saved["revision"] == saved["agent"]["revision"] == initial + 1
    assert saved["agent"]["name"] == ["First", "Second"][winner]
    assert conflict["code"] == "AGENT_REVISION_CONFLICT"
    assert conflict["current_revision"] == initial + 1
    assert conflict["current"] == saved["agent"] == client.get(url).json()
