"""``ginno sync`` — 跨设备会话同步命令行（macOS 与无桌面 Linux 共用）。

    ginno sync doctor                         检查 Tailscale 与本机身份
    ginno sync pair invite                    生成邀请并等待对方加入（5 分钟）
    ginno sync pair join                      用对方给的邀请加入（从标准输入读）
    ginno sync devices / unpair <名称>         已配对设备
    ginno sync serve [--ip] [--port]          前台运行同步监听（默认绑 Tailscale 地址）
    ginno sync status / sessions              状态、可共享的本机会话
    ginno sync export --session <id>          导出快照文件
    ginno sync import <文件>                  从快照文件导入
    ginno sync send --session <id> --to <设备>  发送副本到已配对设备
    ginno sync pull --peer <设备> --session <id>  从已配对设备拉取并导入
    ginno sync send … --follow               对方已有副本时只追加新消息（跟上最新进展）
    ginno sync send … --mirror               同上，但对方那份是只读镜像（要改就 /fork）
    ginno sync send … --handoff              交接：对方从此执行这段对话，这边变为只读
    ginno sync send … --files               连同这个会话的上传附件（仅 uploads；单文件 ≤10MB，总量 ≤50MB）
    ginno sync auto-send --session <会话> --to <设备> [--off]   每回合结束后自动同步（或关闭）
    ginno sync run --session <会话> --prompt <话>   远程继续：由持有执行权的对方执行这一回合
    ginno sync reclaim <会话>                 接回：在这台设备上重新执行（代次加一，对方下次通信时自动转为只读）
    ginno sync inbox / accept <id> / reject <id>  收件箱
    ginno sync auto-accept on|off             是否自动接收发来的副本

有监听在跑时，本机操作经它的控制接口执行（同一个进程写数据）；没有则就地执行。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import uuid
from pathlib import Path

from . import service
from .identity import tailscale_ipv4
from .service import PORT, SyncError
from .snapshot import SnapshotError


def _out(json_mode: bool, data, text: str = "") -> None:
    """Always flush: ``pair invite`` prints the code and then blocks waiting
    for the other side, and a caller reading our stdout must not wait for it."""
    if json_mode:
        print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)
    elif text:
        print(text, flush=True)


def _fail(json_mode: bool, exc: Exception) -> int:
    if isinstance(exc, (SyncError, SnapshotError)):
        detail, code = getattr(exc, "detail", "") or str(exc), getattr(exc, "code", "ERROR")
    elif isinstance(exc, (ValueError, LookupError)):
        detail, code = str(exc), "BAD_INPUT"  # user input problem: print it, never a traceback
    else:
        raise exc
    _out(json_mode, {"ok": False, "error": code, "detail": detail}, f"错误：{code} {detail}".strip())
    return 1


def _resolve_peer(store, name: str) -> dict:
    peer = store.peer_by_name(name)
    if not peer:
        matches = [p for p in store.peers() if p["device_id"].startswith(name)]
        if len(matches) == 1:
            peer = matches[0]
    if not peer:
        raise SyncError(404, "UNKNOWN_PEER", f"没有配对过「{name}」这台设备")
    return peer


def _my_ip(args_ip: str | None) -> str:
    ip = args_ip or tailscale_ipv4()
    if not ip:
        raise SyncError(400, "NO_TAILSCALE", "没有找到 Tailscale 地址：确认 Tailscale 已登录，或用 --ip 指定")
    return ip


def _inline_state() -> service.State:
    return service.State()


# --------------------------------------------------------------------------- #
def cmd_doctor(args) -> int:
    from .identity import load_identity, sync_dir

    identity = load_identity()
    ip = tailscale_ipv4(args.ts_binary)
    status = service.control("GET", "/control/status")
    data = {
        "ok": bool(ip), "device": {"name": identity.name, "device_id": identity.device_id,
                                   "fingerprint": identity.fingerprint},
        "tailscale_ip": ip, "listening": bool(status), "data_dir": str(sync_dir()),
        "peers": [p["name"] for p in (status or {}).get("peers", [])] if status else None,
        "default_port": PORT,
    }
    _out(args.json, data, "\n".join(filter(None, [
        f"本机      {identity.name}（{identity.short}）",
        f"Tailscale {ip or '未找到——确认已登录，或用 --ip 指定'}",
        f"监听      {'运行中' if status else '未运行（ginno sync serve）'}",
        f"数据目录  {sync_dir()}",
    ])))
    return 0 if ip else 1


def cmd_pair_invite(args) -> int:
    from .identity import load_identity

    state = _inline_state()
    ip = _my_ip(args.ip)
    # The joiner must be told where the SYNC listener is (not the pairing
    # port): the running one if there is, else --port / the default.
    listening = service.control("GET", "/control/status") or {}
    main_port = args.port or (listening.get("port") if listening.get("ip") else None) or service.PORT
    pair_port = service.free_port()  # never a fixed port: it would collide across devices
    code, invite = service.create_invite(state, ip, port=pair_port, ttl_s=args.minutes * 60, main_port=main_port)

    def announce() -> None:
        # Only now is it safe to share the code: the pairing port is accepting.
        _out(args.json, {"ok": True, "invite": code, "expires_in_s": args.minutes * 60},
             f"把下面这行发给对方（{args.minutes} 分钟内有效）：\n\n{code}\n\n等待对方加入…")

    try:
        peer = asyncio.run(service.serve_pairing(
            state, ip, pair_port, invite, timeout_s=args.minutes * 60, on_listening=announce))
    except service.SyncError as exc:
        raise exc
    except OSError as exc:
        raise SyncError(400, "BIND_FAILED", f"无法监听 {ip}:{pair_port}（{exc.strerror or exc}）") from exc
    if not peer:
        _out(args.json, {"ok": False, "error": "TIMEOUT"}, "没有人加入，邀请已作废。")
        return 1
    _out(args.json, {"ok": True, "paired": {k: v for k, v in peer.items() if k != "cert_pem"}},
         f"已配对：{peer['name']}（{peer['device_id'][:12]}）")
    return 0


def cmd_pair_join(args) -> int:
    ip = _my_ip(args.ip)
    text = args.code or sys.stdin.read()
    if not text.strip():
        raise SyncError(400, "NO_INVITE", "没有读到邀请：用 --code 传入，或通过管道输入")
    peer = service.join(text.strip(), my_ip=ip, my_port=args.port)
    _out(args.json, {"ok": True, "paired": {k: v for k, v in peer.items() if k != "cert_pem"}},
         f"已配对：{peer['name']}（{peer['device_id'][:12]}）。运行 ginno sync serve 后对方才能连到本机。")
    return 0


def cmd_devices(args) -> int:
    peers = _inline_state().store.peers()
    public = [{k: v for k, v in p.items() if k != "cert_pem"} for p in peers]
    _out(args.json, {"ok": True, "peers": public},
         "\n".join(f"{p['name']:<20} {p['ip']}:{p['port']}  {p['device_id'][:12]}" for p in public) or "还没有配对任何设备")
    return 0


def cmd_unpair(args) -> int:
    state = _inline_state()
    peer = _resolve_peer(state.store, args.name)
    done = service.control("POST", "/control/unpair", {"device_id": peer["device_id"]})
    if done is None:
        state.store.remove_peer(peer["device_id"])
        state.refresh_trust()
    _out(args.json, {"ok": True}, f"已移除配对：{peer['name']}")
    return 0


def _sidecar_listener(enabled: bool) -> dict:
    """Turn the desktop runtime's embedded listener on or off."""
    import httpx

    try:
        with httpx.Client(base_url=service.SIDECAR, trust_env=False, timeout=60.0) as c:
            resp = c.post("/api/sync/listener", json={"enabled": enabled})
    except httpx.HTTPError as exc:
        raise SyncError(502, "SIDECAR_UNREACHABLE", "桌面版运行时没有响应") from exc
    data = resp.json()
    if resp.status_code >= 400:
        detail = data.get("detail") if isinstance(data.get("detail"), dict) else data
        raise SyncError(resp.status_code, str((detail or {}).get("code") or "LISTENER_FAILED"),
                        str((detail or {}).get("detail") or ""))
    return data


def cmd_serve(args) -> int:
    from .identity import load_identity

    ip = _my_ip(args.ip)
    service._check_bind_ip(ip)  # unsafe bind is refused before anything else
    existing = service.control("GET", "/control/status")
    if existing and not args.replace:
        if existing.get("via_sidecar") and not existing.get("listening"):
            # The desktop runtime owns this data dir: let IT start the listener
            # instead of becoming a second writer next to it.
            started = _sidecar_listener(True)
            _out(args.json, started, f"桌面版已启动同步监听：{started.get('ip')}:{started.get('port')}。"
                                     "关闭桌面版后它随之停止。")
            return 0 if started.get("ok") else 1
        raise SyncError(409, "ALREADY_RUNNING", "同步监听已经在运行")
    state = service.State()
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - non-POSIX
            pass
    print(f"ginno sync: 监听 {ip}:{args.port}（本机 {state.identity.name}）", flush=True)
    try:
        loop.run_until_complete(service.Listener(state, ip, args.port).run(stop))
    finally:
        loop.close()
    return 0


def cmd_status(args) -> int:
    data = service.control("GET", "/control/status")
    if data is None:
        from .identity import load_identity

        identity = load_identity()
        data = {"ok": True, "device": {"name": identity.name, "device_id": identity.device_id},
                "ip": None, "port": None, "peers": _inline_state().store.peers(),
                "inbox": {"pending": 0, "total": 0}, "auto_accept": None}
    public_peers = [{k: v for k, v in p.items() if k != "cert_pem"} for p in data.get("peers") or []]
    listen = f"{data.get('ip')}:{data.get('port')}" if data.get("ip") else "未运行"
    inbox = data.get("inbox") or {}
    _out(args.json, {**data, "peers": public_peers}, "\n".join(filter(None, [
        f"本机      {data.get('device', {}).get('name')}（{data.get('device', {}).get('device_id', '')[:12]}）",
        f"监听      {listen}",
        f"已配对    {', '.join(p['name'] for p in public_peers) or '无'}",
        f"收件箱    {inbox.get('pending', 0)} 条待处理 / 共 {inbox.get('total', 0)} 条",
        None if data.get("auto_accept") is None else f"自动接收  {'开' if data['auto_accept'] else '关'}",
    ])))
    return 0


def _local_sessions() -> list[dict]:
    return service.shareable_sessions("default")


def cmd_sessions(args) -> int:
    if args.peer:
        from .identity import load_identity

        state = _inline_state()
        peer = _resolve_peer(state.store, args.peer)
        client = service.PeerClient(peer, state.identity)
        try:
            rows = client.call("GET", "/sync/v1/sessions")["sessions"]
        finally:
            client.close()
    else:
        rows = _local_sessions()
    _out(args.json, {"ok": True, "sessions": rows},
         "\n".join(f"{r['id']}  {r.get('title') or '(无标题)'}" for r in rows) or "没有可共享的会话")
    return 0


def _model_note(result: dict) -> str:
    """Say out loud when the other device's model could not be kept."""
    model = result.get("model") or {}
    if model.get("matched") is not False:
        return ""
    src, dst = model.get("source") or {}, model.get("local_default") or {}
    note = (f"\n模型：对端用的 {src.get('provider')}/{src.get('model')} 在本机不可用，"
            f"改用本机默认 {dst.get('provider')}/{dst.get('model') or '（未设置）'}")
    if not dst.get("enabled"):
        note += "\n注意：本机默认连接没有启用，发消息前请先在设置里启用一个模型连接。"
    return note


def _export(session_id: str, *, follow: bool = False, mirror: bool = False, handoff: bool = False,
            files: bool = False) -> dict:
    """Build a snapshot: through the running listener if there is one (it owns
    the data dir), else in this process."""
    data = service.control("POST", "/control/export",
                           {"session_id": session_id, "follow": follow, "mirror": mirror,
                            "handoff": handoff, "files": files})
    if data is not None:
        return data["payload"]
    return asyncio.run(service.export_payload(
        _inline_state(), session_id, follow=follow, mirror=mirror, handoff=handoff, files=files))


def _import(payload: dict, from_device: str) -> dict:
    data = service.control("POST", "/control/import", {"payload": payload, "from_device": from_device})
    if data is not None:
        return data["result"]
    state = _inline_state()
    return asyncio.run(service._import(state, payload, from_device))


def cmd_export(args) -> int:
    payload = _export(args.session)
    if args.out:
        path = Path(args.out).expanduser()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        _out(args.json, {"ok": True, "out": str(path), "messages": len(payload["manifest"]["messages"])},
             f"已导出 {len(payload['manifest']['messages'])} 条消息到 {path}")
    else:
        print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_import(args) -> int:
    """Import a snapshot FILE (the offline counterpart of ``export``): the
    same validation and model resolution as a network delivery."""
    try:
        payload = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(400, "BAD_FILE", f"读不了快照文件：{exc}") from exc
    result = _import(payload, getattr(args, "from_device", None) or "文件导入")
    _out(args.json, {"ok": True, **result},
         f"已导入为会话 {result.get('session_id')}：{result.get('messages')} 条消息" + _model_note(result))
    return 0


def cmd_send(args) -> int:
    from .identity import load_identity

    state = _inline_state()
    peer = _resolve_peer(state.store, args.to)
    payload = _export(args.session, follow=args.follow, mirror=args.mirror, handoff=args.handoff,
                      files=args.files)
    client = service.PeerClient(peer, state.identity, timeout=service.TURN_TIMEOUT_S)
    result = client.send_offer(payload)  # kept open: attachments may follow on it

    def yield_right(epoch: int) -> None:
        body = {"session_id": args.session, "writable": False, "epoch": epoch,
                "holder": peer["name"], "holder_id": peer["device_id"]}
        if service.control("POST", "/control/authority", body) is None:
            service.set_local_authority(args.session, writable=False, epoch=epoch, holder=peer["name"],
                                        holder_id=peer["device_id"], my_device_id=state.identity.device_id)

    # Remember "--auto" where the data dir is owned: through the listener when
    # there is one, else in this process (after_send does it).
    auto_kind = ("mirror" if args.mirror else "follow") if args.auto else ""
    remembered = bool(auto_kind) and service.control(
        "POST", "/control/auto-send",
        {"session_id": args.session, "to_device_id": peer["device_id"], "to_device": peer["name"],
         "access": auto_kind, "files": args.files}) is not None
    rights = service.after_send(state, args.session, peer, result, yield_right=yield_right,
                                auto="" if remembered else auto_kind, client=client, payload=payload)
    if args.files:
        listed = (payload.get("files") or {})
        rights["files"] = {**(rights.get("files") or {}), "skipped": listed.get("skipped") or []}
    rights["auto"] = bool(rights.get("auto")) or remembered
    client.close()
    if rights.get("handed_off"):
        text = (f"已交接：这段对话现在由「{rights['holder']}」执行，这台设备上的会话变为只读。"
                "对方把它交回后恢复。")
        _out(args.json, {"ok": True, **result, **rights}, text)
        return 0
    if result["state"] == "accepted" and (result.get("result") or {}).get("session_id"):
        text = f"已发送，对方已导入为会话 {result['result']['session_id']}"
        if result["result"].get("updated"):
            text = (f"已同步最新进展：对方会话 {result['result']['session_id']} 新增 "
                    f"{result['result'].get('messages', 0)} 条消息")
        if result["result"].get("readonly"):
            text += "（对方那份是只读镜像）"
    elif result["state"] == "pending":
        text = "已发送。对方需要在收件箱里接受（ginno sync inbox）。"
        if args.handoff:
            text = "已发出交接请求。对方接受之前，这台设备上仍可继续对话；接受之后这里变为只读。"
    if args.files and (payload.get("files") or {}).get("skipped"):
        text += f"　有 {len(payload['files']['skipped'])} 个附件因超限或不是普通文件而未同步。"
    else:
        text = f"对方状态：{result['state']}"
    _out(args.json, {"ok": True, **result, **rights}, text)
    return 0


def cmd_auto_send(args) -> int:
    """Switch automatic after-turn sync for a session on (to one device) or off."""
    if args.off:
        data = service.control("POST", "/control/auto-send", {"session_id": args.session, "off": True})
        if data is None:
            data = {"ok": True, "auto": False, "removed": service.auto.clear_auto(args.session)}
        _out(args.json, data, "已关闭：这个会话的回合结束后不再自动同步。" if data.get("removed")
             else "这个会话本来就没有开自动同步。")
        return 0
    state = _inline_state()
    peer = state.store.peer_by_name(args.to) or state.store.peer(args.to)
    if not peer:
        raise SyncError(404, "UNKNOWN_DEVICE", f"没有配对过的设备：{args.to}")
    body = {"session_id": args.session, "to_device_id": peer["device_id"], "to_device": peer["name"],
            "access": "mirror" if args.mirror else "follow", "files": args.files}
    data = service.control("POST", "/control/auto-send", body)
    if data is None:
        data = {"ok": True, "auto": True, "files": args.files, "to": peer["name"]}
        service.auto.set_auto(args.session, to_device_id=peer["device_id"], to_device=peer["name"],
                              access=body["access"], files=args.files)
    _out(args.json, data, f"已开启：每回合结束后自动同步给「{peer['name']}」。"
         + ("连同上传附件。" if args.files else ""))
    return 0


def cmd_reclaim(args) -> int:
    """Take a handed-off conversation back on THIS device. Raises the epoch by
    one, so the device that held it yields as soon as the two exchange
    anything; if it is reachable right now it is told immediately."""
    from .identity import load_identity

    state = _inline_state()
    mine = service.authority_of_session(args.session)
    if not mine:
        raise SyncError(409, "NOT_HANDED_OFF", "这个会话没有交接过，不需要接回")
    epoch = int(mine.get("epoch") or 0) + 1
    body = {"session_id": args.session, "writable": True, "epoch": epoch, "holder": "", "holder_id": ""}
    data = service.control("POST", "/control/authority", body)
    if data is None:
        data = service.set_local_authority(args.session, writable=True, epoch=epoch,
                                           my_device_id=state.identity.device_id)
    previous = str(mine.get("holder_id") or "")
    notified = False
    if previous:
        peer = state.store.peer(previous)
        if peer:
            client = service.PeerClient(peer, state.identity, timeout=10.0)
            try:
                client.push_authority(service.authority_entries(state))
                notified = True
            except SyncError:
                pass  # offline: it yields on the next exchange
            finally:
                client.close()
    holder = mine.get("holder") or "对方"
    text = (f"已接回：这段对话重新由这台设备执行（代次 {data['epoch']}）。"
            + (f"已通知「{holder}」，它那边随之变为只读。" if notified else
               f"没能连上「{holder}」：它下次与这台设备通信时会自动转为只读；在那之前请别让它继续这段对话。"))
    _out(args.json, {"ok": True, **data, "notified": notified}, text)
    return 0


def cmd_run(args) -> int:
    """Continue a handed-off conversation from HERE: the holder runs the turn."""
    from . import remote

    body = {"session_id": args.session, "prompt": args.prompt}
    data = service.control("POST", "/control/remote-turn", body)
    if data is None:
        data = {"ok": False, **remote.continue_on_holder(_inline_state(), args.session, args.prompt)}
    data.pop("events", None)
    if data.get("ok"):
        text = data.get("text") or "对方执行完了这一回合，但没有返回文字。"
        if data.get("interrupted"):
            text += "（这一回合停在对方设备上的一个确认步骤，请去那边处理）"
    else:
        text = f"对方执行失败：{data.get('outcome') or '没有完成'}"
    _out(args.json, data, text)
    return 0 if data.get("ok") else 1


def cmd_pull(args) -> int:
    from .identity import load_identity

    state = _inline_state()
    peer = _resolve_peer(state.store, args.peer)
    client = service.PeerClient(peer, state.identity)
    try:
        payload = client.pull_snapshot(args.session)
    finally:
        client.close()
    result = _import(payload, peer["name"])
    text = f"已导入为会话 {result.get('session_id')}：{result.get('messages')} 条消息" + _model_note(result)
    _out(args.json, {"ok": True, **result}, text)
    return 0


def cmd_inbox(args) -> int:
    data = service.control("GET", "/control/inbox")
    rows = (data or {}).get("offers") if data else _inline_state().store.offers()
    _out(args.json, {"ok": True, "offers": rows}, "\n".join(
        f"{o['offer_id'][:12]}  [{o['state']}]  {o['from_name']}  「{o['title']}」" for o in rows or []
    ) or "收件箱是空的")
    return 0


def _offer_id(prefix: str) -> str:
    store = _inline_state().store
    matches = [o for o in store.offers() if o["offer_id"].startswith(prefix)]
    if len(matches) != 1:
        raise SyncError(404, "NOT_FOUND", "找不到这条投递（ginno sync inbox 查看编号）")
    return matches[0]["offer_id"]


def cmd_accept(args) -> int:
    offer_id = _offer_id(args.offer)
    data = service.control("POST", f"/control/inbox/{offer_id}/accept")
    if data is None:
        state = _inline_state()
        data = asyncio.run(service.accept_offer(state, offer_id))
    result = data.get("result") or {}
    text = f"已导入为会话 {result.get('session_id')}：{result.get('messages')} 条消息" + _model_note(result)
    _out(args.json, {"ok": True, **data}, text)
    return 0


def cmd_reject(args) -> int:
    offer_id = _offer_id(args.offer)
    data = service.control("POST", f"/control/inbox/{offer_id}/reject")
    if data is None:
        _inline_state().store.set_offer_state(offer_id, "rejected")
    _out(args.json, {"ok": True}, "已拒绝。")
    return 0


def cmd_auto_accept(args) -> int:
    enabled = args.state == "on"
    data = service.control("POST", "/control/auto-accept", {"enabled": enabled})
    if data is None:
        _inline_state().store.set("auto_accept", enabled)
    _out(args.json, {"ok": True, "auto_accept": enabled}, f"自动接收：{'开' if enabled else '关'}")
    return 0


def cmd_continue(args) -> int:
    """Diagnostic: run ONE headless turn on an existing session and print the
    reply — proves an imported session still carries its context."""
    async def run() -> str:
        from ..scheduler import _last_assistant_text
        from ..api.sessions import _ensure_session
        from ..api.stream.turn import _run_stream
        from .. import server_shared as shared

        session = _ensure_session(args.session)
        if not session:
            raise SyncError(404, "NOT_FOUND", "会话不存在或无法加载")
        # Say it here too (the turn itself already refuses): a bare "FAILED"
        # would read as a broken session instead of a read-only one.
        from .authority import READONLY_ZH, readonly_reason

        if readonly_reason(args.session):
            raise SyncError(423, "READONLY", READONLY_ZH)
        turn_id = uuid.uuid4().hex
        config = {"configurable": {
            "thread_id": args.session, "project_slug": session["project_slug"],
            "agent_id": session.get("agent_id"), "turn_id": turn_id, "user_text": args.prompt,
            "usage_source": "sync-verify",
        }}
        shared._RUNNING_TURNS[args.session] = turn_id
        try:
            await _run_stream(None, session["graph"], config, args.prompt, session,
                              session.get("agent_id"), origin="schedule")
        finally:
            if shared._RUNNING_TURNS.get(args.session) == turn_id:
                shared._RUNNING_TURNS.pop(args.session, None)
        # This process is about to exit: let the automatic sync it may have
        # started finish first (it cannot outlive the interpreter).
        from . import auto

        await asyncio.to_thread(auto.flush, args.session)
        return await _last_assistant_text(args.session, session["project_slug"])

    reply = asyncio.run(run())
    _out(args.json, {"ok": True, "reply": reply}, reply)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ginno sync", description="跨设备会话同步（Tailscale）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--ts-binary", help="tailscale 可执行文件路径（找不到时指定）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    pair = sub.add_parser("pair").add_subparsers(dest="pair_cmd", required=True)
    inv = pair.add_parser("invite", help="生成邀请并等待对方加入")
    inv.add_argument("--minutes", type=int, default=5)
    inv.add_argument("--ip", help="监听地址（默认取 Tailscale 地址）")
    inv.add_argument("--port", type=int, help="本机同步监听端口（默认取正在运行的监听）")
    inv.set_defaults(fn=cmd_pair_invite)
    join = pair.add_parser("join", help="用邀请加入对方")
    join.add_argument("--code", help="邀请码（默认从标准输入读）")
    join.add_argument("--ip", help="本机地址（默认取 Tailscale 地址）")
    join.add_argument("--port", type=int, default=PORT)
    join.set_defaults(fn=cmd_pair_join)
    sub.add_parser("devices").set_defaults(fn=cmd_devices)
    unp = sub.add_parser("unpair", help="移除配对")
    unp.add_argument("name")
    unp.set_defaults(fn=cmd_unpair)
    serve = sub.add_parser("serve", help="前台运行同步监听")
    serve.add_argument("--ip")
    serve.add_argument("--port", type=int, default=PORT)
    serve.add_argument("--replace", action="store_true", help="允许与已有监听并存（不建议）")
    serve.set_defaults(fn=cmd_serve)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sess = sub.add_parser("sessions", help="列出可共享的会话")
    sess.add_argument("--peer", help="列出对方设备上的会话")
    sess.set_defaults(fn=cmd_sessions)
    exp = sub.add_parser("export", help="导出快照")
    exp.add_argument("--session", required=True)
    exp.add_argument("--out", help="写到文件（默认打印到标准输出）")
    exp.set_defaults(fn=cmd_export)
    imp = sub.add_parser("import", help="从快照文件导入（export 的离线对应）")
    imp.add_argument("file")
    imp.add_argument("--from-device", default="文件导入", help="来源设备名（仅作记录）")
    imp.set_defaults(fn=cmd_import)
    send = sub.add_parser("send", help="发送副本到已配对设备")
    send.add_argument("--session", required=True)
    send.add_argument("--to", required=True, help="设备名称")
    send.add_argument("--follow", action="store_true",
                      help="对方已有这份副本时，只追加这边新增的消息，不再新建会话")
    send.add_argument("--mirror", action="store_true",
                      help="像 --follow 一样跟上进展，但对方的副本是只读的（对话在这台设备上执行）")
    send.add_argument("--handoff", action="store_true",
                      help="把执行权交给对方：对方的副本从此可写，这台设备上的会话变为只读")
    send.add_argument("--auto", action="store_true",
                      help="以后每回合结束都自动把新消息同步给对方（对方需开启自动接收）")
    send.add_argument("--files", action="store_true",
                      help="连同这个会话的上传附件（仅 uploads 目录；单文件 ≤10MB，总量 ≤50MB；不跟随符号链接）")
    send.set_defaults(fn=cmd_send)
    pull = sub.add_parser("pull", help="从已配对设备拉取并导入")
    pull.add_argument("--peer", required=True)
    pull.add_argument("--session", required=True)
    pull.set_defaults(fn=cmd_pull)
    sub.add_parser("inbox").set_defaults(fn=cmd_inbox)
    acc = sub.add_parser("accept", help="接受一条投递并导入")
    acc.add_argument("offer")
    acc.set_defaults(fn=cmd_accept)
    rej = sub.add_parser("reject", help="拒绝一条投递")
    rej.add_argument("offer")
    rej.set_defaults(fn=cmd_reject)
    auto = sub.add_parser("auto-accept", help="自动接收发来的副本")
    auto.add_argument("state", choices=["on", "off"])
    auto.set_defaults(fn=cmd_auto_accept)
    autosend = sub.add_parser("auto-send", help="回合结束后自动同步：开启（指定设备）或关闭")
    autosend.add_argument("--session", required=True, help="会话编号")
    autosend.add_argument("--to", help="目标设备（名称或编号）；省略时须与 --off 同用")
    autosend.add_argument("--mirror", action="store_true", help="对方那份保持只读")
    autosend.add_argument("--off", action="store_true", help="关闭这个会话的自动同步")
    autosend.add_argument("--files", action="store_true", help="自动同步时连同上传附件")
    autosend.set_defaults(fn=cmd_auto_send)

    run = sub.add_parser("run", help="在已交接的会话上发一句话：由持有执行权的对方设备执行")
    run.add_argument("--session", required=True, help="会话编号")
    run.add_argument("--prompt", required=True, help="要发送的话（纯文本）")
    run.set_defaults(fn=cmd_run)

    reclaim = sub.add_parser("reclaim", help="接回已交接的会话：在这台设备上重新执行")
    reclaim.add_argument("--session", required=True, help="会话编号")
    reclaim.set_defaults(fn=cmd_reclaim)

    cont = sub.add_parser("_continue", help="诊断：在已有会话上无界面跑一个回合")
    cont.add_argument("--session", required=True)
    cont.add_argument("--prompt", required=True)
    cont.set_defaults(fn=cmd_continue)
    return parser


def cli_main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (SyncError, SnapshotError, LookupError, ValueError) as exc:
        return _fail(args.json, exc)
