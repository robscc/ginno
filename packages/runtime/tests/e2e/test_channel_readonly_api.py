"""E2E: channel sessions (wecom/dingtalk) are read-only at the API layer too.

2026-11-16: the desktop renders channel sessions read-only (ChatStream
isChannel), but a raw WS invoke/steer could still converse into them — a
UI-only restriction is no restriction. The WS gate must reject invoke, steer,
and @session delivery targeting a channel session, while the adapters' own
in-process path stays unaffected. Legacy sessions carrying only the channel
field (pre type-marker) are covered too.
"""

from __future__ import annotations

import json

import pytest
from conftest import as_fake_model, events_of
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def _mk_session(client, patch_build_model, **extra):
    patch_build_model(as_fake_model(script(text="ok")))
    r = client.post(
        "/api/sessions",
        json={"project_slug": "default", "workspace": "/tmp", **extra},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok"), body
    return body.get("session_id") or body.get("id")


def _is_readonly_error(events):
    return any(
        e.get("event") == "error"
        and e.get("i18n_key") == "stream.error_channel_readonly"
        for e in events
    )


def _readonly_errors(events):
    return [e for e in events if e.get("event") == "error"
            and e.get("i18n_key") == "stream.error_channel_readonly"]


def test_invoke_into_wecom_session_rejected(client, ws_conv, patch_build_model):
    sid = _mk_session(client, patch_build_model, type="channel", channel="wecom", title="ro-wecom")
    with ws_conv(sid) as conv:
        conv.invoke("hello from desktop")
        events = conv.recv_until("error", "message.end")
    # exactly one rejection, as the first (and only) event: no model step ran
    errs = _readonly_errors(events)
    assert len(errs) == 1, events
    assert events[0] is errs[0], "the rejection must precede any other event"
    assert not events_of(events, "turn.start"), (
        "no turn may start in a channel session via WS invoke"
    )
    # nothing was persisted: the invoke must not enter the channel session's history
    msgs = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert "hello from desktop" not in json.dumps(msgs, ensure_ascii=False), msgs


def test_invoke_into_dingtalk_session_rejected(client, ws_conv, patch_build_model):
    sid = _mk_session(client, patch_build_model, type="channel", channel="dingtalk", title="ro-ding")
    with ws_conv(sid) as conv:
        conv.invoke("hello from desktop")
        events = conv.recv_until("error", "message.end")
    assert _is_readonly_error(events), events


def test_steer_into_channel_session_rejected(client, ws_conv, patch_build_model):
    sid = _mk_session(client, patch_build_model, type="channel", channel="wecom", title="ro-steer")
    with ws_conv(sid) as conv:
        conv.send({"type": "steer", "text": "inject", "steer_id": "s-ro"})
        events = conv.recv_until("error", "message.end")
    assert _is_readonly_error(events), events


def test_legacy_channel_field_only_rejected(client, ws_conv, patch_build_model):
    # Sessions created before the type marker carry only `channel`.
    sid = _mk_session(client, patch_build_model, channel="wecom", title="ro-legacy")
    with ws_conv(sid) as conv:
        conv.invoke("hello from desktop")
        events = conv.recv_until("error", "message.end")
    assert _is_readonly_error(events), events


def test_normal_session_invoke_unaffected(client, ws_conv, patch_build_model):
    sid = _mk_session(client, patch_build_model, title="ro-normal")
    # (the session already holds the scripted "ok" model from _mk_session)
    with ws_conv(sid) as conv:
        conv.invoke("hello")
        events = conv.recv_until("message.end", "error")
    # the gate is scoped to channel sessions: a normal invoke runs a full turn
    assert not _is_readonly_error(events), events
    assert [e["event"] for e in events if e["event"] in ("turn.start", "message.end")] == [
        "turn.start", "message.end"
    ]
    assert events[-1]["event"] == "message.end"
    # and the reply is the model's text, persisted in history
    msgs = client.get(f"/api/sessions/{sid}/history").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"], msgs
    assert msgs[-1]["blocks"][0] == {"kind": "text", "text": "ok"}