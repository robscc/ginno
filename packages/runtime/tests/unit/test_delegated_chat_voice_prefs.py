"""Per-contact tone preferences: storage, REST, and prompt wiring for delegated chat."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from ginno_runtime import paths
from ginno_runtime.delegated_chat import voice_prefs
from ginno_runtime.delegated_chat.turns import LocalTurnDriver, _voice_context
from test_delegated_chat_coordinator import BINDING, create, phase  # noqa: F401
from test_delegated_chat_coordinator import runtime as runtime  # noqa: F401

pytestmark = pytest.mark.unit
BASE = "/api/delegated-chat/voice-prefs"
CONTACT = voice_prefs.contact_key(BINDING["instance_id"], BINDING["binding_ref"])
OTHER = voice_prefs.contact_key("shim", "account:other")


@pytest.fixture
def store(tmp_path):
    return voice_prefs.VoicePrefs(tmp_path / "prefs" / "voice-prefs.json")


# --------------------------------------------------------------------------- #
# Storage


def test_set_get_list_and_clear(store):
    assert store.path.is_file() is False and store.list() == {} and store.get(CONTACT) is None
    assert store.tone_text(*BINDING.values()) is None
    entry = store.set(CONTACT, "  对张工用正式语气、简短、先说结论  ")
    assert entry["tone_text"] == "对张工用正式语气、简短、先说结论"
    assert store.path.is_file()
    on_disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert on_disk == {CONTACT: {"tone_text": entry["tone_text"], "updated_at": entry["updated_at"]}}
    assert set(entry) == {"tone_text", "updated_at"} and entry["updated_at"].endswith("+00:00")
    # A fresh instance reads the same document back.
    reread = voice_prefs.VoicePrefs(store.path)
    assert reread.get(CONTACT) == entry
    assert reread.tone_text("shim", "account:chat") == entry["tone_text"]
    # Other contacts are untouched.
    assert reread.tone_text("shim", "account:other") is None
    reread.set(OTHER, "随意一点")
    assert list(reread.list()) == [CONTACT, OTHER]
    # Blank text clears only that contact.
    assert reread.set(OTHER, "   ") is None
    assert list(reread.list()) == [CONTACT]
    reread.clear(CONTACT)
    assert reread.list() == {} and json.loads(store.path.read_text(encoding="utf-8")) == {}
    reread.clear(CONTACT)  # idempotent


def test_set_rejects_oversized_text_without_writing(store):
    with pytest.raises(ValueError):
        store.set(CONTACT, "x" * (voice_prefs.MAX_TONE_TEXT + 1))
    assert store.path.exists() is False
    assert store.set(CONTACT, "x" * voice_prefs.MAX_TONE_TEXT)["tone_text"] == "x" * voice_prefs.MAX_TONE_TEXT


def test_tone_text_never_raises_on_broken_document(store):
    store.path.parent.mkdir(parents=True)
    store.path.write_text("{not json", encoding="utf-8")
    assert store.tone_text(*BINDING.values()) is None
    store.path.write_text("[1, 2]", encoding="utf-8")
    assert store.tone_text(*BINDING.values()) is None
    assert store.tone_text("", "binding") is None and store.tone_text("shim", None) is None
    with pytest.raises((OSError, ValueError)):
        store.list()


def test_malformed_entries_are_ignored_and_overwritten(store):
    store.path.parent.mkdir(parents=True)
    store.path.write_text(json.dumps({
        "bad:1": "text", "bad:2": {"tone_text": "  "}, "bad:3": {"tone_text": 3},
        "good:1": {"tone_text": "ok", "updated_at": "t"},
    }), encoding="utf-8")
    assert list(store.list()) == ["good:1"]
    store.set(CONTACT, "new")
    assert set(store.list()) == {"good:1", CONTACT}


def test_default_store_lives_in_app_data_home(isolated_home):
    assert voice_prefs.default_path() == isolated_home / voice_prefs.FILENAME
    assert paths.home() == isolated_home
    assert voice_prefs.store() is voice_prefs.store()
    voice_prefs.store().set("a:b", "hello")
    assert (isolated_home / voice_prefs.FILENAME).is_file()
    voice_prefs.store().clear("a:b")


# --------------------------------------------------------------------------- #
# Prompt wiring


def _payload(context, tone):
    return _voice_context(context, context.get("profile"), tone)


def test_voice_context_is_unchanged_without_preference():
    context = {"goal": "g", "scope": "s", "guidance": ["x"], "profile": {"name": "直接", "traits": "简洁"}}
    baseline = {
        "goal": "g", "scope": "s", "private_guidance": ["x"],
        "voice": {"name": "直接", "traits": "简洁", "samples": ""}, "message_count": 1,
    }
    assert _payload(context, None) == baseline
    assert json.dumps(_payload(context, None), ensure_ascii=False, sort_keys=True) == json.dumps(
        baseline, ensure_ascii=False, sort_keys=True)
    assert _payload(context, "正式、简短") == {**baseline, "contact_tone_preference": "正式、简短"}


class _Model:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.requests.append(json.loads(messages[1].content))
        item = next(self.responses)
        return await item() if callable(item) else item


def _context(tmp_path_factory, **overrides):
    from ginno_runtime.session_meta import _session_meta_upsert
    _session_meta_upsert("default", {"id": "owner-tone"})
    workspace = paths.session_files_dir("default", "owner-tone").resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    return {
        "id": "mandate-tone", "execution_id": "exec-tone", "turn_id": "turn-tone",
        "session_id": "owner-tone", "project_slug": "default", "goal": "确认评审",
        "scope": "仅讨论时间", "revision": 1, "profile": {"name": "直接", "traits": "简洁"},
        "guidance": [], "resources": [], "records": [], **overrides,
    }


async def _run(context):
    model = _Model([AIMessage(content=json.dumps({"action": "reply", "text": "草稿"}))] * 2)
    driver = LocalTurnDriver(model_factory=lambda *_: model)

    async def refresh():
        return context

    async def emit(kind, text):
        pass

    await driver.run(context, refresh, emit)
    await driver.preview(context, "试说一句", context["profile"])
    return model.requests  # [turn payload, preview payload]


async def test_turn_prompt_includes_saved_preference_only_for_that_contact(isolated_home, tmp_path_factory):
    store = voice_prefs.store()
    store.set(OTHER, "随意一点")
    without = await _run(_context(tmp_path_factory, instance_id=BINDING["instance_id"], binding_ref=BINDING["binding_ref"]))
    # Another contact's preference never leaks into this one, and a mandate without a
    # contact (legacy context) is byte-identical to the pre-feature payload.
    for payload in without:
        assert "contact_tone_preference" not in payload
        assert "随意一点" not in json.dumps(payload, ensure_ascii=False)
    legacy = await _run(_context(tmp_path_factory))
    assert legacy == without

    store.set(CONTACT, "对张工用正式语气、简短、先说结论")
    with_pref = await _run(_context(tmp_path_factory, instance_id=BINDING["instance_id"], binding_ref=BINDING["binding_ref"]))
    for before, after in zip(without, with_pref):
        assert after == {**before, "contact_tone_preference": "对张工用正式语气、简短、先说结论"}
    other = await _run(_context(tmp_path_factory, instance_id="shim", binding_ref="account:other"))
    assert all(p["contact_tone_preference"] == "随意一点" for p in other)

    # Clearing restores the exact baseline prompt, even if the document becomes unreadable.
    store.clear(CONTACT)
    assert await _run(_context(tmp_path_factory, instance_id=BINDING["instance_id"], binding_ref=BINDING["binding_ref"])) == without
    (isolated_home / voice_prefs.FILENAME).write_text("garbage", encoding="utf-8")
    assert await _run(_context(tmp_path_factory, instance_id=BINDING["instance_id"], binding_ref=BINDING["binding_ref"])) == without


async def test_coordinator_passes_contact_to_the_turn_context(runtime, isolated_home):
    running, clock, shim, driver, events = runtime
    voice_prefs.store().set(CONTACT, "正式")
    async with running() as service:
        await phase(service, await create(service, mode="auto"), "ready")
        assert len(driver.calls) == 1
        context = driver.calls[0]
        assert (context["instance_id"], context["binding_ref"]) == (BINDING["instance_id"], BINDING["binding_ref"])
        assert "contact_tone_preference" not in context  # resolved by the turn driver, not the coordinator
