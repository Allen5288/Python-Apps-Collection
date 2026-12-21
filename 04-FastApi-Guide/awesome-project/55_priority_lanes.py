"""55 — Priority lanes: the calls that matter go first,
and the rest still finish.

Modules 47-54 built the resilience stack piece by piece:
deadlines and cancellation (47), retries (48), a circuit
breaker (49), bulkheads with a bounded queue (50), hedged
requests (51), request coalescing (52), an adaptive
concurrency limit (53), and deadline-aware admission
(54). Every one of them is priority-blind. They decide
*how much* work runs and *whether* it can still finish in
time, but not *which* work deserves the slot. Under
overload that omission is the outage: a reporting job
fires ten thousand cheap batch calls, they fill every
slot and the whole queue in FIFO order, and the handful
of interactive calls a person is staring at wait behind
work nobody would miss for an hour. Total throughput
looks fine; the traffic that matters is down. The fix is
to split callers into lanes, reserve some capacity for
the lane that cannot wait, order the queue by lane
instead of arrival alone, and — the part that is easy to
forget — guarantee the low lanes are delayed, not
starved.

(a) **Lanes are server policy, not a client claim.**
Here a caller states its lane in an ``X-Priority-Lane``
header (``interactive`` / ``standard`` / ``batch``,
default ``standard``, anything else a 400) so the demo
is easy to drive. In a real service the server must
derive the lane itself — from the route, the API key,
the tenant's plan, or whether a human is waiting on the
answer — because a lane a client can simply claim is a
lane every client claims, and then there are no lanes,
only a new spelling of FIFO. Keep the lane count small
(two or three): each lane is a promise about who waits
behind whom, and ten lanes is ten promises nobody can
reason about under pressure. Classification should be
by *cost of delay*, not by caller importance in the
abstract: interactive means a person or a synchronous
flow is blocked on the answer, batch means the answer
is just as good in a minute, standard is everything
between.

(b) **Reserve capacity, and decide what idle means.**
Queue order alone does not protect interactive work: if
batch calls already hold every slot, an interactive
arrival still waits for the slowest running batch call,
because priority pre-empts queue places, never running
work — cancelling a half-finished call to start another
usually wastes more than it saves, and the cancelled
caller retries into the same overload. So some slots
are reserved: non-interactive work may hold at most
``slots - reserved_interactive_slots`` of them, which
means an interactive arrival finds a slot immediately
however deep the batch queue is. The cost is real: a
strictly reserved slot sits idle while batch work
queues, trading total throughput for interactive
latency. ``allow_borrow_reserved`` softens that — batch
work may borrow the reserved slot while no interactive
caller is waiting — but the guarantee softens with it:
an interactive arrival during a borrowed slot waits for
that one call to finish. Borrow when batch calls are
short and uniform; keep the reserve strict when batch
calls are long-tailed, because one borrowed slot held
by a 30-second report is exactly the stall the reserve
exists to prevent. Size the reserve from interactive
peak concurrency, not from total traffic share.

(c) **Weighted queue order, with ageing against
starvation.** When a slot frees, the next waiter is
chosen by effective priority, not arrival: each lane
has a weight (interactive 4, standard 2, batch 1), so
under contention interactive waiters are picked before
standard, and standard before batch, with FIFO inside
equal priority. Strict priority has a known failure —
under sustained interactive load the batch lane never
runs at all, its queue grows until callers time out and
retry, and the retries make the overload worse. So
waiting itself earns priority: effective priority is
``weight + waited_ms / ageing_interval_ms``, and a
batch caller that has waited three ageing intervals
ties a fresh interactive caller and then passes it.
Ageing turns "batch runs when nothing else wants the
slot" into "batch runs within a bounded wait", and the
bound is arithmetic you can state: worst case, a batch
caller is promoted past fresh interactive work after
``(4 - 1) * ageing_interval_ms``. Two guards keep the
promise honest. The config refuses an ageing interval
so slow that promotion could not happen inside the
maximum queue wait, because a starvation guard that
fires after the caller has already been shed is
decoration. And the maximum queue wait itself sheds a
caller that waited too long with a fast 503 instead of
letting it queue forever: delayed-or-shed-honestly is
the contract, and a shed batch caller can retry later
or be rescheduled, which a caller hanging in a queue
cannot.

(d) **Shed by lane, and watch the lanes separately.**
Queue caps are per lane and deliberately unequal: the
interactive queue is shallow, because an interactive
caller that would wait behind ten others is better
failed fast (503 + ``Retry-After``) while it can still
show a fallback; the batch queue is deep, because
batch work is deferrable and queueing it is the point.
One shared cap would let a batch flood fill the queue
and shed interactive arrivals at the door — the exact
failure lanes exist to prevent, moved one step earlier.
503, not 429, for the same reason as module 54: this
is overload shedding, not a per-caller rate limit, and
the retry hint is lane-shaped too (batch callers are
told to come back later than interactive ones, because
they can). Metrics must be per lane or they lie: total
admissions can look healthy while the batch lane sheds
everything, so ``/stats`` reports admitted, completed,
shed (queue full vs wait exceeded), cancelled, peak
queue, average queue wait, ageing promotions, and
borrowed-reserve grants per lane. A rising promotion
count means the low lanes only run by ageing, i.e.
interactive load is saturating the shared slots; a
rising batch wait-exceeded count means the batch lane
is promised more than the capacity left for it.

When to use this: mixed traffic where the cost of delay
genuinely differs — interactive requests beside reports,
exports, backfills, or webhook fan-out — sharing one
downstream or one process. When not to: traffic that is
all equal value (lanes only add a way to be unfair);
fairness *between tenants* rather than between kinds
of work (that needs per-tenant quotas, the next
module); work that can leave the request path entirely
(a durable job queue with workers is a better batch
lane than an in-process queue); or as a substitute for
capacity — lanes decide who suffers under overload,
they do not reduce the overload. Honest limits: the
gate is per-process like modules 50, 53 and 54, so N
replicas each hold their own lanes and the reserve is
only as good as the load balancer's spread. Priority
here orders admission to *this* process; if every lane
then calls the same saturated downstream, the
downstream needs its own lanes or the queue just moves.
And a lane is only as honest as its classification —
one mislabelled batch job in the interactive lane
recreates the original problem with better credentials.

The downstream here is a countable sleep, so "shed work
never reached it" and the completion order under a
mixed burst are directly visible in the responses.

Run:
    fastapi dev 55_priority_lanes.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /55/,
    # /55/work, /55/burst, /55/stats, /55/reset.

Try:
    # Two slots, one of them reserved for interactive.
    curl -X POST \
         'http://127.0.0.1:8000/reset?slots=2&reserved_interactive_slots=1'
    # One call per lane; the reply names the lane, the
    # queue wait, and the effective priority at grant.
    curl -i -H 'X-Priority-Lane: interactive' \
         'http://127.0.0.1:8000/work?delay_ms=40'
    curl -H 'X-Priority-Lane: batch' \
         'http://127.0.0.1:8000/work?delay_ms=40'
    # No header: the standard lane. A made-up lane is a
    # 400, because silently guessing would hide a broken
    # client (and in production the lane is derived
    # server-side, never trusted from the wire).
    curl 'http://127.0.0.1:8000/work?delay_ms=10'
    curl -i -H 'X-Priority-Lane: urgent' \
         'http://127.0.0.1:8000/work?delay_ms=10'
         -> 400 invalid_priority_lane
    # Mixed burst: 4 batch callers submitted first, then
    # 2 interactive, 100 ms of work, 2 slots (1 reserved).
    # One batch call takes the shared slot and one
    # interactive call takes the reserved slot; the
    # second interactive caller is picked ahead of the
    # queued batch callers when a slot frees, so both
    # interactive calls finish in the first two waves
    # even though they arrived last.
    curl -X POST \
         'http://127.0.0.1:8000/reset?slots=2&reserved_interactive_slots=1'
    curl -X POST \
         'http://127.0.0.1:8000/burst?batch=4&interactive=2&delay_ms=100'
         -> succeeded 6, completion_order shows both
            interactive calls before the last batch calls
    curl http://127.0.0.1:8000/stats
         -> admitted / shed / promoted / queue wait per lane

Try the docs page, then the tests:
pytest 55_priority_lanes.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Header, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="55 — Priority lanes")

T = TypeVar("T")

LANE_HEADER = "X-Priority-Lane"
DEFAULT_LANE = "standard"

# Queue-order weights: higher is picked first when a slot
# frees. The gaps are the ageing arithmetic — a batch
# caller needs (4 - 1) ageing intervals of waiting to tie
# a fresh interactive caller.
LANE_WEIGHTS = {"interactive": 4.0, "standard": 2.0, "batch": 1.0}

# Retry hints are lane-shaped: batch callers can wait
# longer before retrying, so they are told to.
LANE_RETRY_AFTER_MS = {
    "interactive": 200.0,
    "standard": 500.0,
    "batch": 1000.0,
}


@dataclass(frozen=True)
class LaneConfig:
    """The gate's bounds: slots, reserve, caps, ageing.

    slots is the bulkhead width (module 50);
    reserved_interactive_slots of them can only be held
    by interactive work (unless allow_borrow_reserved
    lets lower lanes borrow an idle reserve while no
    interactive caller waits). Queue caps are per lane:
    interactive shallow (fail fast), batch deep
    (deferrable). ageing_interval_ms is how long a waiter
    must wait to earn +1 effective priority;
    max_queue_wait_ms is the honest shed bound — a caller
    that waited that long gets a 503, not a longer queue.
    """

    slots: int = 4
    reserved_interactive_slots: int = 1
    allow_borrow_reserved: bool = False
    max_queue_interactive: int = 10
    max_queue_standard: int = 25
    max_queue_batch: int = 50
    ageing_interval_ms: float = 100.0
    max_queue_wait_ms: float = 2000.0

    def __post_init__(self):
        if self.slots < 1:
            raise ValueError("slots must be at least 1")
        if not 0 <= self.reserved_interactive_slots < self.slots:
            raise ValueError(
                "reserved_interactive_slots must be in "
                "[0, slots): reserving every slot would "
                "starve the other lanes by construction"
            )
        for name in (
            "max_queue_interactive",
            "max_queue_standard",
            "max_queue_batch",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")
        if self.ageing_interval_ms <= 0:
            raise ValueError("ageing_interval_ms must be positive")
        if self.max_queue_wait_ms <= 0:
            raise ValueError("max_queue_wait_ms must be positive")
        # The starvation guard must be reachable: a batch
        # waiter needs (interactive - batch) weight of
        # ageing to tie a fresh interactive caller, and
        # that has to happen before the wait bound sheds
        # it, or ageing is decoration.
        promotion_ms = (
            LANE_WEIGHTS["interactive"] - LANE_WEIGHTS["batch"]
        ) * self.ageing_interval_ms
        if promotion_ms >= self.max_queue_wait_ms:
            raise ValueError(
                "ageing_interval_ms is too slow: a batch "
                "waiter would be shed at max_queue_wait_ms "
                "before ageing could promote it past fresh "
                "interactive work"
            )

    def queue_cap(self, lane: str) -> int:
        return {
            "interactive": self.max_queue_interactive,
            "standard": self.max_queue_standard,
            "batch": self.max_queue_batch,
        }[lane]


def parse_lane(header_value: str | None) -> str:
    """Resolve a lane header to a lane name.

    Missing header -> the standard lane, so unclassified
    callers get neither the reserve nor the deep queue.
    An unknown lane raises ValueError (a 400 at the
    endpoint): silently treating "urgent" as standard
    would hide a broken client. Case and surrounding
    whitespace are forgiven; the vocabulary is not.
    """
    if header_value is None:
        return DEFAULT_LANE
    lane = header_value.strip().lower()
    if lane not in LANE_WEIGHTS:
        raise ValueError(
            f"{LANE_HEADER} must be one of "
            f"{', '.join(sorted(LANE_WEIGHTS))}"
        )
    return lane


def effective_priority(
    lane: str, waited_ms: float, config: LaneConfig
) -> float:
    """Lane weight plus ageing earned by waiting.

    Pure, so the queue-order rule is unit-testable
    without a clock or a queue. Waiting is never
    negative priority: a waiter picked immediately keeps
    exactly its lane weight.
    """
    ageing = max(waited_ms, 0.0) / config.ageing_interval_ms
    return LANE_WEIGHTS[lane] + ageing


class LaneShedError(Exception):
    """Work turned away before it started: its lane queue
    was full, or it waited past the honest bound. Carries
    the lane and the numbers so the endpoint can return
    them and the caller can see *why*, not just *no*."""

    def __init__(
        self,
        reason: str,
        *,
        lane: str,
        queue_depth: int,
        waited_ms: float,
        retry_after_ms: float,
    ):
        super().__init__(reason)
        self.reason = reason
        self.lane = lane
        self.queue_depth = queue_depth
        self.waited_ms = waited_ms
        self.retry_after_ms = retry_after_ms


@dataclass(frozen=True)
class LaneResult:
    """One admitted caller's outcome and lane accounting."""

    value: object
    lane: str
    queue_wait_ms: float
    service_ms: float
    # Effective priority when the slot was granted, and
    # whether ageing had lifted it by at least one full
    # weight step (one ageing interval of waiting).
    effective_priority: float
    promoted: bool
    # True when a non-interactive caller ran in the
    # reserved capacity (only with borrowing enabled).
    borrowed_reserved: bool


@dataclass
class _Waiter:
    """A queued caller, its lane, and its place in line."""

    lane: str
    seq: int  # arrival order; FIFO tie-break
    enqueued_at: float  # on the gate's clock, seconds
    future: asyncio.Future
    grant: dict | None = None  # filled in when granted


def _lane_stats() -> dict:
    return {
        "admitted": 0,            # got a slot and started
        "completed": 0,           # finished without raising
        "failed": 0,              # admitted work raised
        "shed_queue_full": 0,     # lane queue at its cap
        "shed_wait_exceeded": 0,  # waited past the bound
        "cancelled": 0,           # caller left, queued/running
        "promoted": 0,            # granted after ageing lift
        "borrowed_reserved": 0,   # ran in reserved capacity
        "peak_queue": 0,
        "queue_wait_total_ms": 0.0,
        "queue_wait_max_ms": 0.0,
    }


@dataclass
class PriorityLaneGate:
    """A bulkhead split into lanes, with ageing.

    Admission mirrors module 50 (bounded queue, fast 503
    shedding, cancellation-safe slot transfer), with the
    lane rules from the module docstring wrapped around
    it: reserved interactive capacity, weighted queue
    order with ageing, per-lane queue caps, and a maximum
    queue wait after which a caller is shed honestly
    instead of queueing forever. Priority only ever
    reorders the queue; running work is never pre-empted.
    """

    config: LaneConfig = field(default_factory=LaneConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics, per lane
    # because totals lie: admissions can look healthy
    # while one lane sheds everything.
    stats: dict = field(
        default_factory=lambda: {
            lane: _lane_stats() for lane in LANE_WEIGHTS
        },
        init=False,
    )
    _in_flight: dict = field(
        default_factory=lambda: {lane: 0 for lane in LANE_WEIGHTS},
        init=False,
    )
    _queue: list = field(default_factory=list, init=False)
    _seq: int = field(default=0, init=False)

    @property
    def in_flight(self) -> int:
        return sum(self._in_flight.values())

    @property
    def queued(self) -> int:
        return len(self._queue)

    def queued_by_lane(self) -> dict:
        counts = {lane: 0 for lane in LANE_WEIGHTS}
        for waiter in self._queue:
            counts[waiter.lane] += 1
        return counts

    def _non_interactive_in_flight(self) -> int:
        return self.in_flight - self._in_flight["interactive"]

    def _eligible(self, lane: str) -> bool:
        """May this lane take a slot right now?

        Interactive may use any slot, including the
        reserve — that is what the reserve is for. Other
        lanes are capped at the shared slots, unless
        borrowing is enabled and no interactive caller is
        waiting, in which case an idle reserve is not
        wasted. The interactive-queued check is what stops
        an aged batch waiter borrowing the reserve ahead
        of the interactive caller it exists for.
        """
        if self.in_flight >= self.config.slots:
            return False
        if lane == "interactive":
            return True
        shared = (
            self.config.slots
            - self.config.reserved_interactive_slots
        )
        if self._non_interactive_in_flight() < shared:
            return True
        if not self.config.allow_borrow_reserved:
            return False
        return not any(
            waiter.lane == "interactive" for waiter in self._queue
        )

    def _shed(
        self, reason: str, lane: str, waited_ms: float
    ) -> LaneShedError:
        self.stats[lane][f"shed_{reason}"] += 1
        return LaneShedError(
            reason,
            lane=lane,
            queue_depth=self.queued_by_lane()[lane],
            waited_ms=waited_ms,
            retry_after_ms=LANE_RETRY_AFTER_MS[lane],
        )

    async def run(
        self,
        factory: Callable[[], Awaitable[T]],
        *,
        lane: str = DEFAULT_LANE,
    ) -> LaneResult:
        """Run ``factory`` in ``lane`` when a slot is granted.

        The factory is only invoked once admitted, so shed
        work costs the downstream nothing. Raises
        LaneShedError before starting (lane queue full, or
        waited past the bound) and re-raises the factory's
        own exception.
        """
        if lane not in LANE_WEIGHTS:
            raise ValueError(f"unknown lane: {lane!r}")
        grant = await self._acquire(lane)
        started_at = self.clock()
        try:
            value = await factory()
        except asyncio.CancelledError:
            self.stats[lane]["cancelled"] += 1
            raise
        except BaseException:
            self.stats[lane]["failed"] += 1
            raise
        else:
            self.stats[lane]["completed"] += 1
        finally:
            self._release(lane)
        return LaneResult(
            value=value,
            lane=lane,
            queue_wait_ms=grant["queue_wait_ms"],
            service_ms=max(
                (self.clock() - started_at) * 1000, 0.001
            ),
            effective_priority=grant["effective_priority"],
            promoted=grant["promoted"],
            borrowed_reserved=grant["borrowed_reserved"],
        )

    async def _acquire(self, lane: str) -> dict:
        """Take a slot now, queue for one, or be shed.

        Every arrival joins the queue and dispatch decides
        who runs, so an interactive arrival can take the
        reserved slot ahead of queued batch work through
        exactly the same path as a slot handover — there
        is no separate fast path to get the fairness rules
        wrong in. The queue cap is checked after dispatch:
        a cap of 0 means "no queueing", not "no service",
        so a caller granted immediately is admitted even
        with a zero cap.
        """
        loop = asyncio.get_running_loop()
        self._seq += 1
        waiter = _Waiter(
            lane=lane,
            seq=self._seq,
            enqueued_at=self.clock(),
            future=loop.create_future(),
        )
        self._queue.append(waiter)
        self._dispatch()
        if waiter.grant is None:
            depth = self.queued_by_lane()[lane]
            if depth > self.config.queue_cap(lane):
                self._queue.remove(waiter)
                waiter.future.cancel()
                raise self._shed("queue_full", lane, 0.0)
            lane_stats = self.stats[lane]
            lane_stats["peak_queue"] = max(
                lane_stats["peak_queue"], depth
            )
        try:
            # Shielded so the timeout/cancellation below
            # does not cancel the future _dispatch may be
            # granting at the same moment.
            return await asyncio.wait_for(
                asyncio.shield(waiter.future),
                timeout=self.config.max_queue_wait_ms / 1000,
            )
        except TimeoutError:
            waited_ms = (self.clock() - waiter.enqueued_at) * 1000
            self._abandon(waiter)
            raise self._shed(
                "wait_exceeded", lane, waited_ms
            ) from None
        except asyncio.CancelledError:
            self._abandon(waiter)
            self.stats[lane]["cancelled"] += 1
            raise

    def _abandon(self, waiter: _Waiter) -> None:
        """Leave the queue, returning a concurrently granted
        slot if dispatch handed one over at the same moment
        this caller gave up — otherwise that slot leaks and
        the gate slowly strangles itself."""
        try:
            self._queue.remove(waiter)
        except ValueError:
            pass  # already granted by _dispatch
        if waiter.grant is not None:
            self._release(waiter.lane)
        elif not waiter.future.done():
            waiter.future.cancel()

    def _dispatch(self) -> None:
        """Grant free slots to the best eligible waiters.

        Best is highest effective priority (lane weight +
        ageing), FIFO on ties. Eligibility is checked per
        waiter, not just for the head: a queued batch
        caller blocked by the reserve must not block an
        interactive caller behind it from taking the
        reserved slot — head-of-line blocking across lanes
        would quietly undo the lanes.
        """
        while self.in_flight < self.config.slots:
            now = self.clock()
            best = None
            best_key = None
            for waiter in self._queue:
                if waiter.future.done():
                    continue  # gave up already
                if not self._eligible(waiter.lane):
                    continue
                waited_ms = (now - waiter.enqueued_at) * 1000
                priority = effective_priority(
                    waiter.lane, waited_ms, self.config
                )
                key = (priority, -waiter.seq)
                if best_key is None or key > best_key:
                    best = waiter
                    best_key = key
            if best is None:
                return
            self._queue.remove(best)
            self._grant(best, now)

    def _grant(self, waiter: _Waiter, now: float) -> None:
        lane = waiter.lane
        waited_ms = max((now - waiter.enqueued_at) * 1000, 0.0)
        priority = effective_priority(
            lane, waited_ms, self.config
        )
        promoted = waited_ms >= self.config.ageing_interval_ms
        shared = (
            self.config.slots
            - self.config.reserved_interactive_slots
        )
        borrowed = (
            lane != "interactive"
            and self._non_interactive_in_flight() >= shared
        )
        self._in_flight[lane] += 1
        lane_stats = self.stats[lane]
        lane_stats["admitted"] += 1
        lane_stats["queue_wait_total_ms"] += waited_ms
        lane_stats["queue_wait_max_ms"] = max(
            lane_stats["queue_wait_max_ms"], waited_ms
        )
        if promoted:
            lane_stats["promoted"] += 1
        if borrowed:
            lane_stats["borrowed_reserved"] += 1
        waiter.grant = {
            "queue_wait_ms": waited_ms,
            "effective_priority": round(priority, 6),
            "promoted": promoted,
            "borrowed_reserved": borrowed,
        }
        waiter.future.set_result(waiter.grant)

    def _release(self, lane: str) -> None:
        """Free one slot and dispatch: the freed slot goes
        to the highest effective priority eligible waiter,
        which is where ageing and the reserve do their
        work."""
        self._in_flight[lane] -= 1
        self._dispatch()

    def snapshot(self) -> dict:
        """Per-lane metrics for /stats, averages included."""
        queued = self.queued_by_lane()
        lanes = {}
        for lane in LANE_WEIGHTS:
            lane_stats = dict(self.stats[lane])
            admitted = lane_stats["admitted"]
            lane_stats["queue_wait_avg_ms"] = (
                round(
                    lane_stats["queue_wait_total_ms"] / admitted, 1
                )
                if admitted
                else 0.0
            )
            lane_stats["queue_wait_total_ms"] = round(
                lane_stats["queue_wait_total_ms"], 1
            )
            lane_stats["queue_wait_max_ms"] = round(
                lane_stats["queue_wait_max_ms"], 1
            )
            lane_stats["weight"] = LANE_WEIGHTS[lane]
            lane_stats["queue_cap"] = self.config.queue_cap(lane)
            lane_stats["in_flight"] = self._in_flight[lane]
            lane_stats["queued"] = queued[lane]
            lanes[lane] = lane_stats
        return lanes


# One shared gate so /stats accumulates across calls, the
# way metrics would in a real service. /reset rebuilds it.
gate = PriorityLaneGate()

# Simulated downstream: a countable sleep. The call count
# is the proof that shed work never reached it, and the
# completion order shows which lane actually ran first.
downstream = {
    "calls": 0,
    "in_flight": 0,
    "peak_in_flight": 0,
    "completion_order": [],
}


def _simulated_downstream(
    delay_ms: float, fail: bool, label: str = "work"
) -> Callable[[], Awaitable[dict]]:
    """A downstream stand-in that records when it finished,
    so a mixed burst can show its completion order."""

    async def compute() -> dict:
        downstream["calls"] += 1
        call_id = downstream["calls"]
        downstream["in_flight"] += 1
        downstream["peak_in_flight"] = max(
            downstream["peak_in_flight"], downstream["in_flight"]
        )
        try:
            await asyncio.sleep(delay_ms / 1000)
            if fail:
                raise RuntimeError(f"downstream call {call_id} failed")
            downstream["completion_order"].append(label)
            return {"call_id": call_id, "label": label}
        finally:
            downstream["in_flight"] -= 1

    return compute


def _shed_response(error: LaneShedError) -> JSONResponse:
    # Retry-After is whole seconds by spec; retry_after_ms
    # in the body carries the lane-shaped precision. The
    # hint differs by lane because batch callers can wait
    # longer before retrying than interactive ones.
    retry_after_s = max(1, math.ceil(error.retry_after_ms / 1000))
    detail = (
        "Shed before starting work: this lane's queue is "
        "full, so no slot or downstream call was spent."
        if error.reason == "queue_full"
        else "Shed before starting work: the queue wait "
        "passed the bound this lane promises, so the "
        "caller is failed honestly instead of queueing "
        "forever."
    )
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(retry_after_s)},
        content={
            "code": f"lane_{error.reason}",
            "detail": detail,
            "lane": error.lane,
            "queue_depth": error.queue_depth,
            "waited_ms": round(error.waited_ms, 1),
            "retry_after_ms": error.retry_after_ms,
            "downstream_calls": downstream["calls"],
        },
    )


@app.get("/")
async def index():
    return {
        "message": "Priority lanes demo",
        "endpoints": [
            "/work?delay_ms=40 (header X-Priority-Lane: interactive)",
            "/burst?batch=4&interactive=2&delay_ms=100 (POST)",
            "/stats",
            "/reset (POST)",
        ],
    }


@app.get("/work")
async def work(
    delay_ms: float = Query(default=40, ge=0, le=10_000),
    fail: bool = Query(default=False),
    x_priority_lane: str | None = Header(default=None),
):
    """One call through the gate. Send X-Priority-Lane to
    pick a lane (interactive / standard / batch); omit it
    for standard. In production the lane is derived
    server-side from the route or API key — the header
    here is a demo stand-in for that classification."""
    try:
        lane = parse_lane(x_priority_lane)
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={"code": "invalid_priority_lane",
                     "detail": str(error)},
        )
    try:
        result = await gate.run(
            _simulated_downstream(delay_ms, fail, lane),
            lane=lane,
        )
    except LaneShedError as error:
        return _shed_response(error)
    except RuntimeError as error:
        return JSONResponse(
            status_code=502,
            content={"code": "downstream_failed",
                     "detail": str(error)},
        )
    return JSONResponse(
        headers={
            "X-Priority-Lane": result.lane,
            "X-Queue-Wait-Ms": str(round(result.queue_wait_ms, 1)),
        },
        content={
            "status": "done",
            "result": result.value,
            "lane": result.lane,
            "queue_wait_ms": round(result.queue_wait_ms, 1),
            "service_ms": round(result.service_ms, 1),
            "effective_priority": round(
                result.effective_priority, 2
            ),
            "promoted": result.promoted,
            "borrowed_reserved": result.borrowed_reserved,
        },
    )


@app.post("/burst")
async def burst(
    interactive: int = Query(default=2, ge=0, le=100),
    standard: int = Query(default=0, ge=0, le=100),
    batch: int = Query(default=4, ge=0, le=100),
    delay_ms: float = Query(default=100, ge=0, le=10_000),
    fail: bool = Query(default=False),
):
    """Fire a mixed burst from a single request. Batch
    callers are submitted first, then standard, then
    interactive — so the completion order shows lanes
    reordering the queue, not arrival order winning."""
    labels = (
        [f"batch-{i + 1}" for i in range(batch)]
        + [f"standard-{i + 1}" for i in range(standard)]
        + [f"interactive-{i + 1}" for i in range(interactive)]
    )
    if not labels:
        return JSONResponse(
            status_code=422,
            content={
                "code": "empty_burst",
                "detail": "request at least one caller",
            },
        )
    calls_before = downstream["calls"]
    order_before = len(downstream["completion_order"])
    started_at = time.monotonic()
    outcomes = await asyncio.gather(
        *(
            gate.run(
                _simulated_downstream(delay_ms, fail, label),
                lane=label.rsplit("-", 1)[0],
            )
            for label in labels
        ),
        return_exceptions=True,
    )
    per_lane = {
        lane: {"succeeded": 0, "shed": {}, "failed": 0}
        for lane in LANE_WEIGHTS
    }
    for label, outcome in zip(labels, outcomes, strict=True):
        lane = label.rsplit("-", 1)[0]
        if isinstance(outcome, LaneResult):
            per_lane[lane]["succeeded"] += 1
        elif isinstance(outcome, LaneShedError):
            shed = per_lane[lane]["shed"]
            shed[outcome.reason] = shed.get(outcome.reason, 0) + 1
        elif isinstance(outcome, RuntimeError):
            per_lane[lane]["failed"] += 1
    return {
        "requested": len(labels),
        "per_lane": per_lane,
        "completion_order": downstream["completion_order"][
            order_before:
        ],
        "downstream_calls": downstream["calls"] - calls_before,
        "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
    }


@app.get("/stats")
async def stats():
    return {
        "slots": gate.config.slots,
        "reserved_interactive_slots": (
            gate.config.reserved_interactive_slots
        ),
        "allow_borrow_reserved": gate.config.allow_borrow_reserved,
        "ageing_interval_ms": gate.config.ageing_interval_ms,
        "max_queue_wait_ms": gate.config.max_queue_wait_ms,
        "in_flight": gate.in_flight,
        "queued": gate.queued,
        "lanes": gate.snapshot(),
        "downstream_calls": downstream["calls"],
        "downstream_peak_in_flight": downstream["peak_in_flight"],
        "completion_order": downstream["completion_order"],
    }


@app.post("/reset")
async def reset(
    slots: int = Query(default=4, ge=1, le=1000),
    reserved_interactive_slots: int = Query(default=1, ge=0, le=1000),
    allow_borrow_reserved: bool = Query(default=False),
    max_queue_interactive: int = Query(default=10, ge=0, le=10_000),
    max_queue_standard: int = Query(default=25, ge=0, le=10_000),
    max_queue_batch: int = Query(default=50, ge=0, le=10_000),
    ageing_interval_ms: float = Query(default=100, gt=0, le=60_000),
    max_queue_wait_ms: float = Query(default=2000, gt=0, le=60_000),
):
    """Demo-only: fresh gate and counters, optionally
    retuned so the walk-through above needs no restart."""
    global gate
    try:
        config = LaneConfig(
            slots=slots,
            reserved_interactive_slots=reserved_interactive_slots,
            allow_borrow_reserved=allow_borrow_reserved,
            max_queue_interactive=max_queue_interactive,
            max_queue_standard=max_queue_standard,
            max_queue_batch=max_queue_batch,
            ageing_interval_ms=ageing_interval_ms,
            max_queue_wait_ms=max_queue_wait_ms,
        )
    except ValueError as error:
        return JSONResponse(
            status_code=422,
            content={"code": "bad_config", "detail": str(error)},
        )
    gate = PriorityLaneGate(config)
    downstream.update(
        {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
         "completion_order": []}
    )
    return {
        "status": "reset",
        "slots": slots,
        "reserved_interactive_slots": reserved_interactive_slots,
        "allow_borrow_reserved": allow_borrow_reserved,
        "max_queue_interactive": max_queue_interactive,
        "max_queue_standard": max_queue_standard,
        "max_queue_batch": max_queue_batch,
        "ageing_interval_ms": ageing_interval_ms,
        "max_queue_wait_ms": max_queue_wait_ms,
    }



# ---------------------------------------------------------------------------
# Tests (pytest 55_priority_lanes.py -v)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app)


class FakeClock:
    """Manually advanced clock: ageing arithmetic without
    real waiting. asyncio timers still run in real time, so
    tests using this finish their awaits promptly."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += ms / 1000


def _recording_factory(
    started: list,
    label: str,
    release: asyncio.Event | None = None,
    fail: bool = False,
):
    """Factory that records when it *started*, so queue
    order is directly assertable. With a release event it
    holds its slot until the test lets it finish."""

    async def compute() -> str:
        started.append(label)
        if release is not None:
            await release.wait()
        if fail:
            raise RuntimeError(f"{label} failed")
        return label

    return compute


async def _settle(rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        LaneConfig(slots=0)
    # Reserving every slot starves the other lanes by
    # construction; a negative reserve is nonsense too.
    with pytest.raises(ValueError):
        LaneConfig(slots=2, reserved_interactive_slots=2)
    with pytest.raises(ValueError):
        LaneConfig(reserved_interactive_slots=-1)
    with pytest.raises(ValueError):
        LaneConfig(max_queue_batch=-1)
    with pytest.raises(ValueError):
        LaneConfig(ageing_interval_ms=0)
    with pytest.raises(ValueError):
        LaneConfig(max_queue_wait_ms=0)
    # Ageing too slow to promote batch past fresh
    # interactive work before the wait bound sheds it:
    # (4 - 1) * 100 ms is not inside a 250 ms bound.
    with pytest.raises(ValueError):
        LaneConfig(ageing_interval_ms=100, max_queue_wait_ms=250)


def test_parse_lane_default_and_invalid():
    assert parse_lane(None) == "standard"
    assert parse_lane("interactive") == "interactive"
    assert parse_lane(" Batch ") == "batch"
    for bad in ("urgent", "high", "", "interactive,batch"):
        with pytest.raises(ValueError):
            parse_lane(bad)


def test_effective_priority_ageing_arithmetic():
    config = LaneConfig(ageing_interval_ms=100)
    assert effective_priority("batch", 0, config) == 1.0
    assert effective_priority("standard", 0, config) == 2.0
    assert effective_priority("interactive", 0, config) == 4.0
    # Three intervals of waiting tie a fresh interactive
    # caller; the fourth passes it. That bound is the
    # starvation guarantee, stated as arithmetic.
    assert effective_priority("batch", 300, config) == 4.0
    assert effective_priority("batch", 400, config) == 5.0
    assert effective_priority("batch", -50, config) == 1.0


def test_interactive_takes_reserved_slot_ahead_of_batch_queue():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(slots=2, reserved_interactive_slots=1)
        )
        started = []
        release = asyncio.Event()
        batch_1 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "batch-1", release),
                lane="batch",
            )
        )
        batch_2 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "batch-2"),
                lane="batch",
            )
        )
        await _settle()
        # batch-1 holds the shared slot; batch-2 queues
        # even though a slot is physically free, because
        # that slot is the interactive reserve.
        assert started == ["batch-1"]
        assert gate_.in_flight == 1
        assert gate_.queued_by_lane()["batch"] == 1
        # The interactive arrival takes the reserve at
        # once, ahead of the queued batch caller, without
        # pre-empting the running batch call.
        result = await gate_.run(
            _recording_factory(started, "interactive-1"),
            lane="interactive",
        )
        assert result.value == "interactive-1"
        assert result.queue_wait_ms < 50
        assert started == ["batch-1", "interactive-1"]
        release.set()
        await asyncio.gather(batch_1, batch_2)
        assert started[-1] == "batch-2"
        assert gate_.in_flight == 0
        assert gate_.queued == 0

    asyncio.run(scenario())


def test_borrowing_uses_idle_reserve_but_never_preempts():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(
                slots=2,
                reserved_interactive_slots=1,
                allow_borrow_reserved=True,
            )
        )
        started = []
        releases = {
            label: asyncio.Event()
            for label in ("batch-1", "batch-2", "interactive-1")
        }
        tasks = {
            label: asyncio.create_task(
                gate_.run(
                    _recording_factory(
                        started, label, releases[label]
                    ),
                    lane=label.rsplit("-", 1)[0],
                )
            )
            for label in ("batch-1", "batch-2")
        }
        await _settle()
        # No interactive caller waiting, so batch-2 borrows
        # the reserve instead of leaving it idle.
        assert started == ["batch-1", "batch-2"]
        interactive = asyncio.create_task(
            gate_.run(
                _recording_factory(
                    started, "interactive-1",
                    releases["interactive-1"],
                ),
                lane="interactive",
            )
        )
        batch_3 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "batch-3"),
                lane="batch",
            )
        )
        await _settle()
        # Borrowing's price: the interactive arrival waits
        # for a running call. Priority reorders the queue,
        # it never cancels running work.
        assert "interactive-1" not in started
        releases["batch-1"].set()
        await _settle()
        # The freed slot goes to the interactive waiter,
        # not the queued batch caller behind it.
        assert started[-1] == "interactive-1"
        assert "batch-3" not in started
        for event in releases.values():
            event.set()
        results = await asyncio.gather(
            *tasks.values(), interactive, batch_3
        )
        by_label = {r.value: r for r in results}
        assert by_label["batch-1"].borrowed_reserved is False
        assert by_label["batch-2"].borrowed_reserved is True
        assert gate_.stats["batch"]["borrowed_reserved"] >= 1

    asyncio.run(scenario())


def test_weighted_order_when_a_slot_frees():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(slots=1, reserved_interactive_slots=0)
        )
        started = []
        release = asyncio.Event()
        blocker = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "blocker", release),
                lane="standard",
            )
        )
        # Queue in the worst order: batch first, then
        # standard, then interactive.
        queued = [
            asyncio.create_task(
                gate_.run(
                    _recording_factory(started, label), lane=lane
                )
            )
            for label, lane in (
                ("batch-1", "batch"),
                ("standard-1", "standard"),
                ("interactive-1", "interactive"),
            )
        ]
        await _settle()
        assert started == ["blocker"]
        release.set()
        await asyncio.gather(blocker, *queued)
        # Lane weight beats arrival order at every handover.
        assert started == [
            "blocker", "interactive-1", "standard-1", "batch-1",
        ]

    asyncio.run(scenario())


def test_ageing_promotes_batch_past_fresh_interactive():
    async def scenario():
        clock = FakeClock()
        gate_ = PriorityLaneGate(
            LaneConfig(
                slots=2,
                reserved_interactive_slots=1,
                ageing_interval_ms=100,
            ),
            clock=clock,
        )
        started = []
        releases = {
            label: asyncio.Event()
            for label in ("batch-1", "interactive-1", "batch-2")
        }
        blockers = [
            asyncio.create_task(
                gate_.run(
                    _recording_factory(
                        started, label, releases[label]
                    ),
                    lane=label.rsplit("-", 1)[0],
                )
            )
            for label in ("batch-1", "interactive-1")
        ]
        batch_2 = asyncio.create_task(
            gate_.run(
                _recording_factory(
                    started, "batch-2", releases["batch-2"]
                ),
                lane="batch",
            )
        )
        await _settle()
        assert gate_.queued_by_lane()["batch"] == 1
        # batch-2 waits 350 ms: effective priority
        # 1 + 3.5 = 4.5, past a fresh interactive 4.0.
        clock.advance_ms(350)
        interactive_2 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "interactive-2"),
                lane="interactive",
            )
        )
        await _settle()
        # Free the shared slot. The aged batch waiter wins
        # it over the fresh interactive waiter: delayed,
        # not starved.
        releases["batch-1"].set()
        await _settle()
        assert started[-1] == "batch-2"
        assert "interactive-2" not in started
        releases["batch-2"].set()
        releases["interactive-1"].set()
        results = await asyncio.gather(
            *blockers, batch_2, interactive_2
        )
        by_label = {r.value: r for r in results}
        assert by_label["batch-2"].promoted is True
        assert by_label["batch-2"].effective_priority == 4.5
        assert gate_.stats["batch"]["promoted"] == 1

    asyncio.run(scenario())


def test_queue_full_sheds_only_that_lane():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(
                slots=1,
                reserved_interactive_slots=0,
                max_queue_batch=1,
            )
        )
        started = []
        release = asyncio.Event()
        blocker = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "blocker", release),
                lane="standard",
            )
        )
        batch_1 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "batch-1"),
                lane="batch",
            )
        )
        await _settle()
        # The batch queue is at its cap: the next batch
        # caller is shed before its factory runs...
        with pytest.raises(LaneShedError) as caught:
            await gate_.run(
                _recording_factory(started, "batch-2"),
                lane="batch",
            )
        assert caught.value.reason == "queue_full"
        assert caught.value.lane == "batch"
        assert caught.value.retry_after_ms == 1000
        assert "batch-2" not in started
        # ...while the interactive lane, with its own cap,
        # still queues. One lane's flood cannot shed
        # another lane at the door.
        interactive = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "interactive-1"),
                lane="interactive",
            )
        )
        await _settle()
        assert gate_.queued_by_lane()["interactive"] == 1
        release.set()
        await asyncio.gather(blocker, batch_1, interactive)
        assert gate_.stats["batch"]["shed_queue_full"] == 1
        assert gate_.stats["interactive"]["completed"] == 1

    asyncio.run(scenario())


def test_zero_queue_cap_means_no_queueing_not_no_service():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(
                slots=1,
                reserved_interactive_slots=0,
                max_queue_batch=0,
            )
        )
        started = []
        # A free slot admits immediately even with cap 0.
        result = await gate_.run(
            _recording_factory(started, "batch-1"), lane="batch"
        )
        assert result.value == "batch-1"
        release = asyncio.Event()
        blocker = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "blocker", release),
                lane="standard",
            )
        )
        await _settle()
        # But queueing for a busy slot is shed at once.
        with pytest.raises(LaneShedError) as caught:
            await gate_.run(
                _recording_factory(started, "batch-2"),
                lane="batch",
            )
        assert caught.value.reason == "queue_full"
        assert "batch-2" not in started
        release.set()
        await blocker

    asyncio.run(scenario())


def test_wait_past_the_bound_is_shed_honestly():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(
                slots=1,
                reserved_interactive_slots=0,
                ageing_interval_ms=10,
                max_queue_wait_ms=50,
            )
        )
        started = []
        release = asyncio.Event()
        blocker = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "blocker", release),
                lane="interactive",
            )
        )
        await _settle()
        # Delayed-or-shed-honestly: after the bound the
        # batch caller gets a shed it can retry from, not
        # an unbounded queue, and its factory never ran.
        with pytest.raises(LaneShedError) as caught:
            await gate_.run(
                _recording_factory(started, "batch-1"),
                lane="batch",
            )
        assert caught.value.reason == "wait_exceeded"
        assert caught.value.waited_ms >= 40
        assert "batch-1" not in started
        assert gate_.queued == 0
        release.set()
        await blocker
        assert gate_.stats["batch"]["shed_wait_exceeded"] == 1
        assert gate_.in_flight == 0

    asyncio.run(scenario())


def test_cancelling_queued_caller_leaks_no_slot():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(slots=1, reserved_interactive_slots=0)
        )
        started = []
        release = asyncio.Event()
        blocker = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "blocker", release),
                lane="standard",
            )
        )
        batch_1 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "batch-1"),
                lane="batch",
            )
        )
        await _settle()
        batch_1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await batch_1
        assert gate_.queued == 0
        standard_1 = asyncio.create_task(
            gate_.run(
                _recording_factory(started, "standard-1"),
                lane="standard",
            )
        )
        await _settle()
        release.set()
        await asyncio.gather(blocker, standard_1)
        assert started == ["blocker", "standard-1"]
        assert gate_.in_flight == 0
        assert gate_.stats["batch"]["cancelled"] == 1

    asyncio.run(scenario())


def test_failure_frees_the_slot_and_is_counted():
    async def scenario():
        gate_ = PriorityLaneGate(
            LaneConfig(slots=1, reserved_interactive_slots=0)
        )
        started = []
        with pytest.raises(RuntimeError):
            await gate_.run(
                _recording_factory(started, "batch-1", fail=True),
                lane="batch",
            )
        result = await gate_.run(
            _recording_factory(started, "batch-2"), lane="batch"
        )
        assert result.value == "batch-2"
        assert gate_.in_flight == 0
        assert gate_.stats["batch"]["failed"] == 1
        assert gate_.stats["batch"]["completed"] == 1

    asyncio.run(scenario())


def test_unknown_lane_is_rejected_before_any_work():
    async def scenario():
        started = []
        with pytest.raises(ValueError):
            await PriorityLaneGate().run(
                _recording_factory(started, "work"), lane="urgent"
            )
        assert started == []

    asyncio.run(scenario())


def test_work_endpoint_lane_header_default_and_invalid():
    client.post(
        "/reset",
        params={"slots": 2, "reserved_interactive_slots": 1},
    )
    response = client.get(
        "/work", params={"delay_ms": 5},
        headers={"X-Priority-Lane": "interactive"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["lane"] == "interactive"
    assert body["effective_priority"] >= 4.0
    assert body["promoted"] is False
    assert body["borrowed_reserved"] is False
    assert response.headers["X-Priority-Lane"] == "interactive"
    assert "X-Queue-Wait-Ms" in response.headers
    defaulted = client.get("/work", params={"delay_ms": 5})
    assert defaulted.json()["lane"] == "standard"
    invalid = client.get(
        "/work", headers={"X-Priority-Lane": "urgent"}
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_priority_lane"


def test_burst_interactive_finishes_ahead_of_queued_batch():
    client.post(
        "/reset",
        params={"slots": 2, "reserved_interactive_slots": 1},
    )
    response = client.post(
        "/burst",
        params={"batch": 4, "interactive": 2, "delay_ms": 60},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["requested"] == 6
    assert body["per_lane"]["interactive"]["succeeded"] == 2
    assert body["per_lane"]["batch"]["succeeded"] == 4
    assert body["downstream_calls"] == 6
    order = body["completion_order"]
    # Batch was submitted first, yet both interactive
    # calls finish before the last batch callers: one
    # took the reserve, the other was picked ahead of
    # the batch queue when a slot freed.
    assert order.index("interactive-2") < order.index("batch-3")
    assert order.index("interactive-2") < order.index("batch-4")


def test_burst_sheds_when_lane_queue_is_full():
    client.post(
        "/reset",
        params={
            "slots": 1,
            "reserved_interactive_slots": 0,
            "max_queue_batch": 0,
            "ageing_interval_ms": 10,
            "max_queue_wait_ms": 50,
        },
    )
    response = client.post(
        "/burst", params={"batch": 3, "interactive": 0,
                           "delay_ms": 50}
    )
    assert response.status_code == 200
    body = response.json()
    # One runs; with no batch queue the other two are
    # shed before the downstream is touched.
    assert body["per_lane"]["batch"]["succeeded"] == 1
    assert body["per_lane"]["batch"]["shed"] == {"queue_full": 2}
    assert body["downstream_calls"] == 1
    stats_body = client.get("/stats").json()
    assert stats_body["lanes"]["batch"]["shed_queue_full"] == 2
    assert stats_body["downstream_calls"] == 1


def test_reset_stats_and_bad_config():
    # Reserving every slot, and ageing too slow to ever
    # promote, are both refused as bad config.
    response = client.post(
        "/reset",
        params={"slots": 2, "reserved_interactive_slots": 2},
    )
    assert response.status_code == 422
    response = client.post(
        "/reset",
        params={"ageing_interval_ms": 100,
                "max_queue_wait_ms": 250},
    )
    assert response.status_code == 422
    client.post(
        "/reset",
        params={"slots": 2, "reserved_interactive_slots": 1},
    )
    client.get(
        "/work", params={"delay_ms": 5},
        headers={"X-Priority-Lane": "batch"},
    )
    stats_body = client.get("/stats").json()
    assert stats_body["slots"] == 2
    assert stats_body["reserved_interactive_slots"] == 1
    assert stats_body["lanes"]["batch"]["completed"] == 1
    assert stats_body["lanes"]["batch"]["weight"] == 1.0
    assert stats_body["lanes"]["interactive"]["queue_cap"] == 10
    assert stats_body["downstream_calls"] == 1


def test_works_under_hub_mount():
    # main.py mounts numbered files under /NN; the module
    # must not assume it owns the root path.
    from fastapi import FastAPI as HubFastAPI

    hub = HubFastAPI()
    hub.mount("/55", app)
    hub_client = TestClient(hub)
    hub_client.post(
        "/55/reset",
        params={"slots": 2, "reserved_interactive_slots": 1},
    )
    response = hub_client.get(
        "/55/work", params={"delay_ms": 5},
        headers={"X-Priority-Lane": "interactive"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert response.json()["lane"] == "interactive"
