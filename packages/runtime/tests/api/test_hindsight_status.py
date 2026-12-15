import json

import httpx
import pytest

from ginno_runtime import paths
from ginno_runtime.memory.hindsight import dashboard_url


def test_hindsight_dashboard_origin(monkeypatch):
    monkeypatch.delenv("GINNO_HINDSIGHT_UI_URL", raising=False)
    assert dashboard_url({}) is None
    monkeypatch.setenv("GINNO_HINDSIGHT_UI_URL", "http://localhost:9999")
    assert dashboard_url({}) == "http://localhost:9999/dashboard"
    for url in ("http://evil.test:99", "http://localhost:0", "http://localhost:9999@other", "file:///tmp"):
        assert dashboard_url({"ui_url": url}) is None


@pytest.mark.parametrize("code,state", [(200, "connected"), (404, "missing"), (500, "unavailable")])
def test_hindsight_stats_only(client, monkeypatch, code, state):
    (paths.home() / "hindsight.json").write_text(json.dumps({
        "url": "http://127.0.0.1:8889", "ui_url": "http://127.0.0.1:9990/",
        "banks": {"default": "test-bank"},
    }))
    requests = []

    async def send(self, request, **kwargs):
        requests.append((request.method, str(request.url)))
        return httpx.Response(code, request=request, json={
            "bank_id": "test-bank", "nodes_by_fact_type": {"world": 3, "experience": 2, "observation": 4},
            "last_memory_write_at": "2026-01-01T00:00:00Z", "extra": "never expose",
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = client.get("/api/memory/hindsight/status").json()
    assert requests == [("GET", "http://127.0.0.1:8889/v1/default/banks/test-bank/stats")]
    expected = {"state": state, "bank": "test-bank", "dashboard": "http://127.0.0.1:9990/dashboard"}
    if code == 200:
        expected.update(memories=5, observations=4, last_write="2026-01-01T00:00:00Z")
    assert result == expected
