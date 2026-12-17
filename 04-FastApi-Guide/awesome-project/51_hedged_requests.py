"""51 — Hedged requests: race a second attempt against a slow first.

Modules 47-50 bounded how long a call may take, retried it
after it failed, stopped calling a downstream that is plainly
down, and capped how many calls are in flight. None of them
helps with the call that has not failed and is not queued —
it is just slow. Tail latency is usually like that: most
calls answer in 50 ms, a few take 2 s because they landed on
a busy replica, hit a GC pause, or queued behind one big
request. A retry (48) only starts after the slow call gives
up or times out, so the caller still pays the full tail. A
hedged request does not wait for failure: if the first attempt
has not answered within a short delay, start a second attempt
alongside it, take whichever succeeds first, and cancel the
loser. You are trading extra downstream work for a much
thinner tail.

(a) **The hedge delay is the whole design.** Set it around
the p95 of normal latency: 95% of calls finish before it and
cost exactly one attempt, and only the slow 5% pay for a
second. Set it at the median and half your traffic doubles;
set it at p99.9 and the hedge almost never fires in time to
help. Cap the attempts too (two is the usual answer, three
at most): each extra attempt is another full request on the
downstream. Here ``hedge_delay_ms`` and ``max_attempts`` are
the two numbers, and a fast *failure* starts the next attempt
immediately rather than waiting out the delay — there is
nothing left to race. If every attempt fails, the caller gets
all of the errors, not just the last one, because "attempt 1
timed out, attempt 2 got a 503" is a different incident from
two identical 503s.

(b) **Hedging is load you choose to add, so budget it.** A
hedge fired at p95 adds roughly 5% more requests; fired at
p50 it adds 50%, aimed at a downstream that is — by the
evidence of being slow — already struggling. That is how
hedging turns a slowdown into an outage: slow responses
trigger hedges, hedges add load, load makes responses
slower. So hedge only where the downstream has real
headroom, keep the attempt cap low, and compose with the
earlier modules instead of replacing them: every attempt
should still take a bulkhead slot (50), still count against
the circuit breaker (49), and still fit inside the caller's
overall deadline (47) — a hedge started with 10 ms of budget
left is waste, not insurance. Watch the counters this module
keeps: hedges fired, hedge wins, attempts cancelled. Hedges
that fire but almost never win mean the delay is too short
or the second attempt is no faster than the first; hedges
winning constantly mean the first path is degraded and
hedging is papering over it. Some systems also cap hedges
as a share of traffic (say, at most 10% of calls may hedge
in any minute) so the extra load has a hard ceiling even
when latency collapses.

(c) **Only hedge work that is safe to do twice.** Cancelling
the loser is a request, not an undo: the downstream may
already have processed it, and "cancelled" on your side can
still mean "charged" on theirs. So hedging belongs on
idempotent reads, or on writes carrying an idempotency key
(module 40) that lets the downstream dedupe the two
attempts into one effect. Never hedge a bare payment, order
placement or email send. The ``/charge`` endpoint below
enforces exactly that: without an ``Idempotency-Key`` header
it runs a single attempt however slow it is; with one, it
may hedge. The same caution applies to anything with side
effects you cannot see — a hedged call that also writes an
audit row, increments a counter or consumes quota does it
twice unless those are deduped too.

(d) **First success wins, and the losers must actually
stop.** The runner here starts attempt 0, waits one hedge
delay, starts attempt 1 if nothing has succeeded, and so on
up to the cap. The first success cancels every other attempt
and *awaits* those cancellations before returning, so no
orphaned task keeps running (or keeps holding a connection)
after the caller has its answer. If the caller itself is
cancelled — client disconnect, deadline from module 47 —
every attempt is cancelled the same way. Two honest limits:
cancellation is cooperative, so an attempt stuck in blocking
sync code will not stop until it next awaits; and cancelling
your HTTP client call does not guarantee the downstream
stops work it already started, which is point (c) again.
Hedging also assumes attempts are independent — hedging
against the same single replica, the same lock, or the same
saturated connection pool just queues twice for the same
bottleneck, which is what the bulkhead in module 50 is for.

The downstream here is a sleep with per-attempt delays, so
the slow-first-attempt case is easy to reproduce exactly.

Run:
    fastapi dev 51_hedged_requests.py  # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /51/,
    # /51/quote, /51/charge, /51/stats, /51/reset.

Try:
    curl -X POST 'http://127.0.0.1:8000/reset'
         -> 100 ms hedge delay, max 2 attempts, counters zeroed
    # Fast first attempt: no hedge ever fires.
    curl 'http://127.0.0.1:8000/quote?first_delay_ms=20'
         -> winner_attempt 0, attempts_started 1, hedges_fired 0
    # Slow first attempt, fast second: the hedge wins and the
    # 2 s first attempt is cancelled instead of waited for.
    curl 'http://127.0.0.1:8000/quote?first_delay_ms=2000&second_delay_ms=50'
         -> winner_attempt 1 after roughly 150 ms, not 2 s
    # First attempt fails fast: the next starts immediately,
    # without waiting out the hedge delay.
    curl 'http://127.0.0.1:8000/quote?first_delay_ms=10&fail_first=true'
         -> winner_attempt 1, hedges_fired 0 (a replacement,
            not a hedge)
    # Both fail: every attempt's error comes back.
    curl -i 'http://127.0.0.1:8000/quote?fail_first=true&fail_second=true'
         -> 502 with both attempt errors listed
    # A write with no idempotency key is never hedged:
    curl -X POST 'http://127.0.0.1:8000/charge?first_delay_ms=800&second_delay_ms=50'
         -> attempts_started 1, hedged_allowed false; slow, safe
    curl -X POST -H 'Idempotency-Key: demo-1' \
      'http://127.0.0.1:8000/charge?first_delay_ms=800&second_delay_ms=50'
         -> hedged_allowed true, winner_attempt 1
    curl http://127.0.0.1:8000/stats
         -> calls / hedges fired / hedge wins / cancelled

Try the docs page, then the tests: pytest 51_hedged_requests.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Header, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="51 — Hedged requests")

T = TypeVar("T")


@dataclass(frozen=True)
class HedgeConfig:
    """The two numbers that define one hedged call.

    hedge_delay_ms is how long an attempt may run before the
    next one starts alongside it — set it near the p95 of
    normal latency, so only the slow tail pays for a second
    attempt. max_attempts caps the total attempts including
    the first (1 = hedging off). Zero delay is allowed and
    means "race everything at once": occasionally right for a
    tiny, cheap, read-only call, usually just doubled load.
    """

    hedge_delay_ms: float = 100
    max_attempts: int = 2

    def __post_init__(self):
        if self.hedge_delay_ms < 0:
            raise ValueError("hedge_delay_ms must not be negative")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")


class AllAttemptsFailedError(Exception):
    """Every attempt failed; carries each attempt's error.

    errors is a list of (attempt_index, exception) in the
    order the attempts finished. Surfacing all of them beats
    re-raising only the last: a timeout followed by a 503
    points at a different problem than two 503s.
    """

    def __init__(self, errors: list[tuple[int, BaseException]]):
        self.errors = errors
        summary = "; ".join(
            f"attempt {index}: {error!r}" for index, error in errors
        )
        super().__init__(f"all {len(errors)} attempts failed: {summary}")


@dataclass(frozen=True)
class HedgedResult:
    """A winning attempt and what the race cost to get it."""

    value: object
    winner_attempt: int  # 0 = the first attempt won outright
    attempts_started: int
    hedges_fired: int  # attempts started while another still ran
    elapsed_ms: float


@dataclass
class HedgedRunner:
    """Runs one callable with hedged attempts.

    The factory is called once per attempt with the attempt
    index and must return a fresh awaitable each time — an
    attempt is a new downstream call, not a re-await of the
    old one. In a real client the factory is where each
    attempt would take its bulkhead slot (module 50), check
    the circuit breaker (49) and stamp the remaining deadline
    (47); hedging composes with those, it does not bypass
    them.
    """

    config: HedgeConfig = field(default_factory=HedgeConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics. The pair to
    # watch is hedges_fired vs hedge_wins: fired-but-never-
    # winning hedges are pure extra load, and a hedge win
    # rate near 100% means the first path is degraded.
    stats: dict = field(
        default_factory=lambda: {
            "calls": 0,
            "attempts_started": 0,
            "hedges_fired": 0,       # started while another ran
            "first_attempt_wins": 0,
            "hedge_wins": 0,         # winner was not attempt 0
            "attempts_cancelled": 0,  # losers stopped after a win
            "attempt_failures": 0,
            "all_failed": 0,
            "caller_cancelled": 0,
        },
        init=False,
    )

    async def run(
        self, factory: Callable[[int], Awaitable[T]]
    ) -> HedgedResult:
        """First success wins; losers are cancelled and awaited.

        A fast failure starts the next attempt immediately (a
        replacement, not counted as a hedge). Raises
        AllAttemptsFailedError when every attempt fails, and
        propagates CancelledError — after cancelling every
        attempt — when the caller goes away.
        """
        self.stats["calls"] += 1
        started_at = self.clock()
        loop = asyncio.get_running_loop()
        pending: dict[asyncio.Task, int] = {}
        errors: list[tuple[int, BaseException]] = []
        attempts_started = 0
        hedges_fired = 0
        # When the next hedge may start; None once the cap is
        # reached and there is nothing left to launch.
        next_hedge_at: float | None = None

        def launch() -> None:
            nonlocal attempts_started, hedges_fired, next_hedge_at
            index = attempts_started
            if pending:
                # Starting while another attempt is still
                # running is the hedge; starting into an empty
                # field is a replacement for a failed attempt.
                hedges_fired += 1
                self.stats["hedges_fired"] += 1
            task = asyncio.ensure_future(factory(index))
            pending[task] = index
            attempts_started += 1
            self.stats["attempts_started"] += 1
            next_hedge_at = (
                loop.time() + self.config.hedge_delay_ms / 1000
                if attempts_started < self.config.max_attempts
                else None
            )

        launch()
        try:
            while pending:
                timeout = (
                    max(0.0, next_hedge_at - loop.time())
                    if next_hedge_at is not None
                    else None
                )
                done, _ = await asyncio.wait(
                    pending,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # The hedge delay expired with nothing
                    # finished: start the next attempt alongside.
                    launch()
                    continue
                # Lowest attempt index first, so simultaneous
                # completions resolve deterministically.
                for task in sorted(done, key=lambda t: pending[t]):
                    index = pending.pop(task)
                    if task.cancelled():
                        error: BaseException = asyncio.CancelledError(
                            f"attempt {index} was cancelled"
                        )
                        errors.append((index, error))
                        self.stats["attempt_failures"] += 1
                        continue
                    error = task.exception()
                    if error is None:
                        return await self._win(
                            task.result(),
                            winner=index,
                            pending=pending,
                            attempts_started=attempts_started,
                            hedges_fired=hedges_fired,
                            started_at=started_at,
                        )
                    errors.append((index, error))
                    self.stats["attempt_failures"] += 1
                if not pending and attempts_started < self.config.max_attempts:
                    # Everything failed fast: replace immediately
                    # instead of waiting out a hedge delay with
                    # nothing in flight to race against.
                    launch()
        except asyncio.CancelledError:
            # The caller went away (disconnect / deadline). Stop
            # every attempt and wait for the cancellations to
            # land, so nothing keeps running orphaned.
            self.stats["caller_cancelled"] += 1
            await self._cancel_all(pending)
            raise

        self.stats["all_failed"] += 1
        raise AllAttemptsFailedError(errors)

    async def _win(
        self,
        value,
        *,
        winner: int,
        pending: dict[asyncio.Task, int],
        attempts_started: int,
        hedges_fired: int,
        started_at: float,
    ) -> HedgedResult:
        # Cancel the losers and await them: returning while a
        # loser still runs would keep its connection, bulkhead
        # slot and downstream work alive past the answer.
        self.stats["attempts_cancelled"] += await self._cancel_all(pending)
        if winner == 0:
            self.stats["first_attempt_wins"] += 1
        else:
            self.stats["hedge_wins"] += 1
            logger.info(
                "hedge won: attempt %s of %s", winner, attempts_started
            )
        return HedgedResult(
            value=value,
            winner_attempt=winner,
            attempts_started=attempts_started,
            hedges_fired=hedges_fired,
            elapsed_ms=(self.clock() - started_at) * 1000,
        )

    @staticmethod
    async def _cancel_all(pending: dict[asyncio.Task, int]) -> int:
        """Cancel every pending attempt; returns how many were
        actually still running (already-done tasks don't count)."""
        running = [task for task in pending if not task.done()]
        for task in running:
            task.cancel()
        if running:
            # Await the cancellations so cleanup in the attempts
            # (closing connections, releasing slots) has run
            # before the caller moves on. Their results and
            # errors are deliberately discarded: the race is
            # already decided.
            await asyncio.gather(*running, return_exceptions=True)
        pending.clear()
        return len(running)


# One shared runner so /stats accumulates across calls, the way
# metrics would in a real service. /reset rebuilds it.
runner = HedgedRunner()


def _simulated_upstream(
    first_delay_ms: float,
    second_delay_ms: float,
    fail_first: bool,
    fail_second: bool,
) -> Callable[[int], Awaitable[dict]]:
    """A downstream stand-in with a scripted delay per attempt.

    Attempt 0 uses first_delay_ms, every later attempt uses
    second_delay_ms — enough to reproduce "first attempt landed
    on a slow replica, second was fine" exactly.
    """

    async def attempt(index: int) -> dict:
        delay_ms = first_delay_ms if index == 0 else second_delay_ms
        fail = fail_first if index == 0 else fail_second
        await asyncio.sleep(delay_ms / 1000)
        if fail:
            raise RuntimeError(f"upstream attempt {index} failed")
        return {"attempt": index, "delay_ms": delay_ms, "price": 42}

    return attempt


async def _run_quote(
    *,
    first_delay_ms: float,
    second_delay_ms: float,
    fail_first: bool,
    fail_second: bool,
    hedge_delay_ms: float | None,
    max_attempts: int,
):
    """Shared endpoint body: one hedged call, honest reporting."""
    active = runner
    if hedge_delay_ms is not None or max_attempts != runner.config.max_attempts:
        # Per-call tuning without disturbing the shared stats:
        # a throwaway runner that shares the counters dict.
        active = HedgedRunner(
            HedgeConfig(
                hedge_delay_ms=(
                    runner.config.hedge_delay_ms
                    if hedge_delay_ms is None
                    else hedge_delay_ms
                ),
                max_attempts=max_attempts,
            )
        )
        active.stats = runner.stats
    try:
        result = await active.run(
            _simulated_upstream(
                first_delay_ms, second_delay_ms, fail_first, fail_second
            )
        )
    except AllAttemptsFailedError as failed:
        return JSONResponse(
            status_code=502,
            content={
                "code": "all_attempts_failed",
                "detail": (
                    "Every attempt failed; hedging cannot fix a "
                    "downstream that is down (see module 49)."
                ),
                "attempt_errors": [
                    {"attempt": index, "error": str(error)}
                    for index, error in failed.errors
                ],
            },
        )
    return {
        "status": "done",
        "result": result.value,
        "winner_attempt": result.winner_attempt,
        "attempts_started": result.attempts_started,
        "hedges_fired": result.hedges_fired,
        "elapsed_ms": round(result.elapsed_ms, 1),
    }


@app.get("/")
async def index():
    return {
        "message": "Hedged requests demo",
        "endpoints": [
            "/quote?first_delay_ms=2000&second_delay_ms=50",
            "/charge (POST, Idempotency-Key header gates hedging)",
            "/stats",
            "/reset",
        ],
    }


@app.get("/quote")
async def quote(
    first_delay_ms: float = Query(default=2000, ge=0, le=10_000),
    second_delay_ms: float = Query(default=50, ge=0, le=10_000),
    fail_first: bool = Query(default=False),
    fail_second: bool = Query(default=False),
    hedge_delay_ms: float | None = Query(default=None, ge=0, le=60_000),
    max_attempts: int = Query(default=2, ge=1, le=5),
):
    """An idempotent read: always safe to hedge."""
    return await _run_quote(
        first_delay_ms=first_delay_ms,
        second_delay_ms=second_delay_ms,
        fail_first=fail_first,
        fail_second=fail_second,
        hedge_delay_ms=hedge_delay_ms,
        max_attempts=max_attempts,
    )


@app.post("/charge")
async def charge(
    first_delay_ms: float = Query(default=800, ge=0, le=10_000),
    second_delay_ms: float = Query(default=50, ge=0, le=10_000),
    fail_first: bool = Query(default=False),
    fail_second: bool = Query(default=False),
    idempotency_key: str | None = Header(default=None),
):
    """A write: hedged only with an Idempotency-Key.

    Cancelling the losing attempt does not undo it — the
    downstream may already have taken the money. The key is
    what lets it dedupe two attempts into one charge (module
    40); without one, a single slow attempt is the safe answer.
    """
    hedged_allowed = bool(idempotency_key)
    body = await _run_quote(
        first_delay_ms=first_delay_ms,
        second_delay_ms=second_delay_ms,
        fail_first=fail_first,
        fail_second=fail_second,
        hedge_delay_ms=None,
        max_attempts=2 if hedged_allowed else 1,
    )
    if isinstance(body, dict):
        body["hedged_allowed"] = hedged_allowed
        if not hedged_allowed:
            body["note"] = (
                "No Idempotency-Key: single attempt only, "
                "however slow. Hedging a bare write can "
                "double-charge."
            )
    return body


@app.get("/stats")
async def stats():
    body = dict(runner.stats)
    fired = body["hedges_fired"]
    # The tuning signal: hedges that fire but never win are
    # pure extra load; hedges that always win mean the first
    # path is degraded. Either extreme wants a delay change.
    body["hedge_win_rate"] = (
        round(body["hedge_wins"] / fired, 3) if fired else None
    )
    return body


@app.post("/reset")
async def reset(
    hedge_delay_ms: float = Query(default=100, ge=0, le=60_000),
    max_attempts: int = Query(default=2, ge=1, le=5),
):
    """Demo-only: fresh runner and counters, optionally retuned
    so the walk-through above needs no server restart."""
    global runner
    runner = HedgedRunner(
        HedgeConfig(hedge_delay_ms=hedge_delay_ms, max_attempts=max_attempts)
    )
    return {
        "status": "reset",
        "hedge_delay_ms": hedge_delay_ms,
        "max_attempts": max_attempts,
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 51_hedged_requests.py -v
# ---------------------------------------------------------------------------
import time as time_module  # noqa: E402

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_demo():
    global runner
    runner = HedgedRunner()
    yield


def make_runner(**overrides) -> HedgedRunner:
    config = HedgeConfig(
        hedge_delay_ms=overrides.pop("hedge_delay_ms", 50),
        max_attempts=overrides.pop("max_attempts", 2),
    )
    assert not overrides
    return HedgedRunner(config)


def scripted(delays_ms, failures=(), cancelled=None):
    """Attempt factory: per-index delay, optional failure, and
    an optional list recording which attempts were cancelled."""
    failures = set(failures)

    async def attempt(index: int) -> str:
        delay = delays_ms[min(index, len(delays_ms) - 1)]
        try:
            await asyncio.sleep(delay / 1000)
        except asyncio.CancelledError:
            if cancelled is not None:
                cancelled.append(index)
            raise
        if index in failures:
            raise RuntimeError(f"attempt {index} failed")
        return f"attempt-{index}"

    return attempt


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        HedgeConfig(hedge_delay_ms=-1)
    with pytest.raises(ValueError):
        HedgeConfig(max_attempts=0)


def test_fast_first_attempt_never_hedges():
    hedged = make_runner(hedge_delay_ms=100)
    result = asyncio.run(hedged.run(scripted([10, 10])))
    assert result.value == "attempt-0"
    assert result.winner_attempt == 0
    assert result.attempts_started == 1
    assert result.hedges_fired == 0
    assert hedged.stats["hedges_fired"] == 0
    assert hedged.stats["first_attempt_wins"] == 1


def test_slow_first_attempt_loses_to_the_hedge_and_is_cancelled():
    hedged = make_runner(hedge_delay_ms=50)
    cancelled = []
    started = time_module.monotonic()
    result = asyncio.run(
        hedged.run(scripted([2000, 20], cancelled=cancelled))
    )
    elapsed_ms = (time_module.monotonic() - started) * 1000
    assert result.value == "attempt-1"
    assert result.winner_attempt == 1
    assert result.attempts_started == 2
    assert result.hedges_fired == 1
    # Answered by the hedge (~70 ms), not by waiting out 2 s.
    assert elapsed_ms < 1000
    # The loser was cancelled and its cleanup ran before return.
    assert cancelled == [0]
    assert hedged.stats["hedge_wins"] == 1
    assert hedged.stats["attempts_cancelled"] == 1


def test_first_attempt_can_still_win_after_a_hedge_fires():
    hedged = make_runner(hedge_delay_ms=30)
    cancelled = []
    # Attempt 0 finishes at 60 ms; the hedge starts at 30 ms
    # but would need 500 ms, so attempt 0 still wins.
    result = asyncio.run(
        hedged.run(scripted([60, 500], cancelled=cancelled))
    )
    assert result.winner_attempt == 0
    assert result.hedges_fired == 1
    assert cancelled == [1]
    assert hedged.stats["first_attempt_wins"] == 1
    assert hedged.stats["hedge_wins"] == 0


def test_fast_failure_starts_the_next_attempt_immediately():
    hedged = make_runner(hedge_delay_ms=5000)
    started = time_module.monotonic()
    result = asyncio.run(
        hedged.run(scripted([10, 10], failures={0}))
    )
    elapsed_ms = (time_module.monotonic() - started) * 1000
    assert result.winner_attempt == 1
    # No waiting out the 5 s hedge delay with nothing in flight,
    # and a replacement is not counted as a hedge.
    assert elapsed_ms < 1000
    assert result.hedges_fired == 0
    assert hedged.stats["attempt_failures"] == 1


def test_all_attempts_failing_surfaces_every_error():
    hedged = make_runner(hedge_delay_ms=20)
    with pytest.raises(AllAttemptsFailedError) as caught:
        asyncio.run(
            hedged.run(scripted([10, 10], failures={0, 1}))
        )
    assert [index for index, _ in caught.value.errors] == [0, 1]
    assert hedged.stats["all_failed"] == 1
    assert hedged.stats["attempt_failures"] == 2


def test_max_attempts_one_never_hedges():
    hedged = make_runner(hedge_delay_ms=10, max_attempts=1)
    result = asyncio.run(hedged.run(scripted([80, 5])))
    assert result.winner_attempt == 0
    assert result.attempts_started == 1
    assert hedged.stats["attempts_started"] == 1


def test_third_attempt_fires_after_the_second_delay():
    hedged = make_runner(hedge_delay_ms=30, max_attempts=3)
    cancelled = []
    result = asyncio.run(
        hedged.run(
            scripted([2000, 2000, 10], cancelled=cancelled)
        )
    )
    assert result.winner_attempt == 2
    assert result.attempts_started == 3
    assert result.hedges_fired == 2
    assert sorted(cancelled) == [0, 1]


def test_caller_cancellation_cancels_every_attempt():
    hedged = make_runner(hedge_delay_ms=20)
    cancelled = []

    async def scenario():
        task = asyncio.create_task(
            hedged.run(scripted([2000, 2000], cancelled=cancelled))
        )
        await asyncio.sleep(0.05)  # both attempts now running
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert sorted(cancelled) == [0, 1]  # nothing left orphaned
    assert hedged.stats["caller_cancelled"] == 1


def test_quote_endpoint_hedge_wins_over_slow_first_attempt():
    response = client.get(
        "/quote",
        params={"first_delay_ms": 2000, "second_delay_ms": 20},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["winner_attempt"] == 1
    assert body["attempts_started"] == 2
    assert body["hedges_fired"] == 1
    assert body["elapsed_ms"] < 1000
    stats_body = client.get("/stats").json()
    assert stats_body["hedges_fired"] == 1
    assert stats_body["hedge_wins"] == 1
    assert stats_body["hedge_win_rate"] == 1.0


def test_quote_endpoint_fast_first_attempt_costs_one_attempt():
    response = client.get(
        "/quote", params={"first_delay_ms": 10}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["winner_attempt"] == 0
    assert body["attempts_started"] == 1
    assert client.get("/stats").json()["hedge_win_rate"] is None


def test_quote_endpoint_both_failing_is_502_with_both_errors():
    response = client.get(
        "/quote",
        params={
            "first_delay_ms": 10,
            "second_delay_ms": 10,
            "fail_first": True,
            "fail_second": True,
        },
    )
    assert response.status_code == 502
    body = response.json()
    assert body["code"] == "all_attempts_failed"
    assert [e["attempt"] for e in body["attempt_errors"]] == [0, 1]


def test_charge_without_idempotency_key_is_never_hedged():
    response = client.post(
        "/charge",
        params={"first_delay_ms": 300, "second_delay_ms": 10},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["hedged_allowed"] is False
    assert body["attempts_started"] == 1
    assert body["winner_attempt"] == 0  # slow, but safe
    assert client.get("/stats").json()["hedges_fired"] == 0


def test_charge_with_idempotency_key_may_hedge():
    response = client.post(
        "/charge",
        params={"first_delay_ms": 2000, "second_delay_ms": 20},
        headers={"Idempotency-Key": "demo-1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["hedged_allowed"] is True
    assert body["winner_attempt"] == 1
    assert body["attempts_started"] == 2


def test_reset_endpoint_retunes_and_zeroes():
    assert client.get(
        "/quote", params={"first_delay_ms": 10}
    ).status_code == 200
    response = client.post(
        "/reset", params={"hedge_delay_ms": 250}
    )
    assert response.status_code == 200
    assert response.json()["hedge_delay_ms"] == 250
    assert client.get("/stats").json()["calls"] == 0


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/51", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    response = mounted.get(
        "/51/quote",
        params={"first_delay_ms": 2000, "second_delay_ms": 20},
    )
    assert response.status_code == 200
    assert response.json()["winner_attempt"] == 1
    assert mounted.get("/51/stats").json()["hedge_wins"] == 1
