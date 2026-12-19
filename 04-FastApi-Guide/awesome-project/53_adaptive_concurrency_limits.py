"""53 — Adaptive concurrency limits: let latency size the bulkhead.

Module 50 put a fixed concurrency limit in front of each
dependency: reports get 2 slots, inventory gets 4, excess
callers queue briefly and then shed with 503. That works
until the number is wrong, and the number is always
eventually wrong. The downstream gets a bigger instance, a
neighbour tenant moves in, a deploy halves its thread pool,
traffic shifts to a heavier endpoint — a limit tuned by
hand for last month's capacity is now either starving a
healthy downstream (throughput left on the table, callers
queueing for no reason) or flooding a shrunken one
(queueing delay explodes exactly when the dependency can
least afford the load). Adaptive concurrency limits close
the loop: instead of fixing the limit, measure how long
admitted calls actually take and grow or shrink the limit
from that signal, the way TCP sizes its congestion window
from the network's behaviour rather than from a guess.

(a) **Latency is the signal, and queueing shows up in it.**
While admitted concurrency is below the downstream's real
capacity, calls take their service time and no more. Push
past capacity and the extra calls do not run faster — they
wait, inside the downstream, and response time rises
roughly in proportion to the overload (Little's law from
module 50: concurrency = throughput x latency, so past the
knee extra concurrency buys latency, not throughput). So
the controller keeps a baseline: the best (minimum)
response time it has seen, which approximates pure service
time with no queueing. The ratio ``min_rtt / current_rtt``
— the gradient — is ~1.0 when there is no queueing and
falls as queueing builds. Gradient near 1 means "room to
grow"; gradient well below 1 means "we are the queue".
Two measurement rules matter. First, time only the
admitted call, never the time spent waiting in *our* queue
for a slot: our own queue wait is our own doing, and
feeding it back would shrink the limit for congestion we
created locally. Second, the baseline must age: if the
downstream permanently gets slower (a heavier payload, a
farther region), a min-RTT from last week makes every
healthy call look queued and pins the limit at its floor.
Here the baseline drifts upward a fraction of a percent
per observation, so fresh fast samples keep it honest and
stale ones expire. A baseline can also be poisoned the
other way — the very first samples arrive during an
incident, the "minimum" is already queueing-inflated, and
the controller thinks overload is normal. A short warm-up
at low concurrency, or seeding the baseline from a known
service time, avoids learning the wrong normal.

(b) **Grow cautiously, shrink decisively, smooth
everything.** The update here is the gradient rule used by
Netflix's concurrency-limits library, simplified: on each
successful call, ``target = limit * gradient +
sqrt(limit) * gradient``, then move the limit a smoothing fraction
(20%) of the way toward the target. The ``sqrt(limit) * gradient``
term is a queue allowance — deliberate headroom that lets
the limit keep probing upward while latency is flat,
growing more slowly as the limit gets large, and scaled
by the gradient so the allowance itself shrinks under
queueing instead of propping the limit up (at a limit of
1 an unscaled allowance would outweigh the backoff and
grow the limit into overload). When latency
doubles, gradient is 0.5 and the target is roughly half
the current limit, so the limit backs off hard; when
latency is at baseline, gradient is 1.0 and the target is
a little above the limit, so it probes up gently. That
asymmetry — additive-style probing up, multiplicative
backoff down — is the AIMD shape TCP converged on, and it
is what keeps the limit oscillating tightly around the
real capacity instead of swinging wildly. Three guards
keep the loop stable. The gradient is floored (0.5 here)
so one horrible sample cannot halve the limit in a single
step. The response time fed to the gradient is an EWMA,
not the raw sample, so jitter does not chase the limit
around. And the limit is clamped between a floor and a
ceiling: the floor guarantees the dependency always gets
some traffic (a limit of zero learns nothing and recovers
never), the ceiling bounds the blast radius if the signal
lies. The limit itself is a float — fractional movement
accumulates — and admission uses its floor, so a limit of
9.8 admits 9. Updates happen per completed call, which
means a full window of calls updates the limit many times
per round trip; the small smoothing fraction is what makes
that safe rather than an overreaction multiplied by the
window size.

(c) **Failures and timeouts are a different signal.**
A call that times out or errors did not give a usable
latency sample: a fast failure (connection refused) would
poison the baseline downward and teach the controller that
2 ms is normal service time, and a timeout's "latency" is
just our own deadline (module 47), not the downstream's
behaviour. So failures skip the gradient update entirely
and instead apply a plain multiplicative decrease — limit
times 0.9 here — because an erroring downstream is
usually an overloaded one and shedding load is the right
first move. Caller cancellation is neither: the caller
left, the downstream said nothing, so the slot is released
with no limit change at all. Shrinking never preempts:
calls already admitted run to completion, and queued
callers simply wait until in-flight drops below the new,
smaller limit. The queue in front of the limiter stays
bounded with a queue timeout and 503 shedding, exactly as
in module 50 — adaptation sizes the limit, it does not
make waiting free, and an unbounded queue would hide the
very latency signal the controller needs by moving the
queueing from the downstream (where it is measured) to
here (where it is not).

(d) **One limiter per dependency, and it is per-process.**
Each downstream gets its own limiter, because capacities
drift independently; a shared limit lets one sick
dependency's latency shrink everyone else's allowance —
the bulkhead argument from module 50 again. The limit is
also local to this process: ten replicas each adapting to
"the downstream handles 20" admit 200 between them, and
each one sees the resulting latency and backs off, so the
fleet does converge — but to a per-replica share that
shifts as replicas come and go, and the oscillation is
wider than a single controller's. Treat the ceiling as a
fleet-safety bound, not a target. Composition with the
earlier modules: the circuit breaker (49) still decides
"plainly down, stop calling", adaptation decides "how
much at once while it is up"; coalescing (52) still
collapses duplicates before they consume slots; retries
(48) must count against the limit like any other call, or
retry storms bypass the controller entirely. What to watch
in production: the limit itself over time (a limit pinned
at the floor or ceiling means the bounds, not the signal,
are in charge), gradient/EWMA latency versus baseline,
shed and queue-timeout rates, and admitted throughput —
adaptation is working when throughput holds while latency
stays near baseline as capacity moves.

The downstream here is a sleep whose duration grows once
concurrent calls exceed a capacity you can change at
runtime, so "capacity dropped, limit followed it down" is
directly observable.

Run:
    fastapi dev 53_adaptive_concurrency_limits.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /53/,
    # /53/work, /53/burst, /53/capacity, /53/stats, /53/reset.

Try:
    curl -X POST 'http://127.0.0.1:8000/reset'
         -> limit 10, downstream capacity 8, queue 50
    # One call first: this sets the min-RTT baseline.
    curl 'http://127.0.0.1:8000/work?delay_ms=20'
         -> rtt ~20ms, gradient 1.0, limit probes upward
    # Thirty concurrent callers against capacity 8: latency
    # rises past the knee and the limit backs off.
    curl -X POST 'http://127.0.0.1:8000/burst?count=30&delay_ms=50'
         -> all admitted or queued, limit_after < limit_before
    # Capacity drifts down (a neighbour moved in). The next
    # burst sees worse latency at the same concurrency and
    # the limit follows it down — no retuning by hand.
    curl -X POST 'http://127.0.0.1:8000/capacity?capacity=3'
    curl -X POST 'http://127.0.0.1:8000/burst?count=30&delay_ms=50'
    curl http://127.0.0.1:8000/stats
         -> limit, min_rtt vs EWMA rtt, gradient, sheds
    # Failures shrink the limit multiplicatively and never
    # touch the latency baseline:
    curl -i 'http://127.0.0.1:8000/work?delay_ms=5&fail=true'
         -> 502, limit multiplied by 0.9
    # A full queue sheds fast instead of waiting:
    curl -X POST 'http://127.0.0.1:8000/reset?initial_limit=1&max_queue=0'
    curl -X POST 'http://127.0.0.1:8000/burst?count=5&delay_ms=100'
         -> 1 succeeded, 4 shed with the 503 shape counted

Try the docs page, then the tests:
pytest 53_adaptive_concurrency_limits.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="53 — Adaptive concurrency limits")

T = TypeVar("T")


@dataclass(frozen=True)
class AdaptiveConfig:
    """The bounds and gains of the control loop.

    initial_limit is only a starting guess — the whole
    point is that the loop corrects it — but start it
    conservatively: probing up from too small costs a few
    seconds of throughput, starting far too large floods a
    downstream that may already be struggling. min_limit is
    the floor that keeps some traffic flowing so the loop
    keeps learning; max_limit is the fleet-safety ceiling
    for when the signal lies. smoothing is the fraction of
    the way to the gradient target each completion moves
    the limit; smaller is calmer and slower to react.
    failure_backoff is the multiplicative decrease applied
    on error/timeout. baseline_drift ages the min-RTT
    baseline upward per observation so a permanently
    slower downstream is eventually learned as the new
    normal instead of pinning the limit at its floor.
    """

    initial_limit: float = 10.0
    min_limit: float = 1.0
    max_limit: float = 100.0
    max_queue: int = 50
    queue_timeout_ms: float = 1000.0
    smoothing: float = 0.2
    ewma_alpha: float = 0.2
    min_gradient: float = 0.5
    failure_backoff: float = 0.9
    baseline_drift: float = 0.001

    def __post_init__(self):
        if self.min_limit < 1:
            raise ValueError("min_limit must be at least 1")
        if self.max_limit < self.min_limit:
            raise ValueError("max_limit must be >= min_limit")
        if not self.min_limit <= self.initial_limit <= self.max_limit:
            raise ValueError("initial_limit must be within the bounds")
        if self.max_queue < 0:
            raise ValueError("max_queue must not be negative")
        if self.queue_timeout_ms < 0:
            raise ValueError("queue_timeout_ms must not be negative")
        if not 0 < self.smoothing <= 1:
            raise ValueError("smoothing must be in (0, 1]")
        if not 0 < self.ewma_alpha <= 1:
            raise ValueError("ewma_alpha must be in (0, 1]")
        if not 0 < self.min_gradient <= 1:
            raise ValueError("min_gradient must be in (0, 1]")
        if not 0 < self.failure_backoff < 1:
            raise ValueError("failure_backoff must be in (0, 1)")
        if self.baseline_drift < 0:
            raise ValueError("baseline_drift must not be negative")


def gradient_target(
    limit: float, min_rtt_ms: float, rtt_ms: float, config: AdaptiveConfig
) -> tuple[float, float]:
    """One gradient step: (new_limit, gradient).

    Pure and deterministic so the control law can be unit
    tested without a clock. gradient = min_rtt / rtt,
    clamped to [min_gradient, 1.0]: faster than baseline
    (gradient > 1) is treated as "no queueing", not as a
    reason to grow faster, because a sample below the
    baseline mostly means the baseline is about to move.
    target = limit * gradient + sqrt(limit) * gradient; the
    sqrt term is the queue allowance that keeps probing
    upward while latency is flat, scaled by the gradient
    so it cannot prop the limit up under queueing. The limit then moves `smoothing` of
    the way to the target and is clamped to the bounds.
    """
    if min_rtt_ms <= 0 or rtt_ms <= 0:
        raise ValueError("rtt values must be positive")
    gradient = min_rtt_ms / rtt_ms
    gradient = max(config.min_gradient, min(1.0, gradient))
    target = limit * gradient + math.sqrt(limit) * gradient
    new_limit = limit + config.smoothing * (target - limit)
    new_limit = max(config.min_limit, min(config.max_limit, new_limit))
    return new_limit, gradient


class QueueFullError(Exception):
    """The bounded queue in front of the limiter is full."""


class QueueTimeoutError(Exception):
    """Waited for a slot longer than the queue timeout."""


@dataclass(frozen=True)
class AdaptiveResult:
    """One caller's outcome and what the loop learned."""

    value: object
    rtt_ms: float  # admitted-call time only, queue wait excluded
    queue_wait_ms: float
    limit_before: float
    limit_after: float
    gradient: float | None  # None when no latency signal was used


@dataclass
class AdaptiveLimiter:
    """A bulkhead whose slot count adapts to observed latency.

    Admission mirrors module 50: run now if a slot is free
    and nobody is queued (FIFO fairness), else join a
    bounded FIFO queue with a timeout, else shed. What
    changes is the slot count: a float `limit`, adjusted on
    every completion by the gradient rule for successes and
    by multiplicative decrease for failures. Admission uses
    floor(limit), so fractional adjustments accumulate
    quietly until they cross an integer.
    """

    config: AdaptiveConfig = field(default_factory=AdaptiveConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics. The pair
    # to watch is limit vs gradient: a limit pinned at a
    # bound while gradient disagrees means the bounds are
    # mis-set. Sheds and queue timeouts are callers the
    # downstream never saw — load the limiter absorbed.
    stats: dict = field(
        default_factory=lambda: {
            "admitted": 0,        # calls that got a slot
            "completed": 0,       # admitted calls that succeeded
            "failed": 0,          # admitted calls that raised
            "shed": 0,            # turned away, queue full
            "queue_timeouts": 0,  # waited too long for a slot
            "cancelled": 0,       # caller left, queued or running
            "peak_in_flight": 0,
            "peak_queue": 0,
            "limit_grows": 0,     # updates that raised the limit
            "limit_shrinks": 0,   # updates that lowered it
        },
        init=False,
    )
    limit: float = field(init=False)
    min_rtt_ms: float | None = field(default=None, init=False)
    rtt_ewma_ms: float | None = field(default=None, init=False)
    last_gradient: float | None = field(default=None, init=False)
    _in_flight: int = field(default=0, init=False)
    _queue: deque = field(default_factory=deque, init=False)

    def __post_init__(self):
        self.limit = self.config.initial_limit

    @property
    def effective_limit(self) -> int:
        """Slots admission actually uses: floor, at least 1."""
        return max(1, int(self.limit))

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def queued(self) -> int:
        return len(self._queue)

    async def run(
        self,
        factory: Callable[[], Awaitable[T]],
        *,
        queue_timeout_ms: float | None = None,
    ) -> AdaptiveResult:
        """Run ``factory`` under the adaptive limit.

        Raises QueueFullError / QueueTimeoutError when the
        caller cannot be admitted in time (the endpoint
        maps both to 503 + Retry-After), and re-raises the
        factory's own exception after applying the failure
        backoff. The factory is only invoked once admitted,
        so a shed caller costs the downstream nothing.
        """
        if queue_timeout_ms is not None and queue_timeout_ms < 0:
            raise ValueError("queue_timeout_ms must not be negative")
        timeout_ms = (
            self.config.queue_timeout_ms
            if queue_timeout_ms is None
            else queue_timeout_ms
        )
        limit_before = self.limit
        queue_wait_ms = await self._acquire(timeout_ms)
        started_at = self.clock()
        gradient = None
        try:
            value = await factory()
        except asyncio.CancelledError:
            # The caller left; the downstream said nothing,
            # so no signal either way. Just release the slot.
            self.stats["cancelled"] += 1
            raise
        except BaseException:
            # Error or timeout: no usable latency sample (a
            # fast failure would poison the baseline), so
            # back off multiplicatively and move on.
            self.stats["failed"] += 1
            self._apply_failure_backoff()
            raise
        else:
            rtt_ms = max((self.clock() - started_at) * 1000, 0.001)
            gradient = self._observe_success(rtt_ms)
            self.stats["completed"] += 1
        finally:
            self._release()
        return AdaptiveResult(
            value=value,
            rtt_ms=rtt_ms,
            queue_wait_ms=queue_wait_ms,
            limit_before=limit_before,
            limit_after=self.limit,
            gradient=gradient,
        )

    def _observe_success(self, rtt_ms: float) -> float:
        """Feed one latency sample to the gradient rule."""
        if self.min_rtt_ms is None:
            # First sample defines the baseline. If it was
            # taken under load it is already inflated — the
            # warm-up caveat from the module docstring.
            self.min_rtt_ms = rtt_ms
        else:
            # Age the baseline upward a touch, then let a
            # genuinely faster sample pull it back down.
            aged = self.min_rtt_ms * (1 + self.config.baseline_drift)
            self.min_rtt_ms = min(aged, rtt_ms)
        if self.rtt_ewma_ms is None:
            self.rtt_ewma_ms = rtt_ms
        else:
            alpha = self.config.ewma_alpha
            self.rtt_ewma_ms = (
                alpha * rtt_ms + (1 - alpha) * self.rtt_ewma_ms
            )
        new_limit, gradient = gradient_target(
            self.limit, self.min_rtt_ms, self.rtt_ewma_ms, self.config
        )
        self._set_limit(new_limit)
        self.last_gradient = gradient
        return gradient

    def _apply_failure_backoff(self) -> None:
        new_limit = max(
            self.config.min_limit,
            self.limit * self.config.failure_backoff,
        )
        self._set_limit(new_limit)
        logger.info("downstream failure; limit now %.2f", self.limit)

    def _set_limit(self, new_limit: float) -> None:
        if new_limit > self.limit:
            self.stats["limit_grows"] += 1
        elif new_limit < self.limit:
            self.stats["limit_shrinks"] += 1
        self.limit = new_limit

    async def _acquire(self, timeout_ms: float) -> float:
        """Take a slot now, queue FIFO for one, or shed.

        Returns the queue wait in ms. A queued caller is
        granted a slot by _release transferring it directly
        (in_flight is incremented before the waiter wakes),
        so a slot is never double-granted or lost between
        release and wake-up.
        """
        if not self._queue and self._in_flight < self.effective_limit:
            self._admit()
            return 0.0
        if len(self._queue) >= self.config.max_queue:
            self.stats["shed"] += 1
            raise QueueFullError("adaptive limiter queue is full")
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future = loop.create_future()
        self._queue.append(waiter)
        self.stats["peak_queue"] = max(
            self.stats["peak_queue"], len(self._queue)
        )
        started_at = self.clock()
        try:
            # Shielded so the timeout/cancellation below does
            # not cancel the future _release may be granting.
            await asyncio.wait_for(
                asyncio.shield(waiter), timeout=timeout_ms / 1000
            )
        except TimeoutError:
            self._abandon(waiter)
            self.stats["queue_timeouts"] += 1
            raise QueueTimeoutError(
                f"no slot within {timeout_ms} ms"
            ) from None
        except asyncio.CancelledError:
            self._abandon(waiter)
            self.stats["cancelled"] += 1
            raise
        return max((self.clock() - started_at) * 1000, 0.0)

    def _abandon(self, waiter: asyncio.Future) -> None:
        """Leave the queue, returning a concurrently granted
        slot if _release handed one over at the same moment
        this caller gave up — otherwise that slot leaks and
        the limiter slowly strangles itself."""
        try:
            self._queue.remove(waiter)
        except ValueError:
            pass  # already popped by _release
        if waiter.done() and not waiter.cancelled() and waiter.result():
            self._release()

    def _admit(self) -> None:
        self._in_flight += 1
        self.stats["admitted"] += 1
        self.stats["peak_in_flight"] = max(
            self.stats["peak_in_flight"], self._in_flight
        )

    def _release(self) -> None:
        """Free one slot and hand slots to queued waiters
        while in-flight is below the (possibly just shrunk)
        limit. If the limit shrank below in-flight, nobody
        new is admitted until the excess drains — shrinking
        never preempts a running call."""
        self._in_flight -= 1
        while self._queue and self._in_flight < self.effective_limit:
            waiter = self._queue.popleft()
            if waiter.done():
                continue  # gave up already; try the next
            self._admit()
            waiter.set_result(True)


# One shared limiter so /stats accumulates across calls, the
# way metrics would in a real service. /reset rebuilds it.
limiter = AdaptiveLimiter()

# Simulated downstream: capacity is how many concurrent
# calls it serves at full speed. Beyond capacity, calls
# queue inside it and latency grows in proportion — the
# knee the gradient rule exists to find. /capacity moves
# the knee at runtime to simulate capacity drift.
downstream = {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
              "capacity": 8}


def _simulated_downstream(
    delay_ms: float, fail: bool
) -> Callable[[], Awaitable[dict]]:
    """A downstream stand-in: countable, can fail, and slow
    in proportion to overload past its capacity."""

    async def compute() -> dict:
        downstream["calls"] += 1
        call_id = downstream["calls"]
        downstream["in_flight"] += 1
        downstream["peak_in_flight"] = max(
            downstream["peak_in_flight"], downstream["in_flight"]
        )
        try:
            overload = max(
                1.0, downstream["in_flight"] / downstream["capacity"]
            )
            await asyncio.sleep(delay_ms * overload / 1000)
            if fail:
                raise RuntimeError(f"downstream call {call_id} failed")
            return {"call_id": call_id, "overload": round(overload, 2)}
        finally:
            downstream["in_flight"] -= 1

    return compute


def _shed_response(code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "1"},
        content={"code": code, "detail": detail},
    )


@app.get("/")
async def index():
    return {
        "message": "Adaptive concurrency limits demo",
        "endpoints": [
            "/work?delay_ms=20",
            "/burst?count=30&delay_ms=50 (POST)",
            "/capacity?capacity=3 (POST)",
            "/stats",
            "/reset (POST)",
        ],
    }


@app.get("/work")
async def work(
    delay_ms: float = Query(default=20, ge=0, le=10_000),
    fail: bool = Query(default=False),
    queue_timeout_ms: float | None = Query(default=None, ge=0, le=60_000),
):
    """One call through the limiter. Watch limit_after move:
    up while latency is at baseline, down when it is not,
    and down by the failure backoff when fail=true."""
    try:
        result = await limiter.run(
            _simulated_downstream(delay_ms, fail),
            queue_timeout_ms=queue_timeout_ms,
        )
    except QueueFullError:
        return _shed_response(
            "queue_full",
            "Queue in front of the adaptive limiter is full; "
            "shed rather than wait without limit.",
        )
    except QueueTimeoutError:
        return _shed_response(
            "queue_timeout",
            "No slot freed within the queue timeout; the "
            "downstream never saw this call.",
        )
    except RuntimeError as error:
        return JSONResponse(
            status_code=502,
            content={
                "code": "downstream_failed",
                "detail": (
                    f"{error}. The limit was backed off "
                    "multiplicatively; the latency baseline "
                    "was not touched."
                ),
                "limit": round(limiter.limit, 2),
            },
        )
    return {
        "status": "done",
        "result": result.value,
        "rtt_ms": round(result.rtt_ms, 1),
        "queue_wait_ms": round(result.queue_wait_ms, 1),
        "limit_before": round(result.limit_before, 2),
        "limit_after": round(result.limit_after, 2),
        "effective_limit": limiter.effective_limit,
        "gradient": (
            round(result.gradient, 3) if result.gradient else None
        ),
    }


@app.post("/burst")
async def burst(
    count: int = Query(default=30, ge=1, le=200),
    delay_ms: float = Query(default=50, ge=0, le=10_000),
    fail: bool = Query(default=False),
):
    """Fire ``count`` concurrent callers through the limiter
    from a single request, so adaptation is visible with one
    curl: compare limit_before with limit_after, then move
    /capacity and burst again."""
    limit_before = limiter.limit
    calls_before = downstream["calls"]
    started_at = time.monotonic()
    outcomes = await asyncio.gather(
        *(
            limiter.run(_simulated_downstream(delay_ms, fail))
            for _ in range(count)
        ),
        return_exceptions=True,
    )
    results = [o for o in outcomes if isinstance(o, AdaptiveResult)]
    shed = [
        o for o in outcomes
        if isinstance(o, (QueueFullError, QueueTimeoutError))
    ]
    failures = [
        o for o in outcomes
        if isinstance(o, BaseException) and o not in shed
    ]
    return {
        "requested": count,
        "succeeded": len(results),
        "shed": len(shed),
        "failed": len(failures),
        "downstream_calls": downstream["calls"] - calls_before,
        "capacity": downstream["capacity"],
        "limit_before": round(limit_before, 2),
        "limit_after": round(limiter.limit, 2),
        "effective_limit": limiter.effective_limit,
        "min_rtt_ms": (
            round(limiter.min_rtt_ms, 1) if limiter.min_rtt_ms else None
        ),
        "rtt_ewma_ms": (
            round(limiter.rtt_ewma_ms, 1)
            if limiter.rtt_ewma_ms else None
        ),
        "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
    }


@app.post("/capacity")
async def capacity(
    capacity: int = Query(default=8, ge=1, le=1000),
):
    """Demo-only: move the downstream's real capacity, the
    drift a fixed limit cannot follow and this one must."""
    downstream["capacity"] = capacity
    return {"status": "capacity_set", "capacity": capacity}


@app.get("/stats")
async def stats():
    body = dict(limiter.stats)
    body["limit"] = round(limiter.limit, 2)
    body["effective_limit"] = limiter.effective_limit
    body["in_flight"] = limiter.in_flight
    body["queued"] = limiter.queued
    body["min_rtt_ms"] = (
        round(limiter.min_rtt_ms, 1) if limiter.min_rtt_ms else None
    )
    body["rtt_ewma_ms"] = (
        round(limiter.rtt_ewma_ms, 1) if limiter.rtt_ewma_ms else None
    )
    body["last_gradient"] = (
        round(limiter.last_gradient, 3)
        if limiter.last_gradient else None
    )
    body["downstream_calls"] = downstream["calls"]
    body["downstream_capacity"] = downstream["capacity"]
    body["downstream_peak_in_flight"] = downstream["peak_in_flight"]
    return body


@app.post("/reset")
async def reset(
    initial_limit: float = Query(default=10, ge=1, le=1000),
    min_limit: float = Query(default=1, ge=1, le=1000),
    max_limit: float = Query(default=100, ge=1, le=10_000),
    max_queue: int = Query(default=50, ge=0, le=10_000),
    queue_timeout_ms: float = Query(default=1000, ge=0, le=60_000),
    capacity: int = Query(default=8, ge=1, le=1000),
):
    """Demo-only: fresh limiter and counters, optionally
    retuned so the walk-through above needs no restart."""
    global limiter
    try:
        config = AdaptiveConfig(
            initial_limit=initial_limit,
            min_limit=min_limit,
            max_limit=max_limit,
            max_queue=max_queue,
            queue_timeout_ms=queue_timeout_ms,
        )
    except ValueError as error:
        return JSONResponse(
            status_code=422,
            content={"code": "bad_config", "detail": str(error)},
        )
    limiter = AdaptiveLimiter(config)
    downstream.update(
        {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
         "capacity": capacity}
    )
    return {
        "status": "reset",
        "initial_limit": initial_limit,
        "max_queue": max_queue,
        "capacity": capacity,
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 53_adaptive_concurrency_limits.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_demo():
    global limiter
    limiter = AdaptiveLimiter()
    downstream.update(
        {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
         "capacity": 8}
    )
    yield


class FakeClock:
    """Manually advanced clock: RTT samples become exact
    numbers the test chooses, not wall-clock races."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += ms / 1000


def timed(clock: FakeClock, rtt_ms: float, fail: bool = False):
    """Factory that 'takes' exactly rtt_ms of fake time."""

    async def compute() -> dict:
        clock.advance_ms(rtt_ms)
        if fail:
            raise RuntimeError("downstream failed")
        return {"answer": 42}

    return compute


def run_calls(limiter_: AdaptiveLimiter, clock: FakeClock,
              rtts: list[float]):
    async def scenario():
        results = []
        for rtt in rtts:
            results.append(await limiter_.run(timed(clock, rtt)))
        return results

    return asyncio.run(scenario())


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        AdaptiveConfig(min_limit=0)
    with pytest.raises(ValueError):
        AdaptiveConfig(initial_limit=5, min_limit=10)
    with pytest.raises(ValueError):
        AdaptiveConfig(smoothing=0)
    with pytest.raises(ValueError):
        AdaptiveConfig(failure_backoff=1)


def test_gradient_probes_up_at_baseline_latency():
    config = AdaptiveConfig()
    new_limit, gradient = gradient_target(10.0, 20.0, 20.0, config)
    assert gradient == 1.0  # no queueing at baseline
    # target = 10 + sqrt(10); move 20% of the way there.
    assert new_limit == pytest.approx(10 + 0.2 * math.sqrt(10))


def test_gradient_backs_off_when_latency_doubles():
    config = AdaptiveConfig()
    new_limit, gradient = gradient_target(10.0, 20.0, 40.0, config)
    assert gradient == 0.5
    assert new_limit < 10.0  # queueing: shrink toward half + allowance
    assert new_limit == pytest.approx(
        10 + 0.2 * (10 * 0.5 + math.sqrt(10) * 0.5 - 10)
    )


def test_gradient_is_floored_and_limit_is_clamped():
    config = AdaptiveConfig()
    # 20x baseline latency still only floors the gradient.
    _, gradient = gradient_target(10.0, 20.0, 400.0, config)
    assert gradient == config.min_gradient
    # Faster than baseline is "no queueing", never > 1.
    _, gradient = gradient_target(10.0, 20.0, 5.0, config)
    assert gradient == 1.0
    # Bounds win over the signal in both directions.
    low = AdaptiveConfig(initial_limit=1, min_limit=1)
    new_limit, _ = gradient_target(1.0, 20.0, 400.0, low)
    assert new_limit == 1.0
    high = AdaptiveConfig(initial_limit=100, max_limit=100)
    new_limit, _ = gradient_target(100.0, 20.0, 20.0, high)
    assert new_limit == 100.0


def test_limit_grows_on_fast_calls_and_shrinks_on_slow():
    clock = FakeClock()
    lim = AdaptiveLimiter(clock=clock)
    run_calls(lim, clock, [20.0])  # baseline sample
    assert lim.min_rtt_ms == pytest.approx(20.0)
    grown = run_calls(lim, clock, [20.0] * 10)
    assert lim.limit > 10.0  # probing up while latency is flat
    assert grown[-1].gradient == pytest.approx(1.0)
    run_calls(lim, clock, [80.0] * 30)  # 4x baseline: queueing
    assert lim.limit < 10.0  # followed the latency down
    assert lim.last_gradient < 0.6
    assert lim.stats["limit_grows"] > 0
    assert lim.stats["limit_shrinks"] > 0


def test_baseline_ages_so_a_slower_normal_is_learned():
    clock = FakeClock()
    lim = AdaptiveLimiter(clock=clock)
    run_calls(lim, clock, [20.0])
    # Downstream permanently takes 40ms now. The drifting
    # baseline rises to meet it instead of pinning the
    # limit at its floor forever.
    run_calls(lim, clock, [40.0] * 3000)
    assert lim.min_rtt_ms > 30.0
    assert lim.limit > lim.config.min_limit


def test_failure_backs_off_without_poisoning_baseline():
    clock = FakeClock()
    lim = AdaptiveLimiter(clock=clock)
    run_calls(lim, clock, [20.0])
    limit_before = lim.limit
    # A fast failure (2ms) must not become the baseline.
    with pytest.raises(RuntimeError):
        asyncio.run(lim.run(timed(clock, 2.0, fail=True)))
    assert lim.limit == pytest.approx(limit_before * 0.9)
    assert lim.min_rtt_ms == pytest.approx(20.0)
    assert lim.stats["failed"] == 1
    assert lim.in_flight == 0  # slot released


def test_queue_is_fifo_and_bounded_with_shedding():
    config = AdaptiveConfig(
        initial_limit=1, min_limit=1, max_limit=1, max_queue=1
    )
    lim = AdaptiveLimiter(config)
    order = []

    async def scenario():
        release = asyncio.Event()

        async def first():
            await release.wait()
            order.append("first")
            return {}

        async def second():
            order.append("second")
            return {}

        one = asyncio.create_task(lim.run(first))
        await asyncio.sleep(0.01)  # admitted, holding the slot
        two = asyncio.create_task(lim.run(second))
        await asyncio.sleep(0.01)  # queued
        # Queue holds one; the next caller sheds immediately.
        with pytest.raises(QueueFullError):
            await lim.run(second)
        release.set()
        await asyncio.gather(one, two)

    asyncio.run(scenario())
    assert order == ["first", "second"]  # FIFO, not LIFO
    assert lim.stats["shed"] == 1
    assert lim.in_flight == 0 and lim.queued == 0


def test_queue_timeout_sheds_and_leaks_no_slot():
    config = AdaptiveConfig(
        initial_limit=1, min_limit=1, max_limit=1, max_queue=5
    )
    lim = AdaptiveLimiter(config)

    async def scenario():
        async def slow():
            await asyncio.sleep(0.15)
            return {}

        async def quick():
            return {"ok": True}

        holder = asyncio.create_task(lim.run(slow))
        await asyncio.sleep(0.01)
        with pytest.raises(QueueTimeoutError):
            await lim.run(quick, queue_timeout_ms=30)
        await holder
        # The timed-out waiter took no slot with it.
        result = await lim.run(quick)
        assert result.value == {"ok": True}

    asyncio.run(scenario())
    assert lim.stats["queue_timeouts"] == 1
    assert lim.in_flight == 0 and lim.queued == 0


def test_cancelling_a_queued_caller_leaks_no_slot():
    config = AdaptiveConfig(
        initial_limit=1, min_limit=1, max_limit=1, max_queue=5
    )
    lim = AdaptiveLimiter(config)

    async def scenario():
        async def slow():
            await asyncio.sleep(0.1)
            return {}

        holder = asyncio.create_task(lim.run(slow))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(lim.run(slow))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await holder
        result = await lim.run(slow)  # slot still usable
        assert result.value == {}

    asyncio.run(scenario())
    assert lim.stats["cancelled"] == 1
    assert lim.in_flight == 0 and lim.queued == 0


def test_cancelling_a_running_caller_changes_no_limit():
    lim = AdaptiveLimiter()
    limit_before = lim.limit

    async def scenario():
        async def slow():
            await asyncio.sleep(5)
            return {}

        task = asyncio.create_task(lim.run(slow))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    # Caller leaving is not a downstream signal.
    assert lim.limit == limit_before
    assert lim.min_rtt_ms is None
    assert lim.in_flight == 0


def test_shrunk_limit_admits_nobody_until_excess_drains():
    config = AdaptiveConfig(
        initial_limit=2, min_limit=1, max_limit=10, max_queue=5
    )
    lim = AdaptiveLimiter(config)
    started = []

    async def scenario():
        release = asyncio.Event()

        async def work(name):
            started.append(name)
            await release.wait()
            return {}

        one = asyncio.create_task(lim.run(lambda: work("one")))
        two = asyncio.create_task(lim.run(lambda: work("two")))
        await asyncio.sleep(0.01)
        assert lim.in_flight == 2
        three = asyncio.create_task(lim.run(lambda: work("three")))
        await asyncio.sleep(0.01)
        # Capacity collapses: limit drops to the floor while
        # two calls are running. Neither is preempted, and
        # the queued caller waits for both to drain.
        lim.limit = 1.0
        release.set()
        await asyncio.gather(one, two, three)

    asyncio.run(scenario())
    assert started == ["one", "two", "three"]
    assert lim.in_flight == 0


def test_work_endpoint_reports_limit_movement():
    warm = client.get("/work", params={"delay_ms": 20})
    assert warm.status_code == 200
    body = warm.json()
    assert body["gradient"] == 1.0
    assert body["limit_after"] > body["limit_before"]
    failed = client.get(
        "/work", params={"delay_ms": 5, "fail": True}
    )
    assert failed.status_code == 502
    assert failed.json()["code"] == "downstream_failed"
    assert failed.json()["limit"] < body["limit_after"]


def test_burst_endpoint_adapts_to_capacity():
    client.get("/work", params={"delay_ms": 20})  # baseline
    response = client.post(
        "/burst", params={"count": 30, "delay_ms": 50}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["succeeded"] == 30
    assert body["shed"] == 0
    assert body["downstream_calls"] == 30
    # 10 admitted against capacity 8: latency rose past the
    # knee, so the limit backed off during the burst.
    assert body["limit_after"] < body["limit_before"]
    stats_body = client.get("/stats").json()
    assert stats_body["completed"] == 31
    assert stats_body["in_flight"] == 0
    assert stats_body["queued"] == 0


def test_capacity_drift_is_followed_without_retuning():
    client.post("/reset", params={"capacity": 20})
    client.get("/work", params={"delay_ms": 20})  # baseline
    roomy = client.post(
        "/burst", params={"count": 30, "delay_ms": 30}
    ).json()
    # Capacity collapses; same burst, worse latency, and
    # the limit ends lower than the roomy run left it.
    client.post("/capacity", params={"capacity": 2})
    squeezed = client.post(
        "/burst", params={"count": 30, "delay_ms": 30}
    ).json()
    assert squeezed["succeeded"] == 30
    assert squeezed["limit_after"] < roomy["limit_after"]


def test_burst_sheds_when_queue_is_zero():
    client.post(
        "/reset", params={"initial_limit": 1, "max_queue": 0}
    )
    response = client.post(
        "/burst", params={"count": 5, "delay_ms": 100}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["succeeded"] == 1
    assert body["shed"] == 4
    assert body["downstream_calls"] == 1  # shed costs nothing
    assert client.get("/stats").json()["shed"] == 4


def test_reset_endpoint_retunes_and_zeroes():
    client.post("/burst", params={"count": 5, "delay_ms": 20})
    response = client.post(
        "/reset",
        params={"initial_limit": 4, "max_queue": 3, "capacity": 2},
    )
    assert response.status_code == 200
    assert response.json()["initial_limit"] == 4
    stats_body = client.get("/stats").json()
    assert stats_body["admitted"] == 0
    assert stats_body["limit"] == 4
    assert stats_body["min_rtt_ms"] is None
    assert stats_body["downstream_capacity"] == 2
    bad = client.post(
        "/reset",
        params={"initial_limit": 1, "min_limit": 5},
    )
    assert bad.status_code == 422


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/53", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    response = mounted.post(
        "/53/burst", params={"count": 10, "delay_ms": 30}
    )
    assert response.status_code == 200
    assert response.json()["succeeded"] == 10
    assert mounted.get("/53/stats").json()["completed"] == 10
