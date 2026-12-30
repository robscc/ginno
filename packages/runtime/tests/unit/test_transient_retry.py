"""Turn auto-retry contract: classifier + the retry policy that consumes it.

Incident (2026-09-29, turn f50a6304): ssl SSLV3_ALERT_BAD_RECORD_MAC mid-stream
+ a 180s prefill stall on the checkpoint retry killed a healthy turn twice.
`_is_transient_model_error` decides which turn failures are worth an automatic
backoff retry from the last checkpoint.

Two layers, two entry points:

- **Classifier** — pure function, called directly. Each case pins one class of
  failure to retry / no-retry, including the cases that look similar but must
  differ (bare ``TimeoutError`` vs ``ReadTimeout``; stall ``RuntimeError`` vs
  any other ``RuntimeError``; ``server_error`` vs ``invalid_prompt``).
- **Retry policy** (``stages/closeout.handle_turn_error``) — driven through the
  public ``stream_graph_staged`` entry on the REAL compiled graph with a
  scripted model that raises at the provider boundary. The backoff sleeps are
  intercepted by a controlled clock, so the assertions are "at the retry
  boundary the model has been called exactly N times" with no wall-clock
  waiting. Protected behaviours: retry happens after the FIRST backoff only;
  stops on success; budget is exactly ``AUTO_RETRY_MAX`` retries (no unbounded
  loop); each attempt runs under a fresh execution turn id while the client
  keeps one stable turn id; non-transient failures propagate immediately.
"""

from __future__ import annotations

import asyncio
import json
import ssl
from types import SimpleNamespace

import pytest

from ginno_runtime import server_shared
from ginno_runtime.api.stream import (
    AUTO_RETRY_MAX,
    _is_transient_model_error,
    engine,
)
from ginno_runtime.api.stream.outcome import TurnOutcome
from ginno_runtime.api.stream.stages import closeout, stream_graph_staged
from ginno_runtime.graph import build_graph
from ginno_runtime.session_meta import _find_meta
from ginno_runtime.testing.fake_model import (
    ScriptedChatModel,
    script,
    script_raise,
    script_tool_call,
)

# Module-level policy constants are read via ``eng.AUTO_RETRY_*`` at failure
# time; pin them per test with monkeypatch so the expected attempt counts and
# backoff values below are independent of production tuning.

# The classifier matches by exact CLASS NAME (no hard imports of openai/
# anthropic/httpx), so the stand-in must literally be named APIConnectionError.
APIConnectionError = type("APIConnectionError", (Exception,), {})


class _FakeAPIStatusError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"status {status_code}")
        self.status_code = status_code


def test_stall_watchdog_runtime_error_is_transient_only_by_stall_message():
    # The watchdog's signature is the message, not the RuntimeError class:
    # a stall of any duration retries, a differently-worded RuntimeError
    # (graph bug) must not be swept in by a class-only match.
    for seconds in (180, 3.5):
        assert _is_transient_model_error(
            RuntimeError(f"model/stream stall: no chunk for {seconds}s")
        )
    assert not _is_transient_model_error(RuntimeError("some graph bug"))
    assert not _is_transient_model_error(
        RuntimeError("upstream said 'stall' in prose, but not the watchdog")
    )


def test_connection_error_is_transient_by_class_name_including_subclass():
    # Matched by NAME on the MRO so openai/anthropic SDK wrappers (which the
    # runtime does not import) are covered; a subclass inherits the match.
    assert _is_transient_model_error(APIConnectionError("Connection error."))

    class _Wrapped(APIConnectionError):
        pass

    assert _is_transient_model_error(_Wrapped("Connection error."))
    # Same shape, different name: an unrelated exception type is NOT transient.
    Unrelated = type("Unrelated", (Exception,), {})
    assert not _is_transient_model_error(Unrelated("Connection error."))


def test_ssl_error_is_transient_down_to_the_socket_layer():
    # 2026-09-29 incident shape: the TLS alert surfaced bare (no SDK wrapper).
    assert _is_transient_model_error(
        ssl.SSLError("ssl/tls alert bad record mac (_ssl.c:2580)")
    )
    # SSLError subclasses OSError (== the builtin ConnectionError family);
    # the SSLError name itself is pinned, not the OSError base.
    assert not _is_transient_model_error(OSError("disk full"))


def test_builtin_connection_errors_are_transient_but_not_other_oserrors():
    for exc in (
        ConnectionResetError("reset by peer"),
        ConnectionRefusedError("connection refused"),
        BrokenPipeError("broken pipe"),
    ):
        assert _is_transient_model_error(exc), type(exc).__name__
    # Timeout on a tool-internal wait_for (asyncio.TimeoutError == TimeoutError)
    # must NOT trigger a whole-turn retry; network timeouts are typed.
    assert not _is_transient_model_error(TimeoutError())
    # FileNotFoundError is an OSError too — a missing file is not a network blip.
    assert not _is_transient_model_error(FileNotFoundError("no such file"))


@pytest.mark.parametrize(
    "timeout_class_name",
    ["ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout", "APITimeoutError"],
)
def test_network_timeout_error_names_are_transient(timeout_class_name):
    # Network timeouts surface as httpx / SDK typed errors — all retried.
    network_timeout = type(timeout_class_name, (Exception,), {})
    assert _is_transient_model_error(network_timeout()), timeout_class_name


def test_bare_timeout_error_is_not_transient_even_as_nested_cause():
    # asyncio.TimeoutError == TimeoutError: usually a tool-internal wait_for,
    # not a network failure — must NOT trigger a whole-turn retry, neither
    # directly nor when a wrapper nests it as __cause__ (otherwise a slow tool
    # would silently restart the whole turn).
    assert not _is_transient_model_error(TimeoutError())
    outer = RuntimeError("tool task failed")
    outer.__cause__ = TimeoutError()
    assert not _is_transient_model_error(outer)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 529])
def test_overloaded_or_temporary_status_codes_are_transient(status):
    # The SDK already spent its fast internal retries by the time the turn
    # sees these; a longer backoff is exactly what an overloaded provider needs.
    assert _is_transient_model_error(_FakeAPIStatusError(status)), status


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422])
def test_permanent_4xx_status_codes_are_not_retried(status):
    # Retrying a rejected request just gets it rejected again.
    assert not _is_transient_model_error(_FakeAPIStatusError(status)), status


def test_status_code_must_be_an_int_attribute():
    # A string "500" or a missing attribute is not a provider status signal.
    class _StrStatus(Exception):
        status_code = "500"

    assert not _is_transient_model_error(_StrStatus())
    assert not _is_transient_model_error(Exception("status 500 in prose"))


def test_nested_cause_chain_is_walked_via_cause_and_context():
    # langgraph/wrapper exceptions can nest the real transport failure — the
    # walk must follow BOTH __cause__ (explicit ``from``) and __context__
    # (implicit, set while handling another exception), at any depth.
    inner = APIConnectionError("Connection error.")
    outer = RuntimeError("task failed")
    try:
        try:
            raise inner
        except Exception as e:
            raise outer from e
    except RuntimeError as caught:
        assert _is_transient_model_error(caught)

    deep = RuntimeError("task group")
    deep.__cause__ = ValueError("wrapper")
    deep.__cause__.__context__ = type("ReadTimeout", (Exception,), {})()
    assert _is_transient_model_error(deep)


def test_nested_chain_without_any_transient_link_stays_non_transient():
    # Walking the chain must not turn "has a chain" into "transient".
    outer = RuntimeError("task failed")
    outer.__cause__ = ValueError("bad input")
    outer.__cause__.__context__ = KeyError("agent")
    assert not _is_transient_model_error(outer)


def test_nested_chain_cycle_terminates_without_transient_verdict():
    # Defensive: a self-referencing chain (buggy wrapper) must not loop forever
    # and must not be classified transient by exhaustion.
    a = RuntimeError("a")
    b = RuntimeError("b")
    a.__cause__ = b
    b.__cause__ = a
    assert not _is_transient_model_error(a)


def test_business_error_is_not_transient_even_with_transient_words_in_message():
    # The classifier never matches on free text (except the two documented
    # signatures): a disabled provider or a config KeyError is the user's to
    # fix, and retrying would burn the budget for nothing.
    for exc in (
        ValueError("provider custom is disabled (enable it in Settings)"),
        KeyError("agent"),
        RuntimeError("APIConnectionError was raised earlier in a tool"),
        ValueError("ReadTimeout: connection error."),
    ):
        assert not _is_transient_model_error(exc), repr(exc)


def test_responses_in_band_server_error_is_transient():
    # LangChain's Responses streaming adapter raises ValueError(repr(error))
    # for in-band failures — no HTTP status or transport cause remains, so the
    # ResponseError code in the text is the only signal. Only ``server_error``
    # counts (the 2026-09-29 incident shape: connection lost mid-reply).
    assert _is_transient_model_error(ValueError(
        "ResponseError(code='server_error', message='ChatGPT: connection lost mid-reply (unexpected EOF)')"
    ))


@pytest.mark.parametrize(
    "code",
    [
        "invalid_prompt",
        "invalid_request_error",
        "context_length_exceeded",
        # NOTE: pinned as CURRENT behaviour, not as a design goal — an in-band
        # rate limit is arguably transient (HTTP 429 is retried) but arrives
        # here without a status_code, so the classifier lets it through.
        "rate_limit_exceeded",
    ],
)
def test_responses_in_band_client_failures_are_not_transient(code):
    # Sending the same rejected request again yields the same rejection.
    assert not _is_transient_model_error(ValueError(
        f"ResponseError(code={code!r}, message='invalid input')"
    )), code


def test_responses_error_signature_requires_the_leading_response_error_repr():
    # Only the adapter's repr SHAPE counts: the word server_error in ordinary
    # model/user text (which may reach a ValueError) is not a provider signal.
    assert not _is_transient_model_error(ValueError("discussed server_error in prose"))
    assert not _is_transient_model_error(ValueError(
        "wrapped: ResponseError(code='server_error', message='x')"
    ))


# --------------------------------------------------------------------------- #
# Retry policy — public entry (stream_graph_staged) on the real compiled graph
# --------------------------------------------------------------------------- #


class _ControlledClock:
    """Advance only closeout's backoff timer, leaving other event loops alone."""

    def __init__(self, backoff_steps: tuple[float, ...]) -> None:
        self.now = 0.0
        self.backoff_starts: list[tuple[float, float]] = []
        self._steps = frozenset(backoff_steps)

    async def sleep(self, delay: float) -> None:
        assert delay in self._steps
        self.backoff_starts.append((self.now, delay))
        self.now += delay
        await asyncio.sleep(0)


class _RecordingSocket:
    """Stand-in for a session WebSocket: records every frame sent to it."""

    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_text(self, data: str) -> None:
        self.frames.append(json.loads(data))

    def events(self, *names: str) -> list[dict]:
        return [f for f in self.frames if f.get("event") in names]


def _transient() -> Exception:
    # Named to match the classifier's SDK-wrapper class name (no SDK import).
    return type("APIConnectionError", (Exception,), {})("Connection error.")


def _non_transient() -> Exception:
    return ValueError("provider custom is disabled (enable it in Settings)")


class _RetryHarness:
    """One real graph + scripted model + recorded socket, driven by a clock.

    ``bash`` is pre-allowed in the isolated home's settings so a scripted tool
    call really executes (and checkpoints) instead of parking on a permission
    prompt.

    The scripted model is the provider boundary: ``script_raise`` makes the
    REAL agent node raise, so the failure travels the same path as production
    (langgraph -> stream loop -> handle_turn_error). The graph is built with
    the real ``build_graph`` so checkpointing (what a retry resumes from) is
    real too.
    """

    def __init__(
        self, create_session, monkeypatch, scripts: list, *, session: dict, isolated_home
    ) -> None:
        # Read the product's backoff schedule instead of overwriting it: the
        # clock must track what production actually waits, so a schedule that
        # is shortened or zeroed in ``errors.py`` shows up here as a model
        # call made before the clock reached the boundary.
        self.backoff_steps = tuple(float(s) for s in engine.AUTO_RETRY_BACKOFF_S)
        self.clock = _ControlledClock(backoff_steps=self.backoff_steps)
        monkeypatch.setattr(closeout, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": self.clock.sleep}))
        self.model = ScriptedChatModel(scripts=list(scripts))
        self.session_id = create_session([script(text="placeholder")])
        settings_path = isolated_home / "settings.json"
        settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings["permissions"] = {"allow": ["bash"], "ask": [], "deny": []}
        settings_path.write_text(json.dumps(settings))
        monkeypatch.setattr(
            "ginno_runtime.api.sessions.build_model", lambda *a, **k: self.model
        )
        import os

        self.graph = build_graph(self.model, "default", session["workspace"])
        self.socket = _RecordingSocket()
        server_shared._SESSION_WS[self.session_id] = [self.socket]

    @property
    def calls(self) -> int:
        return self.model._i

    def run(self) -> TurnOutcome:
        config = {
            "configurable": {
                "thread_id": self.session_id,
                "project_slug": "default",
                "agent_id": "dev",
                "turn_id": "retry-turn-1",
                "user_text": "hi",
                "usage_source": "chat",
            }
        }
        return asyncio.run(
            stream_graph_staged(
                self.graph, config, input_state={"messages": []}, command=None
            )
        )


@pytest.fixture
def retry_harness(create_session, monkeypatch, isolated_home):
    def _make(scripts: list) -> _RetryHarness:
        return _RetryHarness(
            create_session, monkeypatch, scripts,
            session={"workspace": str(isolated_home / "ws")},
            isolated_home=isolated_home,
        )

    return _make


def test_transient_failure_retries_once_at_first_backoff_then_stops_on_success(
    retry_harness,
):
    """First attempt fails transiently, second succeeds.

    Pins: no retry BEFORE the first backoff boundary (model still called
    once while the clock sits at 0); exactly one more model call right after
    the 5s boundary; NO further model call / notice after success even when
    the clock is driven past the second backoff boundary (the window where a
    "keep retrying" bug would show); the client sees ONE turn id throughout.
    """
    h = retry_harness([script_raise(_transient()), script(text="recovered")])

    outcome = h.run()

    assert outcome == TurnOutcome.COMPLETED
    assert h.calls == 2, "one retry must re-invoke the model exactly once"
    # The wait is the product's own schedule (``AUTO_RETRY_BACKOFF_S[0]``),
    # not a constant this file pins: zeroing or shortening it in errors.py
    # fails here because the model would be called again at clock 0.
    assert h.clock.backoff_starts == [(0.0, h.backoff_steps[0])], (
        "backoff must start at failure time with the FIRST step only: "
        f"{h.clock.backoff_starts}"
    )
    notices = h.socket.events("notice")
    assert [n["i18n_key"] for n in notices] == ["stream.auto_retry"]
    assert notices[0]["params"]["attempt"] == 1
    assert notices[0]["params"]["seconds"] == "5"
    assert notices[0]["params"]["max"] == AUTO_RETRY_MAX
    assert notices[0]["params"]["error"] == "Connection error."
    # Success close-out, no error card, one client-facing turn id.
    assert h.socket.events("message.end"), "turn must complete"
    assert h.socket.events("error") == [], "a recovered turn must not surface an error card"
    _ids = {f["turn_id"] for f in h.socket.frames if "turn_id" in f}
    assert _ids == {"retry-turn-1"}
    assert _find_meta(h.session_id)[0].get("last_error") in (None, {})


def test_retry_budget_exhausts_after_auto_retry_max_then_fails(
    retry_harness, monkeypatch
):
    """Persistent transient failure: exactly AUTO_RETRY_MAX retries, then error.

    A budget off by one (or an attempt counter that never increments -> an
    unbounded loop) shows up as a wrong model call count and as a third
    notice / a missing terminal error. The terminal state is also checked on
    the session index (the error card must survive a reload).
    """
    h = retry_harness([script_raise(_transient()) for _ in range(AUTO_RETRY_MAX + 2)])

    outcome = h.run()

    assert outcome == TurnOutcome.FAILED
    assert h.calls == AUTO_RETRY_MAX + 1, "initial attempt + AUTO_RETRY_MAX retries"
    # (clock time when the backoff STARTED, its duration): the second retry
    # waits only after the first 5s elapsed — no retry fires before a boundary.
    first, second = h.backoff_steps
    assert h.clock.backoff_starts == [(0.0, first), (first, second)], (
        f"one backoff per retry, in order, no extra: {h.clock.backoff_starts}"
    )
    assert h.clock.now == first + second
    notices = h.socket.events("notice")
    assert [n["params"]["attempt"] for n in notices] == [1, 2]
    assert [n["params"]["seconds"] for n in notices] == ["5", "20"]
    errors = h.socket.events("error")
    assert len(errors) == 1, "exactly one terminal error card"
    assert errors[0]["i18n_key"] == "stream.turn_failed"
    assert errors[0]["params"]["error"] == "APIConnectionError: Connection error."
    # The terminal frame of the turn is the error card: nothing (no retry
    # notice, no completion) follows it.
    assert [f["event"] for f in h.socket.events("notice", "error", "message.end")] == [
        "notice", "notice", "error",
    ]
    assert _find_meta(h.session_id)[0]["last_error"]["turn_id"] == "retry-turn-1"
    assert not server_shared._RUNNING_TURNS, "turn registry must be released after failure"


def test_retry_budget_respects_a_lower_configured_max(retry_harness, monkeypatch):
    """AUTO_RETRY_MAX=0 means the classifier says transient but no retry runs.

    Separates "is transient" from "will retry": the policy gate, not the
    classifier, owns the budget. A gate that ignores the setting retries here.
    """
    monkeypatch.setattr(engine, "AUTO_RETRY_MAX", 0)
    h = retry_harness([script_raise(_transient()), script(text="never reached")])

    outcome = h.run()

    assert outcome == TurnOutcome.FAILED
    assert h.calls == 1
    assert h.clock.backoff_starts == []
    assert h.socket.events("notice") == []
    assert h.socket.events("error"), "with no budget the failure propagates"


def test_each_retry_runs_under_a_fresh_execution_turn_id_with_one_client_turn_id(
    retry_harness,
):
    """Exec ids differ per attempt (checkpoint writes must not be refused);
    the client-facing turn id is stable (one continuous turn in the UI).

    A retry that reused the abandoned execution id would have every checkpoint
    write silently refused (see FileCheckpointer's exact-match gate): the
    turn would "recover" but persist nothing.
    """
    h = retry_harness([script_raise(_transient()), script(text="recovered")])

    assert h.run() == TurnOutcome.COMPLETED

    client_ids = {f["turn_id"] for f in h.socket.frames if "turn_id" in f}
    assert client_ids == {"retry-turn-1"}
    end_meta = h.socket.events("message.end")[0]["meta"]
    exec_id = end_meta["turn_id"]
    assert exec_id != "retry-turn-1"
    assert exec_id.startswith("retry-turn-1--a1-"), exec_id
    # Every frame the client saw was tagged with the client id, never the
    # derived execution id.
    assert all(f.get("turn_id") != exec_id for f in h.socket.frames)


def test_retry_resumes_from_checkpoint_and_keeps_completed_tool_work(
    retry_harness,
):
    """Transient failure AFTER a tool ran: the retry resumes from the checkpoint.

    Contract: the tool is NOT executed a second time (its result is durable
    in the checkpoint) and the model's post-retry call sees the tool result.
    A retry that re-ran the original input would repeat the tool (visible
    here as a second ``tool.start``/``tool.end`` pair and a 3rd model call
    being fed a fresh conversation instead of the checkpoint).
    """
    h = retry_harness([
        script(tool_calls=[script_tool_call("bash", {"command": "echo hi"})]),
        script_raise(_transient()),
        script(text="recovered"),
    ])

    outcome = h.run()

    assert outcome == TurnOutcome.COMPLETED
    assert h.calls == 3, "tool call -> failed call -> one retry call"
    tool_ends = [f for f in h.socket.events("tool.end")]
    assert len(tool_ends) == 1, f"the tool must run exactly once: {tool_ends}"
    assert "hi" in json.dumps(tool_ends[0]), "the durable tool result reaches the client"
    assert h.socket.events("message.end")[0]["text"] == "recovered"
    # Nothing pending: the checkpoint was consumed by the retry, not parked.
    assert h.socket.events("user.question") == []
    assert not server_shared._RUNNING_TURNS


@pytest.mark.parametrize("terminal", ["recover", "exhaust", "permanent"])
def test_mixed_model_failures_after_tool_keep_one_turn(retry_harness, terminal):
    stall = RuntimeError("model/stream stall: no chunk for 180s")
    eof = ValueError("ResponseError(code='server_error', message='unexpected EOF')")
    scripts = [script(tool_calls=[script_tool_call("bash", {"command": "echo checkpoint"})]),
               script_raise(stall)]
    if terminal == "permanent":
        scripts.append(script_raise(_non_transient()))
    else:
        scripts.extend([script_raise(eof), script(text="done") if terminal == "recover" else script_raise(_transient())])
    h = retry_harness(scripts)
    success = terminal == "recover"
    assert h.run() == (TurnOutcome.COMPLETED if success else TurnOutcome.FAILED)
    assert h.calls == len(scripts)
    assert len(h.socket.events("tool.start")) == len(h.socket.events("tool.end")) == 1
    assert len(h.socket.events("notice")) == len(scripts) - 2
    assert [f["event"] for f in h.socket.events("error", "message.end")] == ["message.end" if success else "error"]
    assert {f["turn_id"] for f in h.socket.frames if "turn_id" in f} == {"retry-turn-1"}
    assert not server_shared._RUNNING_TURNS


def test_non_transient_failure_propagates_immediately_without_retry(
    retry_harness,
):
    """A business/config error is the user's to fix: fail at once, no backoff.

    A classifier that says yes to everything (or a policy that retries before
    classifying) burns the budget on a request that will be rejected again,
    and delays the error card by the whole backoff schedule.
    """
    h = retry_harness([script_raise(_non_transient())])

    outcome = h.run()

    assert outcome == TurnOutcome.FAILED
    assert h.calls == 1, "non-transient failures must not re-invoke the model"
    assert h.clock.backoff_starts == [], "no backoff wait for a permanent failure"
    assert h.socket.events("notice") == [], "no auto-retry notice"
    errors = h.socket.events("error")
    assert len(errors) == 1
    assert "provider custom is disabled" in errors[0]["params"]["error"]


def test_user_stop_during_backoff_aborts_the_retry(retry_harness, monkeypatch):
    """Stop pressed while waiting out the backoff: the retry does NOT run.

    The stop signal is the cooperative per-session event; it is set from
    inside the controlled backoff sleep (i.e. DURING the wait), which is the
    only window where this race exists. The event object is the one the
    running turn armed, fetched from the registry mid-flight.

    The same stop path must win over the pending provider failure.
    """
    h = retry_harness([script_raise(_transient()), script(text="never reached")])
    stop_events: list[asyncio.Event] = []

    async def _stop_mid_backoff(delay: float) -> None:
        await h.clock.sleep(delay)
        if delay in h.backoff_steps:
            for evt in list(server_shared._TURN_STOP.values()):
                evt.set()
                stop_events.append(evt)
            # Only cancellation by the cooperative stop waiter releases this timer.
            try:
                await asyncio.wait_for(asyncio.Event().wait(), timeout=1)
            except TimeoutError:
                stop_events.clear()

    monkeypatch.setattr(closeout.asyncio, "sleep", _stop_mid_backoff)

    outcome = h.run()

    assert len(stop_events) == 1, "the stop event must have been set during the backoff"
    assert h.calls == 1, "no retry after the user stopped the turn"
    assert h.clock.backoff_starts == [(0.0, h.backoff_steps[0])], "only the first backoff was entered"
    assert h.socket.events("message.end") == [], "stopped turn must not complete"
    assert [n["params"]["attempt"] for n in h.socket.events("notice")] == [1]
    assert outcome == TurnOutcome.STOPPED
    assert not h.socket.events("error")
    assert len(h.socket.events("turn.stopped")) == 1
    assert not _find_meta(h.session_id)[0].get("last_error")
    assert not server_shared._RUNNING_TURNS, "turn registry must be released"


def test_retry_turn_meta_includes_prior_calls_and_backoff(retry_harness, monkeypatch):

    h = retry_harness([
        script(tool_calls=[script_tool_call("bash", {"command": "echo hi"})],
               usage={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}),
        script_raise(_transient()),
        script_raise(_transient()),
        script(text="done", usage={"input_tokens": 150, "output_tokens": 20, "total_tokens": 170}),
    ])
    monkeypatch.setattr(engine, "time", SimpleNamespace(**{**vars(engine.time), "monotonic": lambda: h.clock.now}))
    assert h.run() == TurnOutcome.COMPLETED
    meta = h.socket.events("message.end")[0]["meta"]
    assert meta["calls"] == 2
    assert meta["input_tokens"] == 250 and meta["output_tokens"] == 30
    assert meta["context_tokens"] == 150
    assert meta["elapsed_s"] == sum(h.backoff_steps[:2])
    assert meta["turn_id"].startswith("retry-turn-1--a2-")


@pytest.mark.parametrize("fault", ["read_error", "empty", "pending_tools", "result_only", "stale_agent", "stop"])
@pytest.mark.parametrize("attempt", [1, 2])
def test_retry_checkpoint_race_after_tool(retry_harness, monkeypatch, fault, attempt):
    call = script(tool_calls=[script_tool_call("bash", {"command": "echo once"})])
    failures = [script_raise(_FakeAPIStatusError(503)) for _ in range(attempt)]
    h = retry_harness([call, *failures, call, script(text="duplicate")])
    if fault == "result_only":
        # After a permission resume we see the result, but the agent's tool
        # call was published in the previous segment. Model that stream here.
        from ginno_runtime.api.stream.stages import run

        handle = run.handle_updates

        async def after_approval(ctx, payload):
            if "agent" not in payload:
                await handle(ctx, payload)

        monkeypatch.setattr(run, "handle_updates", after_approval)
    read = h.graph.aget_state
    injected = False

    async def read_once(*args, **kwargs):
        nonlocal injected
        if len(h.clock.backoff_starts) == attempt and not injected:
            injected = True
            if fault == "read_error":
                raise OSError("checkpoint unavailable")
            if fault == "empty":
                return SimpleNamespace(values={})
            if fault == "stale_agent":
                return SimpleNamespace(values={"messages": []}, next=("agent",))
            if fault in ("pending_tools", "result_only"):
                return SimpleNamespace(values={"messages": [call]}, next=("tools",))
            server_shared._TURN_STOP[h.session_id].set()
        return await read(*args, **kwargs)

    monkeypatch.setattr(h.graph, "aget_state", read_once)
    outcome = h.run()
    assert injected
    assert len(h.socket.events("tool.end")) == 1
    assert h.calls == 1 + attempt
    if fault == "stop":
        assert outcome == TurnOutcome.STOPPED
        assert len(h.socket.events("turn.stopped")) == 1
        assert not h.socket.events("error")
    else:
        assert outcome == TurnOutcome.FAILED
        assert len(h.socket.events("error")) == 1
        assert "503" in _find_meta(h.session_id)[0]["last_error"]["message"]


@pytest.mark.parametrize("partial", [False, True])
def test_watchdog_before_or_after_text(retry_harness, monkeypatch, partial):
    h = retry_harness([script(text="partial"), script(text="recovered")])
    original = ScriptedChatModel._astream

    async def interrupted(self, messages, *args, **kwargs):
        if self._i == 0:
            msg = self._next(messages)
            if partial:
                yield next(self._iter_chunks(msg))
            await asyncio.Event().wait()
        async for chunk in original(self, messages, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(ScriptedChatModel, "_astream", interrupted)
    monkeypatch.setattr(engine, "CHUNK_TIMEOUT_S", 0.15)
    assert h.run() == TurnOutcome.COMPLETED
    assert h.calls == 2
    assert len(h.socket.events("notice")) == 1
    assert not h.socket.events("error")
    assert [f["text"] for f in h.socket.events("message.end")] == ["recovered"]
    assert ("partial" in json.dumps(h.socket.events("token.delta"))) == partial


async def test_rate_limit_wait_does_not_consume_next_chunk_timeout(monkeypatch):
    from ginno_runtime.api.stream.stages import streamio

    timeouts = []

    async def observe_wait(tasks, *, timeout, return_when):
        timeouts.append(timeout)
        return await asyncio.wait(tasks, timeout=1, return_when=return_when)

    async def chunks():
        yield "custom", {"ginno_model_error": {"wait_s": 480.0}}
        yield "messages", "first token"

    monkeypatch.setattr(engine, "CHUNK_TIMEOUT_S", 180.0)
    monkeypatch.setattr(streamio, "asyncio", SimpleNamespace(**{**vars(asyncio), "wait": observe_wait}))
    waiter = asyncio.get_running_loop().create_future()
    ctx = SimpleNamespace(stream=chunks(), stop_waiter=waiter)
    try:
        assert len([item async for item in streamio.chunked_stream(ctx)]) == 2
        assert timeouts == [180, 660, 180]
    finally:
        waiter.cancel()
