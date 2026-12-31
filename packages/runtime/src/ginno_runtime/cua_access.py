"""Local CUA authority. All state transitions run synchronously on the sidecar loop.

Only the scheduler registers delegation edges. Tool inputs never name an owner,
resource, generation or approval. Only pre-dispatch graph interrupts can resume.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import paths
from .origin_guard import DEFAULT_ALLOWED_ORIGINS, LOOPBACK_ORIGIN_RE
from .service_tier import local_chat
from .session_meta import _find_meta
from .session_sync.authority import readonly_reason


class Blocked(PermissionError):
    pass


class Stale(ValueError):
    pass


_parents: dict[str, str] = {}


def delegated(child: str, parent: str) -> None:
    _parents[child] = parent


def local_ui(peer) -> bool:
    """Use the same browser boundary for the session WS and approval HTTP calls."""
    if not peer.client or peer.client.host not in ("127.0.0.1", "::1"):
        return False
    # Websocket.base_url may carry ws:// rather than http://.
    address = (
        str(peer.base_url).rstrip("/").replace("ws://", "http://").replace("wss://", "https://")
    )
    return bool(
        LOOPBACK_ORIGIN_RE.fullmatch(address)
        and peer.headers.get("origin")
        in (*DEFAULT_ALLOWED_ORIGINS, address, "http://localhost:3000", "http://127.0.0.1:3000")
        and not any(k in peer.headers for k in ("forwarded", "x-forwarded-for", "x-forwarded-host"))
    )


def ui_attached(sid: str) -> bool:
    from .server_shared import _SESSION_WS

    return any(local_ui(ws) for ws in _SESSION_WS.get(sid, ()))


def family_running(sid: str) -> bool:
    """Granting is out-of-turn, including any active descendants of this root."""
    from .server_shared import _RUNNING_TURNS

    for active in tuple(_RUNNING_TURNS):
        seen = set()
        while active and active not in seen:
            if active == sid:
                return True
            seen.add(active)
            active = _parents.get(active)
    return False


def local_meta(sid: str) -> tuple[dict, str]:
    found = _find_meta(sid) if sid else None
    if not found:
        raise Blocked("APP_APPROVAL_UNAVAILABLE 请在本机主会话中操作。")
    meta, slug = found
    if readonly_reason(sid) or any(
        meta.get(k)
        for k in ("remote_peer", "channel", "archived", "readonly", "read_only", "workflow_id")
    ):
        raise Blocked("APP_APPROVAL_UNAVAILABLE 请切换到本机可写会话。")
    return meta, slug


def root_session(sid: str) -> str:
    seen = set()
    while sid not in seen:
        seen.add(sid)
        meta, _ = local_meta(sid)
        parent = meta.get("parent_session_id")
        if local_chat(meta) and not parent and not meta.get("subagent"):
            return sid
        if (
            not parent
            or _parents.get(sid) != parent
            or meta.get("type") != "subagent"
            or (meta.get("subagent") or {}).get("mode", "standard") != "standard"
        ):
            break
        sid = parent
    raise Blocked("APP_APPROVAL_UNAVAILABLE 请让根会话单独处理，分叉不继承授权。")


@dataclass(frozen=True)
class Grant:
    session_id: str
    root: str
    resources: tuple[str, ...]
    generations: tuple[str, ...]


@dataclass(frozen=True)
class Card:
    grant: Grant
    tool: str
    missing: tuple[str, ...]
    deadline: float
    tab_id: int | None = None
    action: str | None = None


class Access:
    def __init__(self, path: Path):
        self.path = path
        self.secret = secrets.token_bytes(32)
        self.versions: dict[str, int] = {}
        self.sessions: dict[str, set[str]] = {}
        self.pending: dict[str, Card] = {}
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict) or any(v not in ("allow", "deny") for v in data.values()):
            raise Blocked("CUA_STORE_INVALID 请检查本机授权文件。")
        self.permanent = data

    def generation(self, sid: str, key: str) -> str:
        payload = json.dumps([sid, key, self.versions.get(key, 0)]).encode()
        return hmac.digest(self.secret, payload, hashlib.sha256).hex()

    def snapshot(self, sid: str, keys: tuple[str, ...]) -> Grant:
        root = root_session(sid)
        return Grant(sid, root, keys, tuple(self.generation(root, k) for k in keys))

    def state(self, root: str, key: str) -> str:
        if decision := self.permanent.get(key):
            return decision
        return "session" if key in self.sessions.get(root, ()) else "ask"

    def prune(self) -> None:
        for token, card in list(self.pending.items()):
            g = card.grant
            if time.monotonic() >= card.deadline or any(
                self.generation(g.root, k) != v for k, v in zip(g.resources, g.generations)
            ):
                del self.pending[token]

    def require(self, sid: str, keys: tuple[str, ...], tool: str, *, tab_id=None, action=None) -> Grant:
        grant = self.snapshot(sid, keys)
        states = {k: self.state(grant.root, k) for k in keys}
        if "deny" in states.values():
            raise Blocked("CUA_DENIED 本机已拒绝，请用户在授权管理中修改后再试。")
        missing = tuple(k for k in keys if states[k] == "ask")
        if not missing:
            return grant
        if sid != grant.root or not ui_attached(sid):
            raise Blocked("APP_APPROVAL_UNAVAILABLE 请通知用户在本机根会话中发起操作。")
        self.prune()
        if not any((c.grant, c.tool, c.tab_id, c.action) == (grant, tool, tab_id, action) for c in self.pending.values()):
            if len(self.pending) >= 128:
                raise Blocked("APP_APPROVAL_UNAVAILABLE 请先处理待授权请求。")
            self.pending[secrets.token_hex(16)] = Card(grant, tool, missing, time.monotonic() + 120, tab_id, action)
        raise Blocked(
            "CUA_AUTH_REQUIRED 请用户查看本机会话授权卡，授权后重新发起操作。禁止自行批准。"
        )

    def revalidate(self, grant: Grant) -> None:
        if self.snapshot(grant.session_id, grant.resources) != grant or any(
            self.state(grant.root, k) not in ("allow", "session") for k in grant.resources
        ):
            raise Blocked("CUA_STALE 授权已变化，请重新请求。")

    def view(self, sid: str) -> dict:
        self.prune()
        return {
            "resources": [
                dict(
                    resource=k,
                    generation=self.generation(sid, k),
                    decision=self.permanent.get(k, "ask"),
                    session=k in self.sessions.get(sid, ()),
                )
                for k in sorted(self.permanent.keys() | self.sessions.get(sid, set()))
                if not k.startswith("embedded-auto:")
            ],
            "pending": [
                dict(
                    request_id=token,
                    code="CUA_AUTH_REQUIRED",
                    session_id=sid,
                    actions=["session", "allow", "deny"],
                    risk="授权后可查看标签来源，并在所列站点读取页面或操作已登录账号。仍受工具审批限制。",
                    tool=c.tool,
                    tab_id=c.tab_id,
                    action=c.action,
                    resources=c.grant.resources,
                    missing=c.missing,
                    expires_in=max(0, int(c.deadline - time.monotonic())),
                )
                for token, c in self.pending.items()
                if c.grant.root == sid
            ],
        }

    def decide(self, sid: str, request_id: str, decision: str) -> None:
        self.prune()
        card = self.pending.get(request_id)
        if (
            not card
            or card.grant.root != sid
            or self.snapshot(sid, card.grant.resources) != card.grant
        ):
            raise Stale
        self._apply(sid, card.missing, decision)

    def grant_missing(self, sid: str, grant: Grant, missing: tuple[str, ...], decision: str) -> None:
        if (decision not in ("allow", "session") or sid != grant.root or not missing
                or self.snapshot(sid, grant.resources) != grant
                or any(self.state(sid, k) == "deny" for k in grant.resources)
                or tuple(k for k in grant.resources if self.state(sid, k) == "ask") != missing):
            raise Stale
        self._apply(sid, missing, decision)

    def manage(self, sid: str, resource: str, generation: str, decision: str) -> None:
        if (
            generation != self.generation(sid, resource)
            or resource.startswith("embedded-auto:")
            or self.state(sid, resource) == "ask"
            or root_session(sid) != sid
        ):
            raise Stale
        self._apply(sid, (resource,), decision)

    def _apply(self, sid: str, keys: tuple[str, ...], decision: str) -> None:
        if decision not in ("allow", "deny", "ask", "session", "revoke"):
            raise Stale
        data = self.permanent.copy()
        for k in keys:
            if decision in ("allow", "deny"):
                data[k] = decision
            elif decision == "ask":
                data.pop(k, None)
            elif decision == "session" and data.get(k) == "deny":
                raise Stale
        if data != self.permanent:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix("." + secrets.token_hex(12))
            with tmp.open("x") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(data, f)
            os.replace(tmp, self.path)
            self.permanent = data
        for k in keys:
            if decision == "deny":
                for allowed in self.sessions.values():
                    allowed.discard(k)
            elif decision == "session":
                self.sessions.setdefault(sid, set()).add(k)
            elif decision == "revoke":
                self.sessions.get(sid, set()).discard(k)
            self.versions[k] = self.versions.get(k, 0) + 1
        self.prune()
        if decision in ('deny', 'ask', 'revoke'):
            from .browser.activity import tracks
            for track in tracks.values():
                for tab, state in tuple(track.tabs.items()):
                    if not set(keys).isdisjoint(state.resources):
                        track.invalidate(tab, 'permission_changed')


@lru_cache(maxsize=1)
def _access(home: Path) -> Access:
    return Access(home / "cua_access.json")


def access() -> Access:
    return _access(paths.home())
