"""50 — Bulkheads: one slow dependency cannot starve the rest.

Modules 47-49 bounded time, retries and a downstream that is
plainly down. None of them bounds *how many* calls are in
flight at once. That gap is how a merely slow dependency takes
a service down: reports start taking 30 s instead of 300 ms,
every request handler piles up waiting on reports, the shared
connection pool / thread pool / event-loop budget is consumed
by report calls, and now even the healthy inventory calls —
which would have answered in 20 ms — cannot get a slot. The
name comes from ships: watertight compartments, so flooding in
one does not sink the whole vessel.

(a) **A bulkhead is a concurrency cap per dependency (or per
route), not a rate limit.** Module 27 limited requests per
second per client; a bulkhead limits calls *in flight right
now* to one scarce resource. ``reports`` gets, say, 2 slots
and ``inventory`` gets 4, each with its own semaphore. When
reports saturates, report callers queue briefly or fail —
inventory callers never notice, because they were never
competing for the same slots. One global cap would not give
that isolation: the slow dependency would still be able to
occupy every slot. Cap the thing that is actually scarce —
downstream connections, threads, GPU jobs, a paid API's
concurrent-request allowance — and put the semaphore around
that call, not around unrelated work before or after it.

(b) **The queue must be bounded, and waiting must have a
deadline.** An unbounded queue just moves the pile-up: memory
grows, and callers wait past their own request deadline
(module 47) for a slot that arrives too late to use. So each
bulkhead here has three numbers: ``max_concurrent`` slots,
``max_queue`` waiters, and ``queue_timeout_ms``. A caller who
finds every slot taken *and* the queue full is rejected
immediately; a caller who queues but is not admitted within
the timeout is rejected then. Both rejections are a fast,
honest 503 with ``Retry-After`` — load shedding — which is
strictly better than a slow timeout: the caller can retry
elsewhere, serve a fallback, or tell the user, and the slots
that do exist keep doing useful work instead of serving
requests that have already given up. Keep the queue timeout
well inside the caller's overall deadline, and remember a
queued request is still holding its handler, socket and
memory: a long queue is not free capacity, it is deferred
rejection with extra latency.

(c) **Sizing is arithmetic, then tuning.** Little's law says
concurrency = throughput x latency: a dependency answering in
200 ms that you call 50 times a second needs about 10 slots
in flight; cap it far below that and you throttle healthy
traffic, cap it far above the downstream's own pool and the
bulkhead protects nothing (the queue just forms inside the
downstream instead). Start from the downstream's real limit —
its connection pool, its documented concurrency allowance —
take a share of it per replica (the semaphore here is
per-process, so N replicas multiply the effective cap by N),
and leave headroom for the other services calling it. Then
watch the signals this module counts: rejections, queue
timeouts, max queue depth, wait time. Frequent queue-full
rejections with a healthy downstream mean the cap is too low;
a permanently full queue means the dependency or the traffic
shape changed, and raising the cap only moves the overload.

(d) **Cancellation and fairness are where naive semaphores
leak.** A waiter that times out or whose client disconnects
must leave the queue without consuming a slot, and a slot
handed to a waiter that has just been cancelled must pass to
the next waiter, not vanish — otherwise the bulkhead silently
shrinks until nothing is admitted. Waiters here are admitted
in arrival order (FIFO), which stops a stream of new arrivals
from starving whoever queued first; it does not give priority
between tenants or request classes, so if paying traffic must
jump the queue that is a separate bulkhead (or a weighted
scheme), not a tweak to this one. Two composition notes:
retries (48) should re-acquire a slot per attempt, never hold
one while sleeping in backoff, and the circuit breaker (49)
sits outside the bulkhead — when it is open, no slot should be
taken at all. For blocking sync work the same idea is a
dedicated thread pool per dependency; an async semaphore does
not limit threads it never wraps.

The downstream here is a sleep with a query-parameter delay,
and the two bulkheads are deliberately tiny (reports: 2 slots
+ 2 queued; inventory: 4 + 4), so saturation is easy to reach
from a terminal.

Run:
    fastapi dev 50_bulkheads.py  # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /50/,
    # /50/reports, /50/inventory, /50/bulkheads, /50/stats,
    # /50/reset.

Try:
    curl -X POST 'http://127.0.0.1:8000/reset'
         -> reports 2 slots / 2 queued, inventory 4 / 4,
            500 ms queue timeout, counters zeroed
    # Saturate reports: 2 run, 2 queue, the rest are shed.
    for i in 1 2 3 4 5 6; do
      curl -s -o /dev/null -w '%{http_code}\n' \
        'http://127.0.0.1:8000/reports?delay_ms=2000' &
    done; wait
         -> four 200s (2 running + 2 queued, admitted as slots
            free) and two fast 503 bulkhead_full responses
    # While reports is saturated, inventory is unaffected:
    curl 'http://127.0.0.1:8000/reports?delay_ms=3000' &
    curl 'http://127.0.0.1:8000/reports?delay_ms=3000' &
    curl -i 'http://127.0.0.1:8000/inventory?delay_ms=50'
         -> 200 straight away: separate compartments
    curl -i 'http://127.0.0.1:8000/reports?delay_ms=3000'
         -> queued; if no slot frees within 500 ms, 503
            bulkhead_queue_timeout with Retry-After
    curl http://127.0.0.1:8000/bulkheads
         -> per-dependency slots, queue depth, limits
    curl http://127.0.0.1:8000/stats
         -> admitted / completed / rejected / timed-out counters

Try the docs page, then the tests: pytest 50_bulkheads.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="50 — Bulkheads")

T = TypeVar("T")


@dataclass(frozen=True)
class BulkheadConfig:
    """The three numbers that define one compartment.

    max_concurrent is how many calls may run at once,
    max_queue how many more may wait (0 = never queue, shed
    immediately), and queue_timeout_ms how long a waiter will
    wait for a slot before being shed. The queue timeout must
    sit well inside the caller's overall request deadline
    (module 47): a slot granted after the caller gave up is
    wasted work.
    """

    max_concurrent: int = 2
    max_queue: int = 2
    queue_timeout_ms: float = 500

    def __post_init__(self):
        if self.max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        if self.max_queue < 0:
            raise ValueError("max_queue must not be negative")
        if self.queue_timeout_ms < 0:
            raise ValueError("queue_timeout_ms must not be negative")


class BulkheadFullError(Exception):
    """No slot, and no (more) room to wait for one.

    reason is "queue_full" (rejected on arrival) or
    "queue_timeout" (waited, but no slot freed in time).
    Both become a fast 503 + Retry-After at the endpoint:
    shedding load honestly beats queueing it into a timeout.
    """

    def __init__(self, name: str, reason: str, retry_after_ms: float):
        super().__init__(f"bulkhead {name!r} full: {reason}")
        self.name = name
        self.reason = reason
        self.retry_after_ms = retry_after_ms


@dataclass
class Bulkhead:
    """One compartment: a semaphore with a bounded, timed queue.

    Implemented with an explicit FIFO deque of waiter futures
    rather than asyncio.Semaphore, because the interesting
    behaviour is exactly what Semaphore does not give you: a
    cap on how many may wait, a deadline on waiting, and
    cancellation that never leaks or steals a slot.

    Slot accounting: _in_flight counts running calls. When a
    call finishes and a waiter exists, the slot is *transferred*
    to that waiter (_in_flight unchanged); only when nobody is
    waiting does _in_flight drop. A waiter therefore owns its
    slot from the moment it is woken, and if it was cancelled
    in the same instant, the cancellation path hands the slot
    on instead of dropping it.
    """

    name: str
    config: BulkheadConfig = field(default_factory=BulkheadConfig)
    clock: Callable[[], float] = time.monotonic
    _in_flight: int = field(default=0, init=False)
    _waiters: deque = field(default_factory=deque, init=False)
    # Counters a real service exports as metrics. Alert on a
    # rising rejected / queue_timeouts rate: it means callers
    # are being shed, which is either protection working or a
    # cap that no longer fits the traffic — either way, look.
    stats: dict = field(
        default_factory=lambda: {
            "admitted": 0,          # calls that got a slot
            "completed": 0,         # slot holders that finished
            "rejected_queue_full": 0,
            "rejected_queue_timeout": 0,
            "cancelled_waiting": 0,  # waiters cancelled by caller
            "max_in_flight": 0,
            "max_queue_depth": 0,
            "total_wait_ms": 0.0,   # summed queue wait of admitted
        },
        init=False,
    )

    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "in_flight": self._in_flight,
            "queued": len(self._waiters),
            "max_concurrent": self.config.max_concurrent,
            "max_queue": self.config.max_queue,
            "queue_timeout_ms": self.config.queue_timeout_ms,
            "slots_free": max(
                0, self.config.max_concurrent - self._in_flight
            ),
        }

    async def acquire(self) -> float:
        """Take a slot, queueing briefly if none is free.

        Returns how long the caller waited in the queue, in ms
        (0 when admitted immediately). Raises BulkheadFullError
        when the queue is full or the wait times out, and
        propagates CancelledError if the caller goes away —
        in both cases without consuming a slot.
        """
        # Fast path: a slot is free and nobody is queued ahead.
        # The "nobody queued" check is the fairness rule: a new
        # arrival must not jump in front of existing waiters
        # just because a slot freed in the same instant.
        if self._in_flight < self.config.max_concurrent and not self._waiters:
            self._admit(waited_ms=0.0)
            return 0.0

        if len(self._waiters) >= self.config.max_queue:
            self.stats["rejected_queue_full"] += 1
            logger.warning(
                "bulkhead %s full (%s running, %s queued); shedding",
                self.name, self._in_flight, len(self._waiters),
            )
            raise BulkheadFullError(
                self.name, "queue_full", self._retry_after_ms()
            )

        loop = asyncio.get_running_loop()
        waiter: asyncio.Future = loop.create_future()
        self._waiters.append(waiter)
        self.stats["max_queue_depth"] = max(
            self.stats["max_queue_depth"], len(self._waiters)
        )
        started = self.clock()
        try:
            await asyncio.wait_for(
                waiter, timeout=self.config.queue_timeout_ms / 1000
            )
        except asyncio.TimeoutError:
            # wait_for cancelled the waiter future for us; just
            # take it out of the queue so a later release does
            # not try to hand a slot to a caller who has gone.
            self._discard(waiter)
            self.stats["rejected_queue_timeout"] += 1
            raise BulkheadFullError(
                self.name, "queue_timeout", self._retry_after_ms()
            ) from None
        except asyncio.CancelledError:
            self.stats["cancelled_waiting"] += 1
            if waiter.done() and not waiter.cancelled():
                # We were granted the slot and cancelled before
                # resuming: pass the slot to the next waiter (or
                # free it) instead of leaking it.
                self._release_slot()
            else:
                self._discard(waiter)
            raise

        waited_ms = (self.clock() - started) * 1000
        self.stats["total_wait_ms"] += waited_ms
        # _in_flight was already counted by the releaser who
        # transferred the slot to us; just record the admission.
        self.stats["admitted"] += 1
        self.stats["max_in_flight"] = max(
            self.stats["max_in_flight"], self._in_flight
        )
        return waited_ms

    def release(self) -> None:
        """Give the slot back: transfer it to the longest-waiting
        caller if one is queued, otherwise free it."""
        self.stats["completed"] += 1
        self._release_slot()

    def _release_slot(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                # Transfer: _in_flight stays as it is, the slot
                # now belongs to this waiter.
                waiter.set_result(True)
                return
            # A done waiter already timed out / was cancelled and
            # removed itself; skip it rather than granting a
            # slot to nobody.
        self._in_flight = max(0, self._in_flight - 1)

    def _admit(self, waited_ms: float) -> None:
        self._in_flight += 1
        self.stats["admitted"] += 1
        self.stats["total_wait_ms"] += waited_ms
        self.stats["max_in_flight"] = max(
            self.stats["max_in_flight"], self._in_flight
        )

    def _discard(self, waiter: asyncio.Future) -> None:
        try:
            self._waiters.remove(waiter)
        except ValueError:
            pass  # already removed by a release that skipped it

    def _retry_after_ms(self) -> float:
        # A hint, not a promise: roughly one queue timeout is
        # when the picture may have changed. Retry-After is
        # whole seconds at the HTTP layer anyway.
        return max(100.0, self.config.queue_timeout_ms)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[float]:
        """Hold a slot for the block; yields the queue wait in ms.

        The release is in a finally, so an exception — or the
        caller being cancelled mid-call — always returns the
        slot. Holding a slot across a backoff sleep (module 48)
        would waste it: acquire per attempt instead.
        """
        waited_ms = await self.acquire()
        try:
            yield waited_ms
        finally:
            self.release()

    async def run(self, fn: Callable[[], Awaitable[T]]) -> tuple[T, float]:
        """Run fn inside the compartment; returns (result, wait_ms).
        fn is never called when the bulkhead sheds the request."""
        async with self.slot() as waited_ms:
            return await fn(), waited_ms


# Two compartments with deliberately different sizes: reports is
# the slow, expensive dependency that must be fenced in tightly;
# inventory is fast and gets more room. Saturating one says
# nothing about the other — that is the whole point.
def make_bulkheads(
    reports_concurrent: int = 2,
    reports_queue: int = 2,
    inventory_concurrent: int = 4,
    inventory_queue: int = 4,
    queue_timeout_ms: float = 500,
) -> dict[str, Bulkhead]:
    return {
        "reports": Bulkhead(
            "reports",
            BulkheadConfig(
                reports_concurrent, reports_queue, queue_timeout_ms
            ),
        ),
        "inventory": Bulkhead(
            "inventory",
            BulkheadConfig(
                inventory_concurrent, inventory_queue, queue_timeout_ms
            ),
        ),
    }


bulkheads: dict[str, Bulkhead] = make_bulkheads()


async def _call_dependency(name: str, delay_ms: float):
    """Shared endpoint body: sleep inside the named compartment,
    as a stand-in for a downstream call of that duration."""
    bulkhead = bulkheads[name]

    async def downstream() -> dict:
        await asyncio.sleep(delay_ms / 1000)
        return {"dependency": name, "delay_ms": delay_ms}

    try:
        result, waited_ms = await bulkhead.run(downstream)
    except BulkheadFullError as full:
        # Shed fast and say when to come back. 503 (not 429):
        # this is our capacity protecting a dependency, not a
        # per-client rate limit (module 27).
        retry_after_s = max(1, math.ceil(full.retry_after_ms / 1000))
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(retry_after_s)},
            content={
                "code": f"bulkhead_{full.reason}",
                "detail": (
                    f"No {name} slot available; load shed to "
                    "protect the dependency and the other routes."
                ),
                "dependency": name,
                "retry_after_ms": round(full.retry_after_ms, 1),
                "bulkhead": bulkhead.snapshot(),
            },
        )
    return {
        "status": "done",
        "result": result,
        "waited_ms": round(waited_ms, 1),
        "bulkhead": bulkhead.snapshot(),
    }


@app.get("/")
async def index():
    return {
        "message": "Bulkheads demo",
        "endpoints": [
            "/reports?delay_ms=2000",
            "/inventory?delay_ms=50",
            "/bulkheads",
            "/stats",
            "/reset",
        ],
    }


@app.get("/reports")
async def reports(delay_ms: float = Query(default=200, ge=0, le=10_000)):
    """The slow dependency: 2 slots, 2 queued, then shed."""
    return await _call_dependency("reports", delay_ms)


@app.get("/inventory")
async def inventory(delay_ms: float = Query(default=50, ge=0, le=10_000)):
    """The fast dependency: its own, larger compartment, so a
    reports pile-up cannot starve it."""
    return await _call_dependency("inventory", delay_ms)


@app.get("/bulkheads")
async def bulkhead_state():
    """Live slots and queue depth per compartment."""
    return {name: bh.snapshot() for name, bh in bulkheads.items()}


@app.get("/stats")
async def stats():
    return {name: dict(bh.stats) for name, bh in bulkheads.items()}


@app.post("/reset")
async def reset(
    reports_concurrent: int = Query(default=2, ge=1, le=20),
    reports_queue: int = Query(default=2, ge=0, le=20),
    inventory_concurrent: int = Query(default=4, ge=1, le=20),
    inventory_queue: int = Query(default=4, ge=0, le=20),
    queue_timeout_ms: float = Query(default=500, ge=0, le=60_000),
):
    """Demo-only: rebuild both compartments with fresh counters
    (and optionally different sizes) so the walk-through above
    does not need a server restart. Do not reset under load:
    in-flight calls finish against the old compartments."""
    bulkheads.clear()
    bulkheads.update(
        make_bulkheads(
            reports_concurrent=reports_concurrent,
            reports_queue=reports_queue,
            inventory_concurrent=inventory_concurrent,
            inventory_queue=inventory_queue,
            queue_timeout_ms=queue_timeout_ms,
        )
    )
    return {
        "status": "reset",
        "bulkheads": {name: bh.snapshot() for name, bh in bulkheads.items()},
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 50_bulkheads.py -v
# ---------------------------------------------------------------------------
import threading  # noqa: E402
import time as time_module  # noqa: E402

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_demo():
    bulkheads.clear()
    bulkheads.update(make_bulkheads())
    yield


def make_bulkhead(**overrides) -> Bulkhead:
    config = BulkheadConfig(
        max_concurrent=overrides.pop("max_concurrent", 2),
        max_queue=overrides.pop("max_queue", 2),
        queue_timeout_ms=overrides.pop("queue_timeout_ms", 500),
    )
    assert not overrides
    return Bulkhead("test", config)


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        BulkheadConfig(max_concurrent=0)
    with pytest.raises(ValueError):
        BulkheadConfig(max_queue=-1)
    with pytest.raises(ValueError):
        BulkheadConfig(queue_timeout_ms=-1)


def test_admits_up_to_the_limit_then_queues_fifo():
    bh = make_bulkhead(max_concurrent=2, max_queue=2)
    order = []

    async def scenario():
        release = asyncio.Event()

        async def job(name):
            async with bh.slot():
                order.append(name)
                await release.wait()

        tasks = [asyncio.create_task(job(n)) for n in "abcd"]
        await asyncio.sleep(0.05)
        # Two running, two queued, none shed.
        assert bh.snapshot()["in_flight"] == 2
        assert bh.snapshot()["queued"] == 2
        assert order == ["a", "b"]
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    # Queued jobs were admitted in arrival order.
    assert order == ["a", "b", "c", "d"]
    assert bh.stats["admitted"] == 4
    assert bh.stats["completed"] == 4
    assert bh.stats["max_in_flight"] == 2
    assert bh.stats["max_queue_depth"] == 2
    assert bh.snapshot()["in_flight"] == 0


def test_queue_full_sheds_immediately_without_calling_fn():
    bh = make_bulkhead(max_concurrent=1, max_queue=1)
    called = []

    async def scenario():
        release = asyncio.Event()

        async def holder():
            async with bh.slot():
                await release.wait()

        async def queued():
            async with bh.slot():
                pass

        first = asyncio.create_task(holder())
        second = asyncio.create_task(queued())
        await asyncio.sleep(0.05)
        assert bh.snapshot()["queued"] == 1

        async def must_not_run():
            called.append(True)
            return "ran"

        with pytest.raises(BulkheadFullError) as caught:
            await bh.run(must_not_run)
        assert caught.value.reason == "queue_full"
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert called == []  # shed before touching the dependency
    assert bh.stats["rejected_queue_full"] == 1


def test_zero_queue_sheds_as_soon_as_slots_are_taken():
    bh = make_bulkhead(max_concurrent=1, max_queue=0)

    async def scenario():
        async with bh.slot():
            with pytest.raises(BulkheadFullError) as caught:
                await bh.acquire()
            assert caught.value.reason == "queue_full"

    asyncio.run(scenario())
    assert bh.snapshot()["in_flight"] == 0


def test_queue_timeout_sheds_and_leaves_no_ghost_waiter():
    bh = make_bulkhead(
        max_concurrent=1, max_queue=2, queue_timeout_ms=50
    )

    async def scenario():
        release = asyncio.Event()

        async def holder():
            async with bh.slot():
                await release.wait()

        first = asyncio.create_task(holder())
        await asyncio.sleep(0.02)
        started = time_module.monotonic()
        with pytest.raises(BulkheadFullError) as caught:
            await bh.acquire()
        elapsed_ms = (time_module.monotonic() - started) * 1000
        assert caught.value.reason == "queue_timeout"
        assert elapsed_ms >= 50  # it really waited, then shed
        assert bh.snapshot()["queued"] == 0  # no ghost left behind
        release.set()
        await first
        # The freed slot was not granted to the departed waiter:
        # a fresh caller is admitted immediately.
        assert await bh.acquire() == 0.0
        bh.release()

    asyncio.run(scenario())
    assert bh.stats["rejected_queue_timeout"] == 1
    assert bh.snapshot()["in_flight"] == 0


def test_cancelled_waiter_does_not_consume_a_slot():
    bh = make_bulkhead(max_concurrent=1, max_queue=2)

    async def scenario():
        release = asyncio.Event()

        async def holder():
            async with bh.slot():
                await release.wait()

        first = asyncio.create_task(holder())
        await asyncio.sleep(0.02)
        waiter = asyncio.create_task(bh.acquire())
        await asyncio.sleep(0.02)
        assert bh.snapshot()["queued"] == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert bh.snapshot()["queued"] == 0
        release.set()
        await first
        # Slot count intact: the next caller gets in at once.
        assert await bh.acquire() == 0.0
        bh.release()

    asyncio.run(scenario())
    assert bh.stats["cancelled_waiting"] == 1
    assert bh.snapshot()["in_flight"] == 0


def test_exception_inside_the_slot_releases_it():
    bh = make_bulkhead(max_concurrent=1, max_queue=0)

    async def scenario():
        async def boom():
            raise RuntimeError("downstream exploded")

        with pytest.raises(RuntimeError):
            await bh.run(boom)
        assert bh.snapshot()["in_flight"] == 0
        result, waited = await bh.run(lambda: _value("ok"))
        assert (result, waited) == ("ok", 0.0)

    async def _value(v):
        return v

    asyncio.run(scenario())
    assert bh.stats["completed"] == 2


def test_saturated_dependency_does_not_starve_the_other():
    reports = make_bulkhead(max_concurrent=1, max_queue=0)
    inventory = Bulkhead("inventory", BulkheadConfig(2, 2, 500))

    async def scenario():
        release = asyncio.Event()

        async def slow_report():
            async with reports.slot():
                await release.wait()

        holder = asyncio.create_task(slow_report())
        await asyncio.sleep(0.02)
        # Reports is full and shedding...
        with pytest.raises(BulkheadFullError):
            await reports.acquire()
        # ...while inventory, in its own compartment, is fine.
        async with inventory.slot():
            assert inventory.snapshot()["in_flight"] == 1
        release.set()
        await holder

    asyncio.run(scenario())


def test_waited_ms_is_reported_for_queued_callers():
    bh = make_bulkhead(max_concurrent=1, max_queue=1)

    async def scenario():
        async def holder():
            async with bh.slot():
                await asyncio.sleep(0.05)

        first = asyncio.create_task(holder())
        await asyncio.sleep(0.01)
        waited = await bh.acquire()  # queues until holder finishes
        assert waited >= 30
        bh.release()
        await first

    asyncio.run(scenario())
    assert bh.stats["total_wait_ms"] >= 30


def _hold_reports_slot(results: dict):
    """One slow /reports call on a thread, for endpoint tests."""
    results["holder"] = client.get(
        "/reports", params={"delay_ms": 600}
    )


def test_reports_endpoint_sheds_503_when_full():
    client.post(
        "/reset",
        params={"reports_concurrent": 1, "reports_queue": 0},
    )
    results: dict = {}
    holder = threading.Thread(
        target=_hold_reports_slot, args=(results,)
    )
    holder.start()
    try:
        # Wait until the holder really owns the only slot.
        for _ in range(100):
            if client.get("/bulkheads").json()["reports"][
                "in_flight"
            ] == 1:
                break
            time_module.sleep(0.01)
        response = client.get("/reports", params={"delay_ms": 10})
        assert response.status_code == 503
        body = response.json()
        assert body["code"] == "bulkhead_queue_full"
        assert body["dependency"] == "reports"
        assert int(response.headers["retry-after"]) >= 1
        # Isolation at the HTTP layer: inventory still answers.
        ok = client.get("/inventory", params={"delay_ms": 10})
        assert ok.status_code == 200
        assert ok.json()["result"]["dependency"] == "inventory"
    finally:
        holder.join(timeout=5)
    assert results["holder"].status_code == 200
    stats_body = client.get("/stats").json()
    assert stats_body["reports"]["rejected_queue_full"] == 1
    assert stats_body["inventory"]["admitted"] == 1


def test_reports_endpoint_queue_timeout_is_503():
    client.post(
        "/reset",
        params={
            "reports_concurrent": 1,
            "reports_queue": 1,
            "queue_timeout_ms": 50,
        },
    )
    results: dict = {}
    holder = threading.Thread(
        target=_hold_reports_slot, args=(results,)
    )
    holder.start()
    try:
        for _ in range(100):
            if client.get("/bulkheads").json()["reports"][
                "in_flight"
            ] == 1:
                break
            time_module.sleep(0.01)
        response = client.get("/reports", params={"delay_ms": 10})
        assert response.status_code == 503
        assert response.json()["code"] == "bulkhead_queue_timeout"
    finally:
        holder.join(timeout=5)
    assert results["holder"].status_code == 200


def test_reset_endpoint_retunes_and_zeroes():
    assert client.get("/reports").status_code == 200
    response = client.post(
        "/reset", params={"reports_concurrent": 3}
    )
    assert response.status_code == 200
    snap = response.json()["bulkheads"]["reports"]
    assert snap["max_concurrent"] == 3
    assert snap["in_flight"] == 0
    assert client.get("/stats").json()["reports"]["admitted"] == 0


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/50", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    assert mounted.get("/50/reports").status_code == 200
    assert mounted.get("/50/inventory").status_code == 200
    assert mounted.get("/50/bulkheads").json()["reports"][
        "max_concurrent"
    ] == 2
    assert mounted.get("/50/stats").json()["reports"][
        "admitted"
    ] == 1
