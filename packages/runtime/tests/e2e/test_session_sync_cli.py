"""跨设备会话同步 · 命令行逐个子命令（本进程内跑，覆盖率可见）。

与 test_session_sync.py 的分工：那边是两个真实进程 + 真实 TLS 的联调；这里用
一套数据目录把每个子命令走一遍，钉住输出契约与不联网的 导出 → 导入 → 继续 闭环。
"""

from __future__ import annotations

import json
import stat

import pytest
from ginno_runtime.session_sync import cli, service
from ginno_runtime.testing.fake_model import script

pytestmark = pytest.mark.e2e


def _run(capsys, *args) -> int:
    return cli.cli_main(["--json", *args])


def _json(capsys) -> dict:
    """The CLI's JSON document. The runtime may print log lines or banners on
    the same stream when it runs in-process, so take the LAST complete JSON
    object instead of parsing the whole stdout."""
    out = capsys.readouterr().out
    decoder, found = json.JSONDecoder(), []
    for i, ch in enumerate(out):
        if ch == "{" and (i == 0 or out[i - 1] == "\n"):
            try:
                value, _ = decoder.raw_decode(out, i)
                found.append(value)
            except ValueError:
                continue
    assert found, f"no JSON in CLI output:\n{out[-800:]}"
    return found[-1]


@pytest.fixture(autouse=True)
def _no_real_sidecar(monkeypatch):
    """A developer machine may have the real desktop app running. These tests
    must never route anything to it (they use an isolated data dir)."""
    monkeypatch.setattr(service, "sidecar_alive", lambda timeout=1.0: False)
    monkeypatch.setattr(service, "_sidecar_owns_this_home", lambda: False)


@pytest.fixture
def seeded(client, create_session, ws_conv, capsys):
    sid = create_session([script(text="记下了 CLI-MARKER-51")])
    with ws_conv(sid) as conv:
        conv.invoke("请记住 CLI-MARKER-51")
        conv.recv_until("message.end", "error")
    capsys.readouterr()
    return sid


def test_offline_export_then_import_gives_a_new_session_with_the_history(
    client, seeded, tmp_path, isolated_home, capsys
):
    from conftest import event_names  # noqa: F401 - keep the import contract explicit
    from ginno_runtime.checkpointer import FileCheckpointer

    async def texts(sid):
        tup = await FileCheckpointer("default").aget_tuple({"configurable": {"thread_id": sid}})
        return [str(m.content) for m in (tup.checkpoint.get("channel_values") or {}).get("messages") or []]

    import asyncio

    assert _run(capsys, "sessions") == 0
    rows = _json(capsys)["sessions"]
    assert [r["id"] for r in rows] == [seeded]  # subagent/channel sessions never show up here

    out = tmp_path / "会话 快照.json"
    assert _run(capsys, "export", "--session", seeded, "--out", str(out)) == 0
    exported = _json(capsys)
    assert exported["ok"] and exported["out"] == str(out)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600  # a conversation is private data
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["manifest"]["messages"] and "checksum" in payload and "content_id" in payload

    assert _run(capsys, "import", str(out), "--from-device", "旧电脑") == 0
    result = _json(capsys)
    new_sid = result["session_id"]
    assert new_sid != seeded and result["messages"] == len(payload["manifest"]["messages"])
    assert "model" in result
    assert len(_json(capsys)["sessions"] if _run(capsys, "sessions") == 0 else []) == 2
    assert "CLI-MARKER-51" in "".join(asyncio.run(texts(new_sid)))
    assert "CLI-MARKER-51" in "".join(asyncio.run(texts(seeded)))  # the source is untouched

    # An unknown session is a clean error, not a traceback.
    assert _run(capsys, "export", "--session", "no-such-session") == 1
    assert _json(capsys)["error"] == "NOT_FOUND"


def test_tampered_file_is_refused_and_nothing_is_created(client, seeded, tmp_path, capsys):
    out = tmp_path / "snap.json"
    assert _run(capsys, "export", "--session", seeded, "--out", str(out)) == 0
    capsys.readouterr()
    payload = json.loads(out.read_text(encoding="utf-8"))
    payload["manifest"]["messages"][0]["content"][0]["text"] = "改过的内容"
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert _run(capsys, "import", str(out)) == 1
    assert _json(capsys)["error"] in {"BAD_SNAPSHOT", "IMPORT_FAILED"}
    assert _run(capsys, "sessions") == 0
    assert len(_json(capsys)["sessions"]) == 1
    assert _run(capsys, "import", str(tmp_path / "missing.json")) == 1
    assert _json(capsys)["error"] == "BAD_FILE"


def test_device_and_inbox_commands_without_a_listener(client, isolated_home, capsys, monkeypatch):
    assert _run(capsys, "devices") == 0 and _json(capsys)["peers"] == []
    assert _run(capsys, "status") == 0
    status = _json(capsys)
    assert status["ip"] is None and status["device"]["name"]  # not listening, but a real identity
    assert _run(capsys, "inbox") == 0 and _json(capsys)["offers"] == []
    assert _run(capsys, "auto-accept", "on") == 0 and _json(capsys)["auto_accept"] is True
    assert _run(capsys, "auto-accept", "off") == 0 and _json(capsys)["auto_accept"] is False

    assert _run(capsys, "unpair", "nobody") == 1 and _json(capsys)["error"] == "UNKNOWN_PEER"
    assert _run(capsys, "accept", "ffff") == 1 and _json(capsys)["error"] == "NOT_FOUND"
    assert _run(capsys, "reject", "ffff") == 1

    monkeypatch.setattr(cli, "tailscale_ipv4", lambda binary=None: None)  # not on the Tailnet
    assert _run(capsys, "doctor") == 1 and _json(capsys)["ok"] is False
    monkeypatch.setattr(cli, "tailscale_ipv4", lambda binary=None: "100.64.0.9")
    assert _run(capsys, "doctor") == 0
    assert _json(capsys)["tailscale_ip"] == "100.64.0.9"

    # Sending/pulling needs a paired peer; pairing needs a real invite.
    assert _run(capsys, "send", "--session", "x", "--to", "nobody") == 1
    assert _json(capsys)["error"] == "UNKNOWN_PEER"
    assert _run(capsys, "pull", "--peer", "nobody", "--session", "x") == 1
    # A malformed pasted code is a clean error, never a traceback.
    assert _run(capsys, "pair", "join", "--code", "garbage") == 1
    bad = _json(capsys)
    assert bad["error"] == "BAD_INVITE" and "邀请码无法解析" in bad["detail"]


def test_serve_refuses_unsafe_bind_in_process(client, isolated_home, capsys, monkeypatch):
    monkeypatch.delenv("GINNO_SYNC_ALLOW_LOOPBACK", raising=False)
    assert _run(capsys, "serve", "--ip", "0.0.0.0") == 1
    assert _json(capsys)["error"] == "UNSAFE_BIND"
    assert _run(capsys, "serve", "--ip", "127.0.0.1") == 1  # loopback only with the explicit test flag
    assert _json(capsys)["error"] == "UNSAFE_BIND"
    assert _run(capsys, "pair", "invite", "--ip", "0.0.0.0") == 1
    assert _json(capsys)["error"] == "UNSAFE_BIND"


def test_reclaim_needs_a_handoff_and_then_raises_the_epoch(client, seeded, capsys):
    from ginno_runtime.session_sync import authority

    refused = _run(capsys, "reclaim", "--session", seeded)
    assert refused != 0 and _json(capsys)["error"] == "NOT_HANDED_OFF"
    assert authority.readonly_reason(seeded) is None  # nothing was written

    found = __import__("ginno_runtime.session_meta", fromlist=["_find_meta"])._find_meta(seeded)
    authority.set_authority(found[1], seeded, lineage=f"peer/{seeded}", writable=False, epoch=3,
                            holder="linux-box", holder_id="peer")
    assert authority.readonly_reason(seeded) == "sync_handoff"

    assert _run(capsys, "reclaim", "--session", seeded) == 0
    out = _json(capsys)
    assert out["ok"] and out["writable"] is True and out["epoch"] == 4 and out["notified"] is False
    assert authority.readonly_reason(seeded) is None  # we write again


def test_handoff_export_stamps_the_lineage_before_the_request_leaves(client, seeded, capsys):
    """Offering a handoff must make OUR session findable by lineage at once:
    if we never record the accept (crash, offline), the peer's "I hold it now"
    still has to reach us. Until then we keep the right."""
    import asyncio

    from ginno_runtime.session_sync import authority, service

    assert authority.readonly_reason(seeded) is None
    payload = asyncio.run(service.export_payload(service.State(), seeded, handoff=True))
    assert payload["access"] == "exclusive" and payload["epoch"] == 1
    found = __import__("ginno_runtime.session_meta", fromlist=["_find_meta"])._find_meta(seeded)
    mine = authority.authority_of(found[0])
    assert mine["writable"] is True and mine["epoch"] == 0
    assert mine["lineage"] == payload["lineage"] and mine["synced"] == len(payload["manifest"]["messages"])
    assert authority.readonly_reason(seeded) is None  # still ours until the peer accepts
    # A plain send names the conversation too, so the receiver can always find its own copy.
    plain = asyncio.run(service.export_payload(service.State(), seeded))
    assert plain["lineage"] == mine["lineage"] and "access" not in plain
    assert [e["lineage"] for e in plain["authority"]] == [mine["lineage"]]

