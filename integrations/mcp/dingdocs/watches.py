"""SQLite stores routing and digests only. No network I/O in transactions."""

import asyncio
import hashlib
import json
import os
import random
import secrets
import sqlite3
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

from diff import difference
from documents import resolve, snapshot
from dws import Error


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def token():
    return secrets.token_hex(16)


class Watches:
    def __init__(self, cli, home=None):
        self.cli = cli
        root = Path(
            home or os.getenv("DINGDOCS_HOME") or Path.home() / ".local/share/dingdocs"
        )
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise Error("请为 DingDocs 指定独立的 0700 数据目录")
        path = root / "state.sqlite3"
        path.touch(mode=0o600, exist_ok=True)
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise Error("数据库权限应为 0600")
        self.db = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS docs(account TEXT,node TEXT,host TEXT,ref TEXT UNIQUE,title TEXT,
            PRIMARY KEY(account,node,host));
          CREATE TABLE IF NOT EXISTS watches(account TEXT,node TEXT,state TEXT,PRIMARY KEY(account,node));
        """)
        self.memory = OrderedDict()
        self.pending = {}
        self.locks = [asyncio.Lock() for _ in range(64)]
        self.account = None

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    async def identity(self):
        try:
            profile = await self.cli.identity()
        except Error:
            self.memory.clear()
            self.account = None
            raise
        if self.account != profile:
            self.memory.clear()
            self.account = profile
        return profile

    def lookup(self, p, ref):
        row = self.db.execute(
            "SELECT node,host,title FROM docs WHERE account=? AND ref=?",
            (digest(p), ref),
        ).fetchone()
        if not row:
            raise Error("当前账号没有该引用，请重新打开")
        node, host, title = row
        return dict(
            documentRef=ref,
            nodeId=node,
            host=host,
            title=title,
            url=f"https://{host}/i/nodes/{node}",
        )

    async def open(self, p, url):
        doc = await resolve(self.cli, p, url)
        key = digest(p), doc["nodeId"]
        ref = self.db.execute(
            """INSERT INTO docs VALUES(?,?,?,?,?) ON CONFLICT(account,node,host)
          DO UPDATE SET title=excluded.title RETURNING ref""",
            (*key, doc["host"], "doc_" + token(), doc["title"]),
        ).fetchone()[0]
        return dict(
            **doc,
            documentRef=ref,
            previewInstanceId=ref,
            view="document",
            views=["original", "snapshot"],
            watching=self.load(key).get("enabled", False),
            accountHint=key[0][:8],
        )

    def load(self, key):
        row = self.db.execute(
            "SELECT state FROM watches WHERE account=? AND node=?", key
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, key, state):
        self.db.execute(
            "INSERT OR REPLACE INTO watches VALUES(?,?,?)", (*key, json.dumps(state))
        )

    def forget(self, key):
        for entry in list(self.memory):
            if entry[:2] == key:
                del self.memory[entry]

    def states(self, p):
        return [
            json.loads(row[0])
            for row in self.db.execute(
                "SELECT state FROM watches WHERE account=?", (digest(p),)
            )
        ]

    def record(self, p, s):
        base, latest = s["base"], s["history"][-1]
        return dict(
            **self.lookup(p, s["ref"]),
            intervalSec=s["interval"],
            baselineMode=s["mode"],
            baselineId=base["id"],
            baselineAt=base["at"],
            observedId=latest["id"],
            observedAt=latest["at"],
            version=latest["version"],
            unread=base["hash"] != latest["hash"],
            metadataChanged=base["title"] != latest["title"],
            nextCheck=s["next"],
            error=s.get("error"),
        )

    def listing(self, p):
        return dict(
            watches=[self.record(p, s) for s in self.states(p) if s.get("enabled")],
            readScope="account",
        )

    def key(self, p, ref):
        return digest(p), self.lookup(p, ref)["nodeId"]

    async def full(self, p, node):
        key = digest(p), node
        if key not in self.pending:
            self.pending[key] = asyncio.create_task(snapshot(self.cli, p, node))
        task = self.pending[key]
        try:
            return await task
        finally:
            if self.pending.get(key) is task:
                del self.pending[key]

    def unwatch(self, p, ref, clear):
        key = self.key(p, ref)
        with self.transaction():
            s = self.load(key)
            if clear:
                self.db.execute("DELETE FROM watches WHERE account=? AND node=?", key)
                self.forget(key)
            elif s:
                s.update(enabled=False, lease=None, next=None)
                self.save(key, s)
        return dict(watching=False, cleared=clear)

    def mark(self, p, ref, observed):
        key = self.key(p, ref)
        with self.transaction():
            s = self.load(key)
            if not s.get("enabled"):
                raise Error("请先关注文档")
            if observed != s["base"]["id"]:
                for i, item in enumerate(s["history"]):
                    if item["id"] == observed:
                        s.update(base=item, history=s["history"][i:])
                        self.save(key, s)
                        break
                else:
                    raise Error("观测已过期，请重新查看变化")
            return self.record(p, s)

    async def refresh(
        self, p, ref, *, interval=None, mode="hash", due=False, baseline=None
    ):
        key = self.key(p, ref)
        generation = self.load(key).get("generation")
        async with self.locks[hash(key) % len(self.locks)]:
            with self.transaction():
                s = self.load(key)
                now = time.time()
                if interval is None and not s.get("enabled"):
                    raise Error("请先关注文档")
                if baseline is not None and s["base"]["id"] != baseline:
                    raise Error("基线已过期，请刷新")
                if interval is None and generation != s.get("generation"):
                    return None if due else self.changes(p, key, s)
                if s.get("retryUntil", 0) > now:
                    raise Error("DWS 限流，请在下次检查时间后重试")
                if due and s["next"] > now:
                    return
                if s.get("lease") and s["until"] > now:
                    raise Error("正在检查，请稍后重试")
                if interval is not None and (
                    not 60 <= interval <= 86400 or mode not in ("hash", "memory")
                ):
                    raise Error("请检查间隔与基线模式")
                lease = token()
                s.update(lease=lease, until=now + 90)
                self.save(key, s)
            try:
                doc = await resolve(self.cli, p, self.lookup(p, ref)["url"])
                if doc["nodeId"] != key[1]:
                    raise Error("节点目标已变化", "denied")
                snap = await self.full(p, key[1])
                if await self.identity() != p:
                    raise Error("DWS 账号已改变", "auth")
            except (Exception, asyncio.CancelledError) as exc:
                with self.transaction():
                    s = self.load(key)
                    if s.get("lease") == lease:
                        code = getattr(exc, "code", "temporary")
                        failures = min(6, s.get("failures", 0) + 1)
                        delay = max(
                            getattr(exc, "retry", 0),
                            min(900, 30 * 2**failures + random.random() * 5),
                        )
                        s.update(
                            lease=None,
                            failures=failures,
                            next=time.time() + delay,
                            retryUntil=time.time() + getattr(exc, "retry", 0),
                            error=str(exc) if isinstance(exc, Error) else "检查失败",
                        )
                        if code in ("denied", "auth", "unsupported"):
                            s.update(enabled=False, next=None)
                            self.forget(key)
                        self.save(key, s)
                raise
            with self.transaction():
                s = self.load(key)
                if s.get("lease") != lease:
                    raise Error("关注已取消或检查已过期")
                if interval is not None:
                    s.update(ref=ref, interval=interval, mode=mode, enabled=True)
                body = snap["markdown"]
                item = dict(
                    id=token(),
                    hash=digest(body),
                    at=snap["observedAt"],
                    version=snap["version"],
                    title=digest(doc["title"]),
                )
                history = s.setdefault("history", [])
                if history and all(
                    item[k] == history[-1][k] for k in ("hash", "title", "version")
                ):
                    item["id"] = history[-1]["id"]
                    history.pop()
                history.append(item)
                s.setdefault("base", item)
                s.update(
                    history=history[-8:],
                    generation=lease,
                    lease=None,
                    failures=0,
                    error=None,
                    next=time.time() + s["interval"] + random.random() * 5,
                )
                self.db.execute(
                    "UPDATE docs SET title=? WHERE account=? AND node=?",
                    (doc["title"], *key),
                )
                self.save(key, s)
                if s["mode"] == "memory":
                    self.memory[(*key, item["id"])] = body
                    while (
                        sum(map(len, self.memory.values())) > 16_000_000
                        or len(self.memory) > 128
                    ):
                        self.memory.popitem(last=False)
                else:
                    self.forget(key)
            if interval is not None or due:
                return self.record(p, s)
            return self.changes(p, key, s)

    def changes(self, p, key, s):
        record = self.record(p, s)
        before = (
            self.memory.get((*key, s["base"]["id"])) if s["mode"] == "memory" else None
        )
        after = self.memory.get((*key, record["observedId"]))
        if before is not None and after is not None:
            delta = difference(before, after)
        else:
            delta = dict(
                changed=record["unread"],
                exact=False,
                truncated=False,
                changes=[],
                message="仅有摘要，无法展示正文差异",
            )
        return dict(view="changes", **record, **delta)

    async def poll(self):
        while True:
            try:
                row = self.db.execute(
                    "SELECT 1 FROM watches WHERE json_extract(state,'$.enabled')=1 AND json_extract(state,'$.next')<=? LIMIT 1",
                    (time.time(),),
                ).fetchone()
                if row:
                    p = await self.identity()
                    ready = sorted(
                        (
                            s
                            for s in self.states(p)
                            if s.get("enabled")
                            and s["next"] <= time.time()
                            and (not s.get("lease") or s["until"] <= time.time())
                        ),
                        key=lambda s: s["next"],
                    )
                    if not ready:
                        await asyncio.sleep(25)
                    await asyncio.gather(
                        *(self.refresh(p, s["ref"], due=True) for s in ready[:2]),
                        return_exceptions=True,
                    )
            except Error:
                await asyncio.sleep(300)
            except sqlite3.Error:
                await asyncio.sleep(30)
            await asyncio.sleep(5)
