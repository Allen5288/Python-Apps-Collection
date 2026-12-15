"""49 — Circuit breaker: stop calling a downstream that is down.

Module 48 retried transient failures with backoff and jitter.
Retries assume the downstream will recover within a few hundred
milliseconds. When it is plainly down — a bad deploy, a dead
database, a saturated connection pool — retrying every request
makes things worse twice over: callers queue up behind doomed
calls until their own deadlines (module 47) expire, and the
downstream receives a full load of traffic precisely when it
needs quiet to recover. A circuit breaker is the missing
memory: after enough consecutive failures it stops calling
altogether for a while, fails fast, then cautiously tests the
water with a single probe.

(a) **Three states, and only three.** *Closed* is normal:
calls pass through and failures are counted. After
``failure_threshold`` consecutive counted failures the breaker
*opens*: calls are rejected immediately, without touching the
downstream, for ``reset_timeout_ms``. When that timeout
elapses the breaker goes *half-open* and lets ONE probe call
through; if the probe succeeds the breaker closes and the
failure count resets, if it fails the breaker opens again for
another full timeout. The half-open probe is the whole point:
recovery is detected by a trickle, not by releasing the full
flood the moment a timer expires.

(b) **Count only failures that say "the downstream is
unhealthy".** A 503, a connection error or a timeout counts.
A 404 or a 422 does not: the downstream answered promptly and
correctly, the request was simply wrong, and tripping the
breaker on client errors would let one buggy caller take the
integration offline for everyone. This module counts 408,
429 and 5xx plus network/timeout errors — the same set module
48 considered retryable, which is no coincidence. Success
resets the consecutive count, so an occasional blip in a
mostly healthy stream never accumulates into a trip. (A
sliding-window failure *rate* is the usual refinement at high
volume; consecutive failures are simpler to reason about and
fine at moderate traffic.)

(c) **Fail fast, and say when to come back.** While open, the
caller gets an immediate 503 — microseconds instead of a
deadline-length hang — with a ``Retry-After`` derived from the
remaining reset timeout, so well-behaved clients back off
instead of hammering the rejection path. Where a degraded
answer exists (a cached price, a default recommendation, an
empty list), a *fallback* is better still: serve it, mark it
clearly as degraded, and keep the user moving. What a fallback
must never do is hide the outage from operators: count
rejections and fallbacks in metrics and alert on the breaker
opening, because "users see stale data" is an incident, not a
steady state.

(d) **One breaker per downstream, and it composes with
retries and timeouts — it does not replace them.** A breaker
around "everything" trips on the sickest dependency and blocks
calls to healthy ones, so each downstream (or each operation
with very different health) gets its own. Timeouts (47) still
bound each individual call, retries (48) still smooth over
transient blips *inside* the closed state, and the breaker
sits outside both: when it is open, no retry loop should be
started at all. Two honest limits: the state here is
per-process, so N replicas each learn about the outage
separately (usually acceptable — they also recover
separately), and the threshold/timeout are guesses until tuned
against real traffic: too sensitive and a deploy blip opens
the circuit, too lax and the breaker never saves anyone.

The downstream here is a deterministic stub whose behaviour is
a query parameter, and ``clock`` is injectable, so the demo
and the tests can walk closed -> open -> half-open -> closed
without waiting real seconds.

Run:
    fastapi dev 49_circuit_breaker.py  # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /49/,
    # /49/call, /49/breaker, /49/stats, /49/reset.

Try:
    curl -X POST 'http://127.0.0.1:8000/reset?failure_threshold=3&reset_timeout_ms=5000'
         -> closed breaker, counters zeroed (demo knobs)
    curl -i 'http://127.0.0.1:8000/call?fail=true'   # repeat 3 times
         -> 503 downstream_error each time; the third failure
            opens the breaker
    curl -i 'http://127.0.0.1:8000/call'
         -> 503 circuit_open with Retry-After, instantly, and
            downstream_calls does not move: the stub was never
            called
    curl 'http://127.0.0.1:8000/call?fallback=true'
         -> 200 with degraded: true and the cached fallback value
    curl -i 'http://127.0.0.1:8000/call?fail=true&fail_status=404'
         -> 404 passed straight through; client errors never
            count towards the threshold
    # wait out the reset timeout (5 s above), then:
    curl 'http://127.0.0.1:8000/call'
         -> half-open probe succeeds, breaker closes again
    curl http://127.0.0.1:8000/breaker
         -> state, consecutive failures, ms until a probe is allowed
    curl http://127.0.0.1:8000/stats
         -> calls / successes / failures / rejected / probes counters

Try the docs page, then the tests: pytest 49_circuit_breaker.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TypeVar

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="49 — Circuit breaker")

T = TypeVar("T")

# Failures that say "the downstream is unhealthy" and therefore
# count towards opening the breaker. Same set module 48 retried:
# 408/429/5xx. Other 4xx mean the downstream answered fine and
# the request was wrong — those must never trip the breaker.
COUNTED_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


class State(str, Enum):
    CLOSED = "closed"        # normal: calls pass, failures counted
    OPEN = "open"            # failing fast: no calls reach downstream
    HALF_OPEN = "half_open"  # reset timeout elapsed: one probe allowed


@dataclass(frozen=True)
class BreakerConfig:
    """Thresholds for one downstream's breaker.

    failure_threshold counts CONSECUTIVE counted failures; any
    success resets the count. reset_timeout_ms is how long the
    breaker stays open before allowing a half-open probe.
    success_threshold is how many consecutive probe successes
    close it again (1 is the common default; raise it when one
    lucky probe is not evidence of recovery).
    """

    failure_threshold: int = 3
    reset_timeout_ms: float = 5000
    success_threshold: int = 1


DEFAULT_CONFIG = BreakerConfig()


class DownstreamError(Exception):
    """A downstream HTTP failure, as the client layer reports it
    (same shape as module 48)."""

    def __init__(self, status: int):
        super().__init__(f"downstream returned {status}")
        self.status = status


class CircuitOpenError(Exception):
    """The breaker rejected the call without touching the
    downstream. retry_after_ms is the remaining reset timeout
    (or a short hint while a half-open probe is in flight), so
    the endpoint can answer 503 + Retry-After honestly."""

    def __init__(self, state: State, retry_after_ms: float):
        super().__init__(
            f"circuit {state.value}; retry after {retry_after_ms:.0f} ms"
        )
        self.state = state
        self.retry_after_ms = retry_after_ms


def is_counted_failure(error: Exception) -> bool:
    """Does this error say the downstream is unhealthy?

    Counted: network errors, timeouts, and 408/429/5xx.
    Not counted: other 4xx (the downstream answered; the
    request was wrong) and programming errors.
    """
    if isinstance(error, DownstreamError):
        return error.status in COUNTED_STATUSES
    return isinstance(error, (ConnectionError, TimeoutError, asyncio.TimeoutError))


@dataclass
class CircuitBreaker:
    """One breaker for one downstream.

    clock is injectable (monotonic seconds) so tests advance
    time by hand instead of sleeping through reset timeouts.
    State transitions are lazy: an open breaker whose timeout
    has elapsed becomes half-open on the next call or snapshot,
    no background timer needed.
    """

    config: BreakerConfig = DEFAULT_CONFIG
    clock: Callable[[], float] = time.monotonic
    _state: State = field(default=State.CLOSED, init=False)
    _consecutive_failures: int = field(default=0, init=False)
    _half_open_successes: int = field(default=0, init=False)
    _opened_at: float | None = field(default=None, init=False)
    _probe_in_flight: bool = field(default=False, init=False)
    # Counters a real service exports as metrics. Alert on the
    # breaker opening and on a rising rejected/fallback rate —
    # a fallback that serves all day is an outage, not a feature.
    stats: dict = field(
        default_factory=lambda: {
            "calls": 0,          # calls that reached the downstream
            "successes": 0,
            "failures": 0,       # counted failures only
            "ignored_errors": 0,  # 4xx etc.: passed through, not counted
            "rejected": 0,       # fail-fast rejections while open/probing
            "fallbacks": 0,
            "probes": 0,         # half-open probe calls
            "opened": 0,         # transitions into open
        },
        init=False,
    )

    # -- state helpers ---------------------------------------------------

    def _refresh(self) -> None:
        """Open -> half-open once the reset timeout has elapsed."""
        if self._state is State.OPEN and self._opened_at is not None:
            elapsed_ms = (self.clock() - self._opened_at) * 1000
            if elapsed_ms >= self.config.reset_timeout_ms:
                self._state = State.HALF_OPEN
                self._half_open_successes = 0
                logger.info("circuit half-open: probe allowed")

    def _open(self) -> None:
        self._state = State.OPEN
        self._opened_at = self.clock()
        self._probe_in_flight = False
        self.stats["opened"] += 1
        logger.warning(
            "circuit opened after %s consecutive failures; "
            "rejecting for %.0f ms",
            self._consecutive_failures, self.config.reset_timeout_ms,
        )

    def retry_after_ms(self) -> float:
        """How long until a probe will be allowed (0 if a call
        would be let through now)."""
        self._refresh()
        if self._state is State.OPEN and self._opened_at is not None:
            elapsed_ms = (self.clock() - self._opened_at) * 1000
            return max(0.0, self.config.reset_timeout_ms - elapsed_ms)
        if self._state is State.HALF_OPEN and self._probe_in_flight:
            # A probe is already testing the water; everyone else
            # waits a beat rather than joining the flood.
            return 100.0
        return 0.0

    def snapshot(self) -> dict:
        self._refresh()
        return {
            "state": self._state.value,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self.config.failure_threshold,
            "reset_timeout_ms": self.config.reset_timeout_ms,
            "success_threshold": self.config.success_threshold,
            "retry_after_ms": round(self.retry_after_ms(), 1),
            "probe_in_flight": self._probe_in_flight,
        }

    def reset(self, config: BreakerConfig | None = None) -> None:
        """Back to closed with zeroed counters. Exists for the
        demo/tests; production breakers are not reset by hand."""
        if config is not None:
            self.config = config
        self._state = State.CLOSED
        self._consecutive_failures = 0
        self._half_open_successes = 0
        self._opened_at = None
        self._probe_in_flight = False
        for key in self.stats:
            self.stats[key] = 0

    # -- the call path -----------------------------------------------------

    async def call(
        self,
        fn: Callable[[], Awaitable[T]],
        fallback: Callable[[], Awaitable[T]] | None = None,
    ) -> T:
        """Run fn through the breaker.

        Closed: fn runs; a counted failure increments the
        consecutive count and may open the breaker, a success
        resets it, a non-counted error passes straight through.
        Open: fn is NOT run — CircuitOpenError is raised, or
        fallback() is served instead when one is provided.
        Half-open: exactly one probe runs at a time; concurrent
        calls are rejected (or fall back) until the probe
        decides. Probe success closes (after success_threshold
        probes), a counted probe failure re-opens for a full
        new timeout.

        Note the fallback covers rejection only. A call that
        reached the downstream and failed still raises its real
        error: silently swapping in stale data for a live 503
        would hide exactly the failures the breaker is counting.
        """
        self._refresh()

        if self._state is State.OPEN or (
            self._state is State.HALF_OPEN and self._probe_in_flight
        ):
            self.stats["rejected"] += 1
            if fallback is not None:
                self.stats["fallbacks"] += 1
                return await fallback()
            raise CircuitOpenError(self._state, self.retry_after_ms())

        probing = self._state is State.HALF_OPEN
        if probing:
            self._probe_in_flight = True
            self.stats["probes"] += 1
        self.stats["calls"] += 1
        try:
            result = await fn()
        except Exception as error:
            if probing:
                self._probe_in_flight = False
            if not is_counted_failure(error):
                # The downstream answered (e.g. 404): it is alive.
                # Never count it — and as a probe it proves
                # reachability, so it closes the breaker.
                self.stats["ignored_errors"] += 1
                if probing:
                    self._close()
                raise
            self.stats["failures"] += 1
            self._consecutive_failures += 1
            self._half_open_successes = 0
            if probing or (
                self._consecutive_failures >= self.config.failure_threshold
            ):
                self._open()
            raise
        else:
            self.stats["successes"] += 1
            if probing:
                self._probe_in_flight = False
                self._half_open_successes += 1
                if self._half_open_successes >= self.config.success_threshold:
                    self._close()
            else:
                self._consecutive_failures = 0
            return result

    def _close(self) -> None:
        self._state = State.CLOSED
        self._consecutive_failures = 0
        self._half_open_successes = 0
        self._opened_at = None
        self._probe_in_flight = False
        logger.info("circuit closed: downstream healthy again")


@dataclass
class StubDownstream:
    """Deterministic downstream stub: each call either fails
    with fail_status or succeeds, as the caller asks. ``calls``
    is the proof in tests that an open breaker never touches
    the downstream."""

    calls: int = field(default=0, init=False)

    async def fetch(self, fail: bool = False, fail_status: int = 503) -> dict:
        self.calls += 1
        if fail:
            raise DownstreamError(fail_status)
        return {"value": "downstream-ok", "downstream_calls": self.calls}


# One breaker + one stub for the demo app. In production each
# real downstream gets its own breaker instance like this.
breaker = CircuitBreaker()
downstream = StubDownstream()

# The degraded answer served while the breaker is open — think
# "last known price" or "default recommendations". Marked
# degraded so callers (and users) can tell it is not live data.
FALLBACK_VALUE = {"value": "cached-fallback", "degraded": True}


async def _fallback() -> dict:
    return dict(FALLBACK_VALUE)


@app.get("/")
async def index():
    return {
        "message": "Circuit breaker demo",
        "endpoints": ["/call?fail=true", "/breaker", "/stats", "/reset"],
    }


@app.get("/call")
async def call_downstream(
    fail: bool = Query(default=False),
    fail_status: int = Query(default=503, ge=400, le=599),
    fallback: bool = Query(default=False),
):
    """Call the stub through the breaker. ``fail``/``fail_status``
    are demo knobs that script the downstream's health;
    ``fallback=true`` serves the cached value instead of a 503
    while the breaker is open."""
    try:
        result = await breaker.call(
            lambda: downstream.fetch(fail=fail, fail_status=fail_status),
            fallback=_fallback if fallback else None,
        )
    except CircuitOpenError as open_error:
        # Fail fast, and tell the caller when a probe will be
        # allowed. Retry-After is whole seconds, rounded up.
        retry_after_s = max(1, math.ceil(open_error.retry_after_ms / 1000))
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(retry_after_s)},
            content={
                "code": "circuit_open",
                "detail": (
                    "Downstream circuit is open; failing fast "
                    "without calling it."
                ),
                "state": open_error.state.value,
                "retry_after_ms": round(open_error.retry_after_ms, 1),
                "downstream_calls": downstream.calls,
            },
        )
    except DownstreamError as error:
        counted = is_counted_failure(error)
        return JSONResponse(
            status_code=error.status,
            content={
                "code": "downstream_error" if counted else "downstream_client_error",
                "detail": f"Downstream returned {error.status}.",
                "counted_towards_breaker": counted,
                "breaker": breaker.snapshot(),
            },
        )
    return {
        "status": "degraded" if result.get("degraded") else "done",
        "result": result,
        "breaker": breaker.snapshot(),
    }


@app.get("/breaker")
async def breaker_state():
    """Current state and how long until a probe is allowed."""
    return breaker.snapshot()


@app.get("/stats")
async def stats():
    return {**breaker.stats, "downstream_calls": downstream.calls}


@app.post("/reset")
async def reset(
    failure_threshold: int = Query(default=3, ge=1, le=20),
    reset_timeout_ms: float = Query(default=5000, ge=0, le=60_000),
    success_threshold: int = Query(default=1, ge=1, le=10),
):
    """Demo-only: close the breaker, zero the counters, and
    optionally retune the thresholds so the walk-through above
    does not need a server restart."""
    breaker.reset(
        BreakerConfig(
            failure_threshold=failure_threshold,
            reset_timeout_ms=reset_timeout_ms,
            success_threshold=success_threshold,
        )
    )
    downstream.calls = 0
    return {"status": "reset", "breaker": breaker.snapshot()}


# ---------------------------------------------------------------------------
# Tests — run: pytest 49_circuit_breaker.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_demo():
    breaker.reset()
    downstream.calls = 0
    yield


class FakeClock:
    """Manually advanced monotonic clock, in seconds."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance_ms(self, ms: float):
        self.now += ms / 1000


def make_breaker(clock: FakeClock, **overrides) -> CircuitBreaker:
    config = BreakerConfig(
        failure_threshold=overrides.pop("failure_threshold", 3),
        reset_timeout_ms=overrides.pop("reset_timeout_ms", 5000),
        success_threshold=overrides.pop("success_threshold", 1),
    )
    assert not overrides
    return CircuitBreaker(config=config, clock=clock)


def failing(status: int = 503):
    async def fetch():
        raise DownstreamError(status)

    return fetch


def succeeding(value="ok"):
    async def fetch():
        return value

    return fetch


def trip(b: CircuitBreaker, status: int = 503):
    """Fail exactly enough times to open the breaker."""
    for _ in range(b.config.failure_threshold):
        with pytest.raises(DownstreamError):
            asyncio.run(b.call(failing(status)))
    assert b.snapshot()["state"] == "open"


def test_closed_breaker_passes_calls_through():
    b = make_breaker(FakeClock())
    assert asyncio.run(b.call(succeeding())) == "ok"
    assert b.snapshot()["state"] == "closed"
    assert b.stats["calls"] == 1
    assert b.stats["successes"] == 1


def test_opens_after_threshold_consecutive_failures():
    b = make_breaker(FakeClock())
    for expected in (1, 2):
        with pytest.raises(DownstreamError):
            asyncio.run(b.call(failing()))
        assert b.snapshot()["state"] == "closed"
        assert b.snapshot()["consecutive_failures"] == expected
    with pytest.raises(DownstreamError):
        asyncio.run(b.call(failing()))
    assert b.snapshot()["state"] == "open"
    assert b.stats["opened"] == 1


def test_success_resets_the_consecutive_count():
    b = make_breaker(FakeClock())
    for _ in range(2):
        with pytest.raises(DownstreamError):
            asyncio.run(b.call(failing()))
    asyncio.run(b.call(succeeding()))
    assert b.snapshot()["consecutive_failures"] == 0
    # Two more failures are a fresh run of 2, not 4: still closed.
    for _ in range(2):
        with pytest.raises(DownstreamError):
            asyncio.run(b.call(failing()))
    assert b.snapshot()["state"] == "closed"


def test_open_breaker_rejects_without_calling_downstream():
    clock = FakeClock()
    b = make_breaker(clock)
    trip(b)
    calls_before = b.stats["calls"]
    with pytest.raises(CircuitOpenError) as caught:
        asyncio.run(b.call(succeeding()))
    assert caught.value.state is State.OPEN
    assert caught.value.retry_after_ms == 5000
    assert b.stats["calls"] == calls_before  # downstream untouched
    assert b.stats["rejected"] == 1


def test_retry_after_counts_down_with_the_clock():
    clock = FakeClock()
    b = make_breaker(clock)
    trip(b)
    clock.advance_ms(2000)
    assert b.retry_after_ms() == 3000
    clock.advance_ms(2999)
    assert b.snapshot()["state"] == "open"
    clock.advance_ms(1)
    assert b.snapshot()["state"] == "half_open"
    assert b.retry_after_ms() == 0


def test_half_open_probe_success_closes():
    clock = FakeClock()
    b = make_breaker(clock)
    trip(b)
    clock.advance_ms(5000)
    assert asyncio.run(b.call(succeeding())) == "ok"
    snap = b.snapshot()
    assert snap["state"] == "closed"
    assert snap["consecutive_failures"] == 0
    assert b.stats["probes"] == 1


def test_half_open_probe_failure_reopens_for_full_timeout():
    clock = FakeClock()
    b = make_breaker(clock)
    trip(b)
    clock.advance_ms(5000)
    with pytest.raises(DownstreamError):
        asyncio.run(b.call(failing()))
    assert b.snapshot()["state"] == "open"
    assert b.retry_after_ms() == 5000  # a fresh, full timeout
    assert b.stats["opened"] == 2


def test_client_errors_never_trip_the_breaker():
    b = make_breaker(FakeClock())
    for _ in range(10):
        with pytest.raises(DownstreamError) as caught:
            asyncio.run(b.call(failing(404)))
        assert caught.value.status == 404
    snap = b.snapshot()
    assert snap["state"] == "closed"
    assert snap["consecutive_failures"] == 0
    assert b.stats["ignored_errors"] == 10
    assert b.stats["failures"] == 0


def test_network_and_timeout_errors_count():
    b = make_breaker(FakeClock(), failure_threshold=2)

    async def conn_error():
        raise ConnectionError("connection reset")

    async def timeout_error():
        raise TimeoutError("deadline exceeded")

    with pytest.raises(ConnectionError):
        asyncio.run(b.call(conn_error))
    with pytest.raises(TimeoutError):
        asyncio.run(b.call(timeout_error))
    assert b.snapshot()["state"] == "open"


def test_counted_status_set_matches_retryable_set():
    for status in (408, 429, 500, 502, 503, 504):
        assert is_counted_failure(DownstreamError(status))
    for status in (400, 401, 403, 404, 409, 422):
        assert not is_counted_failure(DownstreamError(status))
    assert not is_counted_failure(ValueError("bug"))


def test_fallback_served_only_while_open():
    clock = FakeClock()
    b = make_breaker(clock)

    async def fallback():
        return "cached"

    # Closed + downstream failure: the real error still raises,
    # the fallback does not mask a live failure.
    with pytest.raises(DownstreamError):
        asyncio.run(b.call(failing(), fallback=fallback))
    assert b.stats["fallbacks"] == 0

    asyncio.run(b.call(succeeding()))  # reset the count before tripping
    trip(b)
    assert asyncio.run(b.call(succeeding(), fallback=fallback)) == "cached"
    assert b.stats["fallbacks"] == 1
    assert b.stats["rejected"] == 1


def test_success_threshold_needs_consecutive_probes():
    clock = FakeClock()
    b = make_breaker(clock, success_threshold=2)
    trip(b)
    clock.advance_ms(5000)
    asyncio.run(b.call(succeeding()))
    assert b.snapshot()["state"] == "half_open"  # one probe is not enough
    asyncio.run(b.call(succeeding()))
    assert b.snapshot()["state"] == "closed"
    assert b.stats["probes"] == 2


def test_only_one_probe_in_flight():
    clock = FakeClock()
    b = make_breaker(clock)
    trip(b)
    clock.advance_ms(5000)

    async def scenario():
        release = asyncio.Event()

        async def slow_probe():
            await release.wait()
            return "recovered"

        probe = asyncio.create_task(b.call(slow_probe))
        await asyncio.sleep(0)  # let the probe start
        # Concurrent calls are rejected while the probe decides —
        # recovery is tested by a trickle, not a flood.
        with pytest.raises(CircuitOpenError) as caught:
            await b.call(succeeding())
        assert caught.value.state is State.HALF_OPEN
        release.set()
        assert await probe == "recovered"

    asyncio.run(scenario())
    assert b.snapshot()["state"] == "closed"
    assert b.stats["probes"] == 1
    assert b.stats["rejected"] == 1


def test_call_endpoint_opens_then_fails_fast():
    for _ in range(3):
        response = client.get("/call", params={"fail": True})
        assert response.status_code == 503
        assert response.json()["code"] == "downstream_error"
    assert client.get("/breaker").json()["state"] == "open"

    response = client.get("/call")
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "circuit_open"
    assert body["downstream_calls"] == 3  # stub never called again
    assert int(response.headers["retry-after"]) >= 1

    stats_body = client.get("/stats").json()
    assert stats_body["calls"] == 3
    assert stats_body["rejected"] == 1
    assert stats_body["opened"] == 1


def test_call_endpoint_fallback_is_marked_degraded():
    for _ in range(3):
        client.get("/call", params={"fail": True})
    response = client.get("/call", params={"fallback": True})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["result"]["degraded"] is True
    assert client.get("/stats").json()["fallbacks"] == 1


def test_call_endpoint_client_error_passes_through_uncounted():
    for _ in range(5):
        response = client.get(
            "/call", params={"fail": True, "fail_status": 404}
        )
        assert response.status_code == 404
        assert response.json()["counted_towards_breaker"] is False
    assert client.get("/breaker").json()["state"] == "closed"


def test_reset_endpoint_retunes_and_closes():
    for _ in range(3):
        client.get("/call", params={"fail": True})
    assert client.get("/breaker").json()["state"] == "open"
    response = client.post(
        "/reset",
        params={"failure_threshold": 2, "reset_timeout_ms": 1000},
    )
    assert response.status_code == 200
    snap = response.json()["breaker"]
    assert snap["state"] == "closed"
    assert snap["failure_threshold"] == 2
    assert client.get("/call").status_code == 200


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/49", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    assert mounted.get("/49/call").status_code == 200
    assert mounted.get("/49/breaker").json()["state"] == "closed"
    assert mounted.get("/49/stats").json()["successes"] == 1
