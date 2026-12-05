"""System-proxy switch (Settings → 模型 API → 使用系统代理).

Follow-up to the 2026-08-19 502 incident: honouring the OS proxy is now a
user-visible global switch (settings.json top-level ``use_system_proxy``,
default on; loopback bypass stays unconditional in ``__init__``). OFF swaps
``httpx._client.get_environment_proxies`` so newly built httpx clients
(everything under the anthropic/openai SDKs) get no OS/env proxy mounts.
ON honours explicit proxies and falls back to the macOS proxy when only
exclusions are set. Toggling must also evict cached LLM clients, which freeze
their proxy map at init (``_SESSIONS`` + langchain_anthropic's shared clients).
"""

from __future__ import annotations

import os
from urllib import request

import httpx
import httpx._client as _hx_client
import httpx._utils as _hx_utils
import pytest

import ginno_runtime
from ginno_runtime import providers

pytestmark = pytest.mark.unit

_EXPLICIT_HTTPS_PROXY = "http://proxy.example.com:8080"
_SYSTEM_PROXY = "system-proxy.example.com:7890"


@pytest.fixture
def macos_proxy(monkeypatch):
    for key in tuple(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("no_proxy", "corp.example.com")
    monkeypatch.setenv("NO_PROXY", "")
    ginno_runtime._ensure_loopback_no_proxy()

    def system_proxies():
        return {"http": _SYSTEM_PROXY, "https": _SYSTEM_PROXY}

    monkeypatch.setattr(request, "getproxies_macosx_sysconf", system_proxies, raising=False)
    # Model the macOS stdlib lookup on every test platform.
    monkeypatch.setattr(
        _hx_utils, "getproxies", lambda: request.getproxies_environment() or system_proxies()
    )


@pytest.fixture(autouse=True)
def _restore_proxy_mode():
    """apply_system_proxy mutates process-global httpx state — always
    restore the default (ON) mode, whatever the test did."""
    yield
    providers.apply_system_proxy(True)


def test_default_true_and_flag_reads():
    assert providers.use_system_proxy({}) is True
    assert providers.use_system_proxy({"use_system_proxy": True}) is True
    assert providers.use_system_proxy({"use_system_proxy": False}) is False


def test_off_new_clients_get_no_proxy_mounts(monkeypatch, macos_proxy):
    monkeypatch.setenv("HTTPS_PROXY", _EXPLICIT_HTTPS_PROXY)
    providers.apply_system_proxy(False)
    assert _hx_client.get_environment_proxies() == {}
    with httpx.Client() as client:
        assert client._mounts == {}


def test_on_restores_explicit_proxy_before_system_proxy(monkeypatch, macos_proxy):
    monkeypatch.setenv("HTTPS_PROXY", _EXPLICIT_HTTPS_PROXY)
    providers.apply_system_proxy(False)
    providers.apply_system_proxy(True)
    mounts = _hx_client.get_environment_proxies()
    assert mounts["https://"] == _EXPLICIT_HTTPS_PROXY
    assert "http://" not in mounts


async def test_macos_system_proxy_with_loopback_and_user_exclusions(macos_proxy):
    providers.apply_system_proxy(True)
    mounts = _hx_client.get_environment_proxies()
    assert mounts["https://"] == f"http://{_SYSTEM_PROXY}"
    async with httpx.AsyncClient() as client:
        upstream = httpx.URL("https://model.example.com/v1/messages")
        assert client._transport_for_url(upstream) is not client._transport
        for url in (
            "http://127.0.0.1:3425/v1",
            "https://localhost:3425/v1",
            "http://[::1]:3425/v1",
            "https://api.corp.example.com/v1",
        ):
            assert client._transport_for_url(httpx.URL(url)) is client._transport, url


def test_no_proxy_wildcard_disables_macos_proxy(monkeypatch, macos_proxy):
    monkeypatch.setenv("no_proxy", "corp.example.com, *")
    providers.apply_system_proxy(True)
    assert _hx_client.get_environment_proxies() == {}


def test_apply_clears_langchain_anthropic_shared_clients():
    """langchain_anthropic shares ONE lru_cache'd httpx client across all
    ChatAnthropic instances; a toggle that didn't drop it would leave every
    model on the stale proxy map."""
    from langchain_anthropic import _client_utils as cu

    cu._get_default_httpx_client(base_url="http://127.0.0.1:9", timeout=60.0)
    cu._get_default_async_httpx_client(base_url="http://127.0.0.1:9", timeout=60.0)
    assert cu._get_default_httpx_client.cache_info().currsize == 1
    assert cu._get_default_async_httpx_client.cache_info().currsize == 1

    providers.apply_system_proxy(False)
    assert cu._get_default_httpx_client.cache_info().currsize == 0
    assert cu._get_default_async_httpx_client.cache_info().currsize == 0


def test_put_settings_toggles_and_evicts_sessions(client, macos_proxy):
    """PUT /api/settings applies a changed flag process-wide and drops the
    cached session graphs (their LLM clients froze the old proxy map)."""
    from ginno_runtime import server_shared

    r = client.put("/api/settings", json={"use_system_proxy": False})
    assert r.json()["ok"] is True
    assert _hx_client.get_environment_proxies() == {}

    server_shared._SESSIONS["s1"] = object()
    r = client.put("/api/settings", json={"use_system_proxy": True})
    assert r.json()["ok"] is True
    assert _hx_client.get_environment_proxies()["https://"] == f"http://{_SYSTEM_PROXY}"
    assert "s1" not in server_shared._SESSIONS  # evicted on change


def test_put_settings_unchanged_flag_keeps_sessions(client):
    """No flag change → no eviction (PUTs from other settings panels must
    not blow away live sessions)."""
    from ginno_runtime import server_shared

    server_shared._SESSIONS["s1"] = object()
    r = client.put("/api/settings", json={"unrelated": 1})
    assert r.json()["ok"] is True
    assert "s1" in server_shared._SESSIONS
