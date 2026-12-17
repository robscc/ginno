"""REST contract for per-contact tone preferences (delegated chat)."""

from __future__ import annotations

import json

import httpx
import pytest

from ginno_runtime import server
from ginno_runtime.delegated_chat import voice_prefs

pytestmark = pytest.mark.api
BASE = "/api/delegated-chat/voice-prefs"
CONTACT = voice_prefs.contact_key("shim", "account:chat")
OTHER = voice_prefs.contact_key("shim", "account:other")


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost")


# --------------------------------------------------------------------------- #
# REST


async def test_rest_list_set_and_clear(isolated_home):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
        assert (await client.get(BASE)).json() == {"prefs": {}}
        assert (await client.put(f"{BASE}/a%20b", json={"tone_text": "x"})).status_code == 422
        assert (await client.put(f"{BASE}/k", json={"tone_text": "x" * 1001})).status_code == 422
        assert (await client.put(f"{BASE}/k", json={"tone_text": "x", "other": 1})).status_code == 422
        assert not (isolated_home / voice_prefs.FILENAME).exists()

        saved = await client.put(f"{BASE}/{CONTACT}", json={"tone_text": " 正式、简短 "})
        assert saved.status_code == 200
        body = saved.json()
        assert body["contact_key"] == CONTACT and body["tone_text"] == "正式、简短" and body["updated_at"]
        listed = (await client.get(BASE)).json()
        assert listed == {"prefs": {CONTACT: {"tone_text": "正式、简短", "updated_at": body["updated_at"]}}}
        assert json.loads((isolated_home / voice_prefs.FILENAME).read_text(encoding="utf-8")) == listed["prefs"]
        await client.put(f"{BASE}/{OTHER}", json={"tone_text": "随意"})
        assert set((await client.get(BASE)).json()["prefs"]) == {CONTACT, OTHER}

        cleared = await client.put(f"{BASE}/{CONTACT}", json={"tone_text": "   "})
        assert cleared.json() == {"contact_key": CONTACT, "tone_text": None, "updated_at": None}
        assert set((await client.get(BASE)).json()["prefs"]) == {OTHER}
        assert (await client.put(f"{BASE}/{CONTACT}", json={})).status_code == 200


async def test_rest_requires_desktop_origin():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client:
        headers = {"origin": "https://example.net"}
        assert (await client.get(BASE, headers=headers)).status_code == 403
        assert (await client.put(f"{BASE}/a:b", json={"tone_text": "x"}, headers=headers)).status_code == 403


