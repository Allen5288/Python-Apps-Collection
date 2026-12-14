"""48 — Downstream retries with exponential backoff and jitter.

Module 47 put a deadline on a request. This module is the other
half of calling a downstream service: when a call fails
transiently, try again — but carefully. A naive retry loop
(immediately, forever, on every error) turns a brief downstream
hiccup into a self-inflicted denial of service: every client
retries at once, the recovering service is knocked flat again,
and a request that was never going to succeed burns the whole
deadline proving it. Retries done well are bounded, selective
and spread out.

(a) **Retry only what can succeed next time, and only when it is
safe.** Transient failures are worth another attempt: network
errors, timeouts, and the statuses that mean "not now" — 408,
429, 500, 502, 503, 504. Client errors are not: a 400, 401,
403, 404 or 422 will fail identically on every retry, so
retrying only adds load and latency; pass those straight back.
Safety is the second gate: retrying is only harmless for
idempotent operations (GET, PUT, DELETE, or a POST carrying an
idempotency key — module 40). Retrying a bare POST after a
timeout can create the order twice, because the first attempt
may well have committed before the connection died.

(b) **Back off exponentially, and jitter the wait.** Between
attempts, wait: the cap doubles each time
(``base * 2**attempt``), bounded by a maximum delay. But if a
thousand clients all failed at the same moment and all wait
exactly 100 ms, then 200 ms, then 400 ms, they retry in
lockstep — a synchronised thundering herd hitting the
downstream in waves. Full jitter fixes that: the actual sleep
is ``random(0, cap)``, so the retries smear across the whole
window instead of landing together. When the downstream itself
says how long to wait — a ``Retry-After`` header on a 429 or
503 — honour it instead of guessing; it knows when it will be
ready. (``Retry-After`` is either delta-seconds or an HTTP
date; this module parses the seconds form.)

(c) **Bound the whole thing: attempts AND elapsed time.** A
retry policy needs two budgets. ``max_attempts`` caps the count
(3–4 total attempts is a sane default; the fifth try rarely
succeeds where four failed). ``max_elapsed_ms`` caps the total
time spent, and it must fit inside the caller's deadline from
module 47 — there is no point starting a retry whose sleep
alone would overrun the budget the client is still waiting on,
so the loop checks *before* sleeping and stops instead. When
the budget runs out, fail with the last error and say how many
attempts were made: an honest 503 now beats a silent hang.

(d) **Retry at one layer only.** If the client retries 3 times,
the gateway retries 3 times and the service retries its
downstream 3 times, one user request becomes 27 downstream
calls — retry amplification. Pick the layer that has the
context (usually the immediate caller of the flaky service),
disable retries everywhere else, and count attempts in metrics
so a retry storm is visible before it is an outage. A circuit
breaker — stop calling a downstream that is plainly down — is
the natural next step after this module.

The downstream here is a deterministic stub: it fails a set
number of times with a set status, then succeeds, so the demo
and the tests never depend on luck. ``sleep``, ``rand`` and
``clock`` are injectable for the same reason: the tests record
the delays instead of actually waiting through them.

Run:
    fastapi dev 48_retries_backoff_jitter.py  # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /48/,
    # /48/flaky, /48/policy, /48/stats.

Try:
    curl 'http://127.0.0.1:8000/flaky?fail_times=2'
         -> 200 after 3 attempts; delays_ms shows the two jittered
            backoff sleeps (each under its doubling cap)
    curl -i 'http://127.0.0.1:8000/flaky?fail_times=9&max_attempts=3'
         -> 503 {"code": "downstream_retry_exhausted", ...} after
            exactly 3 attempts, not 10
    curl -i 'http://127.0.0.1:8000/flaky?fail_times=9&fail_status=404'
         -> 404 after ONE attempt: client errors are not retried
    curl 'http://127.0.0.1:8000/flaky?fail_times=1&fail_status=429&retry_after_ms=300'
         -> 200, and delays_ms is [300]: Retry-After beats jitter
    curl -i 'http://127.0.0.1:8000/flaky?fail_times=9&fail_status=429&retry_after_ms=5000&max_elapsed_ms=1000'
         -> 503 immediately: the asked-for wait exceeds the whole
            retry budget, so no second attempt is started
    curl http://127.0.0.1:8000/policy
         -> the default policy and the delay cap per retry
    curl http://127.0.0.1:8000/stats
         -> requests / attempts / retries / exhausted counters

Try the docs page, then the tests: pytest 48_retries_backoff_jitter.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="48 — Downstream retries with backoff and jitter")

T = TypeVar("T")

# "Not now" statuses: the same request may succeed shortly.
# Everything else (400/401/403/404/409/422...) fails identically
# on a retry, so it is passed straight back to the caller.
RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

# Counters the examples and tests observe. A real service exports
# these as metrics — a rising retries/requests ratio is the early
# warning of a retry storm; here /stats simply returns them.
STATS = {
    "requests": 0,
    "attempts": 0,
    "retries": 0,
    "succeeded": 0,
    "succeeded_after_retry": 0,
    "exhausted": 0,
    "non_retryable": 0,
}


@dataclass(frozen=True)
class RetryPolicy:
    """The two budgets plus the backoff shape.

    max_attempts counts the first try: 4 means 1 try + 3 retries.
    max_elapsed_ms is the total wall-clock budget for all
    attempts and sleeps together, and should sit comfortably
    inside the caller's request deadline (module 47).
    """

    max_attempts: int = 4
    base_delay_ms: float = 50
    max_delay_ms: float = 1000
    max_elapsed_ms: float = 2000
    retryable_statuses: frozenset = RETRYABLE_STATUSES


DEFAULT_POLICY = RetryPolicy()


class DownstreamError(Exception):
    """A downstream HTTP failure, as the client layer reports it.

    retry_after_ms is the already-parsed Retry-After header, when
    the downstream sent one (see parse_retry_after_ms).
    """

    def __init__(self, status: int, retry_after_ms: float | None = None):
        super().__init__(f"downstream returned {status}")
        self.status = status
        self.retry_after_ms = retry_after_ms


@dataclass
class Attempt:
    """One try, recorded so callers (and tests) can see exactly
    what happened instead of guessing from the final result."""

    attempt: int  # 1-based
    outcome: str  # "success" | "error"
    status: int | None = None
    error: str | None = None
    delay_before_next_ms: float | None = None


class RetryExhausted(Exception):
    """The policy gave up: attempts or elapsed budget ran out.

    Carries every attempt and the last error, so the endpoint can
    answer honestly (503 + attempt count) instead of hanging or
    pretending the downstream said something it did not.
    """

    def __init__(self, attempts: list[Attempt], last_error: Exception, reason: str):
        super().__init__(f"retries exhausted ({reason}) after {len(attempts)} attempts")
        self.attempts = attempts
        self.last_error = last_error
        self.reason = reason  # "max_attempts" | "budget_exceeded"


def parse_retry_after_ms(value: str | None) -> float | None:
    """Parse a Retry-After header in its delta-seconds form.

    The header may also be an HTTP date ("Wed, 21 Oct 2015
    07:28:00 GMT"); a production client should parse that form
    too. Anything unparsable or negative returns None, meaning
    "no usable instruction — fall back to backoff".
    """
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return seconds * 1000


def delay_cap_ms(retry_index: int, policy: RetryPolicy) -> float:
    """The backoff cap before retry number retry_index (0-based):
    base, 2*base, 4*base, ... never above max_delay_ms."""
    return min(policy.max_delay_ms, policy.base_delay_ms * (2**retry_index))


def compute_delay_ms(
    retry_index: int,
    policy: RetryPolicy,
    rand: Callable[[], float] = random.random,
    retry_after_ms: float | None = None,
) -> float:
    """How long to sleep before the next attempt.

    A Retry-After from the downstream wins outright — it knows
    when it will be ready. Otherwise full jitter: a uniform
    random point under the exponential cap, so clients that
    failed together do not retry together.
    """
    if retry_after_ms is not None:
        return retry_after_ms
    return rand() * delay_cap_ms(retry_index, policy)


def is_retryable(error: Exception, policy: RetryPolicy) -> bool:
    """Transient only: network/timeout errors and "not now"
    statuses. A programming error or a 4xx client error would
    fail identically on every retry."""
    if isinstance(error, DownstreamError):
        return error.status in policy.retryable_statuses
    return isinstance(error, (ConnectionError, TimeoutError, asyncio.TimeoutError))


async def call_with_retries(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy = DEFAULT_POLICY,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Callable[[], float] = random.random,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[T, list[Attempt]]:
    """Call fn until it succeeds, the error is non-retryable, or
    a budget runs out. Returns (result, attempts).

    sleep / rand / clock are injectable so tests can record the
    delays and control time instead of waiting in real seconds.
    Non-retryable errors are re-raised immediately; giving up
    raises RetryExhausted with the full attempt history.
    """
    attempts: list[Attempt] = []
    started = clock()

    for attempt_no in range(1, policy.max_attempts + 1):
        try:
            result = await fn()
        except Exception as error:
            record = Attempt(
                attempt=attempt_no,
                outcome="error",
                status=error.status if isinstance(error, DownstreamError) else None,
                error=type(error).__name__,
            )
            attempts.append(record)
            if not is_retryable(error, policy):
                raise
            if attempt_no == policy.max_attempts:
                raise RetryExhausted(attempts, error, "max_attempts") from error

            delay_ms = compute_delay_ms(
                retry_index=attempt_no - 1,
                policy=policy,
                rand=rand,
                retry_after_ms=(
                    error.retry_after_ms
                    if isinstance(error, DownstreamError)
                    else None
                ),
            )
            # Budget check BEFORE sleeping: never start a wait
            # (or an attempt after it) that the caller's deadline
            # cannot afford. This is what stops a 30-second
            # Retry-After from hijacking a 2-second request.
            elapsed_ms = (clock() - started) * 1000
            if elapsed_ms + delay_ms > policy.max_elapsed_ms:
                raise RetryExhausted(attempts, error, "budget_exceeded") from error

            record.delay_before_next_ms = delay_ms
            logger.info(
                "retrying attempt=%s/%s status=%s delay_ms=%.0f",
                attempt_no, policy.max_attempts, record.status, delay_ms,
            )
            await sleep(delay_ms / 1000)
        else:
            attempts.append(Attempt(attempt=attempt_no, outcome="success"))
            return result, attempts

    raise AssertionError("unreachable: loop always returns or raises")


@dataclass
class FlakyDownstream:
    """Deterministic downstream stub: fails fail_times times with
    fail_status, then succeeds. One instance per request, so the
    demo (and every test) sees exactly the same behaviour."""

    fail_times: int = 2
    fail_status: int = 503
    retry_after_ms: float | None = None
    calls: int = field(default=0, init=False)

    async def fetch(self) -> dict:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise DownstreamError(self.fail_status, self.retry_after_ms)
        return {"value": "downstream-ok", "downstream_calls": self.calls}


def _attempts_payload(attempts: list[Attempt]) -> list[dict]:
    return [
        {
            "attempt": a.attempt,
            "outcome": a.outcome,
            "status": a.status,
            "delay_before_next_ms": (
                None if a.delay_before_next_ms is None
                else round(a.delay_before_next_ms, 1)
            ),
        }
        for a in attempts
    ]


@app.get("/")
async def index():
    return {
        "message": "Downstream retries with backoff and jitter demo",
        "endpoints": ["/flaky?fail_times=2", "/policy", "/stats"],
    }


@app.get("/policy")
async def policy():
    """The default policy, with the delay cap for each retry —
    the actual sleep is a random point under the cap (jitter)."""
    return {
        "max_attempts": DEFAULT_POLICY.max_attempts,
        "base_delay_ms": DEFAULT_POLICY.base_delay_ms,
        "max_delay_ms": DEFAULT_POLICY.max_delay_ms,
        "max_elapsed_ms": DEFAULT_POLICY.max_elapsed_ms,
        "retryable_statuses": sorted(DEFAULT_POLICY.retryable_statuses),
        "delay_caps_ms": [
            delay_cap_ms(i, DEFAULT_POLICY)
            for i in range(DEFAULT_POLICY.max_attempts - 1)
        ],
    }


@app.get("/flaky")
async def flaky(
    fail_times: int = Query(default=2, ge=0, le=20),
    fail_status: int = Query(default=503, ge=400, le=599),
    retry_after_ms: float | None = Query(default=None, ge=0, le=60_000),
    max_attempts: int = Query(default=4, ge=1, le=8),
    base_delay_ms: float = Query(default=50, ge=0, le=500),
    max_elapsed_ms: float = Query(default=2000, ge=0, le=5000),
):
    """Call the flaky downstream under a retry policy. The query
    params are demo knobs (bounded, like module 47's header); in
    production the policy is server configuration, not client
    input. Defaults keep the whole demo well under a second."""
    policy = RetryPolicy(
        max_attempts=max_attempts,
        base_delay_ms=base_delay_ms,
        max_elapsed_ms=max_elapsed_ms,
    )
    downstream = FlakyDownstream(
        fail_times=fail_times,
        fail_status=fail_status,
        retry_after_ms=retry_after_ms,
    )
    STATS["requests"] += 1
    try:
        result, attempts = await call_with_retries(downstream.fetch, policy)
    except RetryExhausted as exhausted:
        STATS["attempts"] += len(exhausted.attempts)
        STATS["retries"] += len(exhausted.attempts) - 1
        STATS["exhausted"] += 1
        last = exhausted.last_error
        return JSONResponse(
            status_code=503,
            content={
                "code": "downstream_retry_exhausted",
                "detail": (
                    f"Downstream still failing after "
                    f"{len(exhausted.attempts)} attempts ({exhausted.reason})."
                ),
                "reason": exhausted.reason,
                "last_status": last.status if isinstance(last, DownstreamError) else None,
                "attempts": _attempts_payload(exhausted.attempts),
            },
        )
    except DownstreamError as error:
        # Non-retryable: one attempt, passed straight back with
        # the downstream's own status — retrying a 404 only
        # makes the same 404 arrive later.
        STATS["attempts"] += 1
        STATS["non_retryable"] += 1
        return JSONResponse(
            status_code=error.status,
            content={
                "code": "downstream_non_retryable",
                "detail": f"Downstream returned {error.status}; not retried.",
                "attempts": [
                    {"attempt": 1, "outcome": "error", "status": error.status,
                     "delay_before_next_ms": None}
                ],
            },
        )

    STATS["attempts"] += len(attempts)
    STATS["retries"] += len(attempts) - 1
    STATS["succeeded"] += 1
    if len(attempts) > 1:
        STATS["succeeded_after_retry"] += 1
    return {
        "status": "done",
        "result": result,
        "attempts": _attempts_payload(attempts),
        "delays_ms": [
            round(a.delay_before_next_ms, 1)
            for a in attempts
            if a.delay_before_next_ms is not None
        ],
    }


@app.get("/stats")
async def stats():
    return dict(STATS)


# ---------------------------------------------------------------------------
# Tests — run: pytest 48_retries_backoff_jitter.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_stats():
    for key in STATS:
        STATS[key] = 0
    yield


class FakeClock:
    """Manually advanced monotonic clock, in seconds."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def recording_sleep(clock: FakeClock | None = None):
    """A sleep that records instead of waiting, and advances the
    fake clock by the slept amount so budget maths sees it."""
    delays: list[float] = []

    async def fake_sleep(seconds: float):
        delays.append(seconds * 1000)
        if clock is not None:
            clock.now += seconds

    return delays, fake_sleep


def test_delay_cap_doubles_then_caps():
    policy = RetryPolicy(base_delay_ms=50, max_delay_ms=1000)
    assert [delay_cap_ms(i, policy) for i in range(6)] == [
        50, 100, 200, 400, 800, 1000,
    ]


def test_full_jitter_is_a_random_point_under_the_cap():
    policy = RetryPolicy(base_delay_ms=50, max_delay_ms=1000)
    # rand() == 0.5 lands halfway under each cap.
    assert compute_delay_ms(0, policy, rand=lambda: 0.5) == 25
    assert compute_delay_ms(1, policy, rand=lambda: 0.5) == 50
    assert compute_delay_ms(2, policy, rand=lambda: 0.5) == 100
    # rand() near 1 approaches but never exceeds the cap.
    assert compute_delay_ms(0, policy, rand=lambda: 0.999) < 50
    assert compute_delay_ms(0, policy, rand=lambda: 0.0) == 0


def test_retry_after_beats_jitter():
    policy = RetryPolicy(base_delay_ms=50)
    delay = compute_delay_ms(0, policy, rand=lambda: 0.5, retry_after_ms=300)
    assert delay == 300


def test_parse_retry_after_seconds_form():
    assert parse_retry_after_ms("2") == 2000
    assert parse_retry_after_ms(" 0 ") == 0
    assert parse_retry_after_ms(None) is None
    assert parse_retry_after_ms("soon") is None
    assert parse_retry_after_ms("-5") is None


def test_succeeds_after_transient_failures_with_recorded_delays():
    downstream = FlakyDownstream(fail_times=2, fail_status=503)
    delays, fake_sleep = recording_sleep()
    result, attempts = asyncio.run(
        call_with_retries(
            downstream.fetch,
            RetryPolicy(max_attempts=4, base_delay_ms=50),
            sleep=fake_sleep,
            rand=lambda: 0.5,
        )
    )
    assert result["value"] == "downstream-ok"
    assert [a.outcome for a in attempts] == ["error", "error", "success"]
    # Half of the 50 ms cap, then half of the 100 ms cap.
    assert delays == [25, 50]


def test_first_try_success_never_sleeps():
    downstream = FlakyDownstream(fail_times=0)
    delays, fake_sleep = recording_sleep()
    _, attempts = asyncio.run(
        call_with_retries(downstream.fetch, sleep=fake_sleep)
    )
    assert len(attempts) == 1
    assert delays == []


def test_non_retryable_status_fails_immediately():
    downstream = FlakyDownstream(fail_times=9, fail_status=404)
    delays, fake_sleep = recording_sleep()
    with pytest.raises(DownstreamError) as caught:
        asyncio.run(call_with_retries(downstream.fetch, sleep=fake_sleep))
    assert caught.value.status == 404
    assert downstream.calls == 1  # exactly one attempt
    assert delays == []


def test_network_errors_are_retryable():
    calls = {"n": 0}

    async def flaky_connection():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("connection reset")
        return "ok"

    delays, fake_sleep = recording_sleep()
    result, attempts = asyncio.run(
        call_with_retries(flaky_connection, sleep=fake_sleep, rand=lambda: 0.5)
    )
    assert result == "ok"
    assert len(attempts) == 3


def test_exhaustion_after_max_attempts_keeps_history():
    downstream = FlakyDownstream(fail_times=99, fail_status=503)
    delays, fake_sleep = recording_sleep()
    with pytest.raises(RetryExhausted) as caught:
        asyncio.run(
            call_with_retries(
                downstream.fetch,
                RetryPolicy(max_attempts=3, base_delay_ms=50),
                sleep=fake_sleep,
                rand=lambda: 0.5,
            )
        )
    assert caught.value.reason == "max_attempts"
    assert len(caught.value.attempts) == 3
    assert downstream.calls == 3
    assert delays == [25, 50]  # no sleep after the final attempt


def test_elapsed_budget_stops_before_an_unaffordable_sleep():
    # Retry-After asks for 5 s; the whole budget is 1 s. The loop
    # must give up immediately rather than sleep past the budget.
    downstream = FlakyDownstream(
        fail_times=99, fail_status=429, retry_after_ms=5000
    )
    clock = FakeClock()
    delays, fake_sleep = recording_sleep(clock)
    with pytest.raises(RetryExhausted) as caught:
        asyncio.run(
            call_with_retries(
                downstream.fetch,
                RetryPolicy(max_attempts=4, max_elapsed_ms=1000),
                sleep=fake_sleep,
                clock=clock,
            )
        )
    assert caught.value.reason == "budget_exceeded"
    assert downstream.calls == 1
    assert delays == []  # the unaffordable sleep never started


def test_elapsed_budget_counts_time_already_spent():
    # Each sleep advances the fake clock; with rand() == 1.0-ish
    # delays of ~50 then ~100 ms, a 120 ms budget affords the
    # first sleep but not the second.
    downstream = FlakyDownstream(fail_times=99, fail_status=503)
    clock = FakeClock()
    delays, fake_sleep = recording_sleep(clock)
    with pytest.raises(RetryExhausted) as caught:
        asyncio.run(
            call_with_retries(
                downstream.fetch,
                RetryPolicy(
                    max_attempts=8, base_delay_ms=50, max_elapsed_ms=120
                ),
                sleep=fake_sleep,
                rand=lambda: 1.0,
                clock=clock,
            )
        )
    assert caught.value.reason == "budget_exceeded"
    assert delays == [50]


def test_flaky_endpoint_succeeds_after_retries():
    response = client.get("/flaky", params={"fail_times": 2})
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["downstream_calls"] == 3
    assert len(body["attempts"]) == 3
    assert len(body["delays_ms"]) == 2
    # Jittered, but never above the doubling caps (50, then 100).
    assert body["delays_ms"][0] <= 50
    assert body["delays_ms"][1] <= 100
    assert STATS["succeeded_after_retry"] == 1
    assert STATS["retries"] == 2


def test_flaky_endpoint_exhausted_is_503_with_attempts():
    response = client.get(
        "/flaky", params={"fail_times": 9, "max_attempts": 3}
    )
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "downstream_retry_exhausted"
    assert body["reason"] == "max_attempts"
    assert body["last_status"] == 503
    assert len(body["attempts"]) == 3
    assert STATS["exhausted"] == 1


def test_flaky_endpoint_non_retryable_passes_through_once():
    response = client.get(
        "/flaky", params={"fail_times": 9, "fail_status": 404}
    )
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "downstream_non_retryable"
    assert len(body["attempts"]) == 1
    assert STATS["non_retryable"] == 1
    assert STATS["retries"] == 0


def test_flaky_endpoint_honours_retry_after():
    response = client.get(
        "/flaky",
        params={
            "fail_times": 1, "fail_status": 429, "retry_after_ms": 300,
        },
    )
    assert response.status_code == 200
    assert response.json()["delays_ms"] == [300]


def test_flaky_endpoint_budget_rejects_long_retry_after():
    response = client.get(
        "/flaky",
        params={
            "fail_times": 9, "fail_status": 429,
            "retry_after_ms": 5000, "max_elapsed_ms": 1000,
        },
    )
    assert response.status_code == 503
    body = response.json()
    assert body["reason"] == "budget_exceeded"
    assert len(body["attempts"]) == 1


def test_policy_endpoint_shows_caps_and_retryable_statuses():
    body = client.get("/policy").json()
    assert body["max_attempts"] == 4
    assert body["delay_caps_ms"] == [50, 100, 200]
    assert body["retryable_statuses"] == [408, 429, 500, 502, 503, 504]


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/48", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    response = mounted.get("/48/flaky", params={"fail_times": 1})
    assert response.status_code == 200
    assert len(response.json()["attempts"]) == 2
