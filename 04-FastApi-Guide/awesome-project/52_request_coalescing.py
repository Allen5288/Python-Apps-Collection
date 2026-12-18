"""52 — Request coalescing: one in-flight call serves every duplicate.

Modules 47-51 bounded, retried, circuit-broke, bulkheaded
and hedged a downstream call. All of them still start one
downstream call per caller. That is wasteful in the common
stampede shape: a cache entry expires (39), a popular page
loads, fifty requests arrive in the same 100 ms asking for
exactly the same thing, and the downstream gets fifty
identical calls — the slowest, most expensive moment is
precisely when the duplicate load lands. Request coalescing
(also called single-flight) collapses concurrent duplicates:
the first caller for a key starts the work, everyone else
who asks for the same key while it is still running waits
on that one computation and shares its result. Fifty callers,
one downstream call. When the computation finishes the entry
is dropped, so the next caller after that starts fresh work
— this is not a cache, it only deduplicates work that is
already in flight.

(a) **The key is the whole design, and a wrong key leaks.**
Coalescing is only correct if every caller sharing a flight
would have received the same answer anyway. So the key must
capture everything the result depends on: the resource id,
the query parameters that change the answer, and — the one
people forget — the caller scope. If the answer depends on
the tenant, the user, or their permissions, that belongs in
the key, or one tenant's result is served to another. The
endpoints below key on ``(tenant, symbol)`` for exactly that
reason. Normalise before keying, too: ``?b=2&a=1`` and
``?a=1&b=2``, or ``ACME`` and ``acme``, are the same request
only if you make them the same key. A key that is too broad
serves wrong answers; a key that is too narrow (a request
id, a timestamp) never coalesces anything.

(b) **Share the failure as well as the success — then
forget it.** Every waiter on a flight gets the same outcome:
the same result object, or the same exception. That couples
unrelated callers to one failure, which is the honest price
of the saved load, and it is why coalescing suits reads and
idempotent computations, not writes with per-caller effects.
What it must not do is remember the failure: the flight is
removed when it completes, success or failure, so the next
caller retries against the downstream instead of replaying a
stale error. (Remembering failures on purpose is negative
caching, a different tool with a TTL and its own trade-offs.)
Sharing the result *object* cuts both ways: waiters all hold
the same dict, so one caller mutating it mutates everyone's
answer. Return immutable values, or copy per caller if
callers mutate.

(c) **One caller leaving must not kill the flight.** Each
waiter awaits the shared task through ``asyncio.shield``, so
a caller that disconnects, hits its own deadline (47), or
times out waiting leaves alone — the computation continues
for everyone still waiting, and each waiter can carry its
own wait timeout without imposing it on the others. The
flight is reference-counted: only when the *last* waiter
leaves is the underlying task cancelled, because at that
point nobody wants the answer and finishing it is pure
waste. Cleanup runs in a done-callback that removes the
entry only if it is still *this* flight, so a slow cleanup
can never evict a newer flight for the same key. Waiters
are also capped per key: past the cap, new callers are shed
with a fast 503 instead of piling unboundedly onto one
computation whose failure would then take them all down
together.

(d) **Coalescing composes with 47-51; it does not replace
them.** Only the leader consumes a bulkhead slot (50), counts
against the circuit breaker (49), and is retried (48) — the
waiters are free, which is the point. Hedging (51) is the
opposite move, deliberately duplicating a slow call;
coalesce first, then hedge the single leader if its tail
still matters. And the limits are real: this only helps
within one process. Two replicas each run their own flight
for the same key, so a fleet-wide stampede is reduced, not
eliminated — closing that gap needs a distributed lock or a
shared cache with request collapsing at the edge, both with
their own failure modes. It also only helps for duplicates
that overlap in time; callers spread out over seconds need
the cache from module 39 in front, with coalescing covering
the miss window.

The downstream here is a sleep with a call counter, so
"twenty callers, one upstream call" is directly observable.

Run:
    fastapi dev 52_request_coalescing.py  # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /52/,
    # /52/quote, /52/burst, /52/stats, /52/reset.

Try:
    curl -X POST 'http://127.0.0.1:8000/reset'
         -> counters zeroed, max 100 waiters per key
    # Twenty concurrent callers, one upstream computation:
    curl -X POST 'http://127.0.0.1:8000/burst?symbol=ACME&count=20&delay_ms=200'
         -> upstream_calls 1, leaders 1, shared_waiters 19,
            one distinct call_id shared by all twenty
    # A single call afterwards recomputes — no result is cached:
    curl 'http://127.0.0.1:8000/quote?symbol=ACME&delay_ms=50'
         -> shared false, a new call_id
    # Same symbol, different tenant: a different key, never shared.
    curl -X POST 'http://127.0.0.1:8000/burst?symbol=ACME&tenant=other&count=5&delay_ms=200'
         -> upstream_calls 1 for that tenant's own flight
    # The shared failure reaches every waiter, then is forgotten:
    curl -X POST 'http://127.0.0.1:8000/burst?symbol=ACME&count=10&fail=true'
         -> succeeded 0, failed 10, upstream_calls 1
    curl 'http://127.0.0.1:8000/quote?symbol=ACME&delay_ms=10'
         -> 200; the failure was not cached
    # A waiter with a short wait timeout leaves alone (504);
    # the computation itself is not cancelled for other waiters.
    curl -i 'http://127.0.0.1:8000/quote?symbol=SLOW&delay_ms=2000&wait_timeout_ms=50'
         -> 504 waiter_timeout
    curl http://127.0.0.1:8000/stats
         -> calls / leaders / shared waiters / saved upstream calls

Try the docs page, then the tests: pytest 52_request_coalescing.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="52 — Request coalescing")

T = TypeVar("T")


@dataclass(frozen=True)
class CoalesceConfig:
    """The one number that bounds a flight.

    max_waiters_per_key caps how many callers may pile onto
    one computation, leader included. Past the cap, new
    callers are shed immediately instead of joining: an
    unbounded flight means one slow computation holds
    unbounded callers, and one failure fails all of them at
    once. Shed callers can retry, serve stale data, or fail
    fast — all better than queueing without limit (module 50
    makes the same argument for bulkhead queues).
    """

    max_waiters_per_key: int = 100

    def __post_init__(self):
        if self.max_waiters_per_key < 1:
            raise ValueError("max_waiters_per_key must be at least 1")


class TooManyWaitersError(Exception):
    """A flight already has as many waiters as it may hold."""

    def __init__(self, key: Hashable, limit: int):
        self.key = key
        self.limit = limit
        super().__init__(
            f"flight for {key!r} already has {limit} waiters"
        )


@dataclass(frozen=True)
class CoalescedResult:
    """One caller's outcome and whether it was shared."""

    value: object
    leader: bool  # True for the caller that started the work
    shared: bool  # True for a waiter who joined a flight
    waiters_at_join: int  # flight size when this caller joined
    elapsed_ms: float


@dataclass
class _Flight:
    """One in-flight computation and its waiter count.

    waiters is reference-counted: it is what lets one caller
    leave without cancelling work others still want, and
    what cancels the work when the last caller leaves.
    """

    task: asyncio.Task
    waiters: int = 0
    peak_waiters: int = 0


@dataclass
class SingleFlight:
    """Coalesces concurrent calls that share a key.

    The first caller for a key (the leader) starts the work;
    callers who arrive while it runs (waiters) share its
    result or its exception. Different keys never interact —
    the locking is per key, not global, so one hot key cannot
    serialise unrelated work. The guard lock is held only for
    the dict lookup/insert that registers a flight, never
    while the work runs.

    In a real client the factory is where the leader would
    take its bulkhead slot (module 50), check the circuit
    breaker (49), retry (48) and stamp the remaining deadline
    (47). Waiters do none of that: they consume no downstream
    capacity at all, which is the saving coalescing exists
    for.
    """

    config: CoalesceConfig = field(default_factory=CoalesceConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics. The pair to
    # watch is leaders vs shared_waiters: waiters are upstream
    # calls that never happened. A shared rate near zero means
    # the keys are too narrow (or there is no duplication to
    # save); flights failing with many waiters means one
    # downstream error is being amplified into many caller
    # errors, which argues for a lower waiter cap.
    stats: dict = field(
        default_factory=lambda: {
            "calls": 0,
            "leaders": 0,          # computations actually started
            "shared_waiters": 0,   # callers who joined a flight
            "flights_failed": 0,   # computations that raised
            "waiters_shed": 0,     # turned away by the waiter cap
            "waiter_timeouts": 0,  # left on their own wait timeout
            "waiter_cancelled": 0,  # left via caller cancellation
            "flights_abandoned": 0,  # last waiter left; work cancelled
            "peak_waiters": 0,     # largest flight ever seen
        },
        init=False,
    )
    _flights: dict[Hashable, _Flight] = field(
        default_factory=dict, init=False
    )
    _guard: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    @property
    def in_flight_keys(self) -> int:
        return len(self._flights)

    async def run(
        self,
        key: Hashable,
        factory: Callable[[], Awaitable[T]],
        *,
        wait_timeout_ms: float | None = None,
    ) -> CoalescedResult:
        """Run ``factory`` once per key while callers overlap.

        The factory is only called by the leader; waiters'
        factories are never invoked, so a waiter must pass a
        factory that *would* produce the same answer — that
        is the key contract from the module docstring.
        ``wait_timeout_ms`` bounds only this caller's wait:
        on expiry it raises TimeoutError and leaves, without
        cancelling the computation for the other waiters.
        Raises TooManyWaitersError when the flight is full,
        and re-raises the computation's own exception to every
        waiter when it fails.
        """
        if wait_timeout_ms is not None and wait_timeout_ms < 0:
            raise ValueError("wait_timeout_ms must not be negative")
        self.stats["calls"] += 1
        started_at = self.clock()

        async with self._guard:
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                task = asyncio.ensure_future(factory())
                flight = _Flight(task=task)
                self._flights[key] = flight
                self.stats["leaders"] += 1
                task.add_done_callback(
                    lambda done, k=key, f=flight: self._forget(k, f, done)
                )
            elif flight.waiters >= self.config.max_waiters_per_key:
                self.stats["waiters_shed"] += 1
                raise TooManyWaitersError(
                    key, self.config.max_waiters_per_key
                )
            else:
                self.stats["shared_waiters"] += 1
            flight.waiters += 1
            flight.peak_waiters = max(flight.peak_waiters, flight.waiters)
            self.stats["peak_waiters"] = max(
                self.stats["peak_waiters"], flight.peak_waiters
            )
            waiters_at_join = flight.waiters

        try:
            # Shielded: this caller being cancelled or timing
            # out must not cancel work other waiters still want.
            # The reference count below decides when the work
            # itself is abandoned.
            if wait_timeout_ms is None:
                value = await asyncio.shield(flight.task)
            else:
                value = await asyncio.wait_for(
                    asyncio.shield(flight.task),
                    timeout=wait_timeout_ms / 1000,
                )
        except TimeoutError:
            self.stats["waiter_timeouts"] += 1
            raise
        except asyncio.CancelledError:
            self.stats["waiter_cancelled"] += 1
            raise
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # Nobody wants the answer any more. Cancel the
                # computation rather than paying to finish it;
                # the done-callback still removes the entry.
                self.stats["flights_abandoned"] += 1
                flight.task.cancel()

        return CoalescedResult(
            value=value,
            leader=leader,
            shared=not leader,
            waiters_at_join=waiters_at_join,
            elapsed_ms=(self.clock() - started_at) * 1000,
        )

    def _forget(
        self, key: Hashable, flight: _Flight, task: asyncio.Task
    ) -> None:
        """Drop a finished flight so the next caller starts fresh.

        Runs as a done-callback, on success, failure and
        cancellation alike — a completed flight is never
        replayed, which is what separates coalescing from a
        cache (module 39) and from negative caching. The
        identity check means a late cleanup cannot evict a
        newer flight registered for the same key.
        """
        if self._flights.get(key) is flight:
            del self._flights[key]
        if task.cancelled():
            return
        # Retrieve the exception even if every waiter already
        # left, so asyncio never logs "exception was never
        # retrieved". Waiters still awaiting the shield get
        # the same exception raised to them as usual.
        if task.exception() is not None:
            self.stats["flights_failed"] += 1
            logger.info("flight for %r failed; waiters share it", key)


# One shared coalescer so /stats accumulates across calls, the
# way metrics would in a real service. /reset rebuilds it.
coalescer = SingleFlight()

# Simulated downstream state: how many computations actually
# ran, which is the number coalescing exists to keep small.
upstream = {"calls": 0}


def _simulated_upstream(
    tenant: str, symbol: str, delay_ms: float, fail: bool
) -> Callable[[], Awaitable[dict]]:
    """A downstream stand-in: slow, countable, can fail.

    call_id identifies the computation, so every waiter on a
    flight can see they shared one, and a later caller can
    see it recomputed instead of replaying a cached answer.
    """

    async def compute() -> dict:
        upstream["calls"] += 1
        call_id = upstream["calls"]
        await asyncio.sleep(delay_ms / 1000)
        if fail:
            raise RuntimeError(f"upstream call {call_id} failed")
        price = 100 + (sum(symbol.encode()) % 50)
        return {
            "tenant": tenant,
            "symbol": symbol,
            "price": price,
            "call_id": call_id,
        }

    return compute


def _key(tenant: str, symbol: str) -> tuple[str, str]:
    """The coalescing key: caller scope plus resource.

    Tenant is in the key because the answer is scoped to it.
    Leaving it out would serve one tenant's result to another
    — the classic coalescing bug. Symbol is upper-cased so
    ``acme`` and ``ACME`` are the same request, not two
    flights.
    """
    return (tenant, symbol.upper())


@app.get("/")
async def index():
    return {
        "message": "Request coalescing demo",
        "endpoints": [
            "/quote?symbol=ACME&delay_ms=200",
            "/burst?symbol=ACME&count=20&delay_ms=200 (POST)",
            "/stats",
            "/reset",
        ],
    }


@app.get("/quote")
async def quote(
    symbol: str = Query(default="ACME", min_length=1, max_length=32),
    tenant: str = Query(default="demo", min_length=1, max_length=32),
    delay_ms: float = Query(default=200, ge=0, le=10_000),
    fail: bool = Query(default=False),
    wait_timeout_ms: float | None = Query(default=None, ge=0, le=60_000),
):
    """One caller: leader if first for the key, waiter if a
    flight for the same (tenant, symbol) is already running."""
    try:
        result = await coalescer.run(
            _key(tenant, symbol),
            _simulated_upstream(tenant, symbol.upper(), delay_ms, fail),
            wait_timeout_ms=wait_timeout_ms,
        )
    except TooManyWaitersError as shed:
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "1"},
            content={
                "code": "too_many_waiters",
                "detail": (
                    f"Flight already has {shed.limit} waiters; "
                    "shed rather than queue without limit."
                ),
            },
        )
    except TimeoutError:
        return JSONResponse(
            status_code=504,
            content={
                "code": "waiter_timeout",
                "detail": (
                    "This caller stopped waiting; the shared "
                    "computation was not cancelled for other "
                    "waiters."
                ),
            },
        )
    except RuntimeError as error:
        return JSONResponse(
            status_code=502,
            content={
                "code": "upstream_failed",
                "detail": (
                    f"{error}. Every waiter on the flight got "
                    "this same failure; it is not cached, so "
                    "the next caller retries."
                ),
            },
        )
    return {
        "status": "done",
        "result": result.value,
        "leader": result.leader,
        "shared": result.shared,
        "waiters_at_join": result.waiters_at_join,
        "elapsed_ms": round(result.elapsed_ms, 1),
    }


@app.post("/burst")
async def burst(
    symbol: str = Query(default="ACME", min_length=1, max_length=32),
    tenant: str = Query(default="demo", min_length=1, max_length=32),
    count: int = Query(default=20, ge=1, le=200),
    delay_ms: float = Query(default=200, ge=0, le=10_000),
    fail: bool = Query(default=False),
):
    """Fire ``count`` concurrent callers at one key from a
    single request, so the collapse is visible with one curl:
    upstream_calls should be 1 however large count is."""
    key = _key(tenant, symbol)
    before = upstream["calls"]
    started_at = time.monotonic()
    outcomes = await asyncio.gather(
        *(
            coalescer.run(
                key,
                _simulated_upstream(
                    tenant, symbol.upper(), delay_ms, fail
                ),
            )
            for _ in range(count)
        ),
        return_exceptions=True,
    )
    results = [o for o in outcomes if isinstance(o, CoalescedResult)]
    failures = [o for o in outcomes if isinstance(o, BaseException)]
    return {
        "requested": count,
        "succeeded": len(results),
        "failed": len(failures),
        "upstream_calls": upstream["calls"] - before,
        "leaders": sum(1 for r in results if r.leader),
        "shared_waiters": sum(1 for r in results if r.shared),
        "distinct_call_ids": sorted(
            {r.value["call_id"] for r in results}
        ),
        "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
    }


@app.get("/stats")
async def stats():
    body = dict(coalescer.stats)
    body["in_flight_keys"] = coalescer.in_flight_keys
    body["upstream_calls"] = upstream["calls"]
    # The saving, stated plainly: every shared waiter is an
    # upstream call that never happened.
    body["upstream_calls_saved"] = body["shared_waiters"]
    calls = body["calls"]
    body["shared_rate"] = (
        round(body["shared_waiters"] / calls, 3) if calls else None
    )
    return body


@app.post("/reset")
async def reset(
    max_waiters_per_key: int = Query(default=100, ge=1, le=10_000),
):
    """Demo-only: fresh coalescer and counters, optionally
    retuned so the walk-through above needs no restart."""
    global coalescer
    coalescer = SingleFlight(
        CoalesceConfig(max_waiters_per_key=max_waiters_per_key)
    )
    upstream["calls"] = 0
    return {
        "status": "reset",
        "max_waiters_per_key": max_waiters_per_key,
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 52_request_coalescing.py -v
# ---------------------------------------------------------------------------
import time as time_module  # noqa: E402

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_demo():
    global coalescer
    coalescer = SingleFlight()
    upstream["calls"] = 0
    yield


def counted(delay_ms=50, fail=False, calls=None, cancelled=None):
    """Factory whose invocations are recorded in ``calls``.

    Only the leader's factory should ever be invoked, so a
    coalesced burst leaves exactly one entry behind.
    """

    async def compute() -> dict:
        if calls is not None:
            calls.append(1)
        try:
            await asyncio.sleep(delay_ms / 1000)
        except asyncio.CancelledError:
            if cancelled is not None:
                cancelled.append(1)
            raise
        if fail:
            raise RuntimeError("upstream failed")
        return {"answer": 42}

    return compute


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        CoalesceConfig(max_waiters_per_key=0)


def test_concurrent_duplicates_share_one_computation():
    flight = SingleFlight()
    calls = []

    async def scenario():
        return await asyncio.gather(
            *(
                flight.run("k", counted(50, calls=calls))
                for _ in range(20)
            )
        )

    results = asyncio.run(scenario())
    assert len(calls) == 1  # one upstream computation, not twenty
    assert sum(1 for r in results if r.leader) == 1
    assert sum(1 for r in results if r.shared) == 19
    # Every waiter holds the same result object.
    assert all(r.value is results[0].value for r in results)
    assert flight.stats["leaders"] == 1
    assert flight.stats["shared_waiters"] == 19
    assert flight.stats["peak_waiters"] == 20
    assert flight.in_flight_keys == 0  # cleaned up on completion


def test_different_keys_run_independently_and_in_parallel():
    flight = SingleFlight()
    calls = []

    async def scenario():
        return await asyncio.gather(
            flight.run("a", counted(100, calls=calls)),
            flight.run("b", counted(100, calls=calls)),
        )

    started = time_module.monotonic()
    results = asyncio.run(scenario())
    elapsed_ms = (time_module.monotonic() - started) * 1000
    assert len(calls) == 2  # per-key, not a global lock
    assert all(r.leader for r in results)
    assert elapsed_ms < 180  # parallel, not serialised to 200 ms


def test_sequential_calls_recompute_nothing_is_cached():
    flight = SingleFlight()
    calls = []

    async def scenario():
        first = await flight.run("k", counted(10, calls=calls))
        second = await flight.run("k", counted(10, calls=calls))
        return first, second

    first, second = asyncio.run(scenario())
    assert len(calls) == 2  # flight dropped on completion
    assert first.leader and second.leader
    assert first.value is not second.value


def test_failure_reaches_every_waiter_then_is_forgotten():
    flight = SingleFlight()
    calls = []

    async def scenario():
        outcomes = await asyncio.gather(
            *(
                flight.run("k", counted(30, fail=True, calls=calls))
                for _ in range(5)
            ),
            return_exceptions=True,
        )
        # The failure is not cached: the next caller retries
        # against the downstream and can succeed.
        retry = await flight.run("k", counted(10, calls=calls))
        return outcomes, retry

    outcomes, retry = asyncio.run(scenario())
    assert all(isinstance(o, RuntimeError) for o in outcomes)
    # The same exception instance, shared like a result would be.
    assert all(o is outcomes[0] for o in outcomes)
    assert retry.value == {"answer": 42}
    assert len(calls) == 2  # one failed flight + one retry
    assert flight.stats["flights_failed"] == 1
    assert flight.in_flight_keys == 0


def test_leader_cancellation_does_not_kill_the_flight():
    flight = SingleFlight()
    calls = []
    cancelled = []

    async def scenario():
        leader = asyncio.create_task(
            flight.run(
                "k", counted(100, calls=calls, cancelled=cancelled)
            )
        )
        await asyncio.sleep(0.01)  # flight registered
        waiter = asyncio.create_task(
            flight.run("k", counted(100, calls=calls))
        )
        await asyncio.sleep(0.01)  # waiter joined
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        return await waiter

    result = asyncio.run(scenario())
    assert result.value == {"answer": 42}  # waiter still served
    assert result.shared
    assert cancelled == []  # computation never cancelled
    assert flight.stats["waiter_cancelled"] == 1
    assert flight.stats["flights_abandoned"] == 0


def test_last_waiter_leaving_cancels_the_computation():
    flight = SingleFlight()
    cancelled = []

    async def scenario():
        task = asyncio.create_task(
            flight.run("k", counted(2000, cancelled=cancelled))
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)  # let the done-callback run

    asyncio.run(scenario())
    assert cancelled == [1]  # nobody wanted it; work stopped
    assert flight.stats["flights_abandoned"] == 1
    assert flight.in_flight_keys == 0  # entry cleaned up


def test_waiter_timeout_leaves_others_untouched():
    flight = SingleFlight()
    calls = []

    async def scenario():
        impatient = asyncio.create_task(
            flight.run(
                "k", counted(150, calls=calls), wait_timeout_ms=30
            )
        )
        await asyncio.sleep(0.01)
        patient = asyncio.create_task(
            flight.run("k", counted(150, calls=calls))
        )
        with pytest.raises(TimeoutError):
            await impatient
        return await patient

    result = asyncio.run(scenario())
    assert result.value == {"answer": 42}
    assert len(calls) == 1
    assert flight.stats["waiter_timeouts"] == 1
    assert flight.stats["flights_abandoned"] == 0


def test_waiter_cap_sheds_instead_of_piling_on():
    flight = SingleFlight(CoalesceConfig(max_waiters_per_key=3))
    calls = []

    async def scenario():
        return await asyncio.gather(
            *(
                flight.run("k", counted(80, calls=calls))
                for _ in range(5)
            ),
            return_exceptions=True,
        )

    outcomes = asyncio.run(scenario())
    results = [o for o in outcomes if isinstance(o, CoalescedResult)]
    shed = [o for o in outcomes if isinstance(o, TooManyWaitersError)]
    assert len(results) == 3  # leader + two waiters
    assert len(shed) == 2
    assert len(calls) == 1
    assert flight.stats["waiters_shed"] == 2


def test_burst_endpoint_collapses_to_one_upstream_call():
    response = client.post(
        "/burst",
        params={"symbol": "ACME", "count": 20, "delay_ms": 100},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["succeeded"] == 20
    assert body["failed"] == 0
    assert body["upstream_calls"] == 1
    assert body["leaders"] == 1
    assert body["shared_waiters"] == 19
    assert len(body["distinct_call_ids"]) == 1
    stats_body = client.get("/stats").json()
    assert stats_body["upstream_calls_saved"] == 19
    assert stats_body["in_flight_keys"] == 0


def test_quote_endpoint_recomputes_after_completion():
    first = client.get(
        "/quote", params={"symbol": "ACME", "delay_ms": 10}
    ).json()
    second = client.get(
        "/quote", params={"symbol": "acme", "delay_ms": 10}
    ).json()
    assert first["leader"] and second["leader"]
    assert first["shared"] is False and second["shared"] is False
    # Same normalised key, but sequential: a new computation
    # each time, so the call ids differ.
    assert first["result"]["call_id"] != second["result"]["call_id"]


def test_burst_failure_is_shared_and_not_cached():
    response = client.post(
        "/burst",
        params={
            "symbol": "ACME",
            "count": 10,
            "delay_ms": 30,
            "fail": True,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["succeeded"] == 0
    assert body["failed"] == 10
    assert body["upstream_calls"] == 1
    # Next caller retries fresh and succeeds.
    retry = client.get(
        "/quote", params={"symbol": "ACME", "delay_ms": 10}
    )
    assert retry.status_code == 200
    assert client.get("/stats").json()["flights_failed"] == 1


def test_quote_waiter_timeout_is_504():
    response = client.get(
        "/quote",
        params={
            "symbol": "SLOW",
            "delay_ms": 2000,
            "wait_timeout_ms": 30,
        },
    )
    assert response.status_code == 504
    assert response.json()["code"] == "waiter_timeout"
    assert client.get("/stats").json()["waiter_timeouts"] == 1


def test_quote_upstream_failure_is_502():
    response = client.get(
        "/quote",
        params={"symbol": "ACME", "delay_ms": 10, "fail": True},
    )
    assert response.status_code == 502
    assert response.json()["code"] == "upstream_failed"


def test_reset_endpoint_retunes_and_zeroes():
    assert client.post(
        "/burst", params={"count": 5, "delay_ms": 30}
    ).status_code == 200
    response = client.post(
        "/reset", params={"max_waiters_per_key": 7}
    )
    assert response.status_code == 200
    assert response.json()["max_waiters_per_key"] == 7
    stats_body = client.get("/stats").json()
    assert stats_body["calls"] == 0
    assert stats_body["upstream_calls"] == 0
    assert stats_body["shared_rate"] is None


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/52", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    response = mounted.post(
        "/52/burst",
        params={"symbol": "ACME", "count": 10, "delay_ms": 50},
    )
    assert response.status_code == 200
    assert response.json()["upstream_calls"] == 1
    assert mounted.get("/52/stats").json()["shared_waiters"] == 9
