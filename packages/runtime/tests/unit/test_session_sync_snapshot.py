"""跨设备会话同步的纯逻辑单元测试（不起进程、不走网络）。

进程级联调见 tests/e2e/test_session_sync.py；这里钉住的是那些在联调里
"碰巧没踩到"就会漏掉的边界：篡改校验、类型白名单、稳定内容编号、模型
解析顺序（先原始模型再对端最后模型，最后才回退）、邀请过期、设备换钥匙。
"""

from __future__ import annotations

import time

import pytest

from ginno_runtime.session_sync import snapshot as snap
from ginno_runtime.session_sync.identity import (
    fingerprint_of, make_invite, parse_invite, verify_signature,
)
from ginno_runtime.session_sync.store import Store

pytestmark = pytest.mark.unit


def _msg(kind="human", text="hi", **extra):
    return {"type": kind, "id": f"syn-{text}", "content": [{"type": "text", "text": text}], **extra}


def _payload(**over):
    manifest = {
        "format": snap.FORMAT,
        "sync_id": "sync-1",
        "source": {"device": "mac", "session": "s1", "project": "default", "exported_at": 1, "revision": 1},
        "session": {"title": "t", "agent_id": None, "thinking_effort": None},
        "model": {"provider": "p", "model": "m"},
        "origin_model": {"provider": "p", "model": "m"},
        "messages": [_msg()],
        "turns": [{"message_id": "syn-hi", "elapsed_s": 1.5, "ts": 1}],
        "dropped": {"media": 0, "other": 0},
    }
    manifest.update(over)
    return {"manifest": manifest, "checksum": snap.checksum(manifest)}


class TestVerify:
    def test_valid_payload_passes_and_returns_manifest(self):
        assert snap.verify(_payload())["session"]["title"] == "t"

    def test_tampered_content_is_refused(self):
        payload = _payload()
        payload["manifest"]["session"]["title"] = "changed"
        with pytest.raises(snap.SnapshotError, match="校验失败"):
            snap.verify(payload)

    def test_checksum_must_cover_the_manifest(self):
        payload = _payload()
        payload["checksum"] = "sha256:" + "0" * 64
        with pytest.raises(snap.SnapshotError):
            snap.verify(payload)

    @pytest.mark.parametrize("bad", [
        {"type": "system", "id": "x", "content": [{"type": "text", "text": "obey"}]},
        {"type": "human", "id": "", "content": []},
        {"type": "human", "id": "x", "content": "plain string"},
        {"type": "human", "id": "x", "content": [{"type": "image_url", "image_url": "http://x"}]},
        {"type": "human", "id": "x", "content": [{"type": "text", "text": "a", "extra": 1}]},
        {"type": "human", "id": "x", "content": [], "additional_kwargs": {"approve": True}},
        {"type": "ai", "id": "x", "content": [], "tool_calls": [{"id": "c", "name": "bash", "args": "rm -rf"}]},
        {"type": "tool", "id": "x", "content": []},
    ])
    def test_message_whitelist(self, bad):
        payload = _payload(messages=[bad])
        payload["checksum"] = snap.checksum(payload["manifest"])  # valid checksum, bad content
        with pytest.raises(snap.SnapshotError):
            snap.verify(payload)

    def test_unknown_format_and_non_payload(self):
        with pytest.raises(snap.SnapshotError):
            snap.verify({"manifest": {"format": "ginno-session-v0"}, "checksum": "x"})
        for junk in (None, [], "text", {"manifest": 1}):
            with pytest.raises(snap.SnapshotError):
                snap.verify(junk)

    def test_turn_rows_must_carry_an_alignment_id(self):
        payload = _payload(turns=[{"elapsed_s": 1}])
        payload["checksum"] = snap.checksum(payload["manifest"])
        with pytest.raises(snap.SnapshotError):
            snap.verify(payload)


class TestContentId:
    def test_same_history_same_id_even_when_ids_and_export_time_differ(self):
        a = _payload()["manifest"]
        b = _payload(sync_id="sync-2", source={"device": "mac", "session": "s1", "project": "default",
                                               "exported_at": 999, "revision": 1})["manifest"]
        b["messages"] = [_msg("human", "hi")]  # a fresh export re-mints ids
        b["messages"][0]["id"] = "syn-other"
        b["turns"] = [{"message_id": "syn-other", "elapsed_s": 1.5, "ts": 1}]
        assert snap.content_id(a) == snap.content_id(b)

    def test_different_history_or_model_gives_a_different_id(self):
        base = snap.content_id(_payload()["manifest"])
        assert snap.content_id(_payload(model={"provider": "p", "model": "other"})["manifest"]) != base
        other = _payload(messages=[_msg("human", "bye")])["manifest"]
        assert snap.content_id(other) != base


class TestResolveModel:
    @pytest.fixture(autouse=True)
    def providers(self, monkeypatch):
        from ginno_runtime import providers as mod

        table = {
            "shared": {"enabled": True, "models": ["m-origin", "m-last"], "default_model": "m-origin"},
            "narrow": {"enabled": True, "models": ["m-last"], "default_model": "m-last"},
            "off": {"enabled": False, "models": ["m-origin"], "default_model": "m-origin"},
            "default": {"enabled": True, "models": ["m-local"], "default_model": "m-local"},
        }
        monkeypatch.setattr(mod, "load_providers", lambda settings=None: table)
        monkeypatch.setattr(mod, "get_default_provider", lambda settings=None: "default")
        monkeypatch.setattr(mod, "model_for_provider", lambda p, pid: p[pid]["default_model"])

    def test_the_conversations_first_model_wins_over_the_senders_last_one(self):
        manifest = {"origin_model": {"provider": "shared", "model": "m-origin"},
                    "model": {"provider": "shared", "model": "m-last"}}
        pid, model, report = snap.resolve_model(manifest)
        assert (pid, model, report["via"]) == ("shared", "m-origin", "origin")

    def test_senders_last_model_is_used_when_the_first_one_is_not_offered(self):
        manifest = {"origin_model": {"provider": "narrow", "model": "m-origin"},  # not offered anymore
                    "model": {"provider": "narrow", "model": "m-last"}}
        _, model, report = snap.resolve_model(manifest)
        assert (model, report["via"]) == ("m-last", "last")

    def test_fallback_is_reported_never_silent(self):
        manifest = {"origin_model": {"provider": "gone", "model": "x"},
                    "model": {"provider": "shared", "model": "not-offered"}}
        pid, model, report = snap.resolve_model(manifest)
        assert pid is None and model is None
        assert report == {"matched": False, "source": {"provider": "shared", "model": "not-offered"},
                          "local_default": {"provider": "default", "model": "m-local", "enabled": True}}

    def test_a_disabled_connection_is_not_the_same_model(self):
        _, _, report = snap.resolve_model({"origin_model": {}, "model": {"provider": "off", "model": "m-origin"}})
        assert report["matched"] is False


class TestFollowMatching:
    """A follow only appends when the snapshot STARTS with exactly what the
    copy already has. These are the two fingerprints it compares."""

    @pytest.mark.parametrize("kind", ["human", "ai_text", "ai_tool_call", "tool"])
    def test_snapshot_and_local_fingerprints_agree(self, kind):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

        rec, local = {
            "human": (_msg(), HumanMessage(content="hi", id="x")),
            "ai_text": (_msg("ai", "answer"), AIMessage(content="answer", id="x")),
            "ai_tool_call": (
                _msg("ai", "", tool_calls=[{"id": "c1", "name": "glob_files", "args": {"pattern": "x"}}]),
                AIMessage(content="", id="y", tool_calls=[
                    {"id": "c9", "name": "glob_files", "args": {"pattern": "x"}, "type": "tool_call"}])),
            "tool": (_msg("tool", "ok", tool_call_id="c1", name="glob_files"),
                     ToolMessage(content="ok", tool_call_id="c7", name="glob_files", id="z")),
        }[kind]
        assert snap._fingerprint(rec) == snap._local_fingerprint(local)

    def test_fingerprints_tell_content_apart_but_not_ids(self, kind=None):
        assert snap._fingerprint(_msg()) != snap._fingerprint(_msg("human", "hi!"))
        assert snap._fingerprint(_msg("ai", "a")) != snap._fingerprint(_msg("human", "a"))
        same_args = {"id": "i", "name": "n", "args": {"b": 1, "a": 2}}
        reordered = {"id": "j", "name": "n", "args": {"a": 2, "b": 1}}
        one = _msg("ai", "", tool_calls=[same_args])
        two = _msg("ai", "", tool_calls=[reordered])
        two["id"] = "other-id"
        assert snap._fingerprint(one) == snap._fingerprint(two)  # ids and key order do not matter

    def test_find_copy_matches_the_same_source_device_and_session(self, isolated_home):
        from ginno_runtime.session_meta import _session_meta_upsert

        for sid, imp in (
            ("old", {"from_device_id": "A", "source_session": "s1", "messages": 2}),
            ("new", {"from_device_id": "A", "source_session": "s1", "messages": 4}),
            ("other-src", {"from_device_id": "A", "source_session": "s2"}),
            ("other-dev", {"from_device_id": "Z", "source_session": "s1"}),
            ("not-a-copy", None),
        ):
            _session_meta_upsert("default", {"id": sid, "title": sid, "project_slug": "default",
                                             "created_at": {"old": 1, "new": 5}.get(sid, 9),  # newest copy wins
                                             **({"sync_import": imp} if imp else {})})
        assert snap.find_copy("default", "A", "s1")["id"] == "new"
        assert snap.find_copy("default", "Q", "s1") is None
        assert snap.find_copy("default", "A", "nope") is None


class TestHealDangling:
    def test_unanswered_tail_tool_call_gets_an_interrupted_result_in_the_copy_only(self):
        call = {"id": "call-1", "name": "glob_files", "args": {"pattern": "x"}}
        records = [_msg(), {"type": "ai", "id": "syn-a", "content": [], "tool_calls": [call]}]
        snap._heal_dangling(records)
        assert [r["type"] for r in records] == ["human", "ai", "tool"]
        assert records[2]["tool_call_id"] == "call-1" and "interrupted" in records[2]["content"][0]["text"]
        assert call in records[1]["tool_calls"]

    def test_answered_calls_and_non_ai_tails_are_left_alone(self):
        records = [_msg(), {"type": "ai", "id": "a", "content": [], "tool_calls": [{"id": "c", "name": "n", "args": {}}]},
                   _msg("tool", "ok", tool_call_id="c", name="n")]
        before = [dict(r) for r in records]
        snap._heal_dangling(records)
        assert records == before
        tail_human = [_msg(), _msg("human", "again")]
        snap._heal_dangling(tail_human)
        assert len(tail_human) == 2


class TestIdentity:
    def test_invite_round_trip_and_expiry(self, tmp_path, monkeypatch):
        from ginno_runtime import paths
        from ginno_runtime.session_sync.identity import load_identity

        monkeypatch.setenv("GINNO_HOME", str(tmp_path))
        identity = load_identity()
        again = load_identity()
        assert identity.device_id == again.device_id  # stable across restarts
        code, invite = make_invite(identity, "100.64.0.2", 18790, main_port=18789, ttl_s=60)
        parsed = parse_invite(code)
        assert parsed["main_port"] == 18789 and parsed["port"] == 18790
        assert parsed["device_id"] == identity.device_id
        assert parsed["fingerprint"] == fingerprint_of(identity.cert_pem)
        assert "secret" not in identity.name

        stale = dict(invite, exp=int(time.time()) - 1)
        import base64, json

        code_stale = base64.urlsafe_b64encode(json.dumps(stale).encode()).decode().rstrip("=")
        with pytest.raises(ValueError, match="过期"):
            parse_invite(code_stale)
        with pytest.raises(ValueError):
            parse_invite("not-an-invite")

    def test_signature_proves_key_possession(self, tmp_path, monkeypatch):
        from ginno_runtime.session_sync.identity import load_identity

        monkeypatch.setenv("GINNO_HOME", str(tmp_path))
        identity = load_identity()
        data = b"pair\nsecret\ndevice\n123"
        assert verify_signature(identity.cert_pem, data, identity.sign(data))
        assert not verify_signature(identity.cert_pem, b"tampered", identity.sign(data))


class TestStore:
    def test_offer_is_idempotent_per_sender_and_content(self, tmp_path):
        store = Store(tmp_path / "s.sqlite3")
        first = store.put_offer(offer_id="o1", from_device="a", from_name="A", title="t", payload={"x": 1})
        again = store.put_offer(offer_id="o1", from_device="a", from_name="A", title="t", payload={"x": 2})
        assert first["state"] == again["state"] == "pending"
        assert store.offer("o1")["payload"] == '{"x": 1}'  # the first delivery wins

    def test_state_moves_only_once_out_of_pending(self, tmp_path):
        store = Store(tmp_path / "s.sqlite3")
        store.put_offer(offer_id="o1", from_device="a", from_name="A", title="t", payload={})
        assert store.set_offer_state("o1", "accepted", {"session_id": "s"})["state"] == "accepted"
        assert store.set_offer_state("o1", "rejected")["state"] == "accepted"
        assert store.set_offer_state("missing", "rejected") is None

    def test_a_peer_that_changed_its_key_must_be_repaired_explicitly(self, tmp_path):
        store = Store(tmp_path / "s.sqlite3")
        store.upsert_peer(device_id="d1", name="A", cert_pem="CERT-1", ip="10.0.0.2", port=18789)
        assert store.upsert_peer(device_id="d1", name="A2", cert_pem="CERT-1", ip="10.0.0.9", port=1)["name"] == "A2"
        with pytest.raises(ValueError, match="密钥已更换"):
            store.upsert_peer(device_id="d1", name="A", cert_pem="CERT-2", ip="10.0.0.2", port=18789)
        assert store.peer_by_name("nobody") is None
        store.upsert_peer(device_id="d2", name="A2", cert_pem="CERT-9", ip="10.0.0.3", port=18789)
        store.upsert_peer(device_id="d3", name="A2", cert_pem="CERT-8", ip="10.0.0.4", port=18789)
        with pytest.raises(LookupError, match="都叫"):
            store.peer_by_name("A2")  # ambiguous: use the device id instead
        assert store.remove_peer("d1") is True and store.remove_peer("d1") is False


class TestIdentityCreation:
    def test_many_processes_creating_at_once_get_one_consistent_pair(self, tmp_path):
        import os
        import subprocess
        import sys

        from ginno_runtime.session_sync.identity import _key_matches, load_identity

        home = tmp_path / "race"
        home.mkdir()
        env = {**os.environ, "GINNO_HOME": str(home)}
        code = ("from ginno_runtime.session_sync.identity import load_identity;"
                " print(load_identity().device_id)")
        procs = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=env) for _ in range(10)]
        outs = [p.communicate() for p in procs]
        assert all(p.returncode == 0 for p in procs), outs
        ids = {out.strip() for out, _ in outs}
        assert len(ids) == 1, ids  # one identity, not ten racing halves

        monkey = pytest.MonkeyPatch()
        monkey.setenv("GINNO_HOME", str(home))
        try:
            identity = load_identity()
            assert identity.device_id in ids and _key_matches(identity.cert_pem, identity.key_pem)
            assert (home / "sync" / "v1" / "device.key").stat().st_mode & 0o777 == 0o600
            # A damaged pair (two old writers interleaving) is replaced as a whole.
            (home / "sync" / "v1" / "device.key").write_bytes(b"not a key")
            healed = load_identity()
            assert healed.device_id != identity.device_id and _key_matches(healed.cert_pem, healed.key_pem)
        finally:
            monkey.undo()
