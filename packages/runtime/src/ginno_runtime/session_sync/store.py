"""同步状态库：已配对设备、收件箱、少量设置。一个 GINNO_HOME 一份 SQLite。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from .identity import SYNC_DIRNAME

_SCHEMA = """
CREATE TABLE IF NOT EXISTS peers (
  device_id TEXT PRIMARY KEY, name TEXT NOT NULL, cert_pem TEXT NOT NULL,
  ip TEXT NOT NULL, port INTEGER NOT NULL, paired_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS inbox (
  offer_id TEXT PRIMARY KEY, from_device TEXT NOT NULL, from_name TEXT NOT NULL,
  title TEXT NOT NULL, received_at INTEGER NOT NULL, state TEXT NOT NULL,
  payload TEXT NOT NULL, result TEXT);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path | None = None):
        from .. import paths

        self.path = Path(path) if path else paths.home() / SYNC_DIRNAME / "state.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._db.commit()
        self.path.chmod(0o600)  # created lazily by the first statement above

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- peers ----
    def peers(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM peers ORDER BY paired_at").fetchall()
        return [dict(r) for r in rows]

    def peer(self, device_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM peers WHERE device_id=?", (device_id,)).fetchone()
        return dict(row) if row else None

    def peer_by_name(self, name: str) -> dict | None:
        with self._lock:
            rows = self._db.execute("SELECT * FROM peers WHERE name=?", (name,)).fetchall()
        if len(rows) > 1:
            raise LookupError(f"有 {len(rows)} 台设备都叫「{name}」，请改用设备 ID")
        return dict(rows[0]) if rows else None

    def upsert_peer(self, *, device_id: str, name: str, cert_pem: str, ip: str, port: int) -> dict:
        if self.peer(device_id) and self.peer(device_id)["cert_pem"] != cert_pem:
            raise ValueError("这台设备的密钥已更换，请先移除旧配对后重新配对")
        with self._lock:
            self._db.execute(
                "INSERT INTO peers(device_id,name,cert_pem,ip,port,paired_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(device_id) DO UPDATE SET name=excluded.name, ip=excluded.ip, port=excluded.port",
                (device_id, name[:60], cert_pem, ip, int(port), int(time.time())))
            self._db.commit()
        return self.peer(device_id)

    def remove_peer(self, device_id: str) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM peers WHERE device_id=?", (device_id,))
            self._db.commit()
        return cur.rowcount > 0

    # ---- inbox ----
    def offers(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT offer_id,from_device,from_name,title,received_at,state,result FROM inbox "
                "ORDER BY received_at DESC").fetchall()
        return [dict(r) for r in rows]

    def offer(self, offer_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM inbox WHERE offer_id=?", (offer_id,)).fetchall()
        return dict(row[0]) if row else None

    def put_offer(self, *, offer_id: str, from_device: str, from_name: str, title: str, payload: dict) -> dict:
        """Idempotent on (sender, snapshot checksum): a retried send returns
        the same offer instead of a second copy."""
        with self._lock:
            self._db.execute(
                "INSERT INTO inbox(offer_id,from_device,from_name,title,received_at,state,payload) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(offer_id) DO NOTHING",
                (offer_id, from_device, from_name[:60], title[:120], int(time.time()), "pending",
                 json.dumps(payload, ensure_ascii=False)))
            self._db.commit()
        return self.offer(offer_id)

    def set_offer_state(self, offer_id: str, state: str, result: dict | None = None) -> dict | None:
        with self._lock:
            self._db.execute("UPDATE inbox SET state=?, result=? WHERE offer_id=? AND state='pending'",
                             (state, json.dumps(result, ensure_ascii=False) if result is not None else None,
                              offer_id))
            self._db.commit()
        return self.offer(offer_id)

    # ---- settings ----
    def get(self, key: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)))
            self._db.commit()
