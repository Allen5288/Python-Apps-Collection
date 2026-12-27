"""61 — Metrics and tracing basics: make the service
observable before you need to debug it at 2am.

Modules 47-60 harden the service and give it runtime
control: deadlines (47), retries (48), a circuit breaker
(49), bulkheads (50), hedged requests (51), coalescing
(52), adaptive limits (53), deadline-aware admission
(54), priority lanes (55), load shedding by tenant (56),
graceful degradation (57), backpressure (58), graceful
shutdown (59), and feature flags (60). Module 38 added a
request id and one JSON log line per request, and module
34 timed individual routes. What is still missing is the
aggregate picture: how many requests, how many errors,
how slow — per route, over time, in a form a dashboard
and an alert can use — plus a way to follow one request
across the downstream calls it makes. That is metrics
and tracing, the two signals that sit next to logs.

The demo is a small orders service. ``GET
/orders/{order_id}`` does two simulated downstream steps
(a database read and a pricing call) as child spans;
``delay_ms`` and ``fail`` query parameters make latency
and errors reproducible. A pure-ASGI middleware records
every request into a metrics registry and starts a
server span. ``GET /metrics`` serves Prometheus text
exposition, ``GET /stats`` serves the same picture as
JSON with derived RED numbers, and ``GET /traces``
shows the spans recorded for recent requests. Everything
is standard library only — no metrics or tracing SDK —
so the mechanics stay visible; the shapes (labelled
series, cumulative histogram buckets, W3C
``traceparent``) are the ones real systems use, so
swapping in a client library later changes the plumbing,
not the design.

(a) **RED: rate, errors, duration — per route, from
three metric types.** For every route template this
module records a counter of requests labelled by method
and status class (``2xx`` / ``4xx`` / ``5xx``), a
histogram of request durations, and a gauge of requests
currently in flight. From those, RED falls out: rate is
requests per second over a rolling window (kept here as
per-minute counts for the last hour, so the rate is
recent, not a lifetime average that hides a spike),
errors is the share of 5xx responses (4xx is usually
the caller's fault and gets its own class so a scanner
probing bad URLs does not page you), and duration is
read from the histogram as estimated p50 / p95 / p99.
Counters only ever go up and reset on restart — that is
fine, because the scraper computes rates from the
increase and treats a reset as a restart. A gauge goes
up and down (in-flight requests). A histogram counts
observations into buckets. Picking the wrong type is
the classic first mistake: a gauge for "total requests"
loses the rate, and a counter for "queue depth" can
never come back down.

(b) **A histogram is buckets, not percentiles — state
the buckets and know what the estimate cannot say.**
Durations here land in cumulative buckets with stated
upper bounds (5ms, 10ms, 25ms, ... 5s, plus ``+Inf``):
each bucket counts every observation at or below its
bound, which is the Prometheus convention and what
makes histograms aggregatable across replicas — you can
add bucket counts from ten instances and estimate a
fleet-wide p95, something pre-computed per-instance
percentiles (summaries) can never do. The price is
resolution: a p95 estimate interpolates inside one
bucket, so it is only as sharp as the bucket width
where your traffic actually sits. Buckets must therefore
bracket the latencies you care about — if your SLO is
"p95 under 300ms", a bucket edge at 250ms and 500ms
cannot tell you whether you are meeting it; put an edge
at 300ms. The sum and count are kept alongside, so the
mean is exact even though quantiles are estimates. This
module's ``/stats`` labels its quantiles ``_estimate``
for exactly that reason, and returns ``None`` rather
than inventing a number when there are no observations.

(c) **Cardinality is the budget: labels are for
dimensions with few values, never for identifiers.**
Every distinct combination of label values is a separate
time series stored, scraped, and queried. ``route``,
``method``, and ``status_class`` have a handful of
values each, so the series count stays small and known.
Labelling by raw path (``/orders/12345``), user id,
tenant id, or request id mints a new series per value,
forever — that is how a metrics system falls over, and
it usually happens during the incident you needed it
for. Two guards here enforce the budget instead of
hoping: requests are labelled with the matched route
*template* (``/orders/{order_id}``), with unmatched
paths collapsing into one ``__unmatched__`` series, and
the registry caps the number of series per metric —
past the cap, new label combinations fold into a single
``__overflow__`` series and a dropped-series counter
increments, so the loss is visible rather than silent.
High-cardinality questions ("which user, which order")
belong in logs and traces, which are built for them;
metrics answer "how many, how often, how slow" in
aggregate. The trace id is the bridge between the two.

(d) **Tracing follows one request: trace id, span id,
parent id, propagated on every downstream call.** A
trace is a tree of spans — one server span for the
incoming request, child spans for the database read,
the pricing call, and so on — sharing one 128-bit trace
id, each span with its own 64-bit span id and a pointer
to its parent. Context crosses process boundaries in
the W3C ``traceparent`` header
(``00-<trace id>-<span id>-<flags>``): the caller sends
its current span, the callee starts its server span as
a child of that span, and the tree reassembles across
services. This module parses and validates inbound
``traceparent`` strictly (version, hex widths, all-zero
ids rejected) and starts a fresh trace when the header
is absent or malformed — a broken header from a caller
must never break the request, but it is counted in
``/stats`` so the breakage is visible. Every response
carries ``traceparent`` and ``X-Trace-Id`` headers, so a
user reporting a slow request can hand you the id that
finds its spans and its log lines. Span names are
low-cardinality too (``GET /orders/{order_id}``,
``db.read_order``), never the raw path with ids in it;
ids go in span attributes, which are not indexed the
way metric labels are.

(e) **Sampling decides what you keep, and the decision
must be consistent across the whole trace.** Recording
every span of every request is real cost — CPU, memory,
export bandwidth — so production systems sample: keep
the full trace for a stated fraction of requests. The
decision is made once, at the trace root, and carried
in the ``traceparent`` flags byte (``01`` = sampled),
so every downstream service honours the same decision
and you never keep half a trace. Here the root decision
is deterministic on the trace id (a hash of the id
against the configured rate), so the same trace id
always gets the same answer even if the root is
recomputed; an inbound sampled flag always wins over
the local rate, because the caller already decided.
Errors are the exception worth paying for: many systems
add tail sampling (decide after the trace completes,
keep anything with an error or extreme latency), which
needs a collector buffering traces — this module keeps
it simple and honest: head sampling only, spans in a
bounded in-memory ring buffer, and the sampling rate
and dropped-span count visible in ``/stats``. A sampled
-out request is still counted in metrics; metrics are
never sampled, which is precisely why alerts fire on
metrics and debugging starts from traces.

(f) **Exposition is a contract: stable names, units in
the name, help text, and an endpoint that does not
observe itself.** ``/metrics`` serves the Prometheus
text format: ``# HELP`` and ``# TYPE`` lines, one line
per series, label values escaped, histogram buckets as
``_bucket{le="..."}`` plus ``_sum`` and ``_count``.
Metric names carry their unit (``_seconds``,
``_total`` for counters) because a dashboard built on
``request_duration`` will eventually be read as
milliseconds by someone. Names and labels are an API:
renaming one breaks every dashboard and alert that
references it, so they change deliberately, not
casually. The scrape endpoint itself, and ``/health``,
are excluded from the request metrics — otherwise the
scraper's own polling becomes your busiest "route" and
a health check every second drowns the error ratio.
They are still traced if a caller sends context, and
the exclusion list is stated in one place. Finally,
metrics and traces answer different questions and
neither replaces logs (module 38) or probes (module
41): metrics say *something is wrong and since when*,
a trace says *where this request spent its time*, and
logs say *what exactly happened*. Alert on the first,
debug with the other two, joined by the trace id.

When to use this: any service that other people or
systems depend on — RED metrics per route and a
``/metrics`` endpoint are table stakes, and trace
context propagation is cheap to add early and painful
to retrofit across services. When not to: do not
hand-roll this in production instead of a maintained
client library and collector (this module is for
learning the mechanics), do not label metrics with
identifiers to avoid writing a log query, and do not
sample at 100% forever just because it fits today —
decide the rate from the span volume you can afford.

Honest limits: all state lives in one process. Metrics
reset on restart (normal for counters; the scraper
handles it) and are per-replica until scraped and
aggregated centrally. Spans sit in a bounded ring
buffer and vanish on restart; there is no exporter, no
collector, and no tail sampling. The downstream calls
are simulated sleeps, not real network calls, so span
timings show shape, not real dependency behaviour.
Quantiles are bucket-interpolated estimates. The
``/stats``, ``/traces``, and ``/reset`` endpoints are
demo controls with no authentication; in production
``/metrics`` is usually network-restricted to the
scraper, because label values can leak route structure.

Run:
    fastapi dev 61_metrics_tracing.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /61/, /61/orders/{id}, /61/metrics, /61/stats,
    # /61/traces, /61/reset.

Try:
    # A few orders: one normal, one slow, one failing.
    curl -i http://127.0.0.1:8000/orders/42
    curl 'http://127.0.0.1:8000/orders/42?delay_ms=250'
    curl -i 'http://127.0.0.1:8000/orders/42?fail=pricing'
    # Continue a trace from a caller:
    curl -i http://127.0.0.1:8000/orders/7 \
      -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01'
    # The three views of the same traffic:
    curl http://127.0.0.1:8000/metrics
    curl http://127.0.0.1:8000/stats
    curl http://127.0.0.1:8000/traces

Try the docs page, then the tests:
pytest 61_metrics_tracing.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="61 — Metrics and Tracing")

# Stated histogram bucket bounds, in seconds. Cumulative:
# bucket le="0.25" counts every observation <= 0.25s.
# Edges bracket the demo's simulated latencies (a few ms
# normally, delay_ms up to 2000) so p95 lands in a bucket
# narrow enough to mean something. A real service puts an
# edge at its SLO threshold.
DEFAULT_BUCKETS = (
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0,
)

UNMATCHED_ROUTE = "__unmatched__"
OVERFLOW_ROUTE = "__overflow__"

# Paths excluded from request metrics: the scraper and the
# health checker must not become the busiest "routes".
# Compared against the path inside this app, so the hub
# mount prefix never leaks into the check.
METRICS_EXCLUDED_PATHS = frozenset({"/metrics", "/health"})

_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")

# Label keys allowed on request metrics. Anything else —
# user_id, tenant_id, order_id — is refused at record
# time, because one unbounded label value set is all it
# takes to explode the series count.
ALLOWED_LABEL_KEYS = frozenset({"route", "method", "status_class"})


# -- trace context -------------------------------------------------


def new_trace_id() -> str:
    """Random 128-bit trace id as 32 lowercase hex chars.

    All-zero is invalid in W3C Trace Context, so re-roll
    in the (astronomically unlikely) zero case.
    """
    while True:
        value = secrets.token_hex(16)
        if value != "0" * 32:
            return value


def new_span_id() -> str:
    """Random 64-bit span id as 16 lowercase hex chars."""
    while True:
        value = secrets.token_hex(8)
        if value != "0" * 16:
            return value


@dataclass(frozen=True)
class SpanContext:
    """The part of a span that propagates downstream."""

    trace_id: str
    span_id: str
    sampled: bool = True

    def __post_init__(self) -> None:
        if not _TRACE_ID_RE.match(self.trace_id) or (
            self.trace_id == "0" * 32
        ):
            raise ValueError(f"bad trace id: {self.trace_id!r}")
        if not _SPAN_ID_RE.match(self.span_id) or (
            self.span_id == "0" * 16
        ):
            raise ValueError(f"bad span id: {self.span_id!r}")

    def to_traceparent(self) -> str:
        flags = "01" if self.sampled else "00"
        return f"00-{self.trace_id}-{self.span_id}-{flags}"


def parse_traceparent(header: str | None) -> SpanContext | None:
    """Parse a W3C ``traceparent`` header, or return None.

    Strict on shape — version ``00``, 32-hex trace id,
    16-hex span id, 2-hex flags, no all-zero ids — because
    silently accepting a near-miss format produces traces
    that never join up. Callers treat None as "start a
    fresh trace", never as a request error.
    """
    if not header:
        return None
    parts = header.strip().lower().split("-")
    if len(parts) != 4:
        return None
    version, trace_id, span_id, flags = parts
    if version != "00":
        return None
    if not re.fullmatch(r"[0-9a-f]{2}", flags):
        return None
    try:
        return SpanContext(
            trace_id=trace_id,
            span_id=span_id,
            sampled=bool(int(flags, 16) & 0x01),
        )
    except ValueError:
        return None


def sampling_decision(trace_id: str, rate: float) -> bool:
    """Deterministic head-sampling decision for a trace id.

    Hashing the trace id (never the salted built-in
    ``hash()``) means the same trace always gets the same
    answer, and raising the rate only ever adds traces —
    the same monotonicity trick as module 60's rollout
    buckets, applied to traces.
    """
    if not 0.0 <= rate <= 1.0:
        raise ValueError(f"sample rate out of range: {rate}")
    if rate == 0.0:
        return False
    if rate == 1.0:
        return True
    digest = hashlib.sha256(trace_id.encode("ascii")).digest()
    bucket = int.from_bytes(digest[:8], "big") % 10_000
    return bucket < rate * 10_000


@dataclass
class Span:
    """One timed unit of work inside a trace."""

    name: str
    context: SpanContext
    parent_span_id: str | None
    start_ns: int
    end_ns: int | None = None
    status: str = "ok"  # ok | error
    attributes: dict[str, str] = field(default_factory=dict)
    events: list[str] = field(default_factory=list)

    @property
    def duration_ms(self) -> float | None:
        if self.end_ns is None:
            return None
        return (self.end_ns - self.start_ns) / 1_000_000

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "trace_id": self.context.trace_id,
            "span_id": self.context.span_id,
            "parent_span_id": self.parent_span_id,
            "sampled": self.context.sampled,
            "status": self.status,
            "duration_ms": (
                round(self.duration_ms, 3)
                if self.duration_ms is not None
                else None
            ),
            "attributes": dict(self.attributes),
            "events": list(self.events),
        }


class SpanStore:
    """Bounded ring buffer of finished, sampled spans.

    Bounded on purpose: an unbounded in-memory trace store
    is a memory leak with extra steps. When full, the
    oldest span is dropped and the drop is counted.
    """

    def __init__(self, capacity: int = 512) -> None:
        if capacity < 1:
            raise ValueError("span store capacity must be >= 1")
        self.capacity = capacity
        self._spans: deque[Span] = deque()
        self.dropped = 0
        self._lock = threading.Lock()

    def add(self, span: Span) -> None:
        with self._lock:
            if len(self._spans) >= self.capacity:
                self._spans.popleft()
                self.dropped += 1
            self._spans.append(span)

    def recent(self, limit: int = 50) -> list[Span]:
        with self._lock:
            return list(self._spans)[-limit:]

    def traces(self, limit: int = 20) -> list[dict]:
        """Recent spans grouped by trace, newest trace first."""
        grouped: dict[str, list[Span]] = {}
        order: list[str] = []
        for span in self.recent(limit=10_000):
            tid = span.context.trace_id
            if tid not in grouped:
                grouped[tid] = []
                order.append(tid)
            grouped[tid].append(span)
        result = []
        for tid in reversed(order[-limit:]):
            spans = grouped[tid]
            result.append(
                {
                    "trace_id": tid,
                    "span_count": len(spans),
                    "has_error": any(
                        s.status == "error" for s in spans
                    ),
                    "spans": [s.as_dict() for s in spans],
                }
            )
        return result

    def reset(self) -> None:
        with self._lock:
            self._spans.clear()
            self.dropped = 0


# The span currently executing in this task/request.
# ContextVar, not a global: concurrent requests must not
# see each other's spans (same pattern as module 38's
# per-request logger).
_current_span: ContextVar[Span | None] = ContextVar(
    "current_span", default=None
)


def current_context() -> SpanContext | None:
    span = _current_span.get()
    return span.context if span is not None else None


def downstream_headers() -> dict[str, str]:
    """Headers to send on a downstream call from here.

    This is the whole propagation contract: the callee
    parses ``traceparent`` and parents its server span to
    the span named in it, so the tree joins across the
    network hop. Empty when called outside a span.
    """
    context = current_context()
    if context is None:
        return {}
    return {
        "traceparent": context.to_traceparent(),
        "x-trace-id": context.trace_id,
    }


# -- metrics registry ----------------------------------------------


def status_class(status: int) -> str:
    """``2xx`` / ``4xx`` / ``5xx`` — few values, on purpose.

    Labelling by exact status code is also defensible
    (bounded by the HTTP spec), but the class is what
    alerts use, and fewer series is the safer default.
    """
    return f"{status // 100}xx"


@dataclass
class Histogram:
    """Cumulative-bucket histogram with sum and count."""

    buckets: tuple[float, ...] = DEFAULT_BUCKETS
    counts: list[int] = field(default_factory=list)
    total: float = 0.0
    observations: int = 0

    def __post_init__(self) -> None:
        if list(self.buckets) != sorted(self.buckets) or any(
            b <= 0 for b in self.buckets
        ):
            raise ValueError("buckets must be positive, ascending")
        if not self.counts:
            self.counts = [0] * len(self.buckets)

    def observe(self, value: float) -> None:
        if value < 0:
            raise ValueError("duration cannot be negative")
        self.observations += 1
        self.total += value
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                self.counts[index] += 1

    def quantile_estimate(self, q: float) -> float | None:
        """Bucket-interpolated quantile, or None if empty.

        Linear interpolation inside the bucket where the
        q-th observation falls. Honest about resolution:
        the answer can never be sharper than that bucket's
        width, and observations past the last finite bound
        report the last bound (the ``+Inf`` bucket has no
        width to interpolate in).
        """
        if not 0.0 < q <= 1.0:
            raise ValueError(f"quantile out of range: {q}")
        if self.observations == 0:
            return None
        target = q * self.observations
        previous_count = 0
        previous_bound = 0.0
        for bound, count in zip(self.buckets, self.counts):
            if count >= target:
                in_bucket = count - previous_count
                if in_bucket == 0:
                    return bound
                fraction = (target - previous_count) / in_bucket
                return previous_bound + fraction * (
                    bound - previous_bound
                )
            previous_count = count
            previous_bound = bound
        return self.buckets[-1]

    @property
    def mean(self) -> float | None:
        if self.observations == 0:
            return None
        return self.total / self.observations


def _check_labels(labels: dict[str, str]) -> None:
    for key in labels:
        if not _LABEL_NAME_RE.match(key):
            raise ValueError(f"bad label name: {key!r}")
        if key not in ALLOWED_LABEL_KEYS:
            raise ValueError(
                f"label {key!r} is not allowed on request "
                "metrics; identifiers belong in logs/traces, "
                "not metric labels"
            )


def _escape_label_value(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
    )


def _format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    inner = ",".join(
        f'{key}="{_escape_label_value(labels[key])}"'
        for key in sorted(labels)
    )
    return "{" + inner + "}"


class MetricsRegistry:
    """RED metrics for one process, with a cardinality cap.

    Series are keyed by (route, method, status_class) for
    the counter and (route, method) for the histogram.
    Once ``max_series`` distinct routes are tracked, new
    routes fold into ``__overflow__`` and the fold is
    counted — the cap is a guard rail against a labelling
    bug, and hitting it must be visible, not silent.
    """

    def __init__(
        self,
        max_series: int = 100,
        buckets: tuple[float, ...] = DEFAULT_BUCKETS,
        clock=time.monotonic,
        wall_clock=time.time,
    ) -> None:
        if max_series < 1:
            raise ValueError("max_series must be >= 1")
        self.max_series = max_series
        self.buckets = buckets
        self._clock = clock
        self._wall = wall_clock
        # RLock: stats() holds the lock while deriving the
        # rolling rate, which takes it again.
        self._lock = threading.RLock()
        self.started_at = wall_clock()
        # (route, method, status_class) -> count
        self.requests: dict[tuple[str, str, str], int] = {}
        # (route, method) -> histogram
        self.durations: dict[tuple[str, str], Histogram] = {}
        self._routes: set[str] = set()
        self.in_flight = 0
        self.in_flight_peak = 0
        self.overflowed_requests = 0
        self.bad_traceparent = 0
        self.unsampled_traces = 0
        # Rolling rate: per-minute request counts, last hour.
        # Key is epoch minute; old minutes pruned on record.
        self._minute_counts: dict[int, int] = {}

    # -- recording ------------------------------------------------

    def _admit_route(self, route: str) -> str:
        """Route template, or overflow once the cap is hit."""
        if route in self._routes:
            return route
        if len(self._routes) >= self.max_series:
            self.overflowed_requests += 1
            return OVERFLOW_ROUTE
        self._routes.add(route)
        return route

    def request_started(self) -> None:
        with self._lock:
            self.in_flight += 1
            self.in_flight_peak = max(
                self.in_flight_peak, self.in_flight
            )

    def request_finished(self) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)

    def record_request(
        self,
        route: str,
        method: str,
        status: int,
        duration_seconds: float,
        labels: dict[str, str] | None = None,
    ) -> None:
        """Record one finished request into counter+histogram."""
        if labels:
            _check_labels(labels)
        method = method.upper()
        with self._lock:
            admitted = self._admit_route(route)
            key = (admitted, method, status_class(status))
            self.requests[key] = self.requests.get(key, 0) + 1
            hist_key = (admitted, method)
            histogram = self.durations.get(hist_key)
            if histogram is None:
                histogram = Histogram(buckets=self.buckets)
                self.durations[hist_key] = histogram
            histogram.observe(duration_seconds)
            minute = int(self._wall() // 60)
            self._minute_counts[minute] = (
                self._minute_counts.get(minute, 0) + 1
            )
            cutoff = minute - 60
            for old in [m for m in self._minute_counts
                        if m < cutoff]:
                del self._minute_counts[old]

    def note_bad_traceparent(self) -> None:
        with self._lock:
            self.bad_traceparent += 1

    def note_unsampled_trace(self) -> None:
        with self._lock:
            self.unsampled_traces += 1

    # -- derived RED numbers --------------------------------------

    def rate_per_second(self, window_minutes: int = 5) -> float:
        """Recent request rate from the per-minute ring.

        A rolling window, not a lifetime average: after a
        quiet hour, a spike must show up as a spike.
        """
        if window_minutes < 1:
            raise ValueError("window_minutes must be >= 1")
        now_minute = int(self._wall() // 60)
        with self._lock:
            total = sum(
                count
                for minute, count in self._minute_counts.items()
                if now_minute - window_minutes < minute
                <= now_minute
            )
        return total / (window_minutes * 60)

    def stats(self, sample_rate: float) -> dict:
        with self._lock:
            routes: dict[str, dict] = {}
            for (route, method, sclass), count in sorted(
                self.requests.items()
            ):
                entry = routes.setdefault(
                    route,
                    {
                        "requests": 0,
                        "errors_5xx": 0,
                        "client_errors_4xx": 0,
                        "by_method_status_class": {},
                    },
                )
                entry["requests"] += count
                if sclass == "5xx":
                    entry["errors_5xx"] += count
                elif sclass == "4xx":
                    entry["client_errors_4xx"] += count
                entry["by_method_status_class"][
                    f"{method} {sclass}"
                ] = count
            for (route, method), histogram in sorted(
                self.durations.items()
            ):
                entry = routes.setdefault(route, {"requests": 0})
                duration = entry.setdefault("duration_seconds", {})
                duration[method] = {
                    "count": histogram.observations,
                    "mean": (
                        round(histogram.mean, 6)
                        if histogram.mean is not None
                        else None
                    ),
                    "p50_estimate": _round_or_none(
                        histogram.quantile_estimate(0.50)
                    ),
                    "p95_estimate": _round_or_none(
                        histogram.quantile_estimate(0.95)
                    ),
                    "p99_estimate": _round_or_none(
                        histogram.quantile_estimate(0.99)
                    ),
                    "buckets": [
                        {"le": bound, "count": count}
                        for bound, count in zip(
                            histogram.buckets, histogram.counts
                        )
                    ]
                    + [
                        {
                            "le": "+Inf",
                            "count": histogram.observations,
                        }
                    ],
                }
            total_requests = sum(
                entry["requests"] for entry in routes.values()
            )
            total_errors = sum(
                entry.get("errors_5xx", 0)
                for entry in routes.values()
            )
            for entry in routes.values():
                entry["error_ratio_5xx"] = (
                    round(entry.get("errors_5xx", 0)
                          / entry["requests"], 6)
                    if entry["requests"]
                    else None
                )
            return {
                "started_at_epoch": round(self.started_at, 3),
                "uptime_seconds": round(
                    self._wall() - self.started_at, 3
                ),
                "total_requests": total_requests,
                "total_errors_5xx": total_errors,
                "error_ratio_5xx": (
                    round(total_errors / total_requests, 6)
                    if total_requests
                    else None
                ),
                "rate_per_second_last_5m": round(
                    self.rate_per_second(5), 6
                ),
                "in_flight": self.in_flight,
                "in_flight_peak": self.in_flight_peak,
                "tracked_routes": sorted(self._routes),
                "max_series": self.max_series,
                "overflowed_requests": self.overflowed_requests,
                "bad_traceparent_headers": self.bad_traceparent,
                "trace_sample_rate": sample_rate,
                "unsampled_traces": self.unsampled_traces,
                "routes": routes,
            }

    # -- Prometheus text exposition -------------------------------

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            lines.append(
                "# HELP http_requests_total Total HTTP requests "
                "by route template, method and status class."
            )
            lines.append("# TYPE http_requests_total counter")
            for (route, method, sclass), count in sorted(
                self.requests.items()
            ):
                labels = _format_labels(
                    {
                        "route": route,
                        "method": method,
                        "status_class": sclass,
                    }
                )
                lines.append(
                    f"http_requests_total{labels} {count}"
                )
            lines.append(
                "# HELP http_request_duration_seconds HTTP "
                "request duration histogram by route template "
                "and method."
            )
            lines.append(
                "# TYPE http_request_duration_seconds histogram"
            )
            for (route, method), histogram in sorted(
                self.durations.items()
            ):
                for bound, count in zip(
                    histogram.buckets, histogram.counts
                ):
                    labels = _format_labels(
                        {
                            "route": route,
                            "method": method,
                            "le": _format_bound(bound),
                        }
                    )
                    lines.append(
                        "http_request_duration_seconds_bucket"
                        f"{labels} {count}"
                    )
                labels = _format_labels(
                    {
                        "route": route,
                        "method": method,
                        "le": "+Inf",
                    }
                )
                lines.append(
                    "http_request_duration_seconds_bucket"
                    f"{labels} {histogram.observations}"
                )
                base = _format_labels(
                    {"route": route, "method": method}
                )
                lines.append(
                    "http_request_duration_seconds_sum"
                    f"{base} {histogram.total:.6f}"
                )
                lines.append(
                    "http_request_duration_seconds_count"
                    f"{base} {histogram.observations}"
                )
            lines.append(
                "# HELP http_requests_in_flight HTTP requests "
                "currently being handled."
            )
            lines.append("# TYPE http_requests_in_flight gauge")
            lines.append(
                f"http_requests_in_flight {self.in_flight}"
            )
            lines.append(
                "# HELP metrics_overflowed_requests_total "
                "Requests folded into the overflow series by "
                "the cardinality cap."
            )
            lines.append(
                "# TYPE metrics_overflowed_requests_total counter"
            )
            lines.append(
                "metrics_overflowed_requests_total "
                f"{self.overflowed_requests}"
            )
            lines.append(
                "# HELP traceparent_rejected_total Inbound "
                "traceparent headers that failed validation."
            )
            lines.append(
                "# TYPE traceparent_rejected_total counter"
            )
            lines.append(
                f"traceparent_rejected_total {self.bad_traceparent}"
            )
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()
            self.durations.clear()
            self._routes.clear()
            self.in_flight = 0
            self.in_flight_peak = 0
            self.overflowed_requests = 0
            self.bad_traceparent = 0
            self.unsampled_traces = 0
            self._minute_counts.clear()
            self.started_at = self._wall()


def _round_or_none(value: float | None) -> float | None:
    return round(value, 6) if value is not None else None


def _format_bound(bound: float) -> str:
    return ("%g" % bound)


# -- config --------------------------------------------------------


@dataclass(frozen=True)
class ObservabilityConfig:
    sample_rate: float = 1.0
    max_series: int = 100
    span_capacity: int = 512


def parse_config(env: dict[str, str]) -> ObservabilityConfig:
    """Strict env parsing: a typo raises, never guesses.

    Same stance as module 60's flag config — a silently
    ignored ``TRACE_SAMPLE_RATE=0.1`` typo means either no
    traces during the incident or 100% sampling cost, and
    both are worse than a failed start.
    """
    sample_rate = 1.0
    if "TRACE_SAMPLE_RATE" in env:
        raw = env["TRACE_SAMPLE_RATE"]
        try:
            sample_rate = float(raw)
        except ValueError:
            raise ValueError(
                f"TRACE_SAMPLE_RATE is not a number: {raw!r}"
            ) from None
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError(
                f"TRACE_SAMPLE_RATE out of range 0..1: {raw!r}"
            )
    max_series = 100
    if "METRICS_MAX_SERIES" in env:
        raw = env["METRICS_MAX_SERIES"]
        try:
            max_series = int(raw)
        except ValueError:
            raise ValueError(
                f"METRICS_MAX_SERIES is not an integer: {raw!r}"
            ) from None
        if max_series < 1:
            raise ValueError("METRICS_MAX_SERIES must be >= 1")
    span_capacity = 512
    if "TRACE_SPAN_CAPACITY" in env:
        raw = env["TRACE_SPAN_CAPACITY"]
        try:
            span_capacity = int(raw)
        except ValueError:
            raise ValueError(
                f"TRACE_SPAN_CAPACITY is not an integer: {raw!r}"
            ) from None
        if span_capacity < 1:
            raise ValueError("TRACE_SPAN_CAPACITY must be >= 1")
    return ObservabilityConfig(
        sample_rate=sample_rate,
        max_series=max_series,
        span_capacity=span_capacity,
    )


# -- tracer --------------------------------------------------------


class Tracer:
    """Starts spans, honours sampling, stores sampled spans."""

    def __init__(
        self,
        store: SpanStore,
        sample_rate: float = 1.0,
        registry: MetricsRegistry | None = None,
    ) -> None:
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError("sample_rate out of range 0..1")
        self.store = store
        self.sample_rate = sample_rate
        self.registry = registry

    def start_server_span(
        self, name: str, inbound: SpanContext | None
    ) -> Span:
        """Server span: child of inbound context, or a root.

        An inbound sampled flag always wins — the caller
        already made the head-sampling decision for the
        whole trace. Only a root applies the local rate.
        """
        if inbound is not None:
            context = SpanContext(
                trace_id=inbound.trace_id,
                span_id=new_span_id(),
                sampled=inbound.sampled,
            )
            parent = inbound.span_id
        else:
            trace_id = new_trace_id()
            context = SpanContext(
                trace_id=trace_id,
                span_id=new_span_id(),
                sampled=sampling_decision(
                    trace_id, self.sample_rate
                ),
            )
            parent = None
        if not context.sampled and self.registry is not None:
            self.registry.note_unsampled_trace()
        return Span(
            name=name,
            context=context,
            parent_span_id=parent,
            start_ns=time.perf_counter_ns(),
        )

    @contextmanager
    def span(self, name: str, **attributes: str):
        """Child span of the current span, timed, error-aware.

        Unsampled spans still propagate context (children
        and downstream calls keep the trace id); they are
        just not stored. An exception marks the span as
        error and re-raises — tracing must never swallow
        the failure it exists to explain.
        """
        parent = _current_span.get()
        if parent is None:
            trace_id = new_trace_id()
            context = SpanContext(
                trace_id=trace_id,
                span_id=new_span_id(),
                sampled=sampling_decision(
                    trace_id, self.sample_rate
                ),
            )
            parent_id = None
        else:
            context = SpanContext(
                trace_id=parent.context.trace_id,
                span_id=new_span_id(),
                sampled=parent.context.sampled,
            )
            parent_id = parent.context.span_id
        span = Span(
            name=name,
            context=context,
            parent_span_id=parent_id,
            start_ns=time.perf_counter_ns(),
            attributes={k: str(v) for k, v in attributes.items()},
        )
        token = _current_span.set(span)
        try:
            yield span
        except BaseException as exc:
            span.status = "error"
            span.events.append(
                f"exception:{type(exc).__name__}"
            )
            raise
        finally:
            span.end_ns = time.perf_counter_ns()
            _current_span.reset(token)
            if span.context.sampled:
                self.store.add(span)

    def finish(self, span: Span) -> None:
        span.end_ns = time.perf_counter_ns()
        if span.context.sampled:
            self.store.add(span)


config = parse_config(dict(os.environ))
registry = MetricsRegistry(max_series=config.max_series)
span_store = SpanStore(capacity=config.span_capacity)
tracer = Tracer(
    span_store,
    sample_rate=config.sample_rate,
    registry=registry,
)


# -- middleware ----------------------------------------------------
#
# Pure ASGI, like modules 42 and 47: it sees the status on
# http.response.start, reads the matched route template
# from scope after routing has run, and records even when
# the handler raises (status 500) before re-raising.


class ObservabilityMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Path inside this app: root_path is the hub mount
        # prefix, so strip it before comparing exclusions
        # and before using the path anywhere (module 45's
        # mounted-app trap).
        path = scope.get("path", "")
        root_path = scope.get("root_path", "")
        inner_path = path
        if root_path and path.startswith(root_path):
            inner_path = path[len(root_path):] or "/"
        excluded = inner_path in METRICS_EXCLUDED_PATHS
        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        raw_traceparent = headers.get("traceparent")
        inbound = parse_traceparent(raw_traceparent)
        if raw_traceparent and inbound is None:
            # Broken caller header: count it, start fresh,
            # never fail the request over observability.
            registry.note_bad_traceparent()
        method = scope.get("method", "GET")
        # Provisional span name; renamed to the route
        # template once routing has matched (below).
        span = tracer.start_server_span(
            f"{method} {UNMATCHED_ROUTE}", inbound
        )
        span.attributes["http.method"] = method
        token = _current_span.set(span)
        if not excluded:
            registry.request_started()
        started = time.perf_counter()
        status = 500
        response_started = False

        async def send_wrapper(message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                extra = [
                    (
                        b"traceparent",
                        span.context.to_traceparent().encode(),
                    ),
                    (
                        b"x-trace-id",
                        span.context.trace_id.encode(),
                    ),
                ]
                message = dict(message)
                message["headers"] = list(
                    message.get("headers", [])
                ) + extra
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException as exc:
            span.status = "error"
            span.events.append(
                f"exception:{type(exc).__name__}"
            )
            if not response_started:
                status = 500
            raise
        finally:
            duration = time.perf_counter() - started
            route = scope.get("route")
            template = getattr(route, "path", None) or (
                UNMATCHED_ROUTE
            )
            span.name = f"{method} {template}"
            span.attributes["http.route"] = template
            span.attributes["http.status_code"] = str(status)
            if status >= 500:
                span.status = "error"
            _current_span.reset(token)
            tracer.finish(span)
            if not excluded:
                registry.request_finished()
                registry.record_request(
                    route=template,
                    method=method,
                    status=status,
                    duration_seconds=duration,
                )


app.add_middleware(ObservabilityMiddleware)


# -- demo service --------------------------------------------------
#
# A small orders service with two simulated downstream
# steps. delay_ms / fail make latency and errors
# reproducible from curl; both are capped so the demo
# cannot be turned into a slow-loris toy.


@app.get("/")
def index() -> dict:
    return {
        "module": "61 — Metrics and Tracing",
        "endpoints": [
            "/orders/{order_id}?delay_ms=&fail=db|pricing",
            "/metrics",
            "/stats",
            "/traces",
            "/health",
            "/reset",
        ],
        "trace_id": (
            current_context().trace_id
            if current_context()
            else None
        ),
    }


@app.get("/health")
def health() -> dict:
    # Excluded from request metrics on purpose: a checker
    # polling every second is not user traffic.
    return {"status": "ok"}


@app.get("/orders/{order_id}")
async def get_order(
    order_id: int,
    delay_ms: int = Query(default=0, ge=0, le=2000),
    fail: str | None = Query(default=None),
) -> dict:
    if fail not in (None, "db", "pricing"):
        return JSONResponse(
            status_code=400,
            content={
                "detail": "fail must be 'db' or 'pricing'"
            },
        )
    # Child span 1: the database read. The order id goes in
    # attributes (not indexed like a metric label), never
    # in the span name or a metric label.
    with tracer.span(
        "db.read_order", **{"order.id": str(order_id)}
    ) as db_span:
        await asyncio.sleep(0.002)
        if fail == "db":
            db_span.events.append("simulated_failure")
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "order store unavailable",
                    "trace_id": db_span.context.trace_id,
                },
            )
    # Child span 2: the pricing call. downstream_headers()
    # is what a real HTTP client would send; it is echoed
    # in the response so the propagation is visible.
    headers = downstream_headers()
    with tracer.span("pricing.quote") as pricing_span:
        pricing_span.attributes["downstream.traceparent"] = (
            headers.get("traceparent", "")
        )
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000)
        else:
            await asyncio.sleep(0.003)
        if fail == "pricing":
            pricing_span.events.append("simulated_failure")
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "pricing service unavailable",
                    "trace_id": pricing_span.context.trace_id,
                },
            )
    context = current_context()
    return {
        "order_id": order_id,
        "status": "confirmed",
        "total": "42.00",
        "currency": "AUD",
        "trace_id": context.trace_id if context else None,
        "downstream_headers": headers,
    }


@app.get("/metrics")
def metrics() -> PlainTextResponse:
    return PlainTextResponse(
        registry.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/stats")
def stats() -> dict:
    result = registry.stats(sample_rate=config.sample_rate)
    result["spans_stored"] = len(span_store.recent(10_000))
    result["spans_dropped"] = span_store.dropped
    result["span_capacity"] = span_store.capacity
    return result


@app.get("/traces")
def traces(limit: int = Query(default=20, ge=1, le=100)) -> dict:
    return {"traces": span_store.traces(limit=limit)}


@app.post("/reset")
def reset() -> dict:
    """Demo control: clear metrics and spans."""
    registry.reset()
    span_store.reset()
    return {"reset": True}


# -- tests ---------------------------------------------------------
#
# pytest 61_metrics_tracing.py -v


def make_registry(**kwargs) -> MetricsRegistry:
    return MetricsRegistry(**kwargs)


def test_traceparent_round_trip_and_validation():
    context = SpanContext(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="00f067aa0ba902b7",
        sampled=True,
    )
    header = context.to_traceparent()
    assert header == (
        "00-4bf92f3577b34da6a3ce929d0e0e4736"
        "-00f067aa0ba902b7-01"
    )
    assert parse_traceparent(header) == context
    unsampled = parse_traceparent(
        "00-4bf92f3577b34da6a3ce929d0e0e4736"
        "-00f067aa0ba902b7-00"
    )
    assert unsampled is not None and not unsampled.sampled
    # Malformed headers parse to None, never raise: a broken
    # caller header must not break the request.
    for bad in (
        None,
        "",
        "not-a-traceparent",
        "01-4bf92f3577b34da6a3ce929d0e0e4736"
        "-00f067aa0ba902b7-01",  # unknown version
        "00-xyz-00f067aa0ba902b7-01",
        "00-" + "0" * 32 + "-00f067aa0ba902b7-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-" + "0" * 16 + "-01",
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-zz",
    ):
        assert parse_traceparent(bad) is None, bad


def test_generated_ids_are_valid_and_unique():
    trace_ids = {new_trace_id() for _ in range(200)}
    span_ids = {new_span_id() for _ in range(200)}
    assert len(trace_ids) == 200
    assert len(span_ids) == 200
    for value in trace_ids:
        SpanContext(trace_id=value, span_id=new_span_id())


def test_sampling_is_deterministic_and_monotonic():
    ids = [new_trace_id() for _ in range(500)]
    assert not any(sampling_decision(i, 0.0) for i in ids)
    assert all(sampling_decision(i, 1.0) for i in ids)
    at_10 = {i for i in ids if sampling_decision(i, 0.10)}
    at_50 = {i for i in ids if sampling_decision(i, 0.50)}
    # Same id, same answer; widening only adds traces.
    assert at_10 <= at_50
    assert at_10 == {i for i in ids if sampling_decision(i, 0.10)}
    # Rate roughly honoured over many ids.
    many = [new_trace_id() for _ in range(4000)]
    kept = sum(sampling_decision(i, 0.25) for i in many)
    assert 800 < kept < 1200


def test_histogram_buckets_are_cumulative():
    histogram = Histogram(buckets=(0.01, 0.05, 0.1))
    for value in (0.005, 0.01, 0.03, 0.2):
        histogram.observe(value)
    # le=0.01: 0.005 and 0.01; le=0.05 adds 0.03;
    # le=0.1 unchanged; 0.2 only in +Inf (observations).
    assert histogram.counts == [2, 3, 3]
    assert histogram.observations == 4
    assert abs(histogram.total - 0.245) < 1e-9
    assert abs(histogram.mean - 0.06125) < 1e-9


def test_histogram_quantile_estimates_and_empty():
    empty = Histogram()
    assert empty.quantile_estimate(0.95) is None
    assert empty.mean is None
    histogram = Histogram(buckets=(0.01, 0.05, 0.1, 0.5))
    for _ in range(90):
        histogram.observe(0.008)
    for _ in range(10):
        histogram.observe(0.2)
    p50 = histogram.quantile_estimate(0.50)
    p95 = histogram.quantile_estimate(0.95)
    assert p50 is not None and p50 <= 0.01
    # p95 falls in the 0.1..0.5 bucket: interpolated,
    # never sharper than the bucket, never past its edge.
    assert p95 is not None and 0.1 < p95 <= 0.5
    # Past the last finite bound: report the bound, do not
    # invent resolution the buckets do not have.
    slow = Histogram(buckets=(0.01, 0.05))
    slow.observe(9.0)
    assert slow.quantile_estimate(0.99) == 0.05


def test_histogram_rejects_bad_buckets_and_values():
    for buckets in ((0.1, 0.05), (0.0, 0.1), (-1.0,)):
        try:
            Histogram(buckets=buckets)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {buckets}")
    try:
        Histogram().observe(-0.1)
    except ValueError:
        pass
    else:
        raise AssertionError("accepted negative duration")


def test_registry_records_red_by_route_template():
    reg = make_registry()
    reg.record_request("/orders/{order_id}", "GET", 200, 0.01)
    reg.record_request("/orders/{order_id}", "GET", 200, 0.02)
    reg.record_request("/orders/{order_id}", "GET", 502, 0.3)
    reg.record_request("/orders/{order_id}", "GET", 404, 0.005)
    stats = reg.stats(sample_rate=1.0)
    assert stats["total_requests"] == 4
    assert stats["total_errors_5xx"] == 1
    assert stats["error_ratio_5xx"] == 0.25
    route = stats["routes"]["/orders/{order_id}"]
    assert route["requests"] == 4
    assert route["errors_5xx"] == 1
    assert route["client_errors_4xx"] == 1
    assert route["by_method_status_class"] == {
        "GET 2xx": 2,
        "GET 4xx": 1,
        "GET 5xx": 1,
    }
    duration = route["duration_seconds"]["GET"]
    assert duration["count"] == 4
    assert duration["p50_estimate"] is not None


def test_cardinality_cap_folds_new_routes_into_overflow():
    reg = make_registry(max_series=2)
    reg.record_request("/a", "GET", 200, 0.01)
    reg.record_request("/b", "GET", 200, 0.01)
    # Third distinct route: over the cap.
    reg.record_request("/c/{id}", "GET", 200, 0.01)
    reg.record_request("/d/{id}", "GET", 500, 0.01)
    # Known routes keep recording under their own name.
    reg.record_request("/a", "GET", 200, 0.01)
    stats = reg.stats(sample_rate=1.0)
    assert stats["tracked_routes"] == ["/a", "/b"]
    assert stats["overflowed_requests"] == 2
    assert stats["routes"][OVERFLOW_ROUTE]["requests"] == 2
    assert stats["routes"]["/a"]["requests"] == 2
    assert "metrics_overflowed_requests_total 2" in (
        reg.render_prometheus()
    )


def test_unbounded_labels_are_refused():
    reg = make_registry()
    for labels in (
        {"user_id": "123"},
        {"order_id": "42"},
        {"tenant": "acme"},
        {"bad-name": "x"},
    ):
        try:
            reg.record_request(
                "/a", "GET", 200, 0.01, labels=labels
            )
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {labels}")


def test_rolling_rate_uses_recent_window_only():
    now = [1_700_000_000.0]
    reg = MetricsRegistry(wall_clock=lambda: now[0])
    for _ in range(60):
        reg.record_request("/a", "GET", 200, 0.01)
    # 60 requests inside the current minute: 60 / 300s.
    assert reg.rate_per_second(5) == 0.2
    # Ten minutes later the same traffic is history, not
    # current rate — a lifetime average would still say
    # something non-zero and hide the quiet.
    now[0] += 10 * 60
    assert reg.rate_per_second(5) == 0.0
    reg.record_request("/a", "GET", 200, 0.01)
    assert abs(reg.rate_per_second(5) - 1 / 300) < 1e-12


def test_prometheus_exposition_shape():
    reg = make_registry()
    reg.record_request("/orders/{order_id}", "GET", 200, 0.02)
    reg.record_request("/orders/{order_id}", "GET", 502, 0.4)
    text = reg.render_prometheus()
    assert "# TYPE http_requests_total counter" in text
    assert (
        'http_requests_total{method="GET",'
        'route="/orders/{order_id}",status_class="2xx"} 1'
    ) in text
    assert (
        'http_request_duration_seconds_bucket{le="+Inf",'
        'method="GET",route="/orders/{order_id}"} 2'
    ) in text
    assert "http_request_duration_seconds_count" in text
    assert "http_requests_in_flight 0" in text
    # Label values are escaped, not interpolated raw.
    reg.record_request('/we"ird', "GET", 200, 0.01)
    assert 'route="/we\\"ird"' in reg.render_prometheus()


def test_in_flight_gauge_tracks_peak():
    reg = make_registry()
    reg.request_started()
    reg.request_started()
    reg.request_finished()
    stats = reg.stats(sample_rate=1.0)
    assert stats["in_flight"] == 1
    assert stats["in_flight_peak"] == 2


def test_config_parsing_is_strict():
    config = parse_config(
        {
            "TRACE_SAMPLE_RATE": "0.25",
            "METRICS_MAX_SERIES": "50",
            "TRACE_SPAN_CAPACITY": "128",
        }
    )
    assert config.sample_rate == 0.25
    assert config.max_series == 50
    assert config.span_capacity == 128
    assert parse_config({}) == ObservabilityConfig()
    for env in (
        {"TRACE_SAMPLE_RATE": "often"},
        {"TRACE_SAMPLE_RATE": "1.5"},
        {"TRACE_SAMPLE_RATE": "-0.1"},
        {"METRICS_MAX_SERIES": "many"},
        {"METRICS_MAX_SERIES": "0"},
        {"TRACE_SPAN_CAPACITY": "0"},
    ):
        try:
            parse_config(env)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted {env}")


def test_span_store_is_bounded_and_counts_drops():
    store = SpanStore(capacity=3)
    local_tracer = Tracer(store, sample_rate=1.0)
    for index in range(5):
        with local_tracer.span(f"op-{index}"):
            pass
    assert len(store.recent(100)) == 3
    assert store.dropped == 2
    assert [s.name for s in store.recent(100)] == [
        "op-2",
        "op-3",
        "op-4",
    ]


def test_child_spans_parent_and_propagate():
    store = SpanStore()
    local_tracer = Tracer(store, sample_rate=1.0)
    with local_tracer.span("server") as parent:
        headers = downstream_headers()
        assert headers["x-trace-id"] == parent.context.trace_id
        inbound = parse_traceparent(headers["traceparent"])
        assert inbound is not None
        assert inbound.span_id == parent.context.span_id
        with local_tracer.span("db.read") as child:
            assert child.parent_span_id == (
                parent.context.span_id
            )
            assert child.context.trace_id == (
                parent.context.trace_id
            )
    traces = store.traces()
    assert len(traces) == 1
    assert traces[0]["span_count"] == 2
    names = {s["name"] for s in traces[0]["spans"]}
    assert names == {"server", "db.read"}
    for span in traces[0]["spans"]:
        assert span["duration_ms"] is not None
        assert span["status"] == "ok"


def test_span_records_error_and_reraises():
    store = SpanStore()
    local_tracer = Tracer(store, sample_rate=1.0)
    try:
        with local_tracer.span("boom"):
            raise RuntimeError("downstream exploded")
    except RuntimeError:
        pass
    else:
        raise AssertionError("exception was swallowed")
    spans = store.recent()
    assert len(spans) == 1
    assert spans[0].status == "error"
    assert "exception:RuntimeError" in spans[0].events


def test_unsampled_spans_propagate_but_are_not_stored():
    store = SpanStore()
    local_tracer = Tracer(store, sample_rate=0.0)
    with local_tracer.span("server") as parent:
        assert not parent.context.sampled
        # Context still propagates: downstream keeps the
        # trace id and the unsampled decision.
        headers = downstream_headers()
        inbound = parse_traceparent(headers["traceparent"])
        assert inbound is not None
        assert inbound.trace_id == parent.context.trace_id
        assert not inbound.sampled
        with local_tracer.span("child"):
            pass
    assert store.recent() == []


def test_inbound_sampled_flag_wins_over_local_rate():
    store = SpanStore()
    # Local rate 0, but the caller already sampled: keep.
    local_tracer = Tracer(store, sample_rate=0.0)
    inbound = SpanContext(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        span_id="00f067aa0ba902b7",
        sampled=True,
    )
    span = local_tracer.start_server_span("GET /x", inbound)
    assert span.context.sampled
    assert span.context.trace_id == inbound.trace_id
    assert span.parent_span_id == inbound.span_id
    assert span.context.span_id != inbound.span_id
    # And the reverse: caller said unsampled, local rate 1
    # must not resurrect half a trace.
    eager = Tracer(store, sample_rate=1.0)
    inbound_off = SpanContext(
        trace_id=inbound.trace_id,
        span_id=inbound.span_id,
        sampled=False,
    )
    span_off = eager.start_server_span("GET /x", inbound_off)
    assert not span_off.context.sampled


def _client():
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.post("/reset").status_code == 200
    return client


def test_endpoints_record_red_and_trace_headers():
    client = _client()
    response = client.get("/orders/42")
    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == 42
    # Response carries the trace identity back to the caller.
    assert response.headers["x-trace-id"] == body["trace_id"]
    echoed = parse_traceparent(response.headers["traceparent"])
    assert echoed is not None
    assert echoed.trace_id == body["trace_id"]
    # Downstream headers were built from the server span.
    downstream = parse_traceparent(
        body["downstream_headers"]["traceparent"]
    )
    assert downstream is not None
    assert downstream.trace_id == body["trace_id"]

    slow = client.get("/orders/42", params={"delay_ms": 60})
    assert slow.status_code == 200
    failed = client.get(
        "/orders/42", params={"fail": "pricing"}
    )
    assert failed.status_code == 502
    missing = client.get("/no-such-route")
    assert missing.status_code == 404

    stats = client.get("/stats").json()
    # /reset, /stats themselves are recorded; /metrics and
    # /health are excluded (checked separately below).
    orders = stats["routes"]["/orders/{order_id}"]
    assert orders["requests"] == 3
    assert orders["errors_5xx"] == 1
    assert orders["by_method_status_class"]["GET 2xx"] == 2
    assert orders["by_method_status_class"]["GET 5xx"] == 1
    # Raw paths never become series: /orders/42 is not a
    # route label, and the 404 collapsed to unmatched.
    assert "/orders/42" not in stats["routes"]
    assert stats["routes"][UNMATCHED_ROUTE]["requests"] == 1
    duration = orders["duration_seconds"]["GET"]
    assert duration["count"] == 3
    assert duration["p95_estimate"] >= 0.05

    text = client.get("/metrics").text
    assert (
        'route="/orders/{order_id}"' in text
    )
    assert "# TYPE http_request_duration_seconds histogram" in text


def test_metrics_and_health_do_not_observe_themselves():
    client = _client()
    client.get("/health")
    client.get("/health")
    client.get("/metrics")
    client.get("/metrics")
    stats = client.get("/stats").json()
    assert "/health" not in stats["routes"]
    assert "/metrics" not in stats["routes"]


def test_inbound_traceparent_continues_the_trace():
    client = _client()
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    response = client.get(
        "/orders/7",
        headers={
            "traceparent": (
                f"00-{trace_id}-00f067aa0ba902b7-01"
            )
        },
    )
    assert response.status_code == 200
    assert response.headers["x-trace-id"] == trace_id
    traces = client.get("/traces").json()["traces"]
    matching = [t for t in traces if t["trace_id"] == trace_id]
    assert len(matching) == 1
    spans = matching[0]["spans"]
    server = [
        s for s in spans
        if s["name"] == "GET /orders/{order_id}"
    ]
    assert len(server) == 1
    # Server span is a child of the caller's span.
    assert server[0]["parent_span_id"] == "00f067aa0ba902b7"
    names = {s["name"] for s in spans}
    assert {"db.read_order", "pricing.quote"} <= names
    children = [
        s for s in spans
        if s["name"] in ("db.read_order", "pricing.quote")
    ]
    for child in children:
        assert child["parent_span_id"] == server[0]["span_id"]


def test_bad_traceparent_starts_fresh_and_is_counted():
    client = _client()
    response = client.get(
        "/orders/7",
        headers={"traceparent": "00-not-valid-01"},
    )
    # Observability never breaks the request.
    assert response.status_code == 200
    assert response.headers["x-trace-id"]
    stats = client.get("/stats").json()
    assert stats["bad_traceparent_headers"] == 1
    assert "traceparent_rejected_total 1" in (
        client.get("/metrics").text
    )


def test_failed_downstream_marks_spans_and_metrics():
    client = _client()
    response = client.get(
        "/orders/9", params={"fail": "db"}
    )
    assert response.status_code == 502
    traces = client.get("/traces").json()["traces"]
    assert traces and traces[0]["has_error"]
    stats = client.get("/stats").json()
    orders = stats["routes"]["/orders/{order_id}"]
    assert orders["errors_5xx"] == 1
    assert orders["error_ratio_5xx"] == 1.0
    # Bad demo input is a 400, counted as 4xx not 5xx.
    bad = client.get("/orders/9", params={"fail": "nope"})
    assert bad.status_code == 400
    stats = client.get("/stats").json()
    orders = stats["routes"]["/orders/{order_id}"]
    assert orders["client_errors_4xx"] == 1
    assert orders["errors_5xx"] == 1


def test_works_under_hub_mount():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    hub = FastAPI()
    hub.mount("/61", app)
    client = TestClient(hub)
    assert client.post("/61/reset").status_code == 200
    response = client.get("/61/orders/42")
    assert response.status_code == 200
    assert response.headers["x-trace-id"]
    # Exclusions still work under the mount prefix, and the
    # route label is the template, not /61/orders/42.
    assert client.get("/61/metrics").status_code == 200
    assert client.get("/61/health").status_code == 200
    stats = client.get("/61/stats").json()
    assert "/orders/{order_id}" in stats["routes"]
    assert "/metrics" not in stats["routes"]
    assert "/health" not in stats["routes"]
    assert not any(
        route.startswith("/61") for route in stats["routes"]
    )
    assert client.get("/61/traces").status_code == 200
