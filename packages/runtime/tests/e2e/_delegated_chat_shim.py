"""Test adapter: pump SQLite fixtures through the reference shim's JSON Lines protocol."""

import json
import queue
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "integrations" / "delegated-chat"))
from mock_shim import BINDING, CAPS, ProtocolError, Shim, wire  # noqa: E402


def main():
    shim = Shim(sys.argv[1])
    reauthorization = Path(sys.argv[1]).with_suffix(".reauth")
    contact_bind_error = Path(sys.argv[1]).with_suffix(".contact-bind-error")
    cached_recent = Path(sys.argv[1]).with_suffix(".cached-recent")
    # Opt-in: while this file exists, every later send answers "unknown" (delivery unverified).
    hold_send = Path(sys.argv[1]).with_suffix(".hold-send")
    unknown = sys.argv[2] == "unknown"
    discovery = sys.argv[2] == "contacts"
    full_auto = sys.argv[2] == "full_auto"
    selected = None
    contacts = {
        "recent": {"contact_ref": "recent", "peer_label": "陈小雨", "account_label": "演示账号", "detail": "2026-12-04 10:00:00"},
        "1001": {"contact_ref": "1001", "peer_label": "王宁", "account_label": "演示账号", "detail": "1001"},
        "1002": {"contact_ref": "1002", "peer_label": "王宁", "account_label": "演示账号", "detail": "1002"},
    }
    shim.db.executescript('''
        CREATE TABLE submits (seq INTEGER PRIMARY KEY, send_key TEXT, binding_ref TEXT, text TEXT);
        CREATE TABLE acks (cursor INTEGER PRIMARY KEY);
        CREATE TABLE controls (seq INTEGER PRIMARY KEY, active INTEGER);
    ''')
    requests = queue.Queue()

    def read_requests():
        for line in sys.stdin.buffer:
            requests.put(json.loads(line))
        requests.put(None)

    threading.Thread(target=read_requests, daemon=True).start()
    last_control = 0
    while True:
        if shim.listening:
            for event in shim.events_after(shim.sent_cursor):
                print(wire(event), flush=True)
                shim.sent_cursor = event["cursor"]
            for seq, active in shim.db.execute("SELECT * FROM controls WHERE seq > ?", (last_control,)):
                print(wire(shim.control("typing", {"active": bool(active), "ttl_ms": 6000})), flush=True)
                last_control = seq
        try:
            req = requests.get(timeout=0.02)
        except queue.Empty:
            continue
        if req is None:
            return
        method, params = req["method"], req["params"]
        events = []
        try:
            if method == "send.submit":
                if full_auto and params.get("auto_start_cursor") != shim.sent_cursor:
                    raise ProtocolError("STALE_DRAFT", "Automatic delivery requires the current cursor")
                with shim.db:
                    shim.db.execute("INSERT INTO submits(send_key,binding_ref,text) VALUES (?,?,?)",
                                    (params["send_key"], params["binding_ref"], params["text"]))
            if discovery and reauthorization.exists() and method in ("contacts.list", "contacts.bind"):
                raise ProtocolError("AUTH_REQUIRED", "Reauthorize the test account")
            if full_auto and method == "calendar.self_busy":
                assert params["binding_ref"] == BINDING and params["start"] < params["end"]
                result = {"availability": "free"}
            elif discovery and method == "contacts.authorize":
                if not reauthorization.exists():
                    raise ProtocolError("UNSUPPORTED", "No authorization pending")
                reauthorization.unlink()
                result = {"authorized": True}
            elif discovery and method == "contacts.list":
                query = params.get("query")
                if not query:
                    matches = [{**contacts["recent"], "cached": True}] if cached_recent.exists() else [contacts["recent"]]
                else:
                    matches = [contacts[key] for key in ("1001", "1002") if query in (key, "王宁")]
                result = {"contacts": matches}
            elif discovery and method == "contacts.bind":
                if contact_bind_error.exists():
                    raise ProtocolError(contact_bind_error.read_text().strip(), "Contact check failed")
                candidate = contacts.get(params.get("contact_ref"))
                if not candidate:
                    raise ProtocolError("CONTACT_EXPIRED", "Select a fresh candidate")
                selected = {"binding_ref": BINDING, "peer_label": candidate["peer_label"],
                            "account_label": candidate["account_label"]}
                result = {"binding": selected}
            elif discovery and method == "bindings.list":
                result = {"bindings": [selected] if selected else []}
            elif unknown and method == "send.submit":
                result = {"state": "unknown"}
            elif hold_send.exists() and method == "send.submit":
                result = {"state": "unknown"}
            else:
                result, events = shim.request(method, params)
            if discovery and method == "hello":
                result = {**result, "capabilities": dict(CAPS, contact_discovery=True, contact_authorization=True, requires_confirmation=True)}
            if unknown and method == "hello":
                result = {**result, "capabilities": dict(CAPS, send_lookup=False, send_idempotency=False)}
            if full_auto and method == "hello":
                result = {**result, "capabilities": dict(CAPS, requires_confirmation=True, auto_start_cursor=True, calendar_read=True)}
            if method == "sync.ack":
                with shim.db:
                    shim.db.execute("INSERT OR IGNORE INTO acks VALUES (?)", (result["acked"],))
            response = {"ok": True, "result": result}
        except ProtocolError as error:
            response = {"ok": False, "error": {"code": error.code, "message": str(error)}}
        print(wire({"type": "response", "id": req["id"], **response}), flush=True)
        for event in events:
            print(wire(event), flush=True)


if __name__ == "__main__":
    main()
