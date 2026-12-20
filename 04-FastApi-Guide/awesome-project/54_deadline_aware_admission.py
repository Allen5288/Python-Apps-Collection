"""54 — Deadline-aware admission: never start work nobody
is still waiting for.

Modules 47-53 built the resilience stack piece by piece:
deadlines and cancellation (47), retries (48), a circuit
breaker (49), bulkheads with a bounded queue (50), hedged
requests (51), request coalescing (52), and an adaptive
concurrency limit (53). One waste survives all of them. A
caller with a 300 ms deadline joins the bulkhead queue,
waits 280 ms for a slot, runs for 100 ms, and produces a
perfect answer 80 ms after the caller gave up. The slot,
the downstream call, and the CPU were all spent on a
response nobody read — and while they were spent, callers
whose deadlines *could* still be met waited behind it.
Under overload this is how systems collapse politely:
every queue is full of already-doomed work, throughput
looks busy, and useful throughput is near zero. The fix
is to make admission deadline-aware: only accept work
that can plausibly finish in time, re-check that while it
queues, and drop it the moment it stops being true.

(a) **The client states a budget, the server caps it.**
The caller knows how long it is willing to wait; the
server cannot guess it. So the caller sends its remaining
budget — here an ``X-Request-Budget-Ms`` header, the same
idea as gRPC's ``grpc-timeout``. Send a *relative* budget
("250 ms left"), not an absolute timestamp ("deadline
12:00:00.250"): relative budgets need no clock agreement
between machines, and they stay correct however long the
request spent in transit, because each hop subtracts the
time it actually consumed before passing the remainder
on (module 47's remaining-budget propagation). The
server still does not trust the number. A budget is
capped at a server maximum, so a client cannot claim an
hour and squat in the queue; a missing header gets a
server default, so old clients still get protection; a
malformed or non-positive header is a 400, because
silently guessing would hide a broken client. Note what
the budget means: time until the *answer is useless*,
which is the caller's deadline minus whatever it needs
to use the answer. The server keeps its own safety
margin inside the budget for serialising and returning
the response, and never hands that margin downstream.

(b) **Admission is an estimate, made before any work.**
At arrival the gate knows three numbers: the remaining
budget, an estimate of how long the work itself takes,
and an estimate of the queue wait ahead of this caller.
The wait estimate is waves: with ``slots`` concurrent
calls and ``queued`` callers already waiting, a new
arrival starts after roughly ``ceil((queued + 1) /
slots)`` service times, because each wave of completions
admits one wave of waiters. The service estimate is an
EWMA of observed admitted-call durations (seeded from
config, updated only on success — a fast failure is not
evidence the work is quick, the same reasoning as module
53's baseline). Admit only if ``wait + service + margin
<= remaining``. Otherwise reject *immediately*, before
touching the downstream: 503 with ``Retry-After`` and a
machine-readable reason (``expired_on_arrival`` when the
budget is already gone, ``unachievable_on_arrival`` when
the arithmetic says the answer would land late). 503,
not 429: 429 says "you, specifically, are over your
rate" (module 27); this says "the service cannot usefully
take this now", which is overload shedding, and the
retry hint is for a *fresh* request with a fresh budget.
``Retry-After`` is whole seconds by spec, too coarse for
millisecond budgets, so the body also carries
``retry_after_ms``. Rejecting early is the whole point:
a fast, honest 503 lets the caller fail over, serve a
fallback, or retry elsewhere while it still has budget;
a slow success-after-deadline helps nobody and costs
the most.

(c) **Queued work expires; re-check at every handover.**
An arrival estimate is a forecast, and forecasts age.
The service estimate can rise while a caller queues, a
wave can take longer than expected, and a caller that
was feasible at arrival becomes doomed in the queue.
Two mechanisms catch that. First, each queued caller
waits only until its *latest useful start time* —
deadline minus estimated service minus margin — not
until the deadline itself; waking up at the deadline to
discover there is no time left to run is the bug this
module exists to remove. Second, when a slot frees, the
gate re-checks the head of the queue against the
*current* estimate before granting: a waiter that can
no longer finish is dropped (counted as
``dropped_in_queue``, its factory never invoked) and the
slot passes to the next feasible waiter instead of being
wasted. Dropping is not failure — it is the system
refusing to spend scarce capacity on a corpse, and the
dropped caller gets the same fast 503 shape. The queue
stays FIFO here: earliest-deadline-first ordering can
save more deadlines under mixed budgets, but it starves
long-deadline callers under sustained load and needs a
fairness guard, so it is a deliberate next step rather
than a silent default. Admission also does not promise
completion: if the work itself overruns the remaining
budget (the estimate was optimistic), it is cancelled
at the deadline and reported as 504, distinct from the
503s — the caller was admitted in good faith and the
work, not the queue, missed.

(d) **Propagate what's left, and count what you saved.**
When work is admitted, the factory is handed the
remaining budget at that moment, minus the safety
margin: that number is what goes in the downstream
call's own budget header, so the next hop makes the
same admission decision with honest inputs instead of
restarting the clock. Each hop subtracting its queue
wait is what makes end-to-end deadlines real; a chain
where every service assumes the full original budget
has no deadline at all. The counters to watch are the
rejections by reason and the downstream calls that
never happened: a rising ``dropped_in_queue`` share
means the queue is too deep or the service estimate is
optimistic; ``unachievable_on_arrival`` dominating means
callers arrive with budgets the service can never meet,
which is a product conversation, not a tuning one.
Honest limits: the estimates are averages, so admission
is probabilistic — an EWMA service estimate admits work
that a p95 estimate would reject, trading more
in-flight overruns for fewer false rejections; pick the
percentile that matches how bad a late answer is. The
gate is per-process like modules 50 and 53, so N
replicas each hold their own queue and the wait estimate
is only as good as the load balancer's spread. And a
deadline is only as honest as the client: a caller that
inflates its budget gets admitted and then abandons the
answer anyway, which is why the server cap and the
in-flight cancellation both exist.

The downstream here is a countable sleep, so "the factory
was never invoked for rejected work" is directly visible
in ``downstream_calls``.

Run:
    fastapi dev 54_deadline_aware_admission.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /54/,
    # /54/work, /54/burst, /54/stats, /54/reset.

Try:
    # Two slots, service estimate 100 ms, margin 10 ms.
    curl -X POST 'http://127.0.0.1:8000/reset?slots=2&estimated_service_ms=100'
    # Comfortable budget: admitted at once, and the reply
    # shows the budget handed downstream (remaining minus
    # the safety margin) and what was left at completion.
    curl -i -H 'X-Request-Budget-Ms: 500' \
         'http://127.0.0.1:8000/work?delay_ms=40'
         -> 200, X-Budget-Remaining-Ms header, downstream_budget_ms ~490
    # Budget too small for the estimated work: rejected
    # before the downstream is touched.
    curl -i -H 'X-Request-Budget-Ms: 50' \
         'http://127.0.0.1:8000/work?delay_ms=40'
         -> 503 unachievable_on_arrival, Retry-After,
            downstream_calls unchanged
    # No header: the server default budget applies. A
    # huge header is capped at the server maximum.
    curl 'http://127.0.0.1:8000/work?delay_ms=10'
    curl -H 'X-Request-Budget-Ms: 999999' \
         'http://127.0.0.1:8000/work?delay_ms=10'
         -> budget_ms 5000 (the cap), budget_capped true
    # Ten callers, 320 ms each, 100 ms of work, 2 slots:
    # waves start at 0/100/200 ms and finish by 300 ms, so
    # 6 are admitted; the last 4 would start at 300 ms and
    # finish late, so they are rejected at arrival instead
    # of queueing for a useless answer.
    curl -X POST 'http://127.0.0.1:8000/reset?slots=2&estimated_service_ms=100'
    curl -X POST \
         'http://127.0.0.1:8000/burst?count=10&delay_ms=100&budget_ms=320'
         -> succeeded 6, rejected 4, downstream_calls 6
    curl http://127.0.0.1:8000/stats
         -> rejections by reason, service estimate, queue

Try the docs page, then the tests:
pytest 54_deadline_aware_admission.py -v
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

from fastapi import FastAPI, Header, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="54 — Deadline-aware admission")

T = TypeVar("T")

BUDGET_HEADER = "X-Request-Budget-Ms"


@dataclass(frozen=True)
class AdmissionConfig:
    """The gate's bounds and its starting estimates.

    slots is the bulkhead width (module 50); max_queue
    bounds how many callers may wait for one.
    default_budget_ms applies when the client sends no
    budget header; max_budget_ms caps whatever it does
    send, so no caller can claim the queue for an hour.
    initial_service_estimate_ms seeds the EWMA of observed
    service times — seed it from a measured p50/p95 of
    the real work, because until real samples arrive it
    *is* the admission decision. safety_margin_ms is kept
    back from every budget for serialising and returning
    the response; it is never handed downstream.
    """

    slots: int = 4
    max_queue: int = 50
    default_budget_ms: float = 1000.0
    max_budget_ms: float = 5000.0
    initial_service_estimate_ms: float = 50.0
    service_ewma_alpha: float = 0.2
    safety_margin_ms: float = 10.0

    def __post_init__(self):
        if self.slots < 1:
            raise ValueError("slots must be at least 1")
        if self.max_queue < 0:
            raise ValueError("max_queue must not be negative")
        if self.default_budget_ms <= 0:
            raise ValueError("default_budget_ms must be positive")
        if self.max_budget_ms < self.default_budget_ms:
            raise ValueError(
                "max_budget_ms must be >= default_budget_ms"
            )
        if self.initial_service_estimate_ms <= 0:
            raise ValueError(
                "initial_service_estimate_ms must be positive"
            )
        if not 0 < self.service_ewma_alpha <= 1:
            raise ValueError("service_ewma_alpha must be in (0, 1]")
        if self.safety_margin_ms < 0:
            raise ValueError("safety_margin_ms must not be negative")


def parse_budget_ms(
    header_value: str | None, config: AdmissionConfig
) -> tuple[float, bool]:
    """Resolve a budget header to (budget_ms, capped).

    Missing header -> the server default, not infinity:
    old clients still get deadline protection. A value
    above the server maximum is capped, not rejected —
    the caller may simply not know our limits — but the
    cap is reported so the behaviour is visible. A
    malformed or non-positive value raises ValueError:
    that is a broken client, and guessing a budget for it
    would hide the bug.
    """
    if header_value is None:
        return config.default_budget_ms, False
    try:
        requested = float(header_value)
    except ValueError:
        raise ValueError(
            f"{BUDGET_HEADER} must be a number of milliseconds"
        ) from None
    if not math.isfinite(requested) or requested <= 0:
        raise ValueError(f"{BUDGET_HEADER} must be positive")
    if requested > config.max_budget_ms:
        return config.max_budget_ms, True
    return requested, False


def estimate_wait_ms(
    in_flight: int, queued: int, slots: int, service_estimate_ms: float
) -> float:
    """How long a new arrival waits for a slot, in waves.

    A free slot and an empty queue mean no wait. Otherwise
    each wave of ``slots`` completions admits one wave of
    waiters, so the arrival behind ``queued`` waiters
    starts after ``ceil((queued + 1) / slots)`` service
    times. This assumes in-flight calls just started; in
    reality they are part-way through, so the estimate is
    deliberately pessimistic by up to one service time —
    the safe direction when the cost of error is a late
    answer.
    """
    if queued == 0 and in_flight < slots:
        return 0.0
    waves = math.ceil((queued + 1) / slots)
    return waves * service_estimate_ms


def admission_reason(
    remaining_ms: float,
    estimated_wait_ms: float,
    estimated_service_ms: float,
    safety_margin_ms: float,
) -> str | None:
    """None to admit, else why not. Pure, so the rule is
    unit-testable without a clock or a queue.

    Exact fit admits: wait + service + margin == remaining
    is a plan that lands on the deadline, and the margin
    is already the slack for returning the answer.
    """
    if remaining_ms <= 0:
        return "expired_on_arrival"
    needed = estimated_wait_ms + estimated_service_ms + safety_margin_ms
    if needed > remaining_ms:
        return "unachievable_on_arrival"
    return None


class DeadlineRejectedError(Exception):
    """Work turned away before it started. Carries the
    numbers behind the decision so the endpoint can return
    them and the caller can see *why*, not just *no*."""

    def __init__(
        self,
        reason: str,
        *,
        remaining_ms: float,
        estimated_wait_ms: float,
        estimated_service_ms: float,
        retry_after_ms: float,
    ):
        super().__init__(reason)
        self.reason = reason
        self.remaining_ms = remaining_ms
        self.estimated_wait_ms = estimated_wait_ms
        self.estimated_service_ms = estimated_service_ms
        self.retry_after_ms = retry_after_ms


class DeadlineExceededInFlightError(Exception):
    """Admitted in good faith, but the work overran the
    remaining budget and was cancelled at the deadline.
    Distinct from a rejection: the queue was not the
    problem, the estimate was."""


@dataclass(frozen=True)
class AdmissionResult:
    """One admitted caller's outcome and budget accounting."""

    value: object
    budget_ms: float
    budget_capped: bool
    estimated_wait_ms: float
    estimated_service_ms: float
    queue_wait_ms: float
    service_ms: float
    remaining_at_admission_ms: float
    # What the factory was handed for its own downstream
    # header: remaining at admission minus the margin.
    downstream_budget_ms: float
    remaining_at_completion_ms: float


@dataclass
class _Waiter:
    """A queued caller and the deadline it is racing."""

    future: asyncio.Future
    deadline_at: float  # on the gate's clock, seconds


@dataclass
class DeadlineGate:
    """A bulkhead that only admits work that can finish.

    Admission mirrors module 50 (run now if a slot is free
    and nobody is queued, else bounded FIFO queue, else
    shed), with the deadline checks from the module
    docstring wrapped around it: arrival arithmetic,
    latest-useful-start queue timeout, re-check on slot
    handover, in-flight cancellation at the deadline.
    """

    config: AdmissionConfig = field(default_factory=AdmissionConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics. The pair
    # to watch is dropped_in_queue vs completed: work the
    # queue held and then threw away is capacity the
    # arrival estimate promised and could not keep.
    stats: dict = field(
        default_factory=lambda: {
            "admitted": 0,              # got a slot and started
            "completed": 0,             # finished inside budget
            "failed": 0,                # admitted work raised
            "expired_on_arrival": 0,    # budget already gone
            "unachievable_on_arrival": 0,  # arithmetic said no
            "dropped_in_queue": 0,      # feasible, then wasn't
            "queue_full": 0,            # no queue room at all
            "exceeded_in_flight": 0,    # overran, cancelled
            "cancelled": 0,             # caller left, queued/running
            "peak_in_flight": 0,
            "peak_queue": 0,
        },
        init=False,
    )
    service_estimate_ms: float = field(init=False)
    _in_flight: int = field(default=0, init=False)
    _queue: deque = field(default_factory=deque, init=False)

    def __post_init__(self):
        self.service_estimate_ms = (
            self.config.initial_service_estimate_ms
        )

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def queued(self) -> int:
        return len(self._queue)

    def _remaining_ms(self, deadline_at: float) -> float:
        return (deadline_at - self.clock()) * 1000

    def _retry_after_ms(self, estimated_wait_ms: float) -> float:
        """When a fresh request might plausibly fit: roughly
        when the current queue drains. At least one service
        time, so the hint never says "retry instantly" into
        the same overload."""
        return max(estimated_wait_ms, self.service_estimate_ms)

    def _reject(
        self, reason: str, remaining_ms: float, wait_ms: float
    ) -> DeadlineRejectedError:
        self.stats[reason] += 1
        return DeadlineRejectedError(
            reason,
            remaining_ms=remaining_ms,
            estimated_wait_ms=wait_ms,
            estimated_service_ms=self.service_estimate_ms,
            retry_after_ms=self._retry_after_ms(wait_ms),
        )

    async def run(
        self,
        factory: Callable[[float], Awaitable[T]],
        *,
        budget_ms: float,
        budget_capped: bool = False,
    ) -> AdmissionResult:
        """Run ``factory`` if it can finish inside the budget.

        The factory receives the downstream budget (remaining
        at admission minus the safety margin) so it can put
        an honest number in its own downstream header. It is
        only invoked once admitted, so rejected work costs
        the downstream nothing. Raises DeadlineRejectedError
        before starting, DeadlineExceededInFlightError if
        the work overruns, and re-raises the factory's own
        exception.
        """
        if budget_ms <= 0:
            # An internal caller propagating an exhausted
            # budget: the deadline passed before this hop
            # even started. (A non-positive *header* is a
            # 400 at parse time; this path is for budgets
            # computed inside the process.)
            raise self._reject("expired_on_arrival", budget_ms, 0.0)
        arrived_at = self.clock()
        deadline_at = arrived_at + budget_ms / 1000
        margin = self.config.safety_margin_ms
        estimated_service = self.service_estimate_ms
        estimated_wait = estimate_wait_ms(
            self._in_flight, len(self._queue),
            self.config.slots, estimated_service,
        )
        reason = admission_reason(
            budget_ms, estimated_wait, estimated_service, margin
        )
        if reason is not None:
            raise self._reject(reason, budget_ms, estimated_wait)

        queue_wait_ms = await self._acquire(deadline_at)
        remaining_at_admission = self._remaining_ms(deadline_at)
        downstream_budget = max(remaining_at_admission - margin, 0.0)
        started_at = self.clock()
        try:
            # Cancel at the deadline (minus margin): work
            # that cannot return in time should stop
            # consuming the slot and the downstream.
            async with asyncio.timeout(downstream_budget / 1000):
                value = await factory(downstream_budget)
        except TimeoutError:
            self.stats["exceeded_in_flight"] += 1
            raise DeadlineExceededInFlightError(
                "work overran its remaining budget and was "
                "cancelled at the deadline"
            ) from None
        except asyncio.CancelledError:
            self.stats["cancelled"] += 1
            raise
        except BaseException:
            # A failure's duration is not a service-time
            # sample (a fast refusal would teach the gate
            # the work is quick), so the estimate is left
            # alone — module 53's baseline rule again.
            self.stats["failed"] += 1
            raise
        else:
            service_ms = max((self.clock() - started_at) * 1000, 0.001)
            alpha = self.config.service_ewma_alpha
            self.service_estimate_ms = (
                alpha * service_ms
                + (1 - alpha) * self.service_estimate_ms
            )
            self.stats["completed"] += 1
        finally:
            self._release()
        return AdmissionResult(
            value=value,
            budget_ms=budget_ms,
            budget_capped=budget_capped,
            estimated_wait_ms=estimated_wait,
            estimated_service_ms=estimated_service,
            queue_wait_ms=queue_wait_ms,
            service_ms=service_ms,
            remaining_at_admission_ms=remaining_at_admission,
            downstream_budget_ms=downstream_budget,
            remaining_at_completion_ms=self._remaining_ms(deadline_at),
        )

    async def _acquire(self, deadline_at: float) -> float:
        """Take a slot now, queue until the latest useful
        start, or be dropped. Returns the queue wait in ms.

        A queued caller is granted a slot by _release
        transferring it directly (in_flight is incremented
        before the waiter wakes), so a slot is never
        double-granted or lost between release and wake-up.
        """
        if not self._queue and self._in_flight < self.config.slots:
            self._admit()
            return 0.0
        if len(self._queue) >= self.config.max_queue:
            wait = estimate_wait_ms(
                self._in_flight, len(self._queue),
                self.config.slots, self.service_estimate_ms,
            )
            raise self._reject(
                "queue_full", self._remaining_ms(deadline_at), wait
            )
        loop = asyncio.get_running_loop()
        waiter = _Waiter(
            future=loop.create_future(), deadline_at=deadline_at
        )
        self._queue.append(waiter)
        self.stats["peak_queue"] = max(
            self.stats["peak_queue"], len(self._queue)
        )
        queued_at = self.clock()
        # Latest useful start: after this moment even an
        # average service time lands past the deadline, so
        # waiting longer only holds a queue place that a
        # feasible caller could use.
        latest_start_ms = (
            self._remaining_ms(deadline_at)
            - self.service_estimate_ms
            - self.config.safety_margin_ms
        )
        try:
            # Shielded so the timeout/cancellation below does
            # not cancel the future _release may be granting
            # (or dropping) at the same moment.
            await asyncio.wait_for(
                asyncio.shield(waiter.future),
                timeout=max(latest_start_ms, 0.0) / 1000,
            )
        except DeadlineRejectedError:
            # _release re-checked this waiter, found it
            # infeasible, and counted the drop already.
            raise
        except TimeoutError:
            self._abandon(waiter)
            wait = estimate_wait_ms(
                self._in_flight, len(self._queue),
                self.config.slots, self.service_estimate_ms,
            )
            raise self._reject(
                "dropped_in_queue",
                self._remaining_ms(deadline_at), wait,
            ) from None
        except asyncio.CancelledError:
            self._abandon(waiter)
            self.stats["cancelled"] += 1
            raise
        return max((self.clock() - queued_at) * 1000, 0.0)

    def _abandon(self, waiter: _Waiter) -> None:
        """Leave the queue, returning a concurrently granted
        slot if _release handed one over at the same moment
        this caller gave up — otherwise that slot leaks and
        the gate slowly strangles itself."""
        try:
            self._queue.remove(waiter)
        except ValueError:
            pass  # already popped by _release
        future = waiter.future
        if future.done() and not future.cancelled():
            if future.exception() is None and future.result():
                self._release()
        elif not future.done():
            future.cancel()

    def _admit(self) -> None:
        self._in_flight += 1
        self.stats["admitted"] += 1
        self.stats["peak_in_flight"] = max(
            self.stats["peak_in_flight"], self._in_flight
        )

    def _release(self) -> None:
        """Free one slot and hand it to the next *feasible*
        waiter. Each head waiter is re-checked against the
        current service estimate: one that can no longer
        finish in time is dropped without invoking its
        factory, and the slot passes on instead of being
        spent on an answer nobody is waiting for."""
        self._in_flight -= 1
        while self._queue and self._in_flight < self.config.slots:
            waiter = self._queue.popleft()
            if waiter.future.done():
                continue  # gave up already; try the next
            remaining = self._remaining_ms(waiter.deadline_at)
            needed = (
                self.service_estimate_ms
                + self.config.safety_margin_ms
            )
            if remaining < needed:
                waiter.future.set_exception(
                    self._reject("dropped_in_queue", remaining, 0.0)
                )
                continue
            self._admit()
            waiter.future.set_result(True)


# One shared gate so /stats accumulates across calls, the
# way metrics would in a real service. /reset rebuilds it.
gate = DeadlineGate()

# Simulated downstream: a countable sleep. The call count
# is the proof that rejected work never reached it, and
# last_downstream_budget_ms records the budget the gate
# handed over for the downstream's own header.
downstream = {
    "calls": 0,
    "in_flight": 0,
    "peak_in_flight": 0,
    "last_downstream_budget_ms": None,
}


def _simulated_downstream(
    delay_ms: float, fail: bool
) -> Callable[[float], Awaitable[dict]]:
    """A downstream stand-in that records the budget it was
    given, the way a real client would send it onward."""

    async def compute(downstream_budget_ms: float) -> dict:
        downstream["calls"] += 1
        call_id = downstream["calls"]
        downstream["last_downstream_budget_ms"] = round(
            downstream_budget_ms, 1
        )
        downstream["in_flight"] += 1
        downstream["peak_in_flight"] = max(
            downstream["peak_in_flight"], downstream["in_flight"]
        )
        try:
            await asyncio.sleep(delay_ms / 1000)
            if fail:
                raise RuntimeError(f"downstream call {call_id} failed")
            return {
                "call_id": call_id,
                "downstream_budget_ms": round(downstream_budget_ms, 1),
            }
        finally:
            downstream["in_flight"] -= 1

    return compute


def _rejected_response(error: DeadlineRejectedError) -> JSONResponse:
    # Retry-After is whole seconds by spec; retry_after_ms
    # in the body carries the precision millisecond budgets
    # need. The hint is for a fresh request with a fresh
    # budget — this request's budget is already spent.
    retry_after_s = max(1, math.ceil(error.retry_after_ms / 1000))
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(retry_after_s)},
        content={
            "code": error.reason,
            "detail": (
                "Rejected before starting work: the answer "
                "could not land inside the remaining budget, "
                "so no slot or downstream call was spent on it."
            ),
            "remaining_ms": round(error.remaining_ms, 1),
            "estimated_wait_ms": round(error.estimated_wait_ms, 1),
            "estimated_service_ms": round(
                error.estimated_service_ms, 1
            ),
            "retry_after_ms": round(error.retry_after_ms, 1),
            "downstream_calls": downstream["calls"],
        },
    )


@app.get("/")
async def index():
    return {
        "message": "Deadline-aware admission demo",
        "endpoints": [
            "/work?delay_ms=40 (header X-Request-Budget-Ms: 500)",
            "/burst?count=10&delay_ms=100&budget_ms=320 (POST)",
            "/stats",
            "/reset (POST)",
        ],
    }


@app.get("/work")
async def work(
    delay_ms: float = Query(default=40, ge=0, le=10_000),
    fail: bool = Query(default=False),
    x_request_budget_ms: str | None = Header(default=None),
):
    """One call through the gate. Send X-Request-Budget-Ms
    to state how long the answer stays useful; omit it for
    the server default. Watch downstream_budget_ms: queue
    wait and the safety margin are already subtracted."""
    try:
        budget_ms, capped = parse_budget_ms(
            x_request_budget_ms, gate.config
        )
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={"code": "invalid_budget_header",
                     "detail": str(error)},
        )
    try:
        result = await gate.run(
            _simulated_downstream(delay_ms, fail),
            budget_ms=budget_ms,
            budget_capped=capped,
        )
    except DeadlineRejectedError as error:
        return _rejected_response(error)
    except DeadlineExceededInFlightError as error:
        return JSONResponse(
            status_code=504,
            content={"code": "deadline_exceeded_in_flight",
                     "detail": str(error)},
        )
    except RuntimeError as error:
        return JSONResponse(
            status_code=502,
            content={"code": "downstream_failed",
                     "detail": str(error)},
        )
    return JSONResponse(
        headers={
            "X-Budget-Remaining-Ms": str(
                round(max(result.remaining_at_completion_ms, 0.0), 1)
            )
        },
        content={
            "status": "done",
            "result": result.value,
            "budget_ms": result.budget_ms,
            "budget_capped": result.budget_capped,
            "estimated_wait_ms": round(result.estimated_wait_ms, 1),
            "estimated_service_ms": round(
                result.estimated_service_ms, 1
            ),
            "queue_wait_ms": round(result.queue_wait_ms, 1),
            "service_ms": round(result.service_ms, 1),
            "remaining_at_admission_ms": round(
                result.remaining_at_admission_ms, 1
            ),
            "downstream_budget_ms": round(
                result.downstream_budget_ms, 1
            ),
            "remaining_at_completion_ms": round(
                result.remaining_at_completion_ms, 1
            ),
        },
    )


@app.post("/burst")
async def burst(
    count: int = Query(default=10, ge=1, le=200),
    delay_ms: float = Query(default=100, ge=0, le=10_000),
    budget_ms: float = Query(default=320, gt=0, le=60_000),
    fail: bool = Query(default=False),
):
    """Fire ``count`` concurrent callers, each with the same
    budget, from a single request: the ones whose wave
    would finish late are rejected at arrival, and
    downstream_calls proves they never reached the work."""
    budget_ms, capped = parse_budget_ms(str(budget_ms), gate.config)
    calls_before = downstream["calls"]
    started_at = time.monotonic()
    outcomes = await asyncio.gather(
        *(
            gate.run(
                _simulated_downstream(delay_ms, fail),
                budget_ms=budget_ms,
                budget_capped=capped,
            )
            for _ in range(count)
        ),
        return_exceptions=True,
    )
    results = [o for o in outcomes if isinstance(o, AdmissionResult)]
    rejected: dict[str, int] = {}
    for outcome in outcomes:
        if isinstance(outcome, DeadlineRejectedError):
            rejected[outcome.reason] = (
                rejected.get(outcome.reason, 0) + 1
            )
    exceeded = sum(
        isinstance(o, DeadlineExceededInFlightError) for o in outcomes
    )
    failures = sum(
        isinstance(o, RuntimeError) for o in outcomes
    )
    return {
        "requested": count,
        "budget_ms": budget_ms,
        "succeeded": len(results),
        "rejected": rejected,
        "exceeded_in_flight": exceeded,
        "failed": failures,
        "downstream_calls": downstream["calls"] - calls_before,
        "service_estimate_ms": round(gate.service_estimate_ms, 1),
        "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
    }


@app.get("/stats")
async def stats():
    body = dict(gate.stats)
    body["slots"] = gate.config.slots
    body["in_flight"] = gate.in_flight
    body["queued"] = gate.queued
    body["service_estimate_ms"] = round(gate.service_estimate_ms, 1)
    body["default_budget_ms"] = gate.config.default_budget_ms
    body["max_budget_ms"] = gate.config.max_budget_ms
    body["safety_margin_ms"] = gate.config.safety_margin_ms
    body["downstream_calls"] = downstream["calls"]
    body["downstream_peak_in_flight"] = downstream["peak_in_flight"]
    body["last_downstream_budget_ms"] = downstream[
        "last_downstream_budget_ms"
    ]
    return body


@app.post("/reset")
async def reset(
    slots: int = Query(default=4, ge=1, le=1000),
    max_queue: int = Query(default=50, ge=0, le=10_000),
    default_budget_ms: float = Query(default=1000, gt=0, le=60_000),
    max_budget_ms: float = Query(default=5000, gt=0, le=60_000),
    estimated_service_ms: float = Query(default=50, gt=0, le=60_000),
    safety_margin_ms: float = Query(default=10, ge=0, le=60_000),
):
    """Demo-only: fresh gate and counters, optionally
    retuned so the walk-through above needs no restart."""
    global gate
    try:
        config = AdmissionConfig(
            slots=slots,
            max_queue=max_queue,
            default_budget_ms=default_budget_ms,
            max_budget_ms=max_budget_ms,
            initial_service_estimate_ms=estimated_service_ms,
            safety_margin_ms=safety_margin_ms,
        )
    except ValueError as error:
        return JSONResponse(
            status_code=422,
            content={"code": "bad_config", "detail": str(error)},
        )
    gate = DeadlineGate(config)
    downstream.update(
        {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
         "last_downstream_budget_ms": None}
    )
    return {
        "status": "reset",
        "slots": slots,
        "max_queue": max_queue,
        "default_budget_ms": default_budget_ms,
        "max_budget_ms": max_budget_ms,
        "estimated_service_ms": estimated_service_ms,
        "safety_margin_ms": safety_margin_ms,
    }


# ---------------------------------------------------------------------------
# Tests (pytest 54_deadline_aware_admission.py -v)
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app)


class FakeClock:
    """Manually advanced clock: deadline arithmetic without
    real waiting. asyncio timers still run in real time, so
    tests using this finish their awaits promptly."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += ms / 1000


def _counting_factory(calls: list, delay_s: float = 0.0):
    async def compute(downstream_budget_ms: float) -> dict:
        calls.append(downstream_budget_ms)
        if delay_s:
            await asyncio.sleep(delay_s)
        return {"ok": True}

    return compute


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        AdmissionConfig(slots=0)
    with pytest.raises(ValueError):
        AdmissionConfig(max_queue=-1)
    with pytest.raises(ValueError):
        AdmissionConfig(default_budget_ms=0)
    with pytest.raises(ValueError):
        AdmissionConfig(default_budget_ms=2000, max_budget_ms=1000)
    with pytest.raises(ValueError):
        AdmissionConfig(initial_service_estimate_ms=0)
    with pytest.raises(ValueError):
        AdmissionConfig(service_ewma_alpha=0)
    with pytest.raises(ValueError):
        AdmissionConfig(safety_margin_ms=-1)


def test_budget_header_default_cap_and_invalid():
    config = AdmissionConfig()
    assert parse_budget_ms(None, config) == (1000.0, False)
    assert parse_budget_ms("250", config) == (250.0, False)
    assert parse_budget_ms("999999", config) == (5000.0, True)
    for bad in ("soon", "0", "-5", "inf", "nan"):
        with pytest.raises(ValueError):
            parse_budget_ms(bad, config)


def test_estimate_wait_counts_waves():
    # Free slot, empty queue: no wait.
    assert estimate_wait_ms(1, 0, 4, 100) == 0
    # Full, nobody queued: wait for the first completion.
    assert estimate_wait_ms(4, 0, 4, 100) == 100
    # Three queued behind 4 slots: still the first wave.
    assert estimate_wait_ms(4, 3, 4, 100) == 100
    # The fifth waiter starts in the second wave.
    assert estimate_wait_ms(4, 4, 4, 100) == 200
    assert estimate_wait_ms(2, 4, 2, 100) == 300


def test_admission_reason_pure_rule():
    assert admission_reason(0, 0, 50, 10) == "expired_on_arrival"
    assert admission_reason(-5, 0, 50, 10) == "expired_on_arrival"
    # 100 wait + 50 service + 10 margin does not fit in 150.
    assert (
        admission_reason(150, 100, 50, 10)
        == "unachievable_on_arrival"
    )
    # Exact fit admits; the margin is already the slack.
    assert admission_reason(160, 100, 50, 10) is None
    assert admission_reason(500, 0, 50, 10) is None


def test_unachievable_on_arrival_never_calls_factory():
    # Slot is free, but the estimated work alone busts the
    # budget: starting would only produce a late answer.
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            initial_service_estimate_ms=100, safety_margin_ms=10,
        ))
        calls: list = []
        with pytest.raises(DeadlineRejectedError) as caught:
            await gate_.run(
                _counting_factory(calls), budget_ms=50
            )
        assert caught.value.reason == "unachievable_on_arrival"
        assert calls == []
        assert gate_.stats["unachievable_on_arrival"] == 1
        assert gate_.stats["admitted"] == 0

    asyncio.run(scenario())


def test_expired_budget_never_calls_factory():
    # A budget exhausted before this hop starts (an internal
    # caller propagating what was left of an upstream
    # deadline): rejected as expired, factory untouched.
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig())
        calls: list = []
        with pytest.raises(DeadlineRejectedError) as caught:
            await gate_.run(_counting_factory(calls), budget_ms=0)
        assert caught.value.reason == "expired_on_arrival"
        assert calls == []
        assert gate_.stats["expired_on_arrival"] == 1

    asyncio.run(scenario())


def test_queued_caller_dropped_at_latest_useful_start():
    # One slot held by slow work; the queued caller's
    # latest useful start passes while it waits, so it is
    # dropped from the queue and its factory never runs.
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            slots=1, initial_service_estimate_ms=20,
            safety_margin_ms=0,
        ))
        release = asyncio.Event()
        calls: list = []

        async def holder(downstream_budget_ms: float) -> dict:
            calls.append("holder")
            await release.wait()
            return {"ok": True}

        first = asyncio.create_task(
            gate_.run(holder, budget_ms=5000)
        )
        await asyncio.sleep(0.01)
        # Feasible on arrival (wait 20 + service 20 <= 90),
        # but the holder does not finish, so at 70 ms the
        # latest useful start passes and it is dropped.
        with pytest.raises(DeadlineRejectedError) as caught:
            await gate_.run(
                _counting_factory(calls), budget_ms=90
            )
        assert caught.value.reason == "dropped_in_queue"
        assert calls == ["holder"]
        assert gate_.stats["dropped_in_queue"] == 1
        release.set()
        await first
        assert gate_.in_flight == 0 and gate_.queued == 0

    asyncio.run(scenario())


def test_release_recheck_skips_infeasible_head():
    # The head waiter's deadline passes while queued (fake
    # clock jump); when the slot frees it is dropped and
    # the feasible caller behind it is admitted instead.
    async def scenario():
        clock = FakeClock()
        gate_ = DeadlineGate(
            AdmissionConfig(
                slots=1, initial_service_estimate_ms=10,
                safety_margin_ms=0,
            ),
            clock=clock,
        )
        release = asyncio.Event()
        calls: list = []

        async def holder(downstream_budget_ms: float) -> dict:
            calls.append("holder")
            await release.wait()
            return {"ok": True}

        first = asyncio.create_task(
            gate_.run(holder, budget_ms=60_000)
        )
        await asyncio.sleep(0.01)
        doomed = asyncio.create_task(gate_.run(
            _counting_factory(calls), budget_ms=100
        ))
        await asyncio.sleep(0.01)
        survivor = asyncio.create_task(gate_.run(
            _counting_factory(calls), budget_ms=60_000
        ))
        await asyncio.sleep(0.01)
        assert gate_.queued == 2
        clock.advance_ms(500)  # doomed caller's budget is gone
        release.set()
        with pytest.raises(DeadlineRejectedError) as caught:
            await doomed
        assert caught.value.reason == "dropped_in_queue"
        result = await survivor
        await first
        assert result.value == {"ok": True}
        # Holder + survivor ran; the doomed factory did not.
        assert len(calls) == 2
        assert gate_.stats["dropped_in_queue"] == 1
        assert gate_.in_flight == 0 and gate_.queued == 0

    asyncio.run(scenario())


def test_downstream_budget_subtracts_wait_and_margin():
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            slots=1, initial_service_estimate_ms=10,
            safety_margin_ms=25,
        ))
        first = asyncio.create_task(gate_.run(
            _counting_factory([], delay_s=0.05), budget_ms=5000
        ))
        await asyncio.sleep(0.01)
        calls: list = []
        result = await gate_.run(
            _counting_factory(calls), budget_ms=1000
        )
        await first
        # Queued ~40 ms behind the first call, so the budget
        # handed downstream is visibly less than 1000 - 25.
        assert result.queue_wait_ms >= 30
        assert calls[0] == pytest.approx(
            result.downstream_budget_ms
        )
        assert result.downstream_budget_ms < 1000 - 25 - 30
        assert result.remaining_at_completion_ms > 0

    asyncio.run(scenario())


def test_in_flight_overrun_is_cancelled_at_deadline():
    # Estimate said 10 ms, work takes 5 s, budget 80 ms:
    # admitted, then cancelled at the deadline as a 504
    # case, and the slot is freed for the next caller.
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            slots=1, initial_service_estimate_ms=10,
            safety_margin_ms=0,
        ))
        cleaned_up = []

        async def slow(downstream_budget_ms: float) -> dict:
            try:
                await asyncio.sleep(5)
            finally:
                cleaned_up.append(True)
            return {"ok": True}

        with pytest.raises(DeadlineExceededInFlightError):
            await gate_.run(slow, budget_ms=80)
        assert cleaned_up == [True]
        assert gate_.stats["exceeded_in_flight"] == 1
        assert gate_.in_flight == 0
        result = await gate_.run(
            _counting_factory([]), budget_ms=1000
        )
        assert result.value == {"ok": True}

    asyncio.run(scenario())


def test_queue_full_sheds_without_calling_factory():
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            slots=1, max_queue=0,
            initial_service_estimate_ms=10, safety_margin_ms=0,
        ))
        release = asyncio.Event()

        async def holder(downstream_budget_ms: float) -> dict:
            await release.wait()
            return {"ok": True}

        first = asyncio.create_task(
            gate_.run(holder, budget_ms=5000)
        )
        await asyncio.sleep(0.01)
        calls: list = []
        with pytest.raises(DeadlineRejectedError) as caught:
            await gate_.run(
                _counting_factory(calls), budget_ms=5000
            )
        assert caught.value.reason == "queue_full"
        assert calls == []
        release.set()
        await first

    asyncio.run(scenario())


def test_cancelling_queued_caller_leaks_no_slot():
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            slots=1, initial_service_estimate_ms=10,
            safety_margin_ms=0,
        ))
        release = asyncio.Event()

        async def holder(downstream_budget_ms: float) -> dict:
            await release.wait()
            return {"ok": True}

        first = asyncio.create_task(
            gate_.run(holder, budget_ms=5000)
        )
        await asyncio.sleep(0.01)
        queued = asyncio.create_task(gate_.run(
            _counting_factory([]), budget_ms=5000
        ))
        await asyncio.sleep(0.01)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        release.set()
        await first
        assert gate_.in_flight == 0 and gate_.queued == 0
        result = await gate_.run(
            _counting_factory([]), budget_ms=1000
        )
        assert result.value == {"ok": True}

    asyncio.run(scenario())


def test_service_estimate_learns_from_success_not_failure():
    async def scenario():
        gate_ = DeadlineGate(AdmissionConfig(
            initial_service_estimate_ms=100,
            service_ewma_alpha=0.5, safety_margin_ms=0,
        ))

        async def failing(downstream_budget_ms: float) -> dict:
            raise RuntimeError("downstream refused")

        with pytest.raises(RuntimeError):
            await gate_.run(failing, budget_ms=5000)
        # A fast failure teaches nothing about service time.
        assert gate_.service_estimate_ms == 100
        await gate_.run(
            _counting_factory([], delay_s=0.04), budget_ms=5000
        )
        # EWMA halfway from 100 toward the ~40 ms sample.
        assert 60 < gate_.service_estimate_ms < 80

    asyncio.run(scenario())


def test_work_endpoint_success_headers_and_propagation():
    client.post(
        "/reset", params={"slots": 2, "estimated_service_ms": 100}
    )
    response = client.get(
        "/work", params={"delay_ms": 20},
        headers={"X-Request-Budget-Ms": "500"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["budget_ms"] == 500
    assert body["budget_capped"] is False
    # Margin (10 ms) already subtracted from what the
    # downstream was handed.
    assert body["downstream_budget_ms"] <= 490
    assert body["result"]["downstream_budget_ms"] == (
        body["downstream_budget_ms"]
    )
    assert float(response.headers["X-Budget-Remaining-Ms"]) > 0


def test_work_endpoint_rejects_before_downstream():
    client.post(
        "/reset", params={"slots": 2, "estimated_service_ms": 100}
    )
    response = client.get(
        "/work", params={"delay_ms": 20},
        headers={"X-Request-Budget-Ms": "50"},
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    body = response.json()
    assert body["code"] == "unachievable_on_arrival"
    assert body["downstream_calls"] == 0
    assert body["retry_after_ms"] >= 100


def test_work_endpoint_budget_cap_default_and_invalid():
    client.post("/reset")
    capped = client.get(
        "/work", params={"delay_ms": 5},
        headers={"X-Request-Budget-Ms": "999999"},
    )
    assert capped.status_code == 200
    assert capped.json()["budget_ms"] == 5000
    assert capped.json()["budget_capped"] is True
    defaulted = client.get("/work", params={"delay_ms": 5})
    assert defaulted.json()["budget_ms"] == 1000
    invalid = client.get(
        "/work", headers={"X-Request-Budget-Ms": "soon"}
    )
    assert invalid.status_code == 400
    assert invalid.json()["code"] == "invalid_budget_header"


def test_burst_rejects_the_wave_that_would_finish_late():
    client.post(
        "/reset", params={"slots": 2, "estimated_service_ms": 100}
    )
    response = client.post(
        "/burst",
        params={"count": 10, "delay_ms": 100, "budget_ms": 320},
    )
    assert response.status_code == 200
    body = response.json()
    # Waves finish at 100/200/300 ms inside the 320 ms
    # budget (6 callers); the fourth wave would finish at
    # 400 ms, so its 4 callers are rejected at arrival and
    # never reach the downstream.
    assert body["succeeded"] == 6
    assert body["rejected"] == {"unachievable_on_arrival": 4}
    assert body["downstream_calls"] == 6
    assert body["elapsed_ms"] < 400


def test_reset_stats_and_bad_config():
    response = client.post(
        "/reset",
        params={"default_budget_ms": 2000, "max_budget_ms": 1000},
    )
    assert response.status_code == 422
    client.post(
        "/reset", params={"slots": 2, "estimated_service_ms": 100}
    )
    client.get(
        "/work", params={"delay_ms": 10},
        headers={"X-Request-Budget-Ms": "50"},
    )
    stats_body = client.get("/stats").json()
    assert stats_body["slots"] == 2
    assert stats_body["unachievable_on_arrival"] == 1
    assert stats_body["downstream_calls"] == 0
    assert stats_body["service_estimate_ms"] == 100


def test_works_under_hub_mount():
    # main.py mounts numbered files under /NN; the module
    # must not assume it owns the root path.
    from fastapi import FastAPI as HubFastAPI

    hub = HubFastAPI()
    hub.mount("/54", app)
    hub_client = TestClient(hub)
    hub_client.post(
        "/54/reset",
        params={"slots": 2, "estimated_service_ms": 100},
    )
    response = hub_client.get(
        "/54/work", params={"delay_ms": 5},
        headers={"X-Request-Budget-Ms": "500"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "done"
