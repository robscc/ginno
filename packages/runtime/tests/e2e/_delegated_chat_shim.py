"""Test adapter: pump SQLite fixtures through the reference shim's JSON Lines protocol."""

import json
import queue
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "integrations" / "delegated-chat"))
from mock_shim import CAPS, ProtocolError, Shim, wire  # noqa: E402


def main():
    shim = Shim(sys.argv[1])
    unknown = sys.argv[2] == "unknown"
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
                with shim.db:
                    shim.db.execute("INSERT INTO submits(send_key,binding_ref,text) VALUES (?,?,?)",
                                    (params["send_key"], params["binding_ref"], params["text"]))
            if unknown and method == "send.submit":
                result = {"state": "unknown"}
            else:
                result, events = shim.request(method, params)
            if unknown and method == "hello":
                result = {**result, "capabilities": dict(CAPS, send_lookup=False, send_idempotency=False)}
            if method == "sync.ack":
                with shim.db:
                    shim.db.execute("INSERT OR IGNORE INTO acks VALUES (?)", (result["acked"],))
            response = {"ok": True, "result": result}
        except ProtocolError as error:
            response = {"ok": False, "error": {"code": error.code, "message": error.message}}
        print(wire({"type": "response", "id": req["id"], **response}), flush=True)
        for event in events:
            print(wire(event), flush=True)


if __name__ == "__main__":
    main()
