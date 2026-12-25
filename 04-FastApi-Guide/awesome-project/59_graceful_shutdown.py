"""59 — Graceful shutdown: stop taking new work, drain
what you already accepted, and say loudly what did not
finish.

Modules 47-58 handle overload while the service is
running: deadlines (47), retries (48), a circuit breaker
(49), bulkheads (50), hedged requests (51), coalescing
(52), adaptive limits (53), deadline-aware admission
(54), priority lanes (55), load shedding by tenant (56),
graceful degradation (57), and backpressure (58). This
module handles the other end of the lifecycle: stopping.
Every deploy, scale-in, and node drain stops a process
that may be holding accepted work — requests in flight,
jobs queued, jobs running. Killing it on the spot turns
a routine deploy into lost work and client-visible
errors; waiting forever turns it into a stuck rollout
that an orchestrator eventually force-kills anyway, at
the worst possible moment and with no record of what was
lost. Graceful shutdown is the bounded middle: refuse
new work early and clearly, finish what was accepted
inside a stated time budget, and count whatever could
not finish instead of pretending it did.

The demo is a small job service plus a simulated slow
request endpoint. ``POST /jobs`` queues work for a fixed
worker pool, ``POST /work`` holds a request in flight,
and ``POST /shutdown`` runs the same sequence a SIGTERM
handler would: readiness flips off first, a short
propagation wait lets the load balancer notice, new work
is then refused, and in-flight requests plus queued and
running jobs drain inside ``drain_timeout_seconds``.
What cannot drain is dropped or cancelled with a count,
and a second shutdown signal forces the issue instead
of hanging.

(a) **Readiness flips first; liveness stays up.** The
first thing shutdown does is fail the readiness probe
(module 41): ``/health/ready`` answers 503 from the
moment shutdown begins, so the load balancer / service
discovery stops routing new work here while there is
still time to finish the old. Liveness is the opposite
contract and must stay 200 through the whole drain —
``/health/live`` only fails once the process is actually
stopped. Confusing the two is the classic self-inflicted
outage: fail liveness during a drain and the
orchestrator helpfully kills the process mid-drain,
which is exactly the ungraceful stop this module exists
to prevent. Readiness says "send me nothing new";
liveness says "do not kill me yet". A draining process
needs both statements at once.

(b) **Wait for the flip to propagate, then refuse new
work loudly.** Readiness is eventually consistent: the
probe interval, the load balancer's health-check cycle,
and in-flight connection reuse all mean new requests
keep arriving for a little while after the flip. So the
sequence has a stated ``readiness_propagation_seconds``
window where readiness is already 503 but work is still
accepted — those arrivals were routed before the flip
was visible, and refusing them would punish clients for
the balancer's lag. When the window closes, refusal is
explicit and immediate: new jobs and new ``/work``
requests get 503 with ``Retry-After``, an
``X-Shutdown-Phase`` header, and ``Connection: close``
so keep-alive clients reconnect elsewhere instead of
pipelining more requests down a dying connection.
Health, stats, and job-status reads stay available for
the whole drain — operators and clients checking on
accepted work must not be locked out by the refusal
that protects it. Accepted-during-propagation and
refused-afterwards are counted separately, because
their ratio is how you learn whether the propagation
window is sized honestly.

(c) **Drain inside a stated bound, and do the budget
arithmetic against the orchestrator.** In-flight
requests, running jobs, and queued jobs are three
different kinds of accepted work and all three count
toward "pending"; the drain is clean only when pending
reaches zero. Queued jobs keep being picked up during
the drain — they were accepted, so they get their
chance inside the bound — which also means a deep queue
(module 58) is a shutdown liability: queue depth times
service time must fit inside the drain budget or the
tail is dropped by design. The numbers have to nest:
``readiness_propagation + drain_timeout + cleanup``
must be comfortably less than the platform's kill
deadline (for example Kubernetes
``terminationGracePeriodSeconds``, which defaults to
30s), and the server's own graceful-shutdown timeout
(for example ``uvicorn --timeout-graceful-shutdown``)
must not cut in earlier than the application budget.
If the outer deadline is shorter, none of the inner
care matters — the process is SIGKILLed mid-drain and
the counts in ``/stats`` never get written. ``/stats``
therefore reports the budget total and a recommended
grace period, so the arithmetic is checked where the
numbers live.

(d) **What cannot drain is dropped loudly, never
silently.** When the drain bound expires, queued jobs
are marked ``dropped`` and running jobs are cancelled,
each with its own count and a per-job status a client
can still read; in-flight HTTP requests cannot be
cancelled from inside the application, so they are
counted as still in flight at force time rather than
claimed as finished. The outcome is recorded as
``clean``, ``timeout``, or ``forced``, with
``pending_at_shutdown`` next to ``completed_during_
shutdown`` so a deploy review can see exactly how much
accepted work the stop cost. Silence is the failure
mode: a dropped job that nobody counts becomes a
missing report, a half-sent notification, a payment
that may or may not have happened. If the work must
not be lost at all, it does not belong in an in-process
queue — it belongs in a durable broker (module 58's
honest limit), and shutdown then only has to stop
claiming new items and finish the current one.

(e) **A second signal forces exit.** Operators send a
second SIGTERM (or Ctrl+C) when the first appears
ignored. Honouring it — dropping and cancelling
immediately, outcome ``forced`` — is both a courtesy
and a safety valve: a drain wedged on a stuck
downstream must not need a SIGKILL from outside, which
would lose even the record of what was pending. The
same applies to long-lived connections the request
counter cannot see finish: WebSockets (module 28) and
SSE streams (module 20) should be closed by the
application during drain with a going-away code
(1001, or 1012 service restart) so clients reconnect
to a healthy replica instead of holding the process
open until the bound expires. Shutdown order matters
for dependencies too: stop accepting, drain work, and
only then close database pools and downstream clients —
closing them first turns every in-flight request into
an error.

(f) **Watch the drain, not just the exit code.** A
process that exits 0 after dropping forty jobs is not
a clean deploy. ``/stats`` exposes the phase, the
outcome, pending by kind (in-flight / running /
queued), accepted-during-propagation, refused new work
by phase, dropped and cancelled counts, drain elapsed
and remaining time, and a bounded event log
(readiness off, refusing new work, stopped, with the
counts at each step). The alerts worth having are
"outcome was timeout or forced" and "refused new work
is climbing during propagation", both of which say the
budgets or the balancer lag are wrong before users
report it.

When to use this: every long-running service that
accepts work worth finishing — which is nearly all of
them — and especially anything behind a load balancer
or orchestrator that deploys by replacing processes.
When not to over-build it: a stateless service whose
requests are all short and idempotent needs little more
than readiness-off plus the server's built-in graceful
timeout; the full sequence earns its keep when requests
are long, jobs are queued, or connections are
long-lived. And never let the drain budget become an
excuse to accept unbounded work: admission control
(54), backpressure (58), and a bounded queue are what
keep "pending at shutdown" a number that can actually
drain.

Honest limits: this is one process demonstrating the
sequence. Jobs live in memory, so a dropped or
cancelled job here is genuinely gone — the counts are
the record, not a recovery mechanism. Signal handlers
are provided (``install_signal_handlers``) but not
installed on import, because under the hub this module
is one sub-application among many and must not claim
the process's signals; run standalone, wire the helper
in your entry point, and remember signal handlers only
work in the main thread. ``POST /shutdown`` and
``POST /reset`` are demo controls — a real service
takes shutdown from the platform signal and has no
reset; exposing either endpoint in production would
let any caller stop the service. In-flight HTTP
requests are counted, not cancelled, at force time:
actually severing them is the server's job once the
application budget expires.

Run:
    fastapi dev 59_graceful_shutdown.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /59/, /59/jobs, /59/stats, /59/reset.

Try:
    # Short budgets so the whole sequence is visible.
    curl -X POST 'http://127.0.0.1:8000/reset?workers=1&propagation_ms=1000&drain_timeout_ms=5000'
    # Accept some work: one running, two queued.
    for i in 1 2 3; do
      curl -X POST http://127.0.0.1:8000/jobs \
        -H 'content-type: application/json' \
        -d "{\\"label\\": \\"report $i\\", \\"duration_ms\\": 800}"
    done
    # Begin shutdown: readiness flips at once...
    curl -X POST http://127.0.0.1:8000/shutdown
    curl -i http://127.0.0.1:8000/health/ready   # -> 503
    curl -i http://127.0.0.1:8000/health/live    # -> 200
    # ...new work is refused after the propagation wait:
    sleep 2
    curl -i -X POST http://127.0.0.1:8000/jobs \
      -H 'content-type: application/json' \
      -d '{"label": "too late"}'   # -> 503, Retry-After
    curl http://127.0.0.1:8000/stats
         # -> outcome clean, completed_during_shutdown 3
    # A second POST /shutdown during a drain forces it.

Try the docs page, then the tests:
pytest 59_graceful_shutdown.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import re
import signal
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="59 — Graceful Shutdown")

PHASE_RUNNING = "running"
PHASE_PROPAGATING = "propagating"
PHASE_DRAINING = "draining"
PHASE_STOPPED = "stopped"

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass
class ShutdownConfig:
    """The shutdown budgets, stated as numbers that nest.

    ``readiness_propagation_seconds`` is how long
    readiness stays failed while work is still accepted
    (load-balancer lag); ``drain_timeout_seconds`` is
    the bound for finishing accepted work once refusal
    starts; ``cleanup_margin_seconds`` covers closing
    pools and flushing logs after the drain. Their sum
    is the minimum platform grace period worth asking
    for. ``queue_capacity`` bounds accepted-but-not-
    started jobs, because every queued job is drain
    time owed at shutdown. ``refused_retry_after_
    seconds`` is the signal sent to new work refused
    during the drain: long enough to land on a healthy
    replica, not a promise about this process.
    """

    workers: int = 2
    queue_capacity: int = 128
    readiness_propagation_seconds: float = 1.0
    drain_timeout_seconds: float = 10.0
    cleanup_margin_seconds: float = 2.0
    refused_retry_after_seconds: int = 5
    poll_seconds: float = 0.01
    max_tracked_jobs: int = 512
    max_events: int = 100

    def __post_init__(self) -> None:
        if self.workers < 1:
            raise ValueError("workers must be >= 1")
        if self.queue_capacity < 1:
            raise ValueError("queue_capacity must be >= 1")
        if self.readiness_propagation_seconds < 0:
            raise ValueError(
                "readiness_propagation_seconds must be >= 0"
            )
        if self.drain_timeout_seconds <= 0:
            raise ValueError("drain_timeout_seconds must be > 0")
        if self.cleanup_margin_seconds < 0:
            raise ValueError("cleanup_margin_seconds must be >= 0")
        if self.refused_retry_after_seconds < 1:
            raise ValueError(
                "refused_retry_after_seconds must be >= 1"
            )
        if not 0 < self.poll_seconds <= 1:
            raise ValueError("poll_seconds must be in (0, 1]")
        if self.max_tracked_jobs < self.queue_capacity + self.workers:
            raise ValueError(
                "max_tracked_jobs must cover queue_capacity + "
                "workers, or live jobs would be evicted from "
                "tracking"
            )
        if self.max_events < 1:
            raise ValueError("max_events must be >= 1")

    @property
    def shutdown_budget_seconds(self) -> float:
        """Propagation + drain: the application's own bound."""
        return (
            self.readiness_propagation_seconds
            + self.drain_timeout_seconds
        )

    @property
    def recommended_grace_seconds(self) -> float:
        """Budget plus cleanup: ask the platform for at least this."""
        return self.shutdown_budget_seconds + self.cleanup_margin_seconds


class WorkRefusedError(Exception):
    """New work arrived after acceptance closed.

    ``reason`` is the phase that refused it (or
    ``queue_full`` while running), so the response and
    the counts can tell "shutting down" apart from
    "full" — the remedies differ: retry elsewhere soon
    versus slow down (module 58).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(eq=False)  # identity hash: jobs sit in a running set
class Job:
    job_id: str
    label: str
    duration_seconds: float
    enqueued_at: float
    started_at: float | None = None
    finished_at: float | None = None
    status: str = "queued"  # queued|running|done|dropped|cancelled

    def body(self) -> dict:
        return {
            "job_id": self.job_id,
            "label": self.label,
            "status": self.status,
            "duration_seconds": round(self.duration_seconds, 3),
        }


class ShutdownCoordinator:
    """Accepted work plus the sequence that stops it.

    One instance owns the phase state machine
    (running -> propagating -> draining -> stopped),
    the bounded job queue and worker pool, the in-flight
    request count, and the record of how the stop went.
    ``begin_shutdown`` is the single entry point a signal
    handler, a platform pre-stop hook, or the demo
    endpoint all call; calling it again while a drain is
    under way is the second signal and forces the stop.
    """

    def __init__(
        self,
        config: ShutdownConfig | None = None,
        clock=time.monotonic,
    ) -> None:
        self.config = config or ShutdownConfig()
        self._clock = clock
        self._created_at = clock()
        self.phase = PHASE_RUNNING
        self.outcome: str | None = None  # clean|timeout|forced
        self.reason: str | None = None
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._running: set[Job] = set()
        self._workers: list[asyncio.Task] = []
        self._drain_task: asyncio.Task | None = None
        self._force_requested = False
        self._sequence = 0
        self.in_flight_requests = 0
        self.accepted = 0
        self.accepted_during_propagation = 0
        self.completed = 0
        self.completed_during_shutdown = 0
        self.refused_new_work = 0
        self.refused_by_phase: dict[str, int] = {}
        self.dropped_queued = 0
        self.cancelled_running = 0
        self.in_flight_at_force = 0
        self.pending_at_shutdown: int | None = None
        self._shutdown_started_at: float | None = None
        self._drain_deadline: float | None = None
        self._stopped_at: float | None = None
        self._events: deque[dict] = deque(
            maxlen=self.config.max_events
        )
        self._event("started", "accepting work, readiness on")

    # -- state readers ---------------------------------------------

    @property
    def ready(self) -> bool:
        """Readiness: only a running process wants new work."""
        return self.phase == PHASE_RUNNING

    @property
    def live(self) -> bool:
        """Liveness: up through the whole drain, down when stopped."""
        return self.phase != PHASE_STOPPED

    @property
    def accepting(self) -> bool:
        """Work is accepted while running and while the
        readiness flip is still propagating to balancers."""
        return self.phase in (PHASE_RUNNING, PHASE_PROPAGATING)

    @property
    def queued(self) -> int:
        return self._queue.qsize()

    @property
    def pending(self) -> int:
        """Accepted work not yet finished, of every kind."""
        return (
            self.queued
            + len(self._running)
            + self.in_flight_requests
        )

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def _event(self, name: str, detail: str) -> None:
        self._events.append(
            {
                "at_seconds": round(self._clock() - self._created_at, 3),
                "event": name,
                "phase": self.phase,
                "detail": detail,
                "pending": self.pending,
            }
        )
        logger.info(
            "shutdown event=%s phase=%s pending=%s %s",
            name, self.phase, self.pending, detail,
        )

    # -- accepting work --------------------------------------------

    async def start(self) -> None:
        """Start the worker pool (idempotent)."""
        if self._workers or self.phase == PHASE_STOPPED:
            return
        for index in range(self.config.workers):
            self._workers.append(
                asyncio.create_task(
                    self._worker(), name=f"drain-worker-{index}"
                )
            )

    def note_refused(self, reason: str) -> None:
        self.refused_new_work += 1
        self.refused_by_phase[reason] = (
            self.refused_by_phase.get(reason, 0) + 1
        )

    def submit(
        self,
        label: str = "",
        duration_seconds: float = 0.25,
        job_id: str | None = None,
    ) -> Job:
        """Accept a job, or refuse it with the reason.

        Synchronous on purpose: the phase check and the
        enqueue happen with no await between them, so a
        job can never slip in after refusal starts.
        """
        if not isinstance(label, str) or len(label) > 200:
            raise ValueError("label must be a string of <= 200 chars")
        if not 0 <= duration_seconds <= 3600:
            raise ValueError("duration_seconds must be in [0, 3600]")
        if job_id is not None:
            if not _JOB_ID_RE.match(job_id):
                raise ValueError(
                    "job_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
                )
            if job_id in self._jobs:
                raise ValueError(f"job_id {job_id!r} already exists")
        if not self.accepting:
            self.note_refused(self.phase)
            raise WorkRefusedError(self.phase)
        if self.queued >= self.config.queue_capacity:
            self.note_refused("queue_full")
            raise WorkRefusedError("queue_full")
        self._sequence += 1
        job = Job(
            job_id=job_id or f"job-{self._sequence}",
            label=label,
            duration_seconds=duration_seconds,
            enqueued_at=self._clock(),
        )
        self._jobs[job.job_id] = job
        while len(self._jobs) > self.config.max_tracked_jobs:
            self._jobs.popitem(last=False)
        self._queue.put_nowait(job)
        self.accepted += 1
        if self.phase == PHASE_PROPAGATING:
            self.accepted_during_propagation += 1
        return job

    def begin_request(self) -> None:
        """Count an HTTP request as in flight (middleware)."""
        self.in_flight_requests += 1

    def end_request(self) -> None:
        self.in_flight_requests = max(0, self.in_flight_requests - 1)

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                if job.status != "queued":
                    continue  # dropped while waiting; skip loudly-counted
                job.status = "running"
                job.started_at = self._clock()
                self._running.add(job)
                try:
                    await asyncio.sleep(job.duration_seconds)
                except asyncio.CancelledError:
                    job.status = "cancelled"
                    job.finished_at = self._clock()
                    raise
                job.status = "done"
                job.finished_at = self._clock()
                self.completed += 1
                if self.phase != PHASE_RUNNING:
                    self.completed_during_shutdown += 1
            finally:
                self._running.discard(job)
                self._queue.task_done()

    # -- the shutdown sequence -------------------------------------

    def begin_shutdown(self, reason: str = "signal") -> dict:
        """Start stopping, or force it if already stopping.

        First call: readiness flips off now, propagation
        wait, then refusal, then the bounded drain.
        Second call (the second signal): force — drop
        queued, cancel running, stop, all counted.
        Must be called from a running event loop.
        """
        if self.phase == PHASE_STOPPED:
            return self.stats()
        if self.phase in (PHASE_PROPAGATING, PHASE_DRAINING):
            if not self._force_requested:
                self._force_requested = True
                self._event(
                    "second_signal",
                    "forcing stop: queued dropped, running "
                    "cancelled, counts recorded",
                )
            return self.stats()
        self.reason = reason
        self.phase = PHASE_PROPAGATING
        self._shutdown_started_at = self._clock()
        self.pending_at_shutdown = self.pending
        self._event(
            "readiness_off",
            f"shutdown begun ({reason}); readiness 503, "
            f"accepting for "
            f"{self.config.readiness_propagation_seconds}s "
            "while the flip propagates",
        )
        self._drain_task = asyncio.create_task(
            self._drain(), name="graceful-shutdown-drain"
        )
        return self.stats()

    async def _sleep_unless_forced(self, seconds: float) -> bool:
        """Sleep in poll steps; True if force cut it short."""
        deadline = self._clock() + seconds
        while not self._force_requested:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            await asyncio.sleep(
                min(self.config.poll_seconds, remaining)
            )
        return True

    async def _drain(self) -> None:
        forced = await self._sleep_unless_forced(
            self.config.readiness_propagation_seconds
        )
        if forced:
            await self._finish("forced")
            return
        self.phase = PHASE_DRAINING
        self._drain_deadline = (
            self._clock() + self.config.drain_timeout_seconds
        )
        self._event(
            "refusing_new_work",
            "propagation window closed; new work gets 503 "
            f"with Retry-After, draining pending inside "
            f"{self.config.drain_timeout_seconds}s",
        )
        while self.pending > 0:
            if self._force_requested:
                await self._finish("forced")
                return
            if self._clock() >= self._drain_deadline:
                await self._finish("timeout")
                return
            await asyncio.sleep(self.config.poll_seconds)
        await self._finish("clean")

    async def _finish(self, outcome: str) -> None:
        """Stop, counting whatever did not drain.

        Queued jobs are dropped and running jobs
        cancelled only on timeout/forced; on a clean
        drain pending is already zero. In-flight HTTP
        requests are counted, not cancelled — severing
        connections is the server's job after this budget.
        """
        if outcome != "clean":
            while True:
                try:
                    job = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if job.status == "queued":
                    job.status = "dropped"
                    job.finished_at = self._clock()
                    self.dropped_queued += 1
                self._queue.task_done()
            self.cancelled_running = len(self._running)
            self.in_flight_at_force = self.in_flight_requests
        self.outcome = outcome
        self.phase = PHASE_STOPPED
        self._stopped_at = self._clock()
        workers, self._workers = self._workers, []
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._event(
            "stopped",
            f"outcome={outcome} "
            f"pending_at_shutdown={self.pending_at_shutdown} "
            f"completed_during_shutdown="
            f"{self.completed_during_shutdown} "
            f"dropped_queued={self.dropped_queued} "
            f"cancelled_running={self.cancelled_running} "
            f"in_flight_at_force={self.in_flight_at_force} "
            f"refused_new_work={self.refused_new_work}",
        )

    async def wait_stopped(self) -> dict:
        """Await the drain sequence (tests, entry points)."""
        if self._drain_task is not None:
            await self._drain_task
        return self.stats()

    async def aclose(self) -> None:
        """Demo/test teardown: cancel drain and workers now.

        Not part of the shutdown sequence — this is how
        ``/reset`` discards a coordinator, and it records
        no outcome because no graceful stop happened.
        """
        tasks = []
        if self._drain_task is not None and not self._drain_task.done():
            tasks.append(self._drain_task)
        tasks.extend(w for w in self._workers if not w.done())
        self._workers = []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- reporting ---------------------------------------------------

    def stats(self) -> dict:
        now = self._clock()
        drain_elapsed = None
        drain_remaining = None
        if self._shutdown_started_at is not None:
            end = self._stopped_at or now
            drain_elapsed = round(end - self._shutdown_started_at, 3)
        if self._drain_deadline is not None and self.phase == PHASE_DRAINING:
            drain_remaining = round(
                max(0.0, self._drain_deadline - now), 3
            )
        return {
            "phase": self.phase,
            "ready": self.ready,
            "live": self.live,
            "accepting_new_work": self.accepting,
            "outcome": self.outcome,
            "reason": self.reason,
            "queued": self.queued,
            "running_jobs": len(self._running),
            "in_flight_requests": self.in_flight_requests,
            "pending": self.pending,
            "pending_at_shutdown": self.pending_at_shutdown,
            "accepted": self.accepted,
            "accepted_during_propagation": (
                self.accepted_during_propagation
            ),
            "completed": self.completed,
            "completed_during_shutdown": (
                self.completed_during_shutdown
            ),
            "refused_new_work": self.refused_new_work,
            "refused_by_phase": dict(self.refused_by_phase),
            "dropped_queued": self.dropped_queued,
            "cancelled_running": self.cancelled_running,
            "in_flight_at_force": self.in_flight_at_force,
            "drain_elapsed_seconds": drain_elapsed,
            "drain_remaining_seconds": drain_remaining,
            "config": {
                "workers": self.config.workers,
                "queue_capacity": self.config.queue_capacity,
                "readiness_propagation_seconds": (
                    self.config.readiness_propagation_seconds
                ),
                "drain_timeout_seconds": (
                    self.config.drain_timeout_seconds
                ),
                "cleanup_margin_seconds": (
                    self.config.cleanup_margin_seconds
                ),
                "shutdown_budget_seconds": round(
                    self.config.shutdown_budget_seconds, 3
                ),
                "recommended_grace_seconds": round(
                    self.config.recommended_grace_seconds, 3
                ),
            },
            "events": list(self._events),
        }


def install_signal_handlers(
    coordinator: ShutdownCoordinator,
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[signal.Signals, ...]:
    """Wire SIGTERM/SIGINT to ``begin_shutdown``.

    Not called on import: under the hub this module is a
    sub-application and must not claim the process's
    signals. Run standalone, call this from the entry
    point (main thread only; ``add_signal_handler`` is
    Unix-only). The first signal drains, the second
    forces — that falls out of ``begin_shutdown`` itself.
    """
    loop = loop or asyncio.get_running_loop()
    installed = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(
            sig,
            lambda name=sig.name: coordinator.begin_shutdown(
                reason=name
            ),
        )
        installed.append(sig)
    return tuple(installed)


# ---------------------------------------------------------------------------
# Endpoints. One module-level coordinator; /reset rebuilds it so
# the demo (and the tests) can set workers and budgets. The
# middleware counts POST /work as an in-flight request and
# refuses it once acceptance closes; health, stats, job-status
# and the demo controls stay reachable through the whole drain.
# ---------------------------------------------------------------------------

service = ShutdownCoordinator()


async def _ensure_started() -> ShutdownCoordinator:
    await service.start()
    return service


def _refused_response(reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        headers={
            "Retry-After": str(
                service.config.refused_retry_after_seconds
            ),
            "X-Shutdown-Phase": service.phase,
            "Connection": "close",
        },
        content={
            "error": "shutting_down" if reason != "queue_full"
            else "queue_full",
            "reason": reason,
            "phase": service.phase,
            "retry_after_seconds": (
                service.config.refused_retry_after_seconds
            ),
            "detail": (
                "this process is stopping and accepts no new "
                "work; retry on another replica after "
                "Retry-After"
                if reason != "queue_full"
                else "queue is at its bound; slow down "
                "(backpressure, module 58)"
            ),
        },
    )


@app.middleware("http")
async def track_in_flight(request: Request, call_next):
    """Count simulated work requests; refuse them post-window.

    Only ``POST .../work`` is tracked: it stands in for a
    real request holding the process open. Control and
    read paths are exempt so the drain stays observable.
    """
    is_work = (
        request.method == "POST"
        and request.url.path.endswith("/work")
    )
    if not is_work:
        return await call_next(request)
    if not service.accepting:
        service.note_refused(service.phase)
        return _refused_response(service.phase)
    service.begin_request()
    try:
        return await call_next(request)
    finally:
        service.end_request()


@app.get("/")
def index() -> dict:
    return {
        "module": "59 — Graceful Shutdown",
        "contract": (
            "readiness flips first, new work is refused after "
            "a propagation wait, accepted work drains inside a "
            "stated bound, and whatever cannot drain is "
            "counted, not hidden"
        ),
        "try": [
            "POST /reset?workers=1&propagation_ms=1000"
            "&drain_timeout_ms=5000",
            'POST /jobs  {"label": "report", "duration_ms": 800}',
            "POST /work?duration_ms=2000",
            "POST /shutdown",
            "GET /health/ready  (503 from shutdown start)",
            "GET /health/live   (200 through the drain)",
            "GET /stats",
        ],
    }


@app.get("/health/live")
def health_live():
    """Liveness: 200 through the drain, 503 only when stopped."""
    return JSONResponse(
        status_code=200 if service.live else 503,
        content={"live": service.live, "phase": service.phase},
    )


@app.get("/health/ready")
def health_ready():
    """Readiness: 503 from the moment shutdown begins."""
    return JSONResponse(
        status_code=200 if service.ready else 503,
        content={"ready": service.ready, "phase": service.phase},
    )


@app.post("/jobs")
async def submit_job(request: Request):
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
    duration_ms = payload.get("duration_ms", 250)
    if not isinstance(duration_ms, (int, float)) or isinstance(
        duration_ms, bool
    ):
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_duration",
                     "detail": "duration_ms must be a number"},
        )
    coordinator = await _ensure_started()
    try:
        job = coordinator.submit(
            label=payload.get("label", ""),
            duration_seconds=duration_ms / 1000,
            job_id=payload.get("job_id"),
        )
    except WorkRefusedError as exc:
        return _refused_response(exc.reason)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_job", "detail": str(exc)},
        )
    body = job.body()
    body["phase"] = coordinator.phase
    body["pending"] = coordinator.pending
    return JSONResponse(status_code=202, content=body)


@app.post("/work")
async def work(duration_ms: float = Query(default=1000.0, ge=0, le=60000)):
    """A simulated in-flight request: holds, then answers.

    Started before shutdown, it is pending work the drain
    waits for; started after the propagation window, the
    middleware refuses it before it gets here.
    """
    await asyncio.sleep(duration_ms / 1000)
    return {
        "done": True,
        "duration_ms": duration_ms,
        "phase": service.phase,
    }


@app.get("/jobs/{job_id}")
def job_status(job_id: str):
    job = service.get_job(job_id)
    if job is None:
        return JSONResponse(
            status_code=404,
            content={"error": "unknown_job", "job_id": job_id},
        )
    return job.body()


@app.post("/shutdown")
async def shutdown(reason: str = Query(default="signal")):
    """Demo control standing in for SIGTERM.

    First call begins the drain; a second call while
    draining is the second signal and forces the stop.
    Never expose this in a real service.
    """
    coordinator = await _ensure_started()
    stats = coordinator.begin_shutdown(reason=reason)
    return {
        "phase": stats["phase"],
        "ready": stats["ready"],
        "live": stats["live"],
        "pending": stats["pending"],
        "pending_at_shutdown": stats["pending_at_shutdown"],
        "outcome": stats["outcome"],
    }


@app.get("/stats")
def stats() -> dict:
    return service.stats()


@app.post("/reset")
async def reset(
    workers: int = Query(default=2, ge=1),
    queue_capacity: int = Query(default=128, ge=1),
    propagation_ms: float = Query(default=1000.0, ge=0),
    drain_timeout_ms: float = Query(default=10000.0, gt=0),
):
    global service
    try:
        config = ShutdownConfig(
            workers=workers,
            queue_capacity=queue_capacity,
            readiness_propagation_seconds=propagation_ms / 1000,
            drain_timeout_seconds=drain_timeout_ms / 1000,
            max_tracked_jobs=max(512, queue_capacity + workers),
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"error": "invalid_config", "detail": str(exc)},
        )
    await service.aclose()
    service = ShutdownCoordinator(config=config)
    await service.start()
    return {
        "reset": True,
        "workers": workers,
        "queue_capacity": queue_capacity,
        "propagation_ms": propagation_ms,
        "drain_timeout_ms": drain_timeout_ms,
        "phase": service.phase,
    }


# ---------------------------------------------------------------------------
# Tests (pytest 59_graceful_shutdown.py -v). Budgets are shrunk
# to milliseconds so the whole sequence runs in real time;
# assertions are on phase, outcome and counts, not wall clock.
# ---------------------------------------------------------------------------

from fastapi.testclient import TestClient  # noqa: E402


def make_coordinator(**config_kwargs) -> ShutdownCoordinator:
    config_kwargs.setdefault("readiness_propagation_seconds", 0.05)
    config_kwargs.setdefault("drain_timeout_seconds", 2.0)
    config_kwargs.setdefault("poll_seconds", 0.005)
    return ShutdownCoordinator(config=ShutdownConfig(**config_kwargs))


def run(coro):
    return asyncio.run(coro)


def test_config_rejects_nonsense():
    for kwargs in (
        {"workers": 0},
        {"queue_capacity": 0},
        {"readiness_propagation_seconds": -1},
        {"drain_timeout_seconds": 0},
        {"cleanup_margin_seconds": -1},
        {"refused_retry_after_seconds": 0},
        {"poll_seconds": 0},
        {"poll_seconds": 2},
        {"queue_capacity": 10, "max_tracked_jobs": 5},
        {"max_events": 0},
    ):
        try:
            ShutdownConfig(**kwargs)
        except ValueError:
            continue
        raise AssertionError(f"accepted bad config {kwargs}")


def test_budget_arithmetic_nests_inside_platform_grace():
    config = ShutdownConfig(
        readiness_propagation_seconds=5,
        drain_timeout_seconds=20,
        cleanup_margin_seconds=5,
    )
    assert config.shutdown_budget_seconds == 25
    # 25 + cleanup = the 30s a default grace period gives.
    assert config.recommended_grace_seconds == 30


def test_readiness_flips_first_liveness_stays_up():
    async def scenario():
        coordinator = make_coordinator(
            readiness_propagation_seconds=0.3
        )
        await coordinator.start()
        assert coordinator.ready and coordinator.live
        coordinator.begin_shutdown(reason="SIGTERM")
        # Immediately: not ready, still live, still accepting
        # while the flip propagates to the balancer.
        assert coordinator.phase == PHASE_PROPAGATING
        assert not coordinator.ready
        assert coordinator.live
        assert coordinator.accepting
        stats = await coordinator.wait_stopped()
        assert stats["phase"] == PHASE_STOPPED
        assert not coordinator.live
        assert stats["outcome"] == "clean"

    run(scenario())


def test_work_accepted_during_propagation_is_counted():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, readiness_propagation_seconds=0.3
        )
        await coordinator.start()
        coordinator.begin_shutdown()
        job = coordinator.submit(label="routed before flip",
                                 duration_seconds=0.01)
        assert job.status in ("queued", "running")
        stats = await coordinator.wait_stopped()
        assert stats["accepted_during_propagation"] == 1
        assert stats["completed_during_shutdown"] == 1
        assert stats["outcome"] == "clean"

    run(scenario())


def test_new_work_refused_after_propagation_window():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, readiness_propagation_seconds=0.05
        )
        await coordinator.start()
        coordinator.submit(label="slow", duration_seconds=0.4)
        coordinator.begin_shutdown()
        await asyncio.sleep(0.15)  # window closed, still draining
        assert coordinator.phase == PHASE_DRAINING
        assert not coordinator.accepting
        try:
            coordinator.submit(label="too late")
        except WorkRefusedError as exc:
            assert exc.reason == PHASE_DRAINING
        else:
            raise AssertionError("accepted work while draining")
        stats = await coordinator.wait_stopped()
        assert stats["refused_new_work"] == 1
        assert stats["refused_by_phase"] == {PHASE_DRAINING: 1}
        assert stats["outcome"] == "clean"

    run(scenario())


def test_clean_drain_finishes_queued_and_running():
    async def scenario():
        coordinator = make_coordinator(workers=1)
        await coordinator.start()
        jobs = [
            coordinator.submit(label=f"job {i}",
                               duration_seconds=0.05)
            for i in range(3)
        ]
        coordinator.begin_shutdown()
        stats = await coordinator.wait_stopped()
        assert stats["outcome"] == "clean"
        assert stats["pending_at_shutdown"] == 3
        assert stats["completed_during_shutdown"] == 3
        assert stats["dropped_queued"] == 0
        assert stats["cancelled_running"] == 0
        assert all(job.status == "done" for job in jobs)

    run(scenario())


def test_timeout_drops_queued_and_cancels_running_loudly():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, drain_timeout_seconds=0.15
        )
        await coordinator.start()
        running = coordinator.submit(label="running",
                                     duration_seconds=5)
        queued = [
            coordinator.submit(label=f"queued {i}",
                               duration_seconds=5)
            for i in range(2)
        ]
        await asyncio.sleep(0.02)  # worker picks the first up
        coordinator.begin_shutdown()
        stats = await coordinator.wait_stopped()
        assert stats["outcome"] == "timeout"
        assert stats["dropped_queued"] == 2
        assert stats["cancelled_running"] == 1
        assert running.status == "cancelled"
        assert all(job.status == "dropped" for job in queued)
        # The record survives the stop for clients/operators.
        assert coordinator.get_job(queued[0].job_id).status == "dropped"

    run(scenario())


def test_second_signal_forces_stop_during_drain():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, drain_timeout_seconds=30
        )
        await coordinator.start()
        coordinator.submit(label="stuck", duration_seconds=30)
        coordinator.submit(label="queued", duration_seconds=30)
        await asyncio.sleep(0.02)
        coordinator.begin_shutdown(reason="SIGTERM")
        await asyncio.sleep(0.1)  # draining, bound far away
        assert coordinator.phase == PHASE_DRAINING
        coordinator.begin_shutdown(reason="SIGTERM")  # second signal
        stats = await asyncio.wait_for(
            coordinator.wait_stopped(), timeout=2
        )
        assert stats["outcome"] == "forced"
        assert stats["dropped_queued"] == 1
        assert stats["cancelled_running"] == 1
        names = [event["event"] for event in stats["events"]]
        assert "second_signal" in names

    run(scenario())


def test_second_signal_during_propagation_also_forces():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, readiness_propagation_seconds=30
        )
        await coordinator.start()
        coordinator.submit(label="queued", duration_seconds=30)
        coordinator.begin_shutdown()
        assert coordinator.phase == PHASE_PROPAGATING
        coordinator.begin_shutdown()
        stats = await asyncio.wait_for(
            coordinator.wait_stopped(), timeout=2
        )
        assert stats["outcome"] == "forced"

    run(scenario())


def test_in_flight_request_blocks_clean_drain_until_it_ends():
    async def scenario():
        coordinator = make_coordinator()
        await coordinator.start()
        coordinator.begin_request()
        coordinator.begin_shutdown()
        await asyncio.sleep(0.15)  # past propagation, request holds
        assert coordinator.phase == PHASE_DRAINING
        assert coordinator.pending == 1
        coordinator.end_request()
        stats = await coordinator.wait_stopped()
        assert stats["outcome"] == "clean"
        assert stats["in_flight_at_force"] == 0

    run(scenario())


def test_in_flight_request_past_bound_is_counted_not_claimed():
    async def scenario():
        coordinator = make_coordinator(drain_timeout_seconds=0.15)
        await coordinator.start()
        coordinator.begin_request()
        coordinator.begin_shutdown()
        stats = await coordinator.wait_stopped()
        assert stats["outcome"] == "timeout"
        assert stats["in_flight_at_force"] == 1
        coordinator.end_request()

    run(scenario())


def test_queue_capacity_bounds_accepted_work_while_running():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, queue_capacity=2, max_tracked_jobs=16
        )
        # Workers not started: everything stays queued.
        coordinator.submit(label="a", duration_seconds=1)
        coordinator.submit(label="b", duration_seconds=1)
        try:
            coordinator.submit(label="c", duration_seconds=1)
        except WorkRefusedError as exc:
            assert exc.reason == "queue_full"
        else:
            raise AssertionError("queue grew past its bound")
        assert coordinator.stats()["refused_by_phase"] == {
            "queue_full": 1
        }
        await coordinator.aclose()

    run(scenario())


def test_bad_job_input_rejected():
    async def scenario():
        coordinator = make_coordinator()
        for kwargs in (
            {"label": "x" * 201},
            {"duration_seconds": -1},
            {"duration_seconds": 99999},
            {"job_id": "bad id!"},
        ):
            try:
                coordinator.submit(**kwargs)
            except ValueError:
                continue
            raise AssertionError(f"accepted bad job {kwargs}")
        coordinator.submit(job_id="job-a", duration_seconds=0)
        try:
            coordinator.submit(job_id="job-a", duration_seconds=0)
        except ValueError:
            pass
        else:
            raise AssertionError("duplicate job_id accepted")
        await coordinator.aclose()

    run(scenario())


def test_event_log_records_sequence_in_order():
    async def scenario():
        coordinator = make_coordinator(workers=1)
        await coordinator.start()
        coordinator.submit(label="work", duration_seconds=0.05)
        coordinator.begin_shutdown(reason="SIGTERM")
        stats = await coordinator.wait_stopped()
        names = [event["event"] for event in stats["events"]]
        assert names == [
            "started",
            "readiness_off",
            "refusing_new_work",
            "stopped",
        ]
        assert "outcome=clean" in stats["events"][-1]["detail"]
        assert stats["reason"] == "SIGTERM"

    run(scenario())


def test_signal_handlers_wire_first_drain_second_force():
    async def scenario():
        coordinator = make_coordinator(
            workers=1, readiness_propagation_seconds=30
        )
        await coordinator.start()
        coordinator.submit(label="work", duration_seconds=30)

        class FakeLoop:
            def __init__(self):
                self.handlers = {}

            def add_signal_handler(self, sig, callback):
                self.handlers[sig] = callback

        fake = FakeLoop()
        installed = install_signal_handlers(coordinator, loop=fake)
        assert set(installed) == {signal.SIGTERM, signal.SIGINT}
        fake.handlers[signal.SIGTERM]()  # first signal: drain
        assert coordinator.phase == PHASE_PROPAGATING
        assert coordinator.reason == "SIGTERM"
        fake.handlers[signal.SIGINT]()  # second signal: force
        stats = await asyncio.wait_for(
            coordinator.wait_stopped(), timeout=2
        )
        assert stats["outcome"] == "forced"

    run(scenario())


def test_begin_shutdown_after_stopped_is_a_no_op():
    async def scenario():
        coordinator = make_coordinator()
        await coordinator.start()
        coordinator.begin_shutdown()
        first = await coordinator.wait_stopped()
        again = coordinator.begin_shutdown()
        assert again["phase"] == PHASE_STOPPED
        assert again["outcome"] == first["outcome"] == "clean"

    run(scenario())


def test_endpoints_health_refusal_and_clean_outcome():
    with TestClient(app) as client:
        reset = client.post(
            "/reset?workers=1&propagation_ms=100"
            "&drain_timeout_ms=5000"
        )
        assert reset.status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.get("/health/live").status_code == 200
        for i in range(2):
            accepted = client.post(
                "/jobs",
                json={"label": f"report {i}", "duration_ms": 150},
            )
            assert accepted.status_code == 202
        shutdown = client.post("/shutdown")
        assert shutdown.status_code == 200
        assert shutdown.json()["phase"] == PHASE_PROPAGATING
        # Readiness fails at once; liveness holds.
        assert client.get("/health/ready").status_code == 503
        assert client.get("/health/live").status_code == 200
        # Past the propagation window new work is refused loudly.
        import time as _time

        _time.sleep(0.25)
        refused = client.post("/jobs", json={"label": "too late"})
        assert refused.status_code == 503
        assert refused.headers["Retry-After"]
        assert refused.headers["X-Shutdown-Phase"] == PHASE_DRAINING
        assert refused.headers["Connection"] == "close"
        refused_work = client.post("/work?duration_ms=1")
        assert refused_work.status_code == 503
        # Stats and job reads stay available through the drain.
        deadline = _time.monotonic() + 5
        stats = client.get("/stats").json()
        while stats["phase"] != PHASE_STOPPED:
            assert _time.monotonic() < deadline
            _time.sleep(0.05)
            stats = client.get("/stats").json()
        assert stats["outcome"] == "clean"
        assert stats["completed_during_shutdown"] == 2
        assert stats["refused_new_work"] == 2
        assert client.get("/health/live").status_code == 503
        # Reset is the demo-only way back to running.
        assert client.post("/reset").json()["phase"] == PHASE_RUNNING
        assert client.get("/health/ready").status_code == 200


def test_endpoint_bad_input_and_unknown_job():
    with TestClient(app) as client:
        client.post("/reset")
        bad = client.post("/jobs", json={"duration_ms": "soon"})
        assert bad.status_code == 400
        missing = client.get("/jobs/nope")
        assert missing.status_code == 404
        ok = client.post("/work?duration_ms=1")
        assert ok.status_code == 200
        assert ok.json()["done"] is True


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/59", app)
    with TestClient(hub) as client:
        assert client.post("/59/reset").status_code == 200
        assert client.get("/59/health/ready").status_code == 200
        accepted = client.post(
            "/59/jobs", json={"label": "mounted", "duration_ms": 10}
        )
        assert accepted.status_code == 202
        assert client.get("/59/stats").json()["accepted"] == 1
