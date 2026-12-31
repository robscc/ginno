"""Bind the control-plane snapshot and activity ticket through both queues."""

from contextvars import ContextVar

from ..hooks import prepare
from . import activity, owned_tabs, routing
from .access import BrowserSnapshot, revalidate_browser
from .relay import RelayRejected

active = ContextVar("browser_guard", default=None)


class Guard:
    def __init__(self, frame, args):
        self.sent = False
        self.frame = frame
        self.args = args
        self.ticket = activity.current_ticket()
        self.attempt = prepare.current()

    def __call__(self):
        frame = self.frame
        try:
            if self.attempt:
                self.attempt.check()
                if self.attempt.sid != frame.grant.session_id:
                    raise ValueError
            if routing.selected(frame.grant.root) != frame.backend:
                raise ValueError
            if frame.backend == "extension":
                frame.before_send()
            else:
                profile = routing.cdp_backend(frame.backend)
                if profile.conn is not frame.connection:
                    raise ValueError
                if frame.tab_id is not None:
                    tab = profile.tabs.get(frame.tab_id)
                    if not tab or (tab.target_id, id(tab)) != frame.document[:2]:
                        raise ValueError
                frame.check_policy()
            if self.ticket:
                activity.recheck(self.ticket, frame.tool, self.args)
            if frame.tab_id is not None and frame.tool != "browser_tabs_close":
                owned_tabs.check(f"{frame.backend}:{frame.tab_id}")
        except RelayRejected:
            raise
        except Exception:
            raise RelayRejected("CUA_STALE 权限、会话或页面变化，请重新观测，禁止重放。") from None


async def guarded(frame, args, dispatch):
    if not isinstance(frame, BrowserSnapshot):
        raise RelayRejected("CUA_IDENTITY_UNAVAILABLE")
    guard = Guard(frame, args)
    if (
        guard.attempt
        and guard.attempt.expected
        and guard.attempt.expected != prepare.browser_target(frame)
    ):
        raise RelayRejected("CUA_STALE 审批后目标已变化，请重新观测。")
    guard()
    try:
        # Without a listener, the just-resolved control-plane snapshot remains
        # bound through the FIFO and the final extension/CDP guards.
        if await prepare.run(frame.tool, frame.backend):
            original = (
                {**args, "paths": [f.requested for f in frame.files]} if frame.files else args
            )
            await revalidate_browser(frame, frame.tool, original)
            guard()
    except prepare.Veto as exc:
        raise RelayRejected(f"{exc.code}: {exc}") from None
    except RelayRejected:
        raise
    except Exception:
        raise RelayRejected("CUA_STALE 页面或授权已变化，请重新观测，禁止重放。") from None
    token = active.set(guard)
    try:
        return await dispatch()
    finally:
        active.reset(token)


def check_profile(method, params=None):
    """Run after the profile lock as well. Always allow cleanup of held input."""
    from .relay import RelayError

    guard = active.get()
    if not guard or guard.frame.backend not in ("profile", "embedded"):
        return
    if method.startswith("Input.") and (params or {}).get("type") in ("mouseReleased", "keyUp"):
        return
    try:
        guard()
    except RelayRejected as exc:
        if guard.sent:
            raise RelayError("CUA_STALE 已中断，结果未知，请检查页面，禁止重放。") from exc
        raise
    if method != "check":
        guard.sent = True
