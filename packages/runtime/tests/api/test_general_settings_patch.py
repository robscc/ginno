from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from ginno_runtime import paths, settings_store

pytestmark = pytest.mark.api

_URL = "/api/settings"


def test_concurrent_patches_keep_other_fields_and_nested_siblings(client):
    settings_store.update(lambda _: {
        "context": {"log_retention_days": 7, "memory_max_chars": 1234},
        "subagent": {"max_concurrent": 5, "custom_option": "retain"},
        "devswap": {"lastwords": {"mode": "notify", "another_option": True}},
        "env": {"USER_ENTRY": "preserve"},
        "code_mode": {"enabled": True, "revision": 3},
    })
    ready = Barrier(2, timeout=10)

    def submit(data):
        ready.wait()
        return client.patch(_URL, json=data)

    with ThreadPoolExecutor(max_workers=2) as workers:
        log_change = workers.submit(submit, {"log_retention_days": 14, "language": "zh-CN"})
        agent_change = workers.submit(submit, {"subagent_max_concurrent": 8, "restart_recovery": "auto"})
        for change in (log_change, agent_change):
            response = change.result(timeout=10)
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}

    saved = settings_store.load_doc().data
    assert saved["context"] == {"log_retention_days": 14, "memory_max_chars": 1234}
    assert saved["subagent"] == {"max_concurrent": 8, "custom_option": "retain"}
    assert saved["devswap"] == {"lastwords": {"mode": "auto", "another_option": True}}
    assert saved["language"] == "zh-CN"
    assert saved["env"] == {"USER_ENTRY": "preserve"}
    assert saved["code_mode"] == {"enabled": True, "revision": 3}


def test_explicit_zero_disables_log_cleanup_and_duplicate_patch_does_not_write(client, monkeypatch):
    response = client.patch(_URL, json={"log_retention_days": 0})
    assert response.status_code == 200, response.text
    assert settings_store.load_doc().data["context"]["log_retention_days"] == 0

    def unexpected_write(_):
        pytest.fail("unchanged preferences must not trigger an atomic write")

    monkeypatch.setattr(settings_store, "_atomic_write_locked", unexpected_write)
    assert client.patch(_URL, json={"log_retention_days": 0}).json() == {"ok": True}
    assert client.patch(_URL, json={}).json() == {"ok": True}


@pytest.mark.parametrize("invalid", [
    {"log_retention_days": ""},
    {"log_retention_days": None},
    {"log_retention_days": False},
    {"log_retention_days": 91},
    {"subagent_max_concurrent": 0},
    {"bypass_permissions": "false"},
    {"restart_recovery": "incorrect"},
    {"code_mode": {"enabled": True}},
    {"env": {"KEY": "value"}},
])
def test_patch_rejects_invalid_or_unowned_fields_without_writing(client, invalid):
    settings_store.update(lambda _: {"context": {"log_retention_days": 7}})
    path = paths.settings_path()
    before = path.read_bytes()
    assert client.patch(_URL, json=invalid).status_code == 422
    assert path.read_bytes() == before


def test_patch_preserves_corrupt_settings_and_returns_recovery(client):
    path = paths.settings_path()
    raw = b'{"context":'
    path.write_bytes(raw)
    response = client.patch(_URL, json={"log_retention_days": 7})
    assert response.status_code == 409
    assert response.json()["error"] == "settings_corrupt"
    assert path.read_bytes() == raw
