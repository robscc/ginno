"""Event-loop local browser activity. Never store page text, key values or coordinates."""

from __future__ import annotations

import asyncio
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..connectors.events import connector_events

RECENT = 30.0
# Only positive evidence of contention can delay an operation. Silence is unknown.
QUIET = {2: (1.0, 4.0), 3: (0.5, 2.0)}
SIGNALS = {
    "blur",
    "focus",
    "hidden",
    "visible",
    "pointer",
    "keyboard",
    "closed",
    "moved",
    "takeover",
    "navigation",
}
_pending: dict[str, dict] = {}


def take(session: str) -> str | None:
    event = _pending.pop(session, None)
    if not event:
        return None
    recovery = (
        "Control belongs to the user. Use browser_handoff and wait for explicit return."
        if event["held"]
        else "Do not reclaim focus or replay input."
    )
    return (
        f"[Browser activity: {event['kind']}, {event['backend']} generation={event['generation']} "
        f"windowId={event['windowId']} tabId={event['tabId']}] "
        "Browser state changed. Discard previous refs and coordinates on affected tabs. "
        "Observe again with browser_read_page or a full screenshot before acting. "
        f"{recovery}"
    )


@dataclass
class Observation:
    last: float = float("-inf")
    stale: bool = False
    stale_kind: str = ""
    coordinates: bool = True
    refs: set[str] | None = None


@dataclass
class WindowTab:
    document: tuple = ()
    resources: tuple = ()
    window: int | None = None
    revision: int = 0
    last_input: float = float("-inf")
    away: set[str] = field(default_factory=set)
    held: bool = False
    busy: bool = False
    sessions: dict[str, Observation] = field(default_factory=dict)


@dataclass(frozen=True)
class Ticket:
    backend: str
    generation: int
    tab: int
    session: str
    revision: int


class Activity:
    def __init__(self, backend, clock=time.monotonic, sleep=asyncio.sleep):
        self.backend = backend
        self.clock = clock
        self.sleep = sleep
        self.generation = 0
        self.tabs: dict[int, WindowTab] = {}

    def reconnect(self):
        for tab, state in self.tabs.items():
            self.invalidate(tab, "disconnected")
            for obs in state.sessions.values():
                obs.last = float("-inf")
            self.tabs[tab] = WindowTab(sessions=state.sessions, held=state.held)
        self.generation += 1
        return self.generation

    def watch(self, session, tab):
        state = self.tabs.setdefault(tab, WindowTab())
        state.sessions.setdefault(session, Observation())
        return Ticket(self.backend, self.generation, tab, session, state.revision)

    def emit(self, session, tab, kind, notify=False):
        state = self.tabs[tab]
        data = dict(
            sessionId=session,
            backend=self.backend,
            generation=self.generation,
            windowId=state.window,
            tabId=tab,
            kind=kind,
            held=state.held,
            requiresObservation=state.sessions[session].stale,
        )
        if notify and session:
            _pending[session] = data
        connector_events().emit("browser_activity", data)

    def invalidate(self, tab, kind, *, actor=None):
        state = self.tabs[tab]
        from ..tools.read_snapshot import forget_page

        state.revision += 1
        for session, obs in state.sessions.items():
            forget_page(session, tab)
            if session == actor:
                continue
            obs.stale, obs.stale_kind, obs.coordinates, obs.refs = True, kind, False, set()
            recent = self.clock() - obs.last <= RECENT
            if recent:
                self.emit(session, tab, kind, notify=True)

    def forget_session(self, session):
        from ..tools.read_snapshot import forget_page

        for tab, state in self.tabs.items():
            if session in state.sessions:
                forget_page(session, tab)
                state.sessions[session] = Observation(stale=True, coordinates=False, refs=set())

    def signal(self, generation, tab, window, kind):
        if (
            generation != self.generation
            or type(tab) is not int
            or (tab not in self.tabs and kind != "watch")
            or type(window) is not int
            or not isinstance(kind, str)
            or kind not in SIGNALS | {"watch"}
        ):
            return
        state = self.tabs.setdefault(tab, WindowTab())
        if state.window is not None and state.window != window and kind != "moved":
            return
        state.window = window
        if kind == "watch":
            return
        if kind == "takeover":
            state.held = True
            self.invalidate(tab, kind)
            return
        if kind in ("keyboard", "pointer"):
            state.last_input = self.clock()
        if kind in ("blur", "hidden"):
            state.away.add(kind)
        elif kind in ("focus", "visible"):
            state.away.discard("blur" if kind == "focus" else "hidden")
        self.invalidate(tab, kind)

    def handoff(self, session, tab, held):
        ticket = self.watch(session, tab)
        self.tabs[tab].held = held
        self.tabs[tab].sessions[session].last = self.clock()
        self.invalidate(tab, "takeover" if held else "returned")
        return ticket

    def check(self, ticket, args, level=4, *, wait=False, name=None):
        from .relay import RelayRejected

        state = self.tabs.get(ticket.tab)
        if not state or ticket.generation != self.generation or ticket.backend != self.backend:
            raise RelayRejected("WINDOW_CHANGED: observe the current browser connection")
        if state.held:
            raise RelayRejected(
                "USER_ACTIVE: await explicit return via browser_handoff; do not replay"
            )
        if level in QUIET and state.away:
            raise RelayRejected("USER_ACTIVE: wait for user return; do not reclaim focus")
        obs = state.sessions[ticket.session]
        refs = [args.get(key) for key in ("ref", "ref_id", "triggerRef")]
        if (
            level in QUIET
            and (obs.stale or ticket.revision != state.revision)
            and self.clock() - state.last_input < QUIET[level][0]
        ):
            raise RelayRejected("USER_ACTIVE: input changed the page; observe again")
        # A full navigation does not act on observed refs/coordinates: the page
        # it lands on is chosen by the URL, not by a snapshot. A page-load
        # "navigation" signal must not veto the next navigate — otherwise
        # "navigate → read → navigate" always fails STALE_SNAPSHOT. Other
        # invalidations (another session, takeover, cross-backend tab collision)
        # still block it.
        nav_after_load = name == "browser_navigate" and obs.stale_kind == "navigation"
        if (
            ticket.revision != state.revision
            or (obs.stale and not nav_after_load)
            or (obs.refs is not None and any(ref and ref not in obs.refs for ref in refs))
            or ((args.get("coordinate") or args.get("region")) and not obs.coordinates)
        ):
            raise RelayRejected(
                "STALE_SNAPSHOT: get a fresh tree for refs or full screenshot for coordinates"
            )
        if level in QUIET:
            last = max(
                s.last_input
                for s in self.tabs.values()
                if s is state or (state.window is not None and s.window == state.window)
            )
            remaining = QUIET[level][0] - (self.clock() - last)
            if remaining > 0:
                if wait:
                    return remaining
                raise RelayRejected("USER_ACTIVE: input detected; do not replay")
        return 0

    async def avoid(self, ticket, args, level, name=None):
        from .relay import RelayRejected

        deadline = self.clock() + QUIET.get(level, (0, 0))[1]
        while delay := self.check(ticket, args, level, wait=True, name=name):
            left = deadline - self.clock()
            if left <= 0:
                raise RelayRejected("USER_ACTIVE: browser busy; do not replay")
            await self.sleep(min(delay, left))

    def finish(self, ticket, name, args, output, mutation):
        state = self.tabs.get(ticket.tab)
        if not state or self.generation != ticket.generation:
            return
        obs = state.sessions[ticket.session]
        obs.last = self.clock()
        if mutation:
            self.invalidate(ticket.tab, "other_session", actor=ticket.session)
        elif state.revision == ticket.revision and not state.held and output:
            if name == "browser_read_page" and not args.get("ref_id") and isinstance(output, str):
                if output.startswith("[error]"):
                    return
                obs.refs = set(re.findall(r"^ *\[(ref_\d+)\]", output, re.MULTILINE))
            elif (
                name == "browser_find"
                and not obs.stale
                and obs.refs is not None
                and isinstance(output, str)
            ):
                obs.refs.update(re.findall(r"^\[(ref_\d+)\]", output, re.MULTILINE))
                return
            elif (
                args.get("action") == "screenshot"
                and isinstance(output, list)
                and any(b.get("type") == "image_url" for b in output)
            ):
                obs.coordinates = True
            else:
                return
            if obs.stale:
                obs.stale, obs.stale_kind = False, ""
                self.emit(ticket.session, ticket.tab, "observed")


tracks = {name: Activity(name) for name in ("extension", "profile", "embedded")}


def level_for(name, args):
    if name in ("browser_resize_window", "browser_tabs_close", "browser_form_input") or (
        name == "browser_computer" and "click" in args.get("action", "")
    ):
        return 3
    if name in ("browser_file_upload", "browser_js", "browser_navigate") or args.get("action") in (
        "key",
        "type",
    ):
        return 2
    return 4


def recheck(ticket: Ticket, name: str, args: dict):
    """Synchronous veto after prepare, immediately before dispatch. Never retries."""
    from .relay import RelayRejected

    if args.get("tabId", ticket.tab) != ticket.tab:
        raise RelayRejected("WINDOW_CHANGED: prepare target changed")
    tracks[ticket.backend].check(ticket, args, level_for(name, args), name=name)


_active: ContextVar[Ticket | None] = ContextVar("browser_attempt", default=None)


def current_ticket():
    return _active.get()


def check_input():
    """A multi-step CDP action may already have sent input. Never report it as unstarted."""
    from .relay import RelayError

    if ticket := _active.get():
        track = tracks[ticket.backend]
        if (
            ticket.generation != track.generation
            or track.tabs[ticket.tab].revision != ticket.revision
        ):
            raise RelayError("USER_ACTIVE: input interrupted; inspect before acting, do not replay")


async def run(backend, owner, name, args, mutation, dispatch):
    """Bind a single physical attempt to the observation it was prepared against."""
    from .relay import RelayRejected

    track = tracks[backend]
    session = owner or ""
    tab = args.get("tabId")
    if tab is None:
        generation = track.generation
        result = await dispatch()
        if name == "browser_tabs_create" and (
            generation == track.generation or backend == "profile"
        ):
            text = result[0] if isinstance(result, tuple) else result
            if isinstance(text, str) and (match := re.fullmatch(r"Created tab tabId=(\d+)", text)):
                ticket = track.watch(session, int(match[1]))
                track.tabs[ticket.tab].sessions[session] = Observation()
                track.finish(ticket, name, args, text, True)
        return result
    # Numeric tab IDs can collide across the extension and the fallback profile.
    # A read on a different backend cannot validate the old target or vice versa.
    for other in tracks.values():
        previous = other.tabs.get(tab)
        if other is track or not session or not previous or session not in previous.sessions:
            continue
        current = track.tabs.setdefault(tab, WindowTab())
        current.sessions.setdefault(session, Observation(stale=True, coordinates=False, refs=set()))
        old = previous.sessions[session]
        if not old.stale:
            old.stale, old.coordinates, old.refs = True, False, set()
            previous.revision += 1
    ticket = track.watch(session, tab)
    state = track.tabs[tab]
    if mutation or args.get("ref_id") or args.get("region"):
        await track.avoid(ticket, args, level_for(name, args), name)
        recheck(ticket, name, args)
    if mutation and state.busy:
        raise RelayRejected("INPUT_BUSY: another browser action is in progress; observe again")
    if mutation:
        state.busy = True
    state.sessions[session].last = track.clock()
    token = _active.set(ticket if mutation else None)
    try:
        result = await dispatch()
    except RelayRejected:
        raise
    except BaseException:
        if mutation and session and ticket.generation == track.generation:
            track.invalidate(tab, "uncertain")
        raise
    finally:
        _active.reset(token)
        if mutation:
            state.busy = False
    if ticket.generation != track.generation:
        from .relay import RelayError

        raise RelayError("WINDOW_CHANGED: connection replaced; do not replay")
    if mutation and session and isinstance(result, tuple) and result[1].dispatched is None:
        track.invalidate(tab, "uncertain")
    else:
        from ..tools.read_snapshot import Page
        if isinstance(result, Page) and (state.revision != ticket.revision or state.held):
            return None
        observed = result.text if isinstance(result, Page) and result.truncated is False else result
        track.finish(ticket, name, args, observed, mutation)
    return result
