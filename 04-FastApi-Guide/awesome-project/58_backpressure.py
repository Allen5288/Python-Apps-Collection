"""58 — Backpressure: a bounded queue that tells
producers to slow down before memory does it for them.

Modules 47-57 protect this service from its callers and
its downstreams: deadlines (47), retries (48), a circuit
breaker (49), bulkheads (50), hedged requests (51),
coalescing (52), adaptive limits (53), deadline-aware
admission (54), priority lanes (55), load shedding by
tenant (56), and graceful degradation (57). This module
closes the loop in the other direction. When work
arrives faster than it can be done, *something* absorbs
the difference. If that something is an unbounded queue,
the overload does not disappear — it moves into memory,
into queueing delay, and eventually into an out-of-memory
kill or a pile of jobs so old nobody wants the result.
Backpressure is the deliberate alternative: bound every
buffer, and when the bound is reached, push the pressure
back to the producer with a clear, honest signal —
slow down, wait this long, then try again — while there
is still time for the producer to do something sensible
with that information.

The demo is a job pipeline: producers ``POST /jobs``,
a bounded ``asyncio.Queue`` holds accepted work, and a
fixed pool of workers drains it at a simulated service
rate. Nothing here is a real job system; the queue, the
signal, and the producer's response to the signal are
the subject.

(a) **Bound the queue, and bound the waiters too.** The
queue capacity is the whole design. A bounded queue
converts "unbounded latency and memory" into a decision
made at submit time, when the producer can still shed,
defer, batch, or store the work somewhere durable. Two
producer modes are offered. ``mode=reject`` (the
default) never blocks: a full queue answers immediately.
``mode=wait`` blocks the producer for a stated bound
(``wait_ms``) and only then rejects — classic
backpressure, the producer's own pace becomes the
throttle. But waiting producers are themselves a queue,
so they are bounded too (``max_waiting_producers``):
past that cap a producer is rejected at once instead of
joining an unbounded line of blocked callers, which
would just rebuild the unbounded buffer one level up,
out of suspended coroutines instead of queued jobs.
Every buffer in the chain gets a number; that is the
rule, with no exceptions for the buffers that are
"only" waiters.

(b) **The rejection is a signal, not just an error.**
A full queue answers 503 with three things a bare error
does not carry. ``Retry-After`` is *computed from the
drain rate* — queued jobs ahead of you divided by
workers-per-service-time, using the observed service
time once jobs have completed — not a constant someone
guessed. A constant is wrong in both directions: too
short and every rejected producer returns while the
queue is still full (a self-inflicted retry storm,
module 48's thundering herd), too long and capacity
sits idle after the queue drains. Headers state the
queue depth, the capacity, the estimated drain time,
and a coarse ``X-Backpressure`` level (``ok`` /
``rising`` / ``high`` / ``full``) — and the same headers
ride on *successful* 202 responses, so a producer can
slow down while it is still being accepted, instead of
learning about overload only by being rejected. That
early signal is the difference between backpressure and
load shedding: shedding (module 56) decides who loses
when capacity runs out; backpressure tries to stop
capacity running out by telling producers the truth
early enough for them to change pace. The hint is
advice, never a guarantee — another producer may ignore
it and take the slot, so a caller must still handle the
503.

(c) **The producer has to hold up its end.** A signal
nobody honours is decoration. ``submit_with_backpressure``
and ``submit_many_with_backpressure`` at the bottom of
the service code are the client half: on 429/503 they
wait ``Retry-After`` as a floor plus jitter on top
(module 48's rule — the floor is the server's drain
estimate, the jitter stops every rejected producer
returning in the same instant), they pause proactively
between submissions when a 202 arrives with a ``high``
or ``full`` hint, and they give up after a bounded
number of attempts and a bounded elapsed time, because
a producer that retries forever has just moved the
unbounded queue into its own retry loop. Non-retryable
answers (a 400 is a bug, not overload) are never
retried. And because a retry can resubmit a job whose
202 was lost, submissions carry a client-supplied
``job_id`` and the pipeline deduplicates accepted ids
(module 40's idempotency, applied to a queue): a
duplicate returns the original acceptance instead of
enqueueing the work twice, while a *rejected* id is not
recorded, so its retry is a real second chance.

(d) **Backpressure, shedding, degradation — pick by
where the pressure can go.** These three are answers to
the same overload, for different shapes of work.
Backpressure fits when the producer can actually slow
down and the work keeps its value while waiting: batch
imports, report generation, webhook processing, log
shipping — delay is acceptable, loss is not, so the
queue absorbs a burst and the signal spreads the rest
over time. Load shedding (56) fits when work loses
value fast or producers cannot be trusted to slow down:
an interactive request that would queue for ten seconds
should be refused now, not buffered, and a tenant over
its share is shed against that share regardless of
hints. Graceful degradation (57) fits when a cheaper
answer exists: drop the optional sections before
refusing or delaying anything. They compose in that
order, roughly: degrade what can be cheapened, apply
backpressure to what can wait, shed what can do
neither. What none of them may do is buffer without a
bound and call the resulting delay "reliability".

(e) **Watch depth and wait, not just rejections.** A
queue that is permanently 90% full is a system running
at its limit with the latency to prove it, even if
nothing is ever rejected. ``/stats`` therefore reports
the queue depth and fill ratio, the oldest queued job's
age, queue wait (enqueue to worker pickup: average,
maximum, and an approximate p95 from a bounded sample),
the observed service time and drain rate the
``Retry-After`` arithmetic rests on, producers currently
waiting, and counts of accepted, rejected (by reason),
duplicate, and completed jobs. The alerts worth having
are "oldest queued age past the job's useful life" and
"fill ratio pinned high" — both fire while the system
is still accepting work, which is when there is still
something to fix.

When to use this: any producer/consumer seam where the
producer can pace itself — internal pipelines, import
and export jobs, notification sending, search indexing,
stream processing between stages. When not to: as a
substitute for capacity when the *average* arrival rate
exceeds the drain rate, because no queue size fixes
arithmetic — backpressure only spreads bursts, it
cannot create throughput; for work whose value expires
before the queue would drain (shed it, module 56, or
degrade it, module 57); and across a boundary where
producers are untrusted and will ignore hints, where
the bound still protects memory but the signal needs
rate limiting (module 27) and fair shares (56) behind
it.

Honest limits: this queue is in one process's memory.
Accepted jobs vanish on restart, depth is per-replica
(a load balancer can fill one replica's queue while
another idles), and there is no ordering guarantee
across producers who retry. A real pipeline puts the
bounded buffer in a durable broker and keeps exactly
the same contract at the edges: bounded in-flight work,
a computed retry signal, producers that honour it.
``Retry-After`` is an estimate from an EWMA of service
time; a downstream that suddenly slows makes it
optimistic, which is why the client adds jitter and a
bounded attempt count instead of trusting it as a
promise. The deduplication table is capped, so a very
old ``job_id`` can be accepted again after eviction —
the cap is stated in ``/stats`` rather than hidden.
Workers are simulated with a fixed latency; no real
downstream is called.

Run:
    fastapi dev 58_backpressure.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /58/, /58/jobs, /58/stats, /58/reset.

Try:
    # Small queue, slow workers, so the bound is visible.
    curl -X POST 'http://127.0.0.1:8000/reset?capacity=3&workers=1&service_ms=1000'
    # Fill it: one running, three queued, hints rising.
    for i in 1 2 3 4; do
      curl -i -X POST http://127.0.0.1:8000/jobs \
        -H 'content-type: application/json' \
        -d "{\\"job_id\\": \\"job-$i\\", \\"label\\": \\"report $i\\"}"
    done
    # The next producer is told the truth, with a
    # Retry-After computed from the drain rate:
    curl -i -X POST http://127.0.0.1:8000/jobs \
      -H 'content-type: application/json' \
      -d '{"job_id": "job-5", "label": "report 5"}'
         -> 503, Retry-After, X-Backpressure: full
    # Or let the producer block, briefly, instead:
    curl -i -X POST 'http://127.0.0.1:8000/jobs?mode=wait&wait_ms=3000' \
      -H 'content-type: application/json' \
      -d '{"job_id": "job-5", "label": "report 5"}'
         -> 202 once a worker frees a slot
    curl http://127.0.0.1:8000/stats
         -> depth, oldest queued age, queue wait, drain rate

Try the docs page, then the tests:
pytest 58_backpressure.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="58 — Backpressure")

LEVEL_OK = "ok"
LEVEL_RISING = "rising"
LEVEL_HIGH = "high"
LEVEL_FULL = "full"

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass
class BackpressureConfig:
    """Every buffer in the chain, stated as a number.

    ``capacity`` bounds queued jobs, ``workers`` bounds
    jobs running at once, ``max_waiting_producers``
    bounds producers blocked in ``mode=wait``. The fill
    thresholds turn depth into the coarse hint level.
    ``expected_service_seconds`` seeds the drain-rate
    arithmetic until real completions replace it;
    ``max_retry_after_seconds`` caps the signal so a
    pathological queue cannot tell producers to vanish
    for an hour. ``max_tracked_jobs`` caps the status /
    deduplication table — product ids are unbounded
    input, and the bookkeeping must not become the
    memory bug the queue bound exists to prevent.
    """

    capacity: int = 32
    workers: int = 4
    max_waiting_producers: int = 16
    rising_at: float = 0.5
    high_at: float = 0.8
    expected_service_seconds: float = 0.25
    max_retry_after_seconds: int = 60
    max_tracked_jobs: int = 512

    def __post_init__(self) -> None:
        if self.capacity < 1:
            raise ValueError("capacity must be >= 1")
        if self.workers < 1:
            raise ValueError("workers must be >= 1")
        if self.max_waiting_producers < 0:
            raise ValueError("max_waiting_producers must be >= 0")
        if not 0 < self.rising_at < self.high_at < 1:
            raise ValueError(
                "thresholds must satisfy 0 < rising_at < high_at < 1"
            )
        if self.expected_service_seconds <= 0:
            raise ValueError("expected_service_seconds must be > 0")
        if self.max_retry_after_seconds < 1:
            raise ValueError("max_retry_after_seconds must be >= 1")
        if self.max_tracked_jobs < self.capacity + self.workers:
            raise ValueError(
                "max_tracked_jobs must cover capacity + workers, "
                "or live jobs would be evicted from tracking"
            )

    def level(self, depth: int) -> str:
        """Coarse hint for a queue depth."""
        if depth >= self.capacity:
            return LEVEL_FULL
        fill = depth / self.capacity
        if fill >= self.high_at:
            return LEVEL_HIGH
        if fill >= self.rising_at:
            return LEVEL_RISING
        return LEVEL_OK


class QueueFullError(Exception):
    """The bound was reached; carries the signal to send.

    ``reason`` distinguishes a queue that was full on
    arrival, a producer whose bounded wait expired, and
    a producer refused a waiting slot at all — the
    remedies differ, so the counts and the response
    body keep them apart.
    """

    def __init__(self, reason: str, retry_after_seconds: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


@dataclass
class Job:
    job_id: str
    label: str
    enqueued_at: float
    started_at: float | None = None
    finished_at: float | None = None
    status: str = "queued"  # queued | processing | done

    def body(self) -> dict:
        return {
            "job_id": self.job_id,
            "label": self.label,
            "status": self.status,
            "queue_wait_seconds": (
                None
                if self.started_at is None
                else round(self.started_at - self.enqueued_at, 3)
            ),
        }


@dataclass
class SubmitResult:
    job: Job
    duplicate: bool = False
    waited_seconds: float = 0.0


class JobPipeline:
    """A bounded queue, a worker pool, and the signal.

    ``clock`` is injectable so ages and waits are exact
    in tests; ``service_seconds`` is the simulated work
    each job takes. Workers are started explicitly
    (``start``) so a test — or the demo's pause — can
    fill the queue deterministically before anything
    drains. All counters live here so ``/stats`` reports
    the pipeline as producers experienced it.
    """

    def __init__(
        self,
        config: BackpressureConfig | None = None,
        *,
        service_seconds: float = 0.25,
        clock=time.monotonic,
    ) -> None:
        if service_seconds < 0:
            raise ValueError("service_seconds must be >= 0")
        self.config = config or BackpressureConfig()
        self.service_seconds = service_seconds
        self.clock = clock
        self._queue: asyncio.Queue[Job] = asyncio.Queue(
            maxsize=self.config.capacity
        )
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._worker_tasks: list[asyncio.Task] = []
        self._gate = asyncio.Event()
        self._gate.set()  # set = workers may process
        self._counter = 0
        self.in_flight = 0
        self.waiting_producers = 0
        self.accepted = 0
        self.duplicates = 0
        self.completed = 0
        self.rejected: dict[str, int] = {
            "queue_full": 0,
            "wait_timeout": 0,
            "too_many_waiters": 0,
        }
        self._waits: deque[float] = deque(maxlen=128)
        self._wait_total = 0.0
        self._wait_count = 0
        self._wait_max = 0.0
        self._service_ewma: float | None = None
        self.tracking_evictions = 0

    # -- lifecycle --------------------------------------------------

    async def start(self) -> None:
        """Start the worker pool once; safe to call again."""
        if self._worker_tasks:
            return
        self._worker_tasks = [
            asyncio.create_task(self._worker(index))
            for index in range(self.config.workers)
        ]

    async def stop(self) -> None:
        for task in self._worker_tasks:
            task.cancel()
        if self._worker_tasks:
            await asyncio.gather(
                *self._worker_tasks, return_exceptions=True
            )
        self._worker_tasks = []

    def pause(self) -> None:
        """Hold processing (demo/tests): workers keep any
        job they already picked up, the queue stops
        draining, and producers meet the bound."""
        self._gate.clear()

    def resume(self) -> None:
        self._gate.set()

    @property
    def paused(self) -> bool:
        return not self._gate.is_set()

    async def _worker(self, index: int) -> None:
        while True:
            job = await self._queue.get()
            try:
                job.status = "processing"
                job.started_at = self.clock()
                wait = job.started_at - job.enqueued_at
                self._waits.append(wait)
                self._wait_total += wait
                self._wait_count += 1
                self._wait_max = max(self._wait_max, wait)
                self.in_flight += 1
                await self._gate.wait()
                started = self.clock()
                if self.service_seconds:
                    await asyncio.sleep(self.service_seconds)
                observed = self.clock() - started
                # EWMA: recent service times weigh most, so
                # a downstream that slows down moves the
                # Retry-After estimate with it.
                if self._service_ewma is None:
                    self._service_ewma = observed
                else:
                    self._service_ewma = (
                        0.7 * self._service_ewma + 0.3 * observed
                    )
                job.status = "done"
                job.finished_at = self.clock()
                self.completed += 1
            finally:
                self.in_flight -= 1
                self._queue.task_done()

    # -- the signal -------------------------------------------------

    @property
    def depth(self) -> int:
        return self._queue.qsize()

    def _service_estimate(self) -> float:
        if self._service_ewma is not None and self._service_ewma > 0:
            return self._service_ewma
        return self.config.expected_service_seconds

    def drain_rate_per_second(self) -> float:
        """Jobs per second the pool can finish, estimated."""
        return self.config.workers / self._service_estimate()

    def estimated_drain_seconds(self) -> float:
        """Seconds to empty the current queue, estimated."""
        return self.depth / self.drain_rate_per_second()

    def retry_after_seconds(self) -> int:
        """When a slot is likely to free, from drain rate.

        The producer needs one slot, which frees after
        roughly ``depth + 1`` completions spread across
        the worker pool. Ceiled (a fractional promise
        sends producers back early), floored at one
        second, capped so the signal stays believable.
        """
        seconds = (self.depth + 1) / self.drain_rate_per_second()
        return max(
            1,
            min(
                self.config.max_retry_after_seconds,
                math.ceil(seconds),
            ),
        )

    def hint_headers(self) -> dict[str, str]:
        """The backpressure signal, sent on 202 and 503 alike."""
        return {
            "X-Backpressure": self.config.level(self.depth),
            "X-Queue-Depth": str(self.depth),
            "X-Queue-Capacity": str(self.config.capacity),
            "X-Estimated-Drain-Seconds": (
                f"{self.estimated_drain_seconds():.1f}"
            ),
        }

    # -- producing --------------------------------------------------

    def _track(self, job: Job) -> None:
        self._jobs[job.job_id] = job
        self._jobs.move_to_end(job.job_id)
        while len(self._jobs) > self.config.max_tracked_jobs:
            # Evict the oldest finished job first; live
            # jobs are never evicted (config validation
            # guarantees the table can hold them all).
            for old_id, old in self._jobs.items():
                if old.status == "done":
                    del self._jobs[old_id]
                    self.tracking_evictions += 1
                    break
            else:
                break

    async def submit(
        self,
        *,
        job_id: str | None = None,
        label: str = "",
        mode: str = "reject",
        wait_seconds: float = 0.0,
    ) -> SubmitResult:
        """Enqueue one job, or raise ``QueueFullError``.

        ``mode=reject`` never blocks. ``mode=wait`` blocks
        up to ``wait_seconds`` for a slot — bounded, and
        the number of blocked producers is bounded too.
        A ``job_id`` that was already accepted returns the
        original job as a duplicate; a rejected id is not
        recorded, so retrying it is a genuine retry.
        """
        if mode not in ("reject", "wait"):
            raise ValueError("mode must be 'reject' or 'wait'")
        if wait_seconds < 0:
            raise ValueError("wait_seconds must be >= 0")
        if job_id is not None and not _JOB_ID_RE.match(job_id):
            raise ValueError(
                "job_id must be 1-64 chars of letters, digits, "
                "'.', '_' or '-', starting alphanumeric"
            )
        if job_id is not None and job_id in self._jobs:
            self.duplicates += 1
            return SubmitResult(job=self._jobs[job_id], duplicate=True)
        if job_id is None:
            self._counter += 1
            job_id = f"job-{self._counter}"
            while job_id in self._jobs:  # a client used it first
                self._counter += 1
                job_id = f"job-{self._counter}"
        job = Job(
            job_id=job_id, label=label, enqueued_at=self.clock()
        )
        waited = 0.0
        if mode == "reject" or wait_seconds == 0:
            try:
                self._queue.put_nowait(job)
            except asyncio.QueueFull:
                self.rejected["queue_full"] += 1
                raise QueueFullError(
                    "queue_full", self.retry_after_seconds()
                ) from None
        else:
            if self.waiting_producers >= (
                self.config.max_waiting_producers
            ):
                self.rejected["too_many_waiters"] += 1
                raise QueueFullError(
                    "too_many_waiters", self.retry_after_seconds()
                )
            self.waiting_producers += 1
            started = self.clock()
            try:
                await asyncio.wait_for(
                    self._queue.put(job), timeout=wait_seconds
                )
            except (asyncio.TimeoutError, TimeoutError):
                self.rejected["wait_timeout"] += 1
                raise QueueFullError(
                    "wait_timeout", self.retry_after_seconds()
                ) from None
            finally:
                self.waiting_producers -= 1
                waited = self.clock() - started
            # The job's queue age starts when it actually
            # entered the queue, not while its producer
            # was blocked outside it.
            job.enqueued_at = self.clock()
        self._track(job)
        self.accepted += 1
        return SubmitResult(job=job, waited_seconds=waited)

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    async def wait_idle(self, timeout: float = 5.0) -> None:
        """Wait until the queue is empty and workers idle."""
        await asyncio.wait_for(self._queue.join(), timeout=timeout)

    # -- metrics ----------------------------------------------------

    def stats(self) -> dict:
        queued = [
            job for job in self._jobs.values() if job.status == "queued"
        ]
        oldest_age = (
            None
            if not queued
            else round(
                self.clock()
                - min(job.enqueued_at for job in queued),
                3,
            )
        )
        waits = sorted(self._waits)
        p95 = (
            None
            if not waits
            else round(
                waits[min(len(waits) - 1, int(0.95 * len(waits)))],
                3,
            )
        )
        return {
            "queue_depth": self.depth,
            "queue_capacity": self.config.capacity,
            "fill_ratio": round(
                self.depth / self.config.capacity, 3
            ),
            "backpressure": self.config.level(self.depth),
            "in_flight": self.in_flight,
            "workers": self.config.workers,
            "paused": self.paused,
            "waiting_producers": self.waiting_producers,
            "oldest_queued_age_seconds": oldest_age,
            "estimated_drain_seconds": round(
                self.estimated_drain_seconds(), 3
            ),
            "drain_rate_per_second": round(
                self.drain_rate_per_second(), 3
            ),
            "service_seconds_estimate": round(
                self._service_estimate(), 3
            ),
            "queue_wait_seconds": {
                "count": self._wait_count,
                "avg": (
                    None
                    if not self._waits
                    else round(
                        self._wait_total / max(1, self._wait_count),
                        3,
                    )
                ),
                "max": round(self._wait_max, 3),
                "p95_approx": p95,
            },
            "accepted": self.accepted,
            "duplicates": self.duplicates,
            "completed": self.completed,
            "rejected": dict(self.rejected),
            "tracked_jobs": len(self._jobs),
            "tracking_evictions": self.tracking_evictions,
            "config": {
                "capacity": self.config.capacity,
                "workers": self.config.workers,
                "max_waiting_producers": (
                    self.config.max_waiting_producers
                ),
                "max_retry_after_seconds": (
                    self.config.max_retry_after_seconds
                ),
                "max_tracked_jobs": self.config.max_tracked_jobs,
            },
        }


# ---------------------------------------------------------------------------
# The producer half. ``send`` is any async callable taking a job dict
# and returning (status, headers, body) — an httpx call in real code,
# a fake in the tests. The rules: Retry-After is a floor, jitter goes
# on top, a high/full hint on a 202 pauses the *next* submission, and
# attempts plus elapsed time are both bounded.
# ---------------------------------------------------------------------------


class BackpressureExhausted(Exception):
    """The producer gave up: attempts or time budget spent."""

    def __init__(self, attempts: int, last_status: int) -> None:
        super().__init__(
            f"gave up after {attempts} attempt(s), "
            f"last status {last_status}"
        )
        self.attempts = attempts
        self.last_status = last_status


def _retry_after(headers: dict, default: float = 1.0) -> float:
    raw = headers.get("Retry-After") or headers.get("retry-after")
    try:
        return max(0.0, float(raw)) if raw is not None else default
    except (TypeError, ValueError):
        return default


async def submit_with_backpressure(
    send,
    job: dict,
    *,
    max_attempts: int = 5,
    max_elapsed_seconds: float = 30.0,
    sleep=asyncio.sleep,
    rand=random.random,
    clock=time.monotonic,
) -> dict:
    """Submit one job, honouring the server's signal.

    Returns the accepted body. Raises
    ``BackpressureExhausted`` when the attempt or elapsed
    budget runs out, and ``ValueError`` immediately on a
    non-retryable status — a 400 will still be a 400
    after a nap. The same ``job_id`` is resent on every
    attempt, so a retry after a lost 202 deduplicates
    server-side instead of enqueueing twice.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    started = clock()
    for attempt in range(1, max_attempts + 1):
        status, headers, body = await send(job)
        if status in (200, 202):
            return body
        if status not in (429, 503):
            raise ValueError(
                f"non-retryable status {status}: {body!r}"
            )
        if attempt == max_attempts:
            raise BackpressureExhausted(attempt, status)
        floor = _retry_after(headers)
        # Jitter on top of the floor, never under it: the
        # floor is the server's drain estimate, the jitter
        # spreads producers who were rejected together.
        wait = floor + rand() * min(1.0, floor * 0.25 + 0.05)
        if clock() - started + wait > max_elapsed_seconds:
            raise BackpressureExhausted(attempt, status)
        await sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover


async def submit_many_with_backpressure(
    send,
    jobs: list[dict],
    *,
    proactive_pause_seconds: float = 0.5,
    sleep=asyncio.sleep,
    rand=random.random,
    **kwargs,
) -> list[dict]:
    """Submit jobs in order, slowing down before rejection.

    The proactive half of backpressure: when a 202 comes
    back with ``X-Backpressure: high`` or ``full``, pause
    (jittered) before the next submission instead of
    marching into the 503. Reactive retries still apply
    per job via ``submit_with_backpressure``.
    """
    results: list[dict] = []
    last_headers: dict = {}

    async def tracking_send(job):
        nonlocal last_headers
        status, headers, body = await send(job)
        last_headers = headers
        return status, headers, body

    for index, job in enumerate(jobs):
        if index and last_headers.get(
            "X-Backpressure"
        ) in (LEVEL_HIGH, LEVEL_FULL):
            await sleep(
                proactive_pause_seconds * (0.5 + rand())
            )
        results.append(
            await submit_with_backpressure(
                tracking_send, job, sleep=sleep, rand=rand, **kwargs
            )
        )
    return results


# ---------------------------------------------------------------------------
# Endpoints. One module-level pipeline; /reset rebuilds it so the
# demo (and the tests) can set capacity, workers and service time,
# and pause processing so the bound is reachable on demand.
# ---------------------------------------------------------------------------

service = JobPipeline()


async def _ensure_started() -> JobPipeline:
    await service.start()
    return service


@app.get("/")
def index() -> dict:
    return {
        "module": "58 — Backpressure",
        "contract": (
            "bounded queue; full queue answers 503 with a "
            "Retry-After computed from the drain rate; every "
            "response carries the X-Backpressure hint"
        ),
        "try": [
            "POST /reset?capacity=3&workers=1&service_ms=1000",
            "POST /jobs  {\"job_id\": \"job-1\", \"label\": \"report\"}",
            "POST /jobs?mode=wait&wait_ms=3000",
            "POST /burst?n=10",
            "GET /jobs/job-1",
            "GET /stats",
        ],
    }


@app.post("/jobs")
async def submit_job(
    request: Request,
    mode: str = Query(default="reject"),
    wait_ms: float = Query(default=0.0, ge=0, le=60000),
):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_body",
                     "detail": "body must be a JSON object"},
        )
    label = payload.get("label", "")
    if not isinstance(label, str) or len(label) > 200:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_label",
                     "detail": "label must be a string of <= 200 chars"},
        )
    pipeline = await _ensure_started()
    try:
        result = await pipeline.submit(
            job_id=payload.get("job_id"),
            label=label,
            mode=mode,
            wait_seconds=wait_ms / 1000,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_job", "detail": str(exc)},
        )
    except QueueFullError as exc:
        headers = pipeline.hint_headers()
        headers["Retry-After"] = str(exc.retry_after_seconds)
        return JSONResponse(
            status_code=503,
            headers=headers,
            content={
                "error": "queue_full",
                "reason": exc.reason,
                "retry_after_seconds": exc.retry_after_seconds,
                "queue_depth": pipeline.depth,
                "queue_capacity": pipeline.config.capacity,
                "detail": (
                    "producer is faster than the drain rate; "
                    "wait Retry-After (plus jitter) or store "
                    "the work durably and resubmit"
                ),
            },
        )
    body = result.job.body()
    body["duplicate"] = result.duplicate
    body["waited_seconds"] = round(result.waited_seconds, 3)
    body["queue_depth"] = pipeline.depth
    return JSONResponse(
        status_code=202, headers=pipeline.hint_headers(), content=body
    )


@app.post("/burst")
async def burst(n: int = Query(default=10, ge=1, le=500)):
    """Submit n jobs at once; count accepted vs rejected.

    The demo in one call: whatever does not fit is told
    to slow down, with the same computed signal.
    """
    pipeline = await _ensure_started()

    async def one(index: int) -> bool:
        try:
            await pipeline.submit(label=f"burst {index}")
            return True
        except QueueFullError:
            return False

    outcomes = await asyncio.gather(*(one(i) for i in range(n)))
    accepted = sum(outcomes)
    headers = pipeline.hint_headers()
    if accepted < n:
        headers["Retry-After"] = str(pipeline.retry_after_seconds())
    return JSONResponse(
        headers=headers,
        content={
            "submitted": n,
            "accepted": accepted,
            "rejected": n - accepted,
            "queue_depth": pipeline.depth,
            "queue_capacity": pipeline.config.capacity,
            "backpressure": pipeline.config.level(pipeline.depth),
        },
    )


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    job = service.get_job(job_id)
    if job is None:
        return JSONResponse(
            status_code=404,
            content={"error": "unknown_job", "job_id": job_id},
        )
    return job.body()


@app.get("/stats")
def stats() -> dict:
    return service.stats()


@app.post("/pause")
def pause() -> dict:
    service.pause()
    return {"paused": True, "queue_depth": service.depth}


@app.post("/resume")
async def resume() -> dict:
    pipeline = await _ensure_started()
    pipeline.resume()
    return {"paused": False, "queue_depth": pipeline.depth}


@app.post("/reset")
async def reset(
    capacity: int = Query(default=32, ge=1),
    workers: int = Query(default=4, ge=1),
    service_ms: float = Query(default=250.0, ge=0),
    max_waiting_producers: int = Query(default=16, ge=0),
    paused: bool = Query(default=False),
):
    global service
    try:
        config = BackpressureConfig(
            capacity=capacity,
            workers=workers,
            max_waiting_producers=max_waiting_producers,
            expected_service_seconds=max(service_ms, 1.0) / 1000,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"error": "invalid_config", "detail": str(exc)},
        )
    await service.stop()
    service = JobPipeline(
        config=config, service_seconds=service_ms / 1000
    )
    if paused:
        service.pause()
    await service.start()
    return {
        "reset": True,
        "capacity": capacity,
        "workers": workers,
        "service_ms": service_ms,
        "paused": paused,
    }


# ---------------------------------------------------------------------------
# Tests (pytest 58_backpressure.py -v). Workers are started
# explicitly so queues fill deterministically; a fake clock makes
# ages exact; fake send/sleep make the producer's waits exact.
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_pipeline(clock=None, service_seconds=0.01, **config_kwargs):
    config_kwargs.setdefault("capacity", 3)
    config_kwargs.setdefault("workers", 1)
    return JobPipeline(
        config=BackpressureConfig(**config_kwargs),
        service_seconds=service_seconds,
        clock=clock or FakeClock(),
    )


def run(coro):
    return asyncio.run(coro)


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        BackpressureConfig(capacity=0)
    with pytest.raises(ValueError):
        BackpressureConfig(workers=0)
    with pytest.raises(ValueError):
        BackpressureConfig(max_waiting_producers=-1)
    with pytest.raises(ValueError):
        BackpressureConfig(rising_at=0.9, high_at=0.8)
    with pytest.raises(ValueError):
        BackpressureConfig(expected_service_seconds=0)
    with pytest.raises(ValueError):
        BackpressureConfig(capacity=10, workers=2,
                               max_tracked_jobs=11)


def test_hint_level_thresholds():
    cfg = BackpressureConfig(capacity=10)
    assert cfg.level(0) == LEVEL_OK
    assert cfg.level(4) == LEVEL_OK
    assert cfg.level(5) == LEVEL_RISING
    assert cfg.level(8) == LEVEL_HIGH
    assert cfg.level(10) == LEVEL_FULL


def test_retry_after_comes_from_drain_rate_not_a_constant():
    async def scenario():
        slow = make_pipeline(
            capacity=10, workers=1, expected_service_seconds=2.0
        )
        for i in range(2):
            await slow.submit(job_id=f"s-{i}")
        # (2 queued + 1) completions at 0.5 jobs/s = 6s.
        assert slow.retry_after_seconds() == 6
        fast = make_pipeline(
            capacity=10, workers=4, expected_service_seconds=2.0
        )
        for i in range(2):
            await fast.submit(job_id=f"f-{i}")
        # Same depth, four workers: ceil(3 / 2) = 2s.
        assert fast.retry_after_seconds() == 2
        assert fast.estimated_drain_seconds() == 1.0

    run(scenario())


def test_retry_after_is_capped():
    async def scenario():
        pipeline = make_pipeline(
            capacity=100, workers=1,
            expected_service_seconds=60.0,
            max_retry_after_seconds=30,
            max_tracked_jobs=200,
        )
        for i in range(50):
            await pipeline.submit(job_id=f"j-{i}")
        assert pipeline.retry_after_seconds() == 30

    run(scenario())


def test_full_queue_rejects_instead_of_buffering():
    async def scenario():
        pipeline = make_pipeline(capacity=2)
        await pipeline.submit(job_id="a")
        await pipeline.submit(job_id="b")
        with pytest.raises(QueueFullError) as caught:
            await pipeline.submit(job_id="c")
        assert caught.value.reason == "queue_full"
        assert caught.value.retry_after_seconds >= 1
        assert pipeline.depth == 2  # never past the bound
        assert pipeline.rejected["queue_full"] == 1

    run(scenario())


def test_concurrent_burst_never_exceeds_capacity():
    async def scenario():
        pipeline = make_pipeline(capacity=10, workers=2)

        async def one(i):
            try:
                await pipeline.submit(job_id=f"burst-{i}")
                return True
            except QueueFullError:
                return False

        outcomes = await asyncio.gather(
            *(one(i) for i in range(50))
        )
        assert sum(outcomes) == 10
        assert pipeline.depth == 10
        assert pipeline.accepted == 10
        assert pipeline.rejected["queue_full"] == 40

    run(scenario())


def test_duplicate_job_id_is_not_enqueued_twice():
    async def scenario():
        pipeline = make_pipeline(capacity=2)
        first = await pipeline.submit(job_id="order-1", label="x")
        again = await pipeline.submit(job_id="order-1", label="x")
        assert not first.duplicate
        assert again.duplicate
        assert again.job is first.job
        assert pipeline.depth == 1
        assert pipeline.duplicates == 1

    run(scenario())


def test_rejected_job_id_can_be_retried_after_drain():
    async def scenario():
        pipeline = make_pipeline(capacity=1, service_seconds=0.01)
        await pipeline.submit(job_id="a")
        with pytest.raises(QueueFullError):
            await pipeline.submit(job_id="b")
        await pipeline.start()
        await pipeline.wait_idle()
        retry = await pipeline.submit(job_id="b")
        assert not retry.duplicate
        await pipeline.wait_idle()
        await pipeline.stop()
        assert pipeline.completed == 2

    run(scenario())


def test_wait_mode_blocks_producer_until_slot_frees():
    async def scenario():
        pipeline = make_pipeline(
            clock=time.monotonic, capacity=1, service_seconds=0.05
        )
        await pipeline.submit(job_id="a")
        await pipeline.start()
        result = await pipeline.submit(
            job_id="b", mode="wait", wait_seconds=2.0
        )
        assert result.job.job_id == "b"
        assert result.waited_seconds > 0
        await pipeline.wait_idle()
        await pipeline.stop()
        assert pipeline.completed == 2

    run(scenario())


def test_wait_mode_times_out_with_signal():
    async def scenario():
        pipeline = make_pipeline(capacity=1)
        await pipeline.submit(job_id="a")
        # No workers started: nothing drains, wait expires.
        with pytest.raises(QueueFullError) as caught:
            await pipeline.submit(
                job_id="b", mode="wait", wait_seconds=0.05
            )
        assert caught.value.reason == "wait_timeout"
        assert pipeline.waiting_producers == 0
        assert pipeline.rejected["wait_timeout"] == 1

    run(scenario())


def test_waiting_producers_are_bounded_too():
    async def scenario():
        pipeline = make_pipeline(
            capacity=1, max_waiting_producers=1
        )
        await pipeline.submit(job_id="a")
        waiter = asyncio.create_task(
            pipeline.submit(job_id="b", mode="wait",
                            wait_seconds=5.0)
        )
        await asyncio.sleep(0.02)
        assert pipeline.waiting_producers == 1
        with pytest.raises(QueueFullError) as caught:
            await pipeline.submit(
                job_id="c", mode="wait", wait_seconds=5.0
            )
        assert caught.value.reason == "too_many_waiters"
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert pipeline.waiting_producers == 0

    run(scenario())


def test_workers_drain_and_record_queue_wait():
    async def scenario():
        clock = FakeClock()
        pipeline = make_pipeline(
            clock=clock, capacity=5, service_seconds=0.01
        )
        for i in range(3):
            await pipeline.submit(job_id=f"j-{i}")
        clock.advance(2.0)  # jobs sit queued for 2s
        await pipeline.start()
        await pipeline.wait_idle()
        await pipeline.stop()
        stats = pipeline.stats()
        assert stats["completed"] == 3
        assert stats["queue_depth"] == 0
        assert stats["queue_wait_seconds"]["count"] == 3
        assert stats["queue_wait_seconds"]["avg"] == 2.0
        assert stats["queue_wait_seconds"]["max"] == 2.0
        assert pipeline.get_job("j-0").status == "done"

    run(scenario())


def test_stats_show_depth_oldest_age_and_rejections():
    async def scenario():
        clock = FakeClock()
        pipeline = make_pipeline(clock=clock, capacity=2)
        await pipeline.submit(job_id="a")
        clock.advance(7.0)
        await pipeline.submit(job_id="b")
        with pytest.raises(QueueFullError):
            await pipeline.submit(job_id="c")
        stats = pipeline.stats()
        assert stats["queue_depth"] == 2
        assert stats["fill_ratio"] == 1.0
        assert stats["backpressure"] == LEVEL_FULL
        assert stats["oldest_queued_age_seconds"] == 7.0
        assert stats["accepted"] == 2
        assert stats["rejected"]["queue_full"] == 1

    run(scenario())


def test_pause_holds_processing_until_resume():
    async def scenario():
        pipeline = make_pipeline(capacity=5, service_seconds=0.01)
        pipeline.pause()
        await pipeline.start()
        await pipeline.submit(job_id="a")
        await asyncio.sleep(0.05)
        assert pipeline.completed == 0
        pipeline.resume()
        await pipeline.wait_idle()
        await pipeline.stop()
        assert pipeline.completed == 1

    run(scenario())


def test_bad_mode_and_job_id_rejected():
    async def scenario():
        pipeline = make_pipeline()
        with pytest.raises(ValueError):
            await pipeline.submit(mode="block-forever")
        with pytest.raises(ValueError):
            await pipeline.submit(job_id="has spaces!")
        with pytest.raises(ValueError):
            await pipeline.submit(wait_seconds=-1)

    run(scenario())


def test_client_honours_retry_after_as_floor_plus_jitter():
    async def scenario():
        replies = [
            (503, {"Retry-After": "2"}, {"error": "queue_full"}),
            (202, {"X-Backpressure": "high"}, {"job_id": "j-1"}),
        ]
        sent, slept = [], []

        async def send(job):
            sent.append(job["job_id"])
            return replies.pop(0)

        async def fake_sleep(seconds):
            slept.append(seconds)

        body = await submit_with_backpressure(
            send, {"job_id": "j-1"},
            sleep=fake_sleep, rand=lambda: 1.0,
            clock=FakeClock(),
        )
        assert body == {"job_id": "j-1"}
        assert sent == ["j-1", "j-1"]  # same id: dedup-safe
        # Floor 2s + full jitter min(1, 2*0.25+0.05)=0.55.
        assert slept == [pytest.approx(2.55)]

    run(scenario())


def test_client_pauses_proactively_on_high_hint():
    async def scenario():
        hints = ["ok", "high", "ok"]
        slept = []

        async def send(job):
            return 202, {"X-Backpressure": hints.pop(0)}, {
                "job_id": job["job_id"]
            }

        async def fake_sleep(seconds):
            slept.append(seconds)

        results = await submit_many_with_backpressure(
            send,
            [{"job_id": "a"}, {"job_id": "b"}, {"job_id": "c"}],
            proactive_pause_seconds=0.4,
            sleep=fake_sleep, rand=lambda: 0.0,
            clock=FakeClock(),
        )
        assert [r["job_id"] for r in results] == ["a", "b", "c"]
        # One pause, before "c": the 202 for "b" said high.
        assert slept == [pytest.approx(0.2)]

    run(scenario())


def test_client_never_retries_a_client_error():
    async def scenario():
        calls = 0

        async def send(job):
            nonlocal calls
            calls += 1
            return 400, {}, {"error": "invalid_job"}

        with pytest.raises(ValueError):
            await submit_with_backpressure(
                send, {"job_id": "x"}, clock=FakeClock()
            )
        assert calls == 1

    run(scenario())


def test_client_gives_up_after_bounded_attempts():
    async def scenario():
        calls = 0

        async def send(job):
            nonlocal calls
            calls += 1
            return 503, {"Retry-After": "1"}, {}

        async def fake_sleep(seconds):
            pass

        with pytest.raises(BackpressureExhausted) as caught:
            await submit_with_backpressure(
                send, {"job_id": "x"}, max_attempts=3,
                sleep=fake_sleep, rand=lambda: 0.0,
                clock=FakeClock(),
            )
        assert calls == 3
        assert caught.value.attempts == 3
        assert caught.value.last_status == 503

    run(scenario())


def test_client_gives_up_when_elapsed_budget_would_break():
    async def scenario():
        clock = FakeClock()

        async def send(job):
            return 429, {"Retry-After": "10"}, {}

        async def fake_sleep(seconds):
            clock.advance(seconds)

        with pytest.raises(BackpressureExhausted):
            await submit_with_backpressure(
                send, {"job_id": "x"}, max_attempts=10,
                max_elapsed_seconds=5.0,
                sleep=fake_sleep, rand=lambda: 0.0, clock=clock,
            )

    run(scenario())


def test_endpoint_accepts_then_signals_full_with_headers():
    with TestClient(app) as client:
        reset = client.post(
            "/reset",
            params={"capacity": 2, "workers": 1,
                    "service_ms": 60000, "paused": True},
        )
        assert reset.status_code == 200
        # Paused worker picks up one job and holds it;
        # the next two fill the queue.
        for i in range(3):
            ok = client.post(
                "/jobs", json={"job_id": f"job-{i}", "label": "r"}
            )
            assert ok.status_code == 202
            assert "X-Backpressure" in ok.headers
            assert ok.headers["X-Queue-Capacity"] == "2"
        full = client.post("/jobs", json={"job_id": "job-9"})
        assert full.status_code == 503
        assert full.headers["X-Backpressure"] == LEVEL_FULL
        assert int(full.headers["Retry-After"]) >= 1
        assert full.json()["reason"] == "queue_full"
        stats = client.get("/stats").json()
        assert stats["queue_depth"] == 2
        assert stats["rejected"]["queue_full"] == 1
        assert client.get("/jobs/job-0").status_code == 200
        assert client.get("/jobs/nope").status_code == 404
        client.post("/reset")  # leave a sane pipeline behind


def test_endpoint_burst_counts_and_bad_input():
    with TestClient(app) as client:
        client.post(
            "/reset",
            params={"capacity": 3, "workers": 1,
                    "service_ms": 60000, "paused": True},
        )
        burst = client.post("/burst", params={"n": 10})
        body = burst.json()
        assert body["submitted"] == 10
        assert body["accepted"] + body["rejected"] == 10
        assert body["rejected"] > 0
        assert "Retry-After" in burst.headers
        bad = client.post("/jobs", json={"job_id": "bad id!"})
        assert bad.status_code == 400
        bad_mode = client.post(
            "/jobs", params={"mode": "block"}, json={}
        )
        assert bad_mode.status_code == 400
        client.post("/reset")


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/58", app)
    with TestClient(hub) as client:
        client.post("/58/reset")
        assert client.get("/58/").status_code == 200
        created = client.post(
            "/58/jobs", json={"job_id": "hub-1", "label": "x"}
        )
        assert created.status_code == 202
        assert client.get("/58/stats").json()["accepted"] >= 1
        client.post("/58/reset")
