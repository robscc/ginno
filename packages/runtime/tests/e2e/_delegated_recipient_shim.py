"""Three isolated direct chats. Log every submit attempt, including duplicate send keys."""

import json
import queue
import sqlite3
import sys
import threading

PEERS = {"demo:chat-01": "王宁", "demo:chat-02": "李佳", "demo:chat-03": "赵青"}


def emit(**frame):
    print(json.dumps(frame), flush=True)


def main():
    uncertain = sys.argv[2] == "recipient_status"
    if uncertain:
        PEERS["demo:chat-02"] = "王宁"
    db = sqlite3.connect(sys.argv[1])
    db.executescript("""
        CREATE TABLE submits(seq INTEGER PRIMARY KEY, send_key TEXT, binding_ref TEXT, text TEXT);
        CREATE TABLE frames(seq INTEGER PRIMARY KEY, ref TEXT, body TEXT);
    """)
    requests = queue.Queue()

    def read():
        for line in sys.stdin:
            requests.put(json.loads(line))
        requests.put(None)

    threading.Thread(target=read, daemon=True).start()
    cursors = dict.fromkeys(PEERS, 0)
    opened = set()
    seen = 0
    while True:
        for seq, ref, body in db.execute("SELECT * FROM frames WHERE seq>? ORDER BY seq", (seen,)).fetchall():
            if ref not in opened:
                break
            seen = seq
            cursors[ref] += 1
            emit(type="event", name="message", binding_ref=ref, event_id=f"peer:{cursors[ref]}",
                 cursor=cursors[ref], data={"author": "peer", "text": body})
        try:
            request = requests.get(timeout=0.02)
        except queue.Empty:
            continue
        if request is None:
            return
        method, params = request["method"], request["params"]
        ref = params.get("binding_ref")
        if method == "hello":
            result = {"version": 1, "capabilities": {"typing": True, "replay": True, "self_events": True,
                                                     "send_lookup": False, "send_idempotency": False}}
        elif method == "bindings.list":
            result = {"bindings": [{"binding_ref": key, "peer_label": name, "account_label": "本地演示账号"}
                                   for key, name in PEERS.items()]}
        elif method == "sync.head":
            result = {"cursor": cursors[ref]}
        elif method == "sync.open":
            opened.add(ref)
            result = {"head": cursors[ref]}
        elif method == "sync.ack":
            result = {"acked": params["cursor"]}
        elif method == "send.submit":
            with db:
                row = db.execute("INSERT INTO submits(send_key,binding_ref,text) VALUES(?,?,?)",
                                 (params["send_key"], ref, params["text"]))
            result = {"state": "accepted", "remote_id": str(row.lastrowid)}
            if uncertain and ref == "demo:chat-02":
                result = {"state": "unknown"}
        else:
            raise ValueError(method)
        emit(type="response", id=request["id"], ok=True, result=result)
        if method == "sync.open":
            emit(type="event", name="sync.ready", binding_ref=ref, data={"through": cursors[ref]})


if __name__ == "__main__":
    main()
