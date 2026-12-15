"""API tests for the v2 multi-provider model-config backend.

Covers (design: docs/design/multi-provider-model-config.md + P1 decisions):
* lazy mapping from the frozen legacy ``providers`` dict (decision Q1)
* CRUD via ``GET/PUT /api/model_configs`` (full-array replacement)
* verify-draft saves on success (decision Q4), nothing on failure
* three-protocol ``build_model`` dispatch incl. openai-responses (decision Q6)
* ``build_model_by_name`` three-tier matching
* deletion guard with reference list
* agent model-binding hard constraint (decision Q3) + runtime fallback
"""

from __future__ import annotations

import pytest

from ginno_runtime import jsonx as json
from ginno_runtime import paths
from ginno_runtime import providers as prov_mod

pytestmark = pytest.mark.api


def _write_legacy_settings(providers: dict, default_provider: str | None = None) -> None:
    settings: dict = {"providers": providers}
    if default_provider:
        settings["default_provider"] = default_provider
    paths.settings_path().write_text(json.dumps(settings))


def _read_settings() -> dict:
    return json.loads(paths.settings_path().read_text())


_LEGACY_THREE = {
    "anthropic": {"enabled": True, "api_key": "sk-ant", "default_model": "claude-x"},
    "openai": {"enabled": False, "api_key": "sk-oai", "default_model": "gpt-4o"},
    "custom": {
        "enabled": True,
        "api_key": "k",
        "base_url": "https://relay.example.com/v1",
        "model": "deepseek-v3",
    },
}


# ------------------------------ lazy mapping ------------------------------ #


def test_lazy_mapping_three_slots(client):
    _write_legacy_settings(_LEGACY_THREE, default_provider="custom")
    r = client.get("/api/model_configs").json()
    by_id = {c["id"]: c for c in r["configs"]}
    assert set(by_id) == {"anthropic", "openai", "custom"}
    # protocol mapping: anthropic slot stays anthropic; openai AND custom
    # collapse to openai-compatible (decision Q6 kebab strings)
    assert by_id["anthropic"]["protocol"] == "anthropic"
    assert by_id["openai"]["protocol"] == "openai-compatible"
    assert by_id["custom"]["protocol"] == "openai-compatible"
    # single-value model fields fold into models[] + default_model
    assert by_id["anthropic"]["models"] == ["claude-x"]
    assert by_id["custom"]["models"] == ["deepseek-v3"]
    assert by_id["custom"]["default_model"] == "deepseek-v3"
    # legacy default_provider is honoured as default_config fallback
    assert r["default_config"] == "custom"
    # empty custom name gets the doc §2.6 default display name
    # legacy empty custom name folds to the display name — locale-dependent
    # (t() resolves en/zh from settings), so accept both spellings
    assert by_id["custom"]["name"] in {"Custom endpoint", "自定义端点"}


def test_lazy_mapping_never_writes_disk(client):
    _write_legacy_settings(_LEGACY_THREE)
    client.get("/api/model_configs")
    disk = _read_settings()
    # decision Q1: old keys frozen, new key only appears on an explicit save
    assert isinstance(disk["providers"], dict)
    assert "model_configs" not in disk


def test_legacy_providers_get_maps_new_store(client):
    # save a v2 array, then read it back through the legacy endpoint
    configs = [
        {
            "id": "custom",
            "name": "中转",
            "protocol": "openai-compatible",
            "base_url": "https://r/v1",
            "api_key": "k",
            "models": ["m1"],
            "default_model": "m1",
            "enabled": True,
        }
    ]
    client.put("/api/model_configs", json={"configs": configs, "default_config": "custom"})
    legacy = client.get("/api/providers").json()
    assert legacy["default_provider"] == "custom"
    assert legacy["providers"]["custom"]["enabled"] is True
    # legacy shape: custom slot keeps its historical `model` field name
    assert legacy["providers"]["custom"]["model"] == "m1"


# ---------------------------------- CRUD ---------------------------------- #


def _relay(cid: str, **kw) -> dict:
    cfg = {
        "id": cid,
        "name": f"relay {cid}",
        "protocol": "openai-compatible",
        "base_url": f"https://{cid}.example.com/v1",
        "api_key": "sk-x",
        "models": ["m1", "m2"],
        "default_model": "m1",
        "enabled": True,
    }
    cfg.update(kw)
    return cfg


def test_put_and_get_model_configs_roundtrip(client):
    # full-array replacement is relative to the current view (the lazily
    # mapped legacy three), like a real client: edit + add, never blind-drop
    cur = client.get("/api/model_configs").json()["configs"]
    configs = cur + [_relay("relay-a"), _relay("relay-b", enabled=False)]
    r = client.put("/api/model_configs", json={"configs": configs, "default_config": "relay-a"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["default_config"] == "relay-a"
    # persisted under the NEW key only; legacy keys untouched
    disk = _read_settings()
    assert [c["id"] for c in disk["model_configs"]][-2:] == ["relay-a", "relay-b"]
    assert disk["default_config"] == "relay-a"
    assert "providers" not in disk or isinstance(disk.get("providers"), dict)
    got = client.get("/api/model_configs").json()
    assert {c["id"] for c in got["configs"]} >= {"relay-a", "relay-b"}


def test_put_model_configs_validation_errors(client):
    bad_model = _relay("relay-a", default_model="nope")
    r = client.put("/api/model_configs", json={"configs": [bad_model]})
    assert r.status_code == 400
    assert "models" in r.json()["error"]
    dup = [_relay("relay-a"), _relay("relay-a")]
    r = client.put("/api/model_configs", json={"configs": dup})
    assert r.status_code == 400
    assert "Duplicate" in r.json()["error"]
    bad_proto = _relay("relay-a", protocol="bedrock")
    r = client.put("/api/model_configs", json={"configs": [bad_proto]})
    assert r.status_code == 400


# ---------------------------- verify → save (Q4) --------------------------- #


_DRAFT = {
    "name": "中转 A",
    "protocol": "openai-compatible",
    "base_url": "https://relay.example.com/v1",
    "api_key": "sk-draft",
    "models": ["qwen-plus"],
    "default_model": "qwen-plus",
}


def test_verify_draft_success_saves(client, monkeypatch):
    # seam: the network probe inside providers._verify_config
    monkeypatch.setattr(prov_mod, "verify_config_draft", lambda cfg: {"ok": True, "latency_ms": 42})
    r = client.post("/api/model_configs/verify", json=_DRAFT)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["latency_ms"] == 42
    cid = body["config"]["id"]
    assert cid  # backend assigns an id for a draft that had none
    assert body["config"]["verified_at"] > 0
    # saved to disk with the verified_at stamp
    disk = _read_settings()
    saved = {c["id"]: c for c in disk["model_configs"]}
    assert saved[cid]["verified_at"] == body["config"]["verified_at"]
    # an existing config is upserted by id, not duplicated
    r2 = client.post("/api/model_configs/verify", json={**_DRAFT, "id": cid, "name": "改名"})
    assert r2.json()["ok"] is True
    disk = _read_settings()
    matches = [c for c in disk["model_configs"] if c["id"] == cid]
    assert len(matches) == 1
    assert matches[0]["name"] == "改名"


@pytest.mark.parametrize(
    "protocol,kind,enabled,expected",
    [
        ("openai-responses", "chat", True, True),
        ("openai-responses", "chat", False, False),
        ("openai-responses", "chat", "false", False),
        ("openai-compatible", "chat", True, False),
        ("openai-compatible", "asr", True, False),
    ],
)
def test_verify_preserves_responses_image_settings(client, monkeypatch, protocol, kind, enabled, expected):
    monkeypatch.setattr(prov_mod, "verify_config_draft", lambda _: {"ok": True})
    draft = {
        **_DRAFT, "protocol": protocol, "kind": kind,
        "enable_image_generation": enabled, "image_generation_model": " codex/gpt-image-2 ",
    }
    saved = client.post("/api/model_configs/verify", json=draft).json()["config"]
    restored = next(c for c in client.get("/api/model_configs").json()["configs"] if c["id"] == saved["id"])
    assert restored["enable_image_generation"] is expected
    assert restored["image_generation_model"] == "codex/gpt-image-2"
    assert restored["models"] == draft["models"]
    assert restored["default_model"] == draft["default_model"]


def test_verify_draft_failure_not_saved(client, monkeypatch):
    monkeypatch.setattr(
        prov_mod,
        "verify_config_draft",
        lambda cfg: {"ok": False, "error": "连接超时", "latency_ms": 5},
    )
    r = client.post("/api/model_configs/verify", json=_DRAFT)
    # failure is a 200 + ok:false so the UI shows the yellow banner
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and "连接超时" in body["error"]
    # nothing was written
    disk = _read_settings()
    assert "model_configs" not in disk


def test_verify_masked_draft_keeps_the_stored_key(client, monkeypatch):
    """Regression (2026-10-24): saving an existing config in Settings sends the
    masked key back. The probe got the restored key but the save wrote the mask
    itself, so the real key was lost — the next request died inside httpx
    header encoding with a bare ``UnicodeEncodeError: 'ascii' codec``."""
    stored_cfg = _relay("p1", api_key="sk-real-key-9999")
    paths.settings_path().write_text(json.dumps({"model_configs": [stored_cfg]}))
    probed: dict = {}

    def _probe(cfg):
        probed.update(cfg)
        return {"ok": True, "latency_ms": 7}

    monkeypatch.setattr(prov_mod, "verify_config_draft", _probe)
    r = client.post(
        "/api/model_configs/verify",
        json={**stored_cfg, "api_key": "••••9999", "name": "改名"},
    )
    assert r.json()["ok"] is True
    assert probed["api_key"] == "sk-real-key-9999"  # probe got the real key
    saved = {c["id"]: c for c in _read_settings()["model_configs"]}
    assert saved["p1"]["api_key"] == "sk-real-key-9999"  # and so did the save
    assert saved["p1"]["name"] == "改名"


def test_verify_unresolvable_mask_is_refused(client, monkeypatch):
    """A mask with no stored counterpart (new or already-corrupted entry) must
    never be probed or persisted as if it were a key."""
    probed: list = []
    monkeypatch.setattr(
        prov_mod,
        "verify_config_draft",
        lambda cfg: probed.append(cfg) or {"ok": True},
    )
    r = client.post("/api/model_configs/verify", json={**_DRAFT, "api_key": "••••wxyz"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and "key" in body["error"].lower()
    assert probed == []  # never sent to the provider
    assert "model_configs" not in _read_settings()


def test_list_models_unresolvable_mask_is_refused(client, monkeypatch):
    """Regression (2026-10-29): list_models 反掩码失败时掩码原样放行，4 个
    bullet（MASK_PREFIX "••••"，非 ASCII）进了 x-api-key header，在 httpx
    ASCII 编码处炸 UnicodeEncodeError: 'ascii' codec can't encode characters
    in position 0-3。verify 端点早有这道闸（2026-10-24），list_models 补齐。"""
    listed: list = []
    monkeypatch.setattr(
        prov_mod, "list_models_draft", lambda cfg: listed.append(cfg) or {"ok": True}
    )
    # 无 id 草稿（新建/复制配置）带掩码 key：无存量可解析 → 必须拒绝且不出网
    r = client.post("/api/model_configs/list_models", json={**_DRAFT, "api_key": "••••wxyz"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and "key" in body["error"].lower()
    assert listed == []  # never reached the provider

    # 存量配置的掩码 key 仍正常反解（不该被这道闸误伤）
    stored = _relay("p1", api_key="sk-real-key-9999")
    paths.settings_path().write_text(json.dumps({"model_configs": [stored]}))
    r2 = client.post(
        "/api/model_configs/list_models",
        json={**stored, "api_key": "••••9999"},
    )
    assert r2.json()["ok"] is True
    assert listed[-1]["api_key"] == "sk-real-key-9999"


# ---------------------------- build_model dispatch ------------------------- #


def _patch_providers(monkeypatch, provs: dict):
    import ginno_runtime.models as M

    monkeypatch.setattr(M.prov_mod, "load_providers", lambda: provs)
    return M


class _FakeModel:
    def __init__(self, **kw):
        self.kw = kw


def test_build_model_dispatch_three_protocols(monkeypatch):
    M = _patch_providers(
        monkeypatch,
        {
            "ant": {
                "enabled": True,
                "protocol": "anthropic",
                "api_key": "k-ant",
                "default_model": "claude-x",
            },
            "compat": {
                "enabled": True,
                "protocol": "openai-compatible",
                "api_key": "k-oai",
                "base_url": "http://localhost:9/v1",
                "default_model": "qwen-plus",
                "enable_thinking": True,
            },
            "resp": {
                "enabled": True,
                "protocol": "openai-responses",
                "api_key": "k-resp",
                "default_model": "gpt-5",
                "org_id": "org-1",
            },
        },
    )
    # reset the cached lazily-built classes so the fakes are picked up
    monkeypatch.setattr(M, "_REASONING_CLS", None)
    monkeypatch.setattr(M, "_RESPONSES_CLS", None)
    monkeypatch.setattr(M, "_ANTHROPIC_CLS", None)
    monkeypatch.setattr("langchain_anthropic.ChatAnthropic", _FakeModel)
    monkeypatch.setattr("langchain_openai.ChatOpenAI", _FakeModel)

    ant = M.build_model("ant")
    assert isinstance(ant, _FakeModel)
    assert ant.kw["model"] == "claude-x"
    assert ant.kw["api_key"] == "k-ant"

    compat = M.build_model("compat")
    assert isinstance(compat, _FakeModel)
    assert "use_responses_api" not in compat.kw  # completions path
    assert compat.kw["extra_body"] == {"enable_thinking": True}

    # The same untagged connection needs an explicit override only for Astra 6.3.
    astra = M.build_model("compat", model_name="codex/gpt-6.3-astra")
    assert astra.kw["use_responses_api"] is False

    resp = M.build_model("resp")
    assert isinstance(resp, _FakeModel)
    # decision Q6/P2: openai-responses → ChatOpenAI(use_responses_api=True)
    assert resp.kw["use_responses_api"] is True
    assert resp.kw["base_url"] == "https://api.openai.com/v1"
    assert resp.kw["openai_organization"] == "org-1"


@pytest.mark.parametrize("bad_key", ["••••OrgQ", "密钥-abc"])
def test_build_model_rejects_masked_or_non_ascii_key(monkeypatch, bad_key):
    """Both fail inside httpx header encoding otherwise, as a bare
    ``UnicodeEncodeError`` far from the config that caused it."""
    M = _patch_providers(
        monkeypatch,
        {
            "zhipu": {
                "enabled": True,
                "protocol": "anthropic",
                "api_key": bad_key,
                "base_url": "https://open.bigmodel.cn/api/anthropic",
                "bearer_auth": True,
                "default_model": "glm-5.3",
            }
        },
    )
    with pytest.raises(ValueError, match="API key"):
        M.build_model("zhipu")


def test_bridge_responses_reasoning():
    import ginno_runtime.models as M

    class Msg:
        def __init__(self):
            self.additional_kwargs = {}

    class Chunk:
        def __init__(self, content):
            self.message = Msg()
            self.message.content = content

    chunk = Chunk(
        [
            {
                "type": "reasoning",
                "summary": [{"index": 0, "type": "summary_text", "text": "思考过程"}],
            },
            {"type": "text", "text": "答案"},
        ]
    )
    out = M.bridge_responses_reasoning(chunk)
    assert out.message.additional_kwargs["reasoning_content"] == "思考过程"

    # non-reasoning chunks pass through untouched
    plain = Chunk([{"type": "text", "text": "hi"}])
    out = M.bridge_responses_reasoning(plain)
    assert "reasoning_content" not in out.message.additional_kwargs
    # non-list content must not blow up
    assert M.bridge_responses_reasoning(Chunk("plain text")) is not None


# --------------------------- build_model_by_name --------------------------- #


def test_build_model_by_name_three_tier(monkeypatch):
    M = _patch_providers(
        monkeypatch,
        {
            "relay": {
                "enabled": True,
                "protocol": "openai-compatible",
                "models": ["qwen-plus", "deepseek-v3"],
                "default_model": "qwen-plus",
            },
            "anthropic": {
                "enabled": True,
                "protocol": "anthropic",
                "models": ["claude-x"],
                "default_model": "claude-x",
            },
            "disabled": {
                "enabled": False,
                "protocol": "openai-compatible",
                "models": ["zombie-model"],
                "default_model": "zombie-model",
            },
        },
    )
    calls: list[tuple] = []
    monkeypatch.setattr(
        M, "build_model", lambda pid, model_name=None, **k: calls.append((pid, model_name)) or "MODEL"
    )
    monkeypatch.setattr(M.prov_mod, "get_default_provider", lambda: "anthropic")

    # ① enabled + name ∈ models[]
    M.build_model_by_name("deepseek-v3")
    assert calls[-1] == ("relay", "deepseek-v3")
    # ① also matches the config's default model when models[] is somehow absent
    M.build_model_by_name("qwen-plus")
    assert calls[-1] == ("relay", "qwen-plus")
    # disabled configs never match by model membership
    M.build_model_by_name("zombie-model")
    assert calls[-1] == ("anthropic", "zombie-model")
    # ② exact id hit
    M.build_model_by_name("anthropic")
    assert calls[-1] == ("anthropic", None)
    # ③ default config + name as override
    M.build_model_by_name("mystery-model")
    assert calls[-1] == ("anthropic", "mystery-model")


# ------------------------------ deletion guard ----------------------------- #


def test_delete_referenced_config_blocked_with_references(client):
    cur = client.get("/api/model_configs").json()["configs"]
    client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-x"), _relay("relay-y")], "default_config": "relay-y"},
    )
    # an agent points at relay-x
    r = client.post(
        "/api/agents", json={"id": "bound", "name": "B", "provider": "relay-x", "model": "m1"}
    )
    assert r.status_code == 200

    # removal via PUT: blocked, with the agent in the reference list
    r = client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-y")], "default_config": "relay-y"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert body["references"]["relay-x"]["agents"][0]["id"] == "bound"

    # removal via DELETE: same guard
    r = client.delete("/api/model_configs/relay-x")
    assert r.status_code == 400
    assert r.json()["references"]["relay-x"]["agents"]

    # once the reference is gone, deletion works
    assert client.delete("/api/agents/bound").json()["ok"] is True
    r = client.delete("/api/model_configs/relay-x")
    assert r.status_code == 200 and r.json()["ok"] is True
    ids = {c["id"] for c in client.get("/api/model_configs").json()["configs"]}
    assert "relay-x" not in ids


def test_delete_default_config_blocked_unless_default_moves(client):
    cur = client.get("/api/model_configs").json()["configs"]
    client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-x"), _relay("relay-y")], "default_config": "relay-y"},
    )
    # default_config references relay-y → plain PUT dropping it is blocked
    r = client.put("/api/model_configs", json={"configs": cur + [_relay("relay-x")]})
    assert r.status_code == 400
    assert r.json()["references"]["relay-y"]["is_default"] is True
    # ...but allowed when the request moves the default at the same time
    r = client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-x")], "default_config": "relay-x"},
    )
    assert r.status_code == 200


def test_delete_config_referenced_by_subagent_model_blocked(client):
    """子代理级绑定也算引用(2026-10-23):守卫原来只看 agent.provider,
    ``subagent_models[type].provider`` 指向的配置能被悄悄删掉,留下悬空
    绑定——现在同样阻断,并在 references 里点名是哪个 agent、哪几个类型。"""
    from ginno_runtime.subagent_types import ensure_seeded, load_subagent_types

    ensure_seeded()
    type_name = next(iter(load_subagent_types(force=True)), None)
    assert type_name, "no sub-agent type registered to bind to"

    cur = client.get("/api/model_configs").json()["configs"]
    client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-s"), _relay("relay-y")], "default_config": "relay-y"},
    )
    # provider 不指向 relay-s,只有子代理绑定指向它
    r = client.post(
        "/api/agents",
        json={
            "id": "host",
            "name": "H",
            "subagent_models": {type_name: {"provider": "relay-s", "model": "m1"}},
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["agent"]["subagent_models"][type_name]["provider"] == "relay-s"

    # removal via PUT → blocked, and the reference names the agent + type
    r = client.put(
        "/api/model_configs",
        json={"configs": cur + [_relay("relay-y")], "default_config": "relay-y"},
    )
    assert r.status_code == 400
    ref = r.json()["references"]["relay-s"]
    assert ref["agents"][0]["id"] == "host"
    assert ref["agents"][0]["subagents"] == [type_name]
    # via DELETE too
    assert client.delete("/api/model_configs/relay-s").status_code == 400

    # once the binding is gone, deletion goes through
    assert client.delete("/api/agents/host").json()["ok"] is True
    r = client.delete("/api/model_configs/relay-s")
    assert r.status_code == 200 and r.json()["ok"] is True


# ------------------------ agent binding (decision Q3) ---------------------- #


def test_agent_model_binding_hard_constraint(client):
    cur = client.get("/api/model_configs").json()["configs"]
    client.put(
        "/api/model_configs",
        json={
            "configs": cur + [_relay("relay-a", models=["m1", "m2"])],
            "default_config": "relay-a",
        },
    )
    # model outside models[] → HTTP 400 listing the allowed values
    r = client.post(
        "/api/agents",
        json={"id": "tester", "name": "T", "provider": "relay-a", "model": "m3"},
    )
    assert r.status_code == 400
    assert "m1" in r.json()["detail"] and "m2" in r.json()["detail"]
    # member model → ok
    r = client.post(
        "/api/agents",
        json={"id": "tester", "name": "T", "provider": "relay-a", "model": "m2"},
    )
    assert r.status_code == 200
    # update onto a non-member is rejected too
    r = client.put("/api/agents/tester", json={"model": "m3"})
    assert r.status_code == 400
    # unknown provider id stays unrestricted (legacy/deleted — edit page flags it)
    r = client.put("/api/agents/tester", json={"provider": "ghost", "model": "anything"})
    assert r.status_code == 200


def test_agent_model_binding_runtime_fallback(monkeypatch):
    """build failure at runtime degrades to the default config, no crash."""
    import ginno_runtime.api.sessions as S

    provs = {
        "dead": {"id": "dead", "enabled": False, "protocol": "openai-compatible"},
        "alive": {
            "id": "alive",
            "enabled": True,
            "protocol": "openai-compatible",
            "default_model": "m-alive",
        },
    }
    monkeypatch.setattr(S.prov_mod, "load_providers", lambda: provs)
    monkeypatch.setattr(S.prov_mod, "get_default_provider", lambda: "alive")
    calls: list[tuple] = []

    def fake_build(pid, model_name=None, enable_search=None, session_id=None, thinking_effort=None):
        if pid == "dead":
            raise ValueError("provider dead is disabled")
        calls.append((pid, model_name))
        return "MODEL"

    monkeypatch.setattr(S, "build_model", fake_build)

    assert S._build_model_with_fallback("dead", "m1") == "MODEL"
    assert calls[-1] == ("alive", "m-alive")


def test_agent_model_binding_runtime_fallback_no_loop(monkeypatch):
    """when the default pair itself fails to build, the error re-raises."""
    import ginno_runtime.api.sessions as S

    provs = {
        "alive": {
            "id": "alive",
            "enabled": True,
            "protocol": "openai-compatible",
            "default_model": "m-alive",
        },
    }
    monkeypatch.setattr(S.prov_mod, "load_providers", lambda: provs)
    monkeypatch.setattr(S.prov_mod, "get_default_provider", lambda: "alive")

    def broken_build(pid, model_name=None, enable_search=None, session_id=None, thinking_effort=None):
        raise ValueError("everything broken")

    monkeypatch.setattr(S, "build_model", broken_build)
    # the fallback target IS the failing pair → re-raise instead of looping
    with pytest.raises(ValueError):
        S._build_model_with_fallback("alive", "m-alive")


# ------------------------ list models (从 API 拉取) ------------------------- #


class _FakeResp:
    def __init__(self, status_code=200, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"data": []}
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


def _patch_httpx_get(monkeypatch, resp=None, exc=None):
    import httpx

    calls: dict = {}

    def fake_get(url, headers=None, timeout=None):
        calls.update(url=url, headers=headers, timeout=timeout)
        if exc is not None:
            raise exc
        return resp

    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


def test_list_models_seam_openai_compatible(monkeypatch):
    calls = _patch_httpx_get(
        monkeypatch,
        _FakeResp(
            payload={"data": [{"id": "b-model", "owned_by": "org-x"}, {"id": "a-model"}]}
        ),
    )
    r = prov_mod._list_models(
        {
            "protocol": "openai-compatible",
            "base_url": "https://relay.example.com/v1/",
            "api_key": "sk-x",
        }
    )
    assert r["ok"] is True
    assert [m["id"] for m in r["models"]] == ["a-model", "b-model"]  # sorted by id
    assert r["models"][0]["owned_by"] is None
    assert r["models"][1]["owned_by"] == "org-x"
    # trailing "/" stripped, /models appended once
    assert calls["url"] == "https://relay.example.com/v1/models"
    assert calls["headers"]["Authorization"] == "Bearer sk-x"
    assert calls["timeout"] <= 8
    assert isinstance(r["latency_ms"], int)


def test_list_models_seam_responses_org_header(monkeypatch):
    calls = _patch_httpx_get(monkeypatch, _FakeResp(payload={"data": [{"id": "gpt-x"}]}))
    r = prov_mod._list_models(
        {"protocol": "openai-responses", "api_key": "sk-r", "org_id": "org-1"}
    )
    assert r["ok"] is True
    # no base_url → official default; org rides the OpenAI-Organization header
    assert calls["url"] == "https://api.openai.com/v1/models"
    assert calls["headers"]["OpenAI-Organization"] == "org-1"


def test_list_models_seam_anthropic_base_url_variants(monkeypatch):
    cases = [
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/models"),
        ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1/models"),
        ("https://gw.example.com/v1/", "https://gw.example.com/v1/models"),
    ]
    for base, expected in cases:
        calls = _patch_httpx_get(
            monkeypatch,
            _FakeResp(payload={"data": [{"id": "claude-x", "display_name": "Claude X"}]}),
        )
        r = prov_mod._list_models(
            {"protocol": "anthropic", "base_url": base, "api_key": "sk-ant"}
        )
        assert r["ok"] is True, base
        # /v1 appended exactly once, display_name rides along as the label
        assert calls["url"] == expected, base
        assert calls["headers"]["x-api-key"] == "sk-ant"
        assert calls["headers"]["anthropic-version"] == "2023-06-01"
        assert "Authorization" not in calls["headers"]
        assert r["models"] == [{"id": "claude-x", "owned_by": "Claude X"}]


def test_list_models_seam_anthropic_bearer_auth(monkeypatch):
    calls = _patch_httpx_get(monkeypatch, _FakeResp(payload={"data": []}))
    r = prov_mod._list_models(
        {
            "protocol": "anthropic",
            "base_url": "https://gw.example.com",
            "api_key": "k",
            "bearer_auth": True,
        }
    )
    assert r["ok"] is True
    assert calls["headers"]["Authorization"] == "Bearer k"
    assert "x-api-key" not in calls["headers"]


def test_list_models_seam_non_200(monkeypatch):
    _patch_httpx_get(monkeypatch, _FakeResp(status_code=401, payload={"error": {}}))
    r = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "bad"}
    )
    assert r["ok"] is False
    assert "401" in r["error"]
    assert isinstance(r["latency_ms"], int)


def test_list_models_seam_connection_error(monkeypatch):
    import httpx

    _patch_httpx_get(monkeypatch, exc=httpx.ConnectError("connection refused"))
    r = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "k"}
    )
    assert r["ok"] is False
    assert "ConnectError" in r["error"]


def test_list_models_seam_non_ascii_fields_rejected_before_request(monkeypatch):
    # 粘贴事故带入中文/全角字符：httpx 按 ASCII 编码 header，请求会炸
    # UnicodeEncodeError 天书（2026-10-29 真机）——guard 必须在发请求前
    # 拦下并指认字段，httpx.get 根本不该被调用。
    calls = _patch_httpx_get(monkeypatch, _FakeResp(payload={"data": [{"id": "m"}]}))
    r = prov_mod._list_models(
        {"protocol": "anthropic", "base_url": "https://gw/v1", "api_key": "密钥sk-1"}
    )
    assert r["ok"] is False
    assert "API Key" in r["error"]
    assert "ASCII" in r["error"]
    assert calls == {}  # never reached the wire

    # org_id 同理（OpenAI-Organization header）
    r2 = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1",
         "api_key": "sk-1", "org_id": "组织id"}
    )
    assert r2["ok"] is False
    assert "Organization ID" in r2["error"]


def test_verify_draft_non_ascii_fields_rejected(monkeypatch):
    # _verify_config 走 SDK（anthropic api_key → x-api-key header）同款炸法
    r = prov_mod.verify_config_draft(
        {"protocol": "anthropic", "base_url": "https://gw", "api_key": "密钥sk-1"}
    )
    assert r["ok"] is False
    assert "API Key" in r["error"]
    assert "ASCII" in r["error"]


def test_list_models_seam_unparsable(monkeypatch):
    # no data list in the payload
    _patch_httpx_get(monkeypatch, _FakeResp(payload={"object": "list"}))
    r = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "k"}
    )
    assert r["ok"] is False
    # body is not JSON at all
    _patch_httpx_get(
        monkeypatch, _FakeResp(payload=None, json_error=ValueError("not json"))
    )
    r2 = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "k"}
    )
    assert r2["ok"] is False


def test_list_models_seam_empty_key(monkeypatch):
    r = prov_mod._list_models(
        {"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "  "}
    )
    assert r["ok"] is False and "API key" in r["error"]


def test_list_models_endpoint_ok(client, monkeypatch):
    monkeypatch.setattr(
        prov_mod,
        "_list_models",
        lambda cfg: {
            "ok": True,
            "models": [{"id": "m1", "owned_by": "org"}],
            "latency_ms": 33,
        },
    )
    r = client.post(
        "/api/model_configs/list_models",
        json={"protocol": "openai-compatible", "base_url": "https://x/v1", "api_key": "k"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["latency_ms"] == 33
    assert body["models"] == [{"id": "m1", "owned_by": "org"}]
    # draft only — nothing persisted
    assert "model_configs" not in _read_settings()


def test_list_models_endpoint_error_is_200(client, monkeypatch):
    monkeypatch.setattr(
        prov_mod,
        "_list_models",
        lambda cfg: {"ok": False, "error": "拉取模型列表失败（HTTP 401）", "latency_ms": 7},
    )
    r = client.post("/api/model_configs/list_models", json={"protocol": "anthropic"})
    # same convention as verify: HTTP 200 + ok:false so the UI shows the banner
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert "401" in r.json()["error"]


# --------------------------- secret masking (SEC-01) --------------------------- #


def _write_v2_settings() -> None:
    paths.settings_path().write_text(
        json.dumps(
            {
                "env": {"OPENAI_API_KEY": "sk-plain-secret-1234", "FOO": "bar"},
                "model_configs": [
                    {
                        "id": "p1",
                        "enabled": True,
                        "protocol": "openai-compatible",
                        "base_url": "https://example.com/v1",
                        "api_key": "sk-abcdefgh-5678",
                        "models": ["m1"],
                        "default_model": "m1",
                    }
                ],
            }
        )
    )


def test_settings_get_masks_keys_and_put_restores_them(client):
    _write_v2_settings()
    got = client.get("/api/settings").json()
    assert got["env"]["OPENAI_API_KEY"] == "••••1234"
    assert got["env"]["FOO"] == "bar"  # not secret-shaped
    assert got["model_configs"][0]["api_key"] == "••••5678"

    # Round-trip (what the proxy toggle does): masked values must resolve back
    got["use_system_proxy"] = True
    assert client.put("/api/settings", json=got).json()["ok"] is True
    stored = _read_settings()
    assert stored["env"]["OPENAI_API_KEY"] == "sk-plain-secret-1234"
    assert stored["model_configs"][0]["api_key"] == "sk-abcdefgh-5678"


def test_settings_masks_classifier_web_connectors_secrets(client):
    """2026-10-29 review：classifier/web/channels/connectors 段的 secret
    字段此前 GET 明文回传（classifier 的网关 token、连接器 secret 都真实
    存在过）。掩码后 PUT 同路径还原；max_tokens 这类名字不能被误伤。"""
    paths.settings_path().write_text(
        json.dumps(
            {
                "classifier": {"backend": "laya", "api_key": "jwt-token-9f3a"},
                "web": {"engines": {"tavily": {"api_key": "tvly-aaaa"}}},
                "connectors": {
                    "wecom-bot": {"bot_id": "b1", "secret": "s3cretZzz",
                                  "asr_api_key": "sk-asr-7777"},
                },
                "model_configs": [
                    {"id": "p1", "api_key": "sk-abcdefgh-5678", "max_tokens": 8192,
                     "models": ["m1"], "default_model": "m1"},
                ],
            }
        )
    )
    got = client.get("/api/settings").json()
    assert got["classifier"]["api_key"].startswith("••••")
    assert got["web"]["engines"]["tavily"]["api_key"].startswith("••••")
    assert got["connectors"]["wecom-bot"]["secret"].startswith("••••")
    assert got["connectors"]["wecom-bot"]["asr_api_key"].startswith("••••")
    assert got["connectors"]["wecom-bot"]["bot_id"] == "b1"  # 非 secret 不动
    assert got["model_configs"][0]["max_tokens"] == 8192  # 名字含 TOKEN 不误伤

    # 同路径 round-trip：掩码还原回真实值落盘
    assert client.put("/api/settings", json=got).json()["ok"] is True
    stored = _read_settings()
    assert stored["classifier"]["api_key"] == "jwt-token-9f3a"
    assert stored["web"]["engines"]["tavily"]["api_key"] == "tvly-aaaa"
    assert stored["connectors"]["wecom-bot"]["secret"] == "s3cretZzz"
    assert stored["connectors"]["wecom-bot"]["asr_api_key"] == "sk-asr-7777"


def test_settings_put_ignores_unresolvable_mask(client):
    """掩码 = 「未修改」占位（2026-10-29 定稿）：还原不了的置空忽略，保存
    不报错，但 •••• 绝不能落盘（否则真实流量带掩码出网炸 ASCII 编码）。"""
    _write_v2_settings()
    doc = {
        "model_configs": [
            {"id": "p1", "api_key": "••••5678", "models": ["m1"]},  # 可还原
            {"id": "ghost", "api_key": "••••abcd", "models": ["m2"]},  # 还原不了
        ],
    }
    r = client.put("/api/settings", json=doc)
    assert r.status_code == 200 and r.json()["ok"] is True
    stored = _read_settings()
    by_id = {c["id"]: c for c in stored["model_configs"]}
    assert by_id["p1"]["api_key"] == "sk-abcdefgh-5678"  # 还原回真实值
    assert by_id["ghost"]["api_key"] == ""  # 置空，掩码没落盘
    assert "••••" not in json.dumps(stored)


def test_model_configs_put_ignores_unresolvable_mask(client):
    """PUT 同语义：反解失败置空忽略（不报错、不落掩码）。"""
    _write_v2_settings()
    body = {
        "configs": [
            {"id": "ghost", "protocol": "openai-compatible",
             "base_url": "https://x/v1", "api_key": "••••abcd",
             "models": ["m1"], "default_model": "m1", "enabled": True},
        ],
    }
    r = client.put("/api/model_configs", json=body)
    assert r.status_code == 200, r.text
    stored = _read_settings()["model_configs"]
    (ghost,) = [c for c in stored if c["id"] == "ghost"]
    assert ghost["api_key"] == ""
    assert "••••" not in json.dumps(stored)


def test_model_configs_get_masks_and_put_restores(client):
    _write_v2_settings()
    got = client.get("/api/model_configs").json()
    assert got["configs"][0]["api_key"] == "••••5678"

    body = {"configs": got["configs"], "default_config": "p1"}
    r = client.put("/api/model_configs", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["configs"][0]["api_key"] == "••••5678"  # masked on the way out
    assert _read_settings()["model_configs"][0]["api_key"] == "sk-abcdefgh-5678"


def test_legacy_providers_get_masks_and_put_restores(client):
    """The legacy dict view obeys SEC-01 too — it used to hand out plaintext,
    and its PUT (what GeneralSettings' 「设为默认」 sends) persisted whatever it
    received."""
    _write_v2_settings()
    got = client.get("/api/providers").json()["providers"]["p1"]
    assert got["api_key"] == "••••5678"

    r = client.put(
        "/api/providers", json={"providers": {"p1": got}, "default_provider": "p1"}
    ).json()
    assert r["ok"] is True
    assert r["providers"]["p1"]["api_key"] == "••••5678"  # echo stays masked
    assert _read_settings()["model_configs"][0]["api_key"] == "sk-abcdefgh-5678"


def test_http_error_detail_dict_is_unwrapped(client):
    """API-05: structured errors keep the {ok:false,...} house shape."""
    r = client.get("/api/sessions/__nope__")
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "unknown session"}


def test_security_headers_present(client):
    r = client.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "SAMEORIGIN"


# ------------------------------ asr kind cards ----------------------------- #


def _asr_cfg(cid: str = "asr_main", enabled: bool = True) -> dict:
    return {
        "id": cid, "name": "千问 ASR", "kind": "asr", "protocol": "openai-compatible",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key": "sk-asr", "models": ["qwen3-asr-flash"],
        "default_model": "qwen3-asr-flash", "enabled": enabled,
    }


def test_asr_kind_roundtrip_and_chat_surfaces_exclude(client):
    """asr 卡可存取（normalize 补 kind），但 load_providers（会话/agents/
    默认链全部经它）与 get_default_config 都跳过它。"""
    base = client.get("/api/model_configs").json()["configs"]
    r = client.put(
        "/api/model_configs",
        json={"configs": [*(_chat_cfg(c) for c in base), _asr_cfg()],
              "default_config": client.get("/api/settings").json().get("default_config")},
    )
    assert r.status_code == 200, r.text
    cfgs = r.json()["configs"]
    asr = next(c for c in cfgs if c["id"] == "asr_main")
    assert asr["kind"] == "asr"  # roundtrip 保留
    assert all(c.get("kind", "chat") == "chat" for c in cfgs if c["id"] != "asr_main")
    # chat 视图与默认链都看不到 asr 卡
    assert "asr_main" not in prov_mod.load_providers()
    assert prov_mod.get_default_config() != "asr_main"


def _chat_cfg(c: dict) -> dict:
    return c


def test_asr_config_cannot_be_default(client):
    base = client.get("/api/model_configs").json()["configs"]
    r = client.put("/api/model_configs",
                   json={"configs": [*(_chat_cfg(c) for c in base), _asr_cfg()],
                         "default_config": "asr_main"})
    assert r.status_code == 400
    assert "asr" in r.json()["error"]


def test_resolve_asr_config_by_id(client):
    from ginno_runtime.asr import resolve_asr_config

    base = client.get("/api/model_configs").json()["configs"]
    r = client.put("/api/model_configs", json={
        "configs": [*(_chat_cfg(c) for c in base), _asr_cfg()],
        "default_config": None})
    assert r.status_code == 200, r.text
    got = resolve_asr_config("asr_main")
    assert got and got["model"] == "qwen3-asr-flash"
    assert got["base_url"].endswith("/compatible-mode/v1")
    # 未启用 → None；chat 卡 id / 不存在 id → None
    client.put("/api/model_configs", json={
        "configs": [*(_chat_cfg(c) for c in base), _asr_cfg(enabled=False)],
        "default_config": None})
    assert resolve_asr_config("asr_main") is None
    first_chat = next((c for c in base if c.get("enabled")), None)
    if first_chat:
        assert resolve_asr_config(first_chat["id"]) is None
    assert resolve_asr_config("nosuch") is None


def test_astra63_efforts_are_effective_without_rewriting_tags(client):
    model = "codex/gpt-6.3-astra"
    configs = []
    for name, cap in (("legacy", None), ("manual", "xhigh")):
        cfg = _relay(name, models=[model], default_model=model)
        cfg["model_tags"] = {model: {"tag": "codex"}}
        if cap:
            cfg["model_tags"][model]["max_effort"] = cap
        configs.append(cfg)
    base = client.get("/api/model_configs").json()["configs"]
    result = client.put("/api/model_configs", json={
        "configs": [*base, *configs], "default_config": "legacy",
    })
    assert result.json()["ok"] is True
    providers = client.get("/api/providers").json()["providers"]
    levels = ["low", "medium", "high", "xhigh"]
    assert providers["legacy"]["model_thinking_efforts"][model] == [*levels, "max"]
    assert providers["manual"]["model_thinking_efforts"][model] == levels
    stored = {c["id"]: c["model_tags"] for c in _read_settings()["model_configs"]}
    for cfg in configs:
        assert stored[cfg["id"]] == cfg["model_tags"]


def test_model_tags_save_load_legacy_view_and_prune(client, monkeypatch):
    shared_model = "codex/gpt-6.2-sol"
    unknown = "alias"
    first = _relay("tagged", models=[shared_model, unknown], default_model=shared_model)
    second = _relay("ordinary", models=[shared_model], default_model=shared_model)
    first["model_tags"] = {
        shared_model: {"tag": "codex", "max_effort": "ultra",
                       "anthropic_effort_field": "reasoning_effort"},
        unknown: {"tag": "codex"},
        "deleted": {"tag": "codex", "max_effort": "max"},
    }
    first["model_tag_recommendations"] = {"deleted": {"tag": "codex"}}
    base = client.get("/api/model_configs").json()["configs"]
    r = client.put("/api/model_configs", json={
        "configs": [*base, first, second], "default_config": "tagged",
    })
    assert r.json()["ok"] is True, r.text
    first["model_tags"].pop("deleted")
    model_configs = {c["id"]: c for c in client.get("/api/model_configs").json()["configs"]}
    assert model_configs["tagged"]["model_tags"] == first["model_tags"]
    assert model_configs["ordinary"]["model_tags"] == {}
    assert "model_tag_recommendations" not in model_configs["tagged"]
    persisted = {c["id"]: c for c in _read_settings()["model_configs"]}
    assert persisted["tagged"]["model_tags"] == first["model_tags"]

    providers = client.get("/api/providers").json()["providers"]
    assert providers["tagged"]["model_thinking_efforts"] == {
        shared_model: ["low", "medium", "high", "xhigh", "max", "ultra"], unknown: [],
    }
    assert "model_thinking_efforts" not in providers["ordinary"]

    # Legacy clients can omit this newer field and still preserve saved tags.
    legacy = dict(providers["tagged"])
    legacy.pop("model_tags")
    r = client.put("/api/providers", json={"providers": {"tagged": legacy}}).json()
    assert r["providers"]["tagged"]["model_tags"] == first["model_tags"]
    persisted = {c["id"]: c for c in _read_settings()["model_configs"]}
    assert "model_thinking_efforts" not in persisted["tagged"]

    # The settings form normally saves through the draft verification endpoint.
    monkeypatch.setattr(prov_mod, "verify_config_draft", lambda _: {"ok": True})
    r = client.post("/api/model_configs/verify", json={**first, "models": [shared_model]}).json()
    assert r["ok"] is True
    assert r["config"]["model_tags"] == {shared_model: first["model_tags"][shared_model]}
    stored = {cfg["id"]: cfg for cfg in prov_mod.load_configs()}
    assert stored["tagged"]["model_tags"] == r["config"]["model_tags"]


def test_model_list_recommendations_require_capability_metadata(client, monkeypatch):
    _patch_httpx_get(monkeypatch, _FakeResp(payload={"data": [
        {"id": "codex/gpt-6.2-astra"},
        {"id": "pool/gpt-6.2-sol", "owned_by": "codex"},
        {"id": "alias", "capabilities": {"model_family": "codex", "supported_reasoning_levels": [
            {"effort": "low"}, {"effort": "ultra"}, {"effort": "unknown"},
        ]}},
        {"id": "unknown", "family": "codex"},
        {"id": "other", "supported_reasoning_efforts": ["ultra"]},
    ]}))
    r = client.post("/api/model_configs/list_models", json=_DRAFT).json()
    assert r["ok"] is True
    assert r["model_tag_recommendations"] == {
        "alias": {"tag": "codex", "max_effort": "ultra"}, "unknown": {"tag": "codex"},
    }
    assert len(r["models"]) == 5


@pytest.mark.asyncio
async def test_verify_draft_keeps_event_loop_available(monkeypatch):
    import asyncio
    import threading

    from ginno_runtime.api.config import verify_model_config_endpoint

    probe_started = threading.Event()
    release_probe = threading.Event()

    def probe(_draft):
        probe_started.set()
        assert release_probe.wait(2)
        return {"ok": False, "error": "probe rejected"}

    monkeypatch.setattr(prov_mod, "verify_config_draft", probe)
    verifying = asyncio.create_task(verify_model_config_endpoint({"api_key": "fixture-key"}))
    try:
        assert await asyncio.to_thread(probe_started.wait, 2)
        assert not verifying.done()
    finally:
        release_probe.set()
        result = await verifying
    assert result["error"] == "probe rejected"


def test_provider_refresh_serializes_index_read_and_write(isolated_home, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ginno_runtime import session_meta
    from ginno_runtime.api.config import _refresh_session_metas

    providers = {"p": {"enabled": True, "models": ["new"], "default_model": "new"}}
    monkeypatch.setattr(prov_mod, "load_providers", lambda _settings: providers)
    monkeypatch.setattr(prov_mod, "get_default_provider", lambda _settings: "p")
    session_meta._session_meta_upsert("default", {
        "id": "s", "title": "before", "provider": "p", "model": "old",
    })
    read_index = session_meta._session_meta_list
    snapshot_read = Event()
    title_write_started = Event()

    def read_during_refresh(slug):
        rows = read_index(slug)
        if not snapshot_read.is_set():
            assert session_meta._IDX_LOCK._is_owned()
            snapshot_read.set()
            assert title_write_started.wait(2)
        return rows

    def rename():
        assert snapshot_read.wait(2)
        title_write_started.set()
        session_meta._session_meta_patch("default", "s", {"title": "renamed"}, touch=False)

    monkeypatch.setattr(session_meta, "_session_meta_list", read_during_refresh)
    with ThreadPoolExecutor(max_workers=2) as pool:
        renaming = pool.submit(rename)
        _refresh_session_metas()
        renaming.result()

    row, = read_index("default")
    assert row["model"] == "new"
    assert row["title"] == "renamed"
