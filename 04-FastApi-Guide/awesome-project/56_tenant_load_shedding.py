"""56 — Load shedding by tenant: a noisy tenant is shed
against its own share, not everyone else's.

Modules 47-55 built the resilience stack piece by piece:
deadlines and cancellation (47), retries (48), a circuit
breaker (49), bulkheads with a bounded queue (50), hedged
requests (51), request coalescing (52), an adaptive
concurrency limit (53), deadline-aware admission (54), and
priority lanes with a starvation guard (55). Lanes decide
which *kind* of work goes first. They say nothing about
*whose* work it is, and that is the other classic outage:
one tenant — a customer whose integration went wrong, a
retry loop, a backfill nobody scheduled with you — sends
ten times its usual traffic, fills every slot and the
whole queue, and every other tenant is down even though
the service itself is healthy and total load is within
capacity. Nothing is broken except fairness. The fix is
to give each tenant a share of the concurrency, queue
callers by how far their tenant is below that share, and
shed the excess against the tenant that caused it.

(a) **Tenant identity is server policy, not a client
claim.** Here a caller states its tenant in an
``X-Tenant-Id`` header so the demo is easy to drive, a
missing header lands in a shared ``anonymous`` tenant,
and a malformed id is a 400 rather than a new tenant. In
a real service the tenant must come from the credential
that authenticated the request — the API key, the token
claim, the mTLS identity — for the same reason module
55's lane must be derived server-side, plus one more: a
tenant id a client can simply claim is a quota a noisy
client can escape by rotating ids. Every fresh id would
arrive with a fresh share, and the shedding would punish
only the honest. Two guards in this module assume ids
can still churn even when they are authenticated (trial
accounts, per-device tenants, a flood of new signups).
The tracked-tenant table is capped
(``max_tracked_tenants``): idle tenants are evicted
least-recently-used first, and if every tracked tenant is
busy, a brand-new tenant is folded into one shared
``__overflow__`` bucket instead of being given a share of
its own. Creating ids must never create capacity, and
the per-tenant metrics table must never become the
memory-exhaustion bug it was meant to observe.

(b) **Fair share is arithmetic, and idle capacity is
borrowed, not wasted.** Each tenant has a weight (1 by
default; a paid tier might be 3). Among the tenants
active right now — running or queued — tenant *i* is
entitled to ``slots * weight_i / sum(weights)`` of the
concurrency. With 4 slots and weights 3:1 that is 3
slots and 1 slot; with two equal tenants it is 2 and 2.
The queue is ordered by each tenant's *normalised
service score*: ``(completed + in_flight) / weight``,
the service the tenant has already received plus the
slots it is holding now, divided by its weight. The
waiter whose tenant has the lowest score goes first.
Counting completed work, not just current concurrency,
is what stops a tenant with many short calls from
winning every tie: each finished call raises its score,
so a waiting tenant is reached in turn instead of
watching the flood's queue drain ahead of it. A tenant
returning after an absence rejoins one normalised unit
below the least-served active tenant — a bounded
one-slot credit, not catch-up for the whole absence, so
minting or rotating tenant ids cannot bank priority,
and a tenant that merely paused between bursts keeps
its old score and gets no credit. That ordering is the
minimum guarantee, stated exactly: a quiet tenant is
promised the *next* freed slot, not an instant one,
because running work is never pre-empted — the noisy
tenant's in-flight calls finish, they just do not get
replaced ahead of you. A strict
per-tenant cap (``max_tenant_slots``) is available when
isolation matters more than utilisation, but it is off
by default, because a hard cap leaves slots idle while
work queues: one tenant alone in the system should be
able to use the whole bulkhead. So exceeding your share
is allowed when nobody below their share is waiting, and
the grant is recorded as *borrowed*. Borrowing is what
keeps utilisation at 100% in quiet times; the queue
order is what takes the capacity back, one freed slot at
a time, the moment a tenant below its share arrives.
What borrowing cannot do is reclaim a slot mid-call, so
the guarantee is only as fast as the noisy tenant's
calls are short — a tenant holding borrowed slots with
30-second calls delays everyone else by up to 30
seconds, and that is the honest price of not wasting
idle capacity. If that price is too high for a tenant
you do not trust, give that tenant a hard cap.

(c) **Tenant first, lane inside the share.** Module 55's
lanes still apply, but *inside* each tenant's share, not
across tenants. The queue key is normalised tenant load
first, then lane priority (interactive / standard /
batch, weights 4/2/1) with the same ageing as module 55
so a tenant's own batch work is promoted past its fresh
interactive work within a stated bound instead of
starving. The ordering of the two keys is the whole
point: a noisy tenant's interactive call does not jump
ahead of a quiet tenant's batch call, because the noisy
tenant is already over its share and the quiet tenant is
under its own. Priority decides which of *your* calls
runs first; fairness decides whether it is your turn at
all. Reversing the keys recreates the original outage
with better manners — the flood just labels itself
interactive.

(d) **Shed against the share that ran out, and say
which.** Queue caps come in two sizes. A per-tenant cap
bounds how much of the queue one tenant may hold, so a
flood cannot fill the waiting room and shed everyone
else at the door; a global cap bounds the queue itself,
because memory and wait time are finite however fairly
they are divided. The status code tells the caller whose
problem it is. Shed by your own tenant's queue cap is a
429: you are over your share, retrying sooner will not
help, and ``Retry-After`` says when it might. Shed by
the global cap, or after waiting past the maximum queue
wait, is a 503: the service is saturated for everyone,
including tenants inside their share. That distinction
matters to the caller deciding whether to back off,
shed its own batch work, or page someone — and to you,
because a 429 storm from one tenant is that tenant's
incident, while 503s across tenants inside their share
are yours. As in modules 50 and 55, a queue cap of 0
means "no queueing", not "no service": a caller granted
a slot immediately is admitted even with a zero cap, and
shed work never reaches the downstream.

(e) **Watch tenants separately, and mind the
cardinality.** Totals lie here in a specific way: total
admissions can look healthy while one tenant sheds
everything and another never queues. ``/stats`` reports
per tenant — weight, current fair share, in flight,
queued, admitted, completed, failed, shed by reason,
cancelled, borrowed grants, peak queue, queue wait — so
"who is being shed, and were they over their share when
it happened" is answerable without a log dive. A rising
borrowed count for one tenant beside rising wait-exceeded
sheds for others means borrowing is being repaid too
slowly (long calls, or weights that no longer match the
business). A tenant permanently at its queue cap is
either misbehaving or under-weighted, and the metrics
cannot tell you which; weights are a business decision
about who paid for what, not a fairness fact the code
can discover. Per-tenant metrics are also a cardinality
risk, which is why the tracked table is capped and
overflow is one bucket: tenant ids are exactly the kind
of unbounded label that takes a metrics system down.

When to use this: any shared service where callers are
identifiable tenants with unequal or untrusted demand —
multi-tenant APIs, internal platforms with one loud
consumer, a downstream several teams share. When not to:
a single-tenant service (the bulkhead in module 50 is
the whole answer); fairness between *kinds* of work
rather than owners (module 55); request *rate* rather
than concurrency (module 27's token bucket — a tenant
sending many fast calls and a tenant holding slots with
slow calls are different problems, and this module only
bounds the second); or as a substitute for capacity,
since fair shares of too little are still too little.
Honest limits: the gate is per-process like modules 50,
53, 54 and 55, so N replicas each hold their own shares
and a tenant's real share is the sum over replicas,
only as even as the load balancer's spread — a tenant
pinned to one replica by sticky sessions gets that
replica's arithmetic, not the fleet's. Concurrency is
not cost: one tenant's slot held by a cheap lookup and
another's held by a full table scan count the same here,
so a tenant can be inside its share and still be the
expensive one; cost-weighted admission is a further
step, not this module. And fairness is defined over
active tenants, so a tenant that arrives during a flood
shares with the flood — the guarantee is a proportion of
capacity, never a reserved slice sitting idle for a
tenant who may not come.

The downstream here is a countable sleep, so "shed work
never reached it" and the completion order under a noisy
burst are directly visible in the responses.

Run:
    fastapi dev 56_tenant_load_shedding.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /56/, /56/work, /56/burst, /56/stats, /56/reset.

Try:
    # Two slots, equal weights: each tenant's fair share
    # is one slot, and either may borrow the other while
    # it is idle.
    curl -X POST 'http://127.0.0.1:8000/reset?slots=2'
    # One call per tenant; the reply names the tenant,
    # its fair share, and whether the grant was borrowed.
    curl -i -H 'X-Tenant-Id: acme' \
         'http://127.0.0.1:8000/work?delay_ms=40'
    curl -H 'X-Tenant-Id: globex' \
         -H 'X-Priority-Lane: interactive' \
         'http://127.0.0.1:8000/work?delay_ms=40'
    # No tenant header: the shared anonymous tenant. A
    # malformed id is a 400, because inventing a tenant
    # for it would hand out a fresh share (and in
    # production the tenant comes from the credential,
    # never from the wire).
    curl 'http://127.0.0.1:8000/work?delay_ms=10'
    curl -i -H 'X-Tenant-Id: not a tenant!' \
         'http://127.0.0.1:8000/work?delay_ms=10'
         -> 400 invalid_tenant_id
    # Noisy burst: 4 batch calls from acme submitted
    # first, then 2 interactive calls from globex, 100 ms
    # of work, 2 slots. Acme takes both slots at first
    # (borrowing globex's share while globex is absent);
    # as slots free, globex — under its share — is picked
    # ahead of acme's queued calls, so both globex calls
    # finish before acme's last queued call even though
    # acme arrived first and sent twice as much.
    curl -X POST 'http://127.0.0.1:8000/reset?slots=2'
    curl -X POST \
         'http://127.0.0.1:8000/burst?noisy=4&quiet=2&delay_ms=100'
         -> succeeded 6, completion_order shows both
            globex calls before the last acme call
    # Weighted shares: acme pays for three times the
    # share, so with 4 slots its fair share is 3.
    curl -X POST \
         'http://127.0.0.1:8000/reset?slots=4&weights=acme:3,globex:1'
    curl http://127.0.0.1:8000/stats
         -> admitted / shed / borrowed / queue wait per tenant

Try the docs page, then the tests:
pytest 56_tenant_load_shedding.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from fastapi import FastAPI, Header, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="56 — Load shedding by tenant")

T = TypeVar("T")

TENANT_HEADER = "X-Tenant-Id"
LANE_HEADER = "X-Priority-Lane"
ANONYMOUS_TENANT = "anonymous"
OVERFLOW_TENANT = "__overflow__"
DEFAULT_LANE = "standard"

# Tenant ids are deliberately boring: a bounded alphabet
# and length, so a header value can never become an
# unbounded metrics label or a log-injection vector.
_TENANT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

# Lane weights inside a tenant's share, as in module 55:
# higher is picked first among that tenant's own waiters.
LANE_WEIGHTS = {"interactive": 4.0, "standard": 2.0, "batch": 1.0}


@dataclass(frozen=True)
class TenantConfig:
    """The gate's bounds: slots, caps, weights, ageing.

    slots is the bulkhead width (module 50) that tenants
    share. tenant_weights overrides default_weight per
    tenant; a tenant's fair share of the slots is its
    weight over the weights of the tenants active right
    now. max_tenant_slots is an optional hard cap: set it
    for strict isolation, leave it None to let a tenant
    borrow idle capacity past its share. Queue caps are
    per tenant and global; ageing_interval_ms and
    max_queue_wait_ms work as in module 55, inside each
    tenant's share. max_tracked_tenants caps the tenant
    table itself (see the module docstring).
    """

    slots: int = 4
    default_weight: float = 1.0
    tenant_weights: dict = field(default_factory=dict)
    max_tenant_slots: int | None = None
    max_queue_per_tenant: int = 25
    max_queue_total: int = 100
    ageing_interval_ms: float = 100.0
    max_queue_wait_ms: float = 2000.0
    max_tracked_tenants: int = 1000
    retry_after_tenant_ms: float = 500.0
    retry_after_global_ms: float = 1000.0
    # How long a tenant must have been absent before it
    # earns the one-unit rejoin credit described in the
    # module docstring. A tenant that merely paused
    # between bursts keeps its old score.
    rejoin_credit_after_ms: float = 1000.0

    def __post_init__(self):
        if self.slots < 1:
            raise ValueError("slots must be at least 1")
        if self.default_weight <= 0:
            raise ValueError("default_weight must be positive")
        weights = {}
        for tenant, weight in self.tenant_weights.items():
            name = parse_tenant(tenant)
            if name != tenant:
                raise ValueError(
                    f"tenant weight key {tenant!r} is not a "
                    "valid tenant id"
                )
            if weight <= 0:
                raise ValueError(
                    f"weight for {tenant!r} must be positive"
                )
            weights[tenant] = float(weight)
        object.__setattr__(self, "tenant_weights", weights)
        if self.max_tenant_slots is not None and not (
            1 <= self.max_tenant_slots <= self.slots
        ):
            raise ValueError(
                "max_tenant_slots must be in [1, slots]: a "
                "cap above the bulkhead width caps nothing"
            )
        if self.max_queue_per_tenant < 0:
            raise ValueError(
                "max_queue_per_tenant must not be negative"
            )
        if self.max_queue_total < 0:
            raise ValueError("max_queue_total must not be negative")
        if self.ageing_interval_ms <= 0:
            raise ValueError("ageing_interval_ms must be positive")
        if self.max_queue_wait_ms <= 0:
            raise ValueError("max_queue_wait_ms must be positive")
        # As in module 55, ageing must be reachable: a
        # batch waiter needs (interactive - batch) weight
        # of ageing to tie fresh interactive work from its
        # own tenant, before the wait bound sheds it.
        promotion_ms = (
            LANE_WEIGHTS["interactive"] - LANE_WEIGHTS["batch"]
        ) * self.ageing_interval_ms
        if promotion_ms >= self.max_queue_wait_ms:
            raise ValueError(
                "ageing_interval_ms is too slow: a batch "
                "waiter would be shed at max_queue_wait_ms "
                "before ageing could promote it past fresh "
                "interactive work from its own tenant"
            )
        if self.max_tracked_tenants < 1:
            raise ValueError("max_tracked_tenants must be at least 1")
        if self.retry_after_tenant_ms <= 0:
            raise ValueError("retry_after_tenant_ms must be positive")
        if self.retry_after_global_ms <= 0:
            raise ValueError("retry_after_global_ms must be positive")
        if self.rejoin_credit_after_ms < 0:
            raise ValueError(
                "rejoin_credit_after_ms must not be negative")

    def weight_for(self, tenant: str) -> float:
        return self.tenant_weights.get(tenant, self.default_weight)


def parse_tenant(header_value: str | None) -> str:
    """Resolve a tenant header to a tenant id.

    Missing header -> the shared anonymous tenant, so
    unidentified callers share one small share between
    them instead of each getting a fresh one. A malformed
    id raises ValueError (a 400 at the endpoint): silently
    inventing a tenant for it would hand out capacity.
    Case and surrounding whitespace are forgiven; the
    alphabet is not.
    """
    if header_value is None:
        return ANONYMOUS_TENANT
    tenant = header_value.strip().lower()
    if not _TENANT_RE.fullmatch(tenant):
        raise ValueError(
            f"{TENANT_HEADER} must be 1-64 characters of "
            "lowercase letters, digits, '-' or '_', "
            "starting with a letter or digit"
        )
    return tenant


def parse_lane(header_value: str | None) -> str:
    """Resolve a lane header, as in module 55."""
    if header_value is None:
        return DEFAULT_LANE
    lane = header_value.strip().lower()
    if lane not in LANE_WEIGHTS:
        raise ValueError(
            f"{LANE_HEADER} must be one of "
            f"{', '.join(sorted(LANE_WEIGHTS))}"
        )
    return lane


def parse_tenant_weights(spec: str) -> dict:
    """Parse ``acme:3,globex:1`` into a weights dict.

    Demo plumbing for /reset, so weighted shares can be
    tried without a restart. In a real service weights
    come from the tenant's plan in a database, never from
    anything the caller sends.
    """
    weights = {}
    if not spec.strip():
        return weights
    for part in spec.split(","):
        name, sep, raw = part.partition(":")
        if not sep:
            raise ValueError(
                f"weights entry {part!r} must look like tenant:weight"
            )
        tenant = parse_tenant(name)
        try:
            weight = float(raw)
        except ValueError:
            raise ValueError(
                f"weight for {tenant!r} is not a number: {raw!r}"
            ) from None
        if weight <= 0:
            raise ValueError(f"weight for {tenant!r} must be positive")
        weights[tenant] = weight
    return weights


def fair_share_slots(
    weight: float, active_weights: list[float], slots: int
) -> float:
    """One tenant's share of the bulkhead right now.

    Pure, so the fairness arithmetic is unit-testable
    without a queue. The share is over *active* tenants
    (running or queued): a tenant nobody has heard from
    today does not hold capacity idle, and a tenant alone
    in the system is entitled to every slot.
    """
    total = sum(active_weights)
    if total <= 0:
        return float(slots)
    return slots * weight / total


def tenant_score(completed: float, in_flight: int, weight: float) -> float:
    """Normalised service a tenant has received and holds.

    The queue-order key: lower goes first. ``completed``
    is the tenant's normalised completed service (each
    finished call adds ``1 / weight``); ``in_flight`` is
    the slots it holds right now. A weight-3 tenant that
    has completed 3 calls and holds none (score 1.0) and
    a weight-1 tenant holding 1 slot (score 1.0) are
    equally served; either served less goes ahead.
    Counting completed work is what makes short calls
    fair: finishing a call raises the score, so the next
    slot goes to a tenant that has had less.
    """
    return completed + in_flight / weight


def lane_priority(
    lane: str, waited_ms: float, config: TenantConfig
) -> float:
    """Lane weight plus ageing, as in module 55. Only ever
    compared between waiters of the same tenant (or of
    tenants at equal normalised load), so it orders a
    tenant's own work without letting priority override
    fairness."""
    ageing = max(waited_ms, 0.0) / config.ageing_interval_ms
    return LANE_WEIGHTS[lane] + ageing


class TenantShedError(Exception):
    """Work turned away before it started. Carries the
    reason and the numbers so the endpoint can return them
    and the caller can see *whose* limit it hit: its own
    tenant's share (429) or the whole service (503)."""

    def __init__(
        self,
        reason: str,
        *,
        tenant: str,
        lane: str,
        tenant_queue_depth: int,
        total_queue_depth: int,
        tenant_in_flight: int,
        fair_share: float,
        waited_ms: float,
        retry_after_ms: float,
    ):
        super().__init__(reason)
        self.reason = reason
        self.tenant = tenant
        self.lane = lane
        self.tenant_queue_depth = tenant_queue_depth
        self.total_queue_depth = total_queue_depth
        self.tenant_in_flight = tenant_in_flight
        self.fair_share = fair_share
        self.waited_ms = waited_ms
        self.retry_after_ms = retry_after_ms

    @property
    def status_code(self) -> int:
        # Over your own share is the caller's problem to
        # fix by backing off (429, as in module 27's rate
        # limit). A full global queue or a wait past the
        # bound means the service is saturated for tenants
        # inside their share too (503, as in modules
        # 50/54/55).
        return 429 if self.reason == "tenant_queue_full" else 503


@dataclass(frozen=True)
class TenantResult:
    """One admitted caller's outcome and share accounting."""

    value: object
    tenant: str  # effective tenant (overflow if folded)
    requested_tenant: str
    lane: str
    queue_wait_ms: float
    service_ms: float
    weight: float
    fair_share_slots: float
    tenant_in_flight_at_grant: int
    # True when the grant took the tenant past its fair
    # share of the slots active at that moment — idle
    # capacity borrowed, to be repaid by queue order when
    # a tenant below its share arrives.
    borrowed: bool
    folded_into_overflow: bool


@dataclass
class _Waiter:
    """A queued caller, its tenant and lane, its place."""

    tenant: str  # effective tenant
    requested_tenant: str
    lane: str
    seq: int  # arrival order; final tie-break
    enqueued_at: float  # on the gate's clock, seconds
    future: asyncio.Future
    grant: dict | None = None  # filled in when granted


def _tenant_stats() -> dict:
    return {
        "admitted": 0,                 # got a slot and started
        "completed": 0,                # finished without raising
        "failed": 0,                   # admitted work raised
        "shed_tenant_queue_full": 0,   # own share's queue cap
        "shed_global_queue_full": 0,   # whole queue at its cap
        "shed_wait_exceeded": 0,       # waited past the bound
        "cancelled": 0,                # caller left, queued/running
        "borrowed": 0,                 # granted past fair share
        "peak_in_flight": 0,
        "peak_queue": 0,
        "queue_wait_total_ms": 0.0,
        "queue_wait_max_ms": 0.0,
    }


@dataclass
class TenantGate:
    """A bulkhead shared fairly between tenants.

    Admission mirrors module 50 (bounded queue, fast
    shedding, cancellation-safe slot transfer), with the
    fairness rules from the module docstring wrapped
    around it: queue order by normalised tenant load, lane
    priority with ageing inside each share, per-tenant and
    global queue caps, a maximum queue wait, an optional
    hard per-tenant cap, and a capped tenant table with
    idle eviction and an overflow bucket. Fairness only
    ever reorders the queue; running work is never
    pre-empted, so a borrowed slot is repaid at the next
    slot handover, not mid-call.
    """

    config: TenantConfig = field(default_factory=TenantConfig)
    clock: Callable[[], float] = time.monotonic
    # Counters a real service exports as metrics, per
    # tenant because totals lie: admissions can look
    # healthy while one tenant sheds everything. The table
    # is capped (max_tracked_tenants) because tenant ids
    # are unbounded input.
    stats: dict = field(default_factory=dict, init=False)
    _in_flight: dict = field(default_factory=dict, init=False)
    _queue: list = field(default_factory=list, init=False)
    _seq: int = field(default=0, init=False)
    # Tracked tenants in least-recently-used order.
    _tracked: list = field(default_factory=list, init=False)
    evicted_tenants: int = field(default=0, init=False)
    folded_requests: int = field(default=0, init=False)
    # Normalised completed service per tenant, and when
    # each tenant last became idle (for the rejoin credit).
    _virtual: dict = field(default_factory=dict, init=False)
    _idle_since: dict = field(default_factory=dict, init=False)

    @property
    def in_flight(self) -> int:
        return sum(self._in_flight.values())

    @property
    def queued(self) -> int:
        return len(self._queue)

    def queued_by_tenant(self) -> dict:
        counts: dict = {}
        for waiter in self._queue:
            counts[waiter.tenant] = counts.get(waiter.tenant, 0) + 1
        return counts

    def _active_tenants(self) -> set:
        """Tenants running or queued right now: the set
        fair shares are divided between."""
        active = {
            tenant
            for tenant, count in self._in_flight.items()
            if count > 0
        }
        active.update(waiter.tenant for waiter in self._queue)
        return active

    def _fair_share(self, tenant: str, extra: str | None = None) -> float:
        active = self._active_tenants()
        active.add(tenant)
        if extra is not None:
            active.add(extra)
        return fair_share_slots(
            self.config.weight_for(tenant),
            [self.config.weight_for(name) for name in active],
            self.config.slots,
        )

    def _ensure_tenant(self, tenant: str) -> None:
        if tenant not in self.stats:
            self.stats[tenant] = _tenant_stats()
            self._in_flight[tenant] = 0

    def _resolve_tenant(self, tenant: str) -> str:
        """Map a requested tenant to its effective tenant.

        Known tenants keep their identity. A new tenant is
        tracked if there is room, or if an idle tenant can
        be evicted to make room; if every tracked tenant
        is busy, the new tenant folds into the shared
        overflow bucket, so minting ids cannot mint
        capacity and the table cannot grow without bound.
        """
        if tenant in self._tracked:
            self._tracked.remove(tenant)
            self._tracked.append(tenant)
            self._ensure_tenant(tenant)
            return tenant
        if len(self._tracked) >= self.config.max_tracked_tenants:
            queued = self.queued_by_tenant()
            evictable = next(
                (
                    name
                    for name in self._tracked
                    if self._in_flight.get(name, 0) == 0
                    and queued.get(name, 0) == 0
                ),
                None,
            )
            if evictable is None:
                self.folded_requests += 1
                self._ensure_tenant(OVERFLOW_TENANT)
                return OVERFLOW_TENANT
            self._tracked.remove(evictable)
            del self.stats[evictable]
            del self._in_flight[evictable]
            self._virtual.pop(evictable, None)
            self._idle_since.pop(evictable, None)
            self.evicted_tenants += 1
        self._tracked.append(tenant)
        self._ensure_tenant(tenant)
        return tenant

    def _score(self, tenant: str) -> float:
        return tenant_score(
            self._virtual.get(tenant, 0.0),
            self._in_flight.get(tenant, 0),
            self.config.weight_for(tenant),
        )

    def _prepare_tenant(self, tenant: str) -> None:
        """Apply the rejoin credit when a tenant returns.

        A tenant that is already active keeps its score. A
        tenant arriving from absence — never seen, or idle
        for at least rejoin_credit_after_ms — rejoins one
        normalised unit below the least-served active
        tenant: enough to take the next freed slot ahead
        of a flood, not enough to catch up for the whole
        absence. A tenant that only paused keeps its old
        score, so pausing cannot be used to jump a queue.
        With nobody else active the score resets to zero,
        which also keeps the numbers bounded.
        """
        if self._in_flight.get(tenant, 0) > 0 or any(
            waiter.tenant == tenant for waiter in self._queue
        ):
            return  # already active; score stands
        # Baseline is the least-served tenant actually
        # holding slots; a merely queued tenant has not
        # been served yet, and basing the credit on it
        # would hand each new arrival a further unit.
        holders = {
            name
            for name, count in self._in_flight.items()
            if count > 0
        } - {tenant}
        others = holders or (self._active_tenants() - {tenant})
        if not others:
            self._virtual[tenant] = 0.0
            return
        idle_since = self._idle_since.get(tenant)
        absent_long_enough = (
            tenant not in self._virtual
            or idle_since is None
            or (self.clock() - idle_since) * 1000
            >= self.config.rejoin_credit_after_ms
        )
        if absent_long_enough:
            self._virtual[tenant] = (
                min(self._score(name) for name in others) - 1.0
            )

    def _mark_idle_if_needed(self, tenant: str) -> None:
        if self._in_flight.get(tenant, 0) == 0 and not any(
            waiter.tenant == tenant for waiter in self._queue
        ):
            self._idle_since[tenant] = self.clock()

    def _shed(
        self, reason: str, waiter: _Waiter, waited_ms: float
    ) -> TenantShedError:
        tenant = waiter.tenant
        self.stats[tenant][f"shed_{reason}"] += 1
        retry_after_ms = (
            self.config.retry_after_tenant_ms
            if reason == "tenant_queue_full"
            else self.config.retry_after_global_ms
        )
        return TenantShedError(
            reason,
            tenant=tenant,
            lane=waiter.lane,
            tenant_queue_depth=self.queued_by_tenant().get(tenant, 0),
            total_queue_depth=self.queued,
            tenant_in_flight=self._in_flight.get(tenant, 0),
            fair_share=round(self._fair_share(tenant), 3),
            waited_ms=waited_ms,
            retry_after_ms=retry_after_ms,
        )

    async def run(
        self,
        factory: Callable[[], Awaitable[T]],
        *,
        tenant: str = ANONYMOUS_TENANT,
        lane: str = DEFAULT_LANE,
    ) -> TenantResult:
        """Run ``factory`` for ``tenant`` when granted.

        The factory is only invoked once admitted, so shed
        work costs the downstream nothing. Raises
        TenantShedError before starting (the tenant's queue
        cap, the global queue cap, or the wait bound) and
        re-raises the factory's own exception.
        """
        requested = parse_tenant(tenant)
        if lane not in LANE_WEIGHTS:
            raise ValueError(f"unknown lane: {lane!r}")
        effective = self._resolve_tenant(requested)
        self._prepare_tenant(effective)
        grant = await self._acquire(effective, requested, lane)
        started_at = self.clock()
        try:
            value = await factory()
        except asyncio.CancelledError:
            self.stats[effective]["cancelled"] += 1
            raise
        except BaseException:
            self.stats[effective]["failed"] += 1
            raise
        else:
            self.stats[effective]["completed"] += 1
        finally:
            self._release(effective)
        return TenantResult(
            value=value,
            tenant=effective,
            requested_tenant=requested,
            lane=lane,
            queue_wait_ms=grant["queue_wait_ms"],
            service_ms=max((self.clock() - started_at) * 1000, 0.001),
            weight=self.config.weight_for(effective),
            fair_share_slots=grant["fair_share_slots"],
            tenant_in_flight_at_grant=grant["tenant_in_flight"],
            borrowed=grant["borrowed"],
            folded_into_overflow=effective != requested,
        )

    async def _acquire(
        self, tenant: str, requested: str, lane: str
    ) -> dict:
        """Take a slot now, queue for one, or be shed.

        Every arrival joins the queue and dispatch decides
        who runs, so a quiet tenant's arrival takes the
        next freed slot ahead of a noisy tenant's queued
        work through exactly the same path as a slot
        handover. Queue caps are checked after dispatch: a
        cap of 0 means "no queueing", not "no service", so
        a caller granted immediately is admitted even with
        a zero cap. The per-tenant cap is checked first,
        so a caller over its own share hears 429 even when
        the global queue is also full.
        """
        loop = asyncio.get_running_loop()
        self._seq += 1
        waiter = _Waiter(
            tenant=tenant,
            requested_tenant=requested,
            lane=lane,
            seq=self._seq,
            enqueued_at=self.clock(),
            future=loop.create_future(),
        )
        self._queue.append(waiter)
        self._dispatch()
        if waiter.grant is None:
            tenant_depth = self.queued_by_tenant()[tenant]
            reason = None
            if tenant_depth > self.config.max_queue_per_tenant:
                reason = "tenant_queue_full"
            elif self.queued > self.config.max_queue_total:
                reason = "global_queue_full"
            if reason is not None:
                self._queue.remove(waiter)
                waiter.future.cancel()
                self._mark_idle_if_needed(tenant)
                raise self._shed(reason, waiter, 0.0)
            tenant_stats = self.stats[tenant]
            tenant_stats["peak_queue"] = max(
                tenant_stats["peak_queue"], tenant_depth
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
                "wait_exceeded", waiter, waited_ms
            ) from None
        except asyncio.CancelledError:
            self._abandon(waiter)
            self.stats[tenant]["cancelled"] += 1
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
            self._release(waiter.tenant)
        elif not waiter.future.done():
            waiter.future.cancel()
        self._mark_idle_if_needed(waiter.tenant)

    def _eligible(self, tenant: str) -> bool:
        """May this tenant take a slot right now? Only the
        optional hard cap says no; fair share is enforced
        by queue order, not by leaving slots idle."""
        if self.in_flight >= self.config.slots:
            return False
        cap = self.config.max_tenant_slots
        return cap is None or self._in_flight.get(tenant, 0) < cap

    def _dispatch(self) -> None:
        """Grant free slots to the fairest waiters.

        Fairest is lowest normalised service score first —
        the tenant that has received least, per weight —
        then highest lane priority with ageing inside that
        share, then FIFO. Eligibility is checked per waiter, not just
        for the head: a waiter blocked by its tenant's hard
        cap must not block another tenant behind it from
        taking a free slot.
        """
        while self.in_flight < self.config.slots:
            now = self.clock()
            best = None
            best_key = None
            for waiter in self._queue:
                if waiter.future.done():
                    continue  # gave up already
                if not self._eligible(waiter.tenant):
                    continue
                load = self._score(waiter.tenant)
                waited_ms = (now - waiter.enqueued_at) * 1000
                priority = lane_priority(waiter.lane, waited_ms, self.config)
                key = (load, -priority, waiter.seq)
                if best_key is None or key < best_key:
                    best = waiter
                    best_key = key
            if best is None:
                return
            self._queue.remove(best)
            self._grant(best, now)

    def _grant(self, waiter: _Waiter, now: float) -> None:
        tenant = waiter.tenant
        waited_ms = max((now - waiter.enqueued_at) * 1000, 0.0)
        in_flight_before = self._in_flight.get(tenant, 0)
        # The waiter has left the queue, so name its tenant
        # explicitly: it is active by virtue of this grant.
        fair_share = self._fair_share(tenant, extra=tenant)
        borrowed = in_flight_before + 1 > fair_share + 1e-9
        self._in_flight[tenant] = in_flight_before + 1
        tenant_stats = self.stats[tenant]
        tenant_stats["admitted"] += 1
        tenant_stats["peak_in_flight"] = max(
            tenant_stats["peak_in_flight"], self._in_flight[tenant]
        )
        tenant_stats["queue_wait_total_ms"] += waited_ms
        tenant_stats["queue_wait_max_ms"] = max(
            tenant_stats["queue_wait_max_ms"], waited_ms
        )
        if borrowed:
            tenant_stats["borrowed"] += 1
        waiter.grant = {
            "queue_wait_ms": waited_ms,
            "fair_share_slots": round(fair_share, 3),
            "tenant_in_flight": self._in_flight[tenant],
            "borrowed": borrowed,
        }
        waiter.future.set_result(waiter.grant)

    def _release(self, tenant: str) -> None:
        """Free one slot and dispatch: the freed slot goes
        to the waiter whose tenant has received least
        normalised service, which is where borrowed
        capacity is repaid. Completing the call moves its
        normalised unit from in-flight to completed, so
        the tenant's score is unchanged by the release
        itself — it was charged when the slot was taken."""
        self._virtual[tenant] = self._virtual.get(tenant, 0.0) + (
            1.0 / self.config.weight_for(tenant)
        )
        self._in_flight[tenant] -= 1
        self._mark_idle_if_needed(tenant)
        self._dispatch()

    def snapshot(self) -> dict:
        """Per-tenant metrics for /stats, averages included."""
        queued = self.queued_by_tenant()
        tenants = {}
        for tenant in sorted(self.stats):
            tenant_stats = dict(self.stats[tenant])
            admitted = tenant_stats["admitted"]
            tenant_stats["queue_wait_avg_ms"] = (
                round(tenant_stats["queue_wait_total_ms"] / admitted, 1)
                if admitted
                else 0.0
            )
            tenant_stats["queue_wait_total_ms"] = round(
                tenant_stats["queue_wait_total_ms"], 1
            )
            tenant_stats["queue_wait_max_ms"] = round(
                tenant_stats["queue_wait_max_ms"], 1
            )
            tenant_stats["weight"] = self.config.weight_for(tenant)
            tenant_stats["fair_share_slots"] = round(
                self._fair_share(tenant), 3
            )
            tenant_stats["score"] = round(self._score(tenant), 3)
            tenant_stats["in_flight"] = self._in_flight.get(tenant, 0)
            tenant_stats["queued"] = queued.get(tenant, 0)
            tenants[tenant] = tenant_stats
        return tenants


# One shared gate so /stats accumulates across calls, the
# way metrics would in a real service. /reset rebuilds it.
gate = TenantGate()

# Simulated downstream: a countable sleep. The call count
# is the proof that shed work never reached it, and the
# completion order shows whose work actually ran first.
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
    so a noisy burst can show its completion order."""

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


def _shed_response(error: TenantShedError) -> JSONResponse:
    # Retry-After is whole seconds by spec; retry_after_ms
    # in the body carries the finer hint. The status code
    # already says whose limit was hit: 429 for the
    # tenant's own share, 503 for the whole service.
    retry_after_s = max(1, math.ceil(error.retry_after_ms / 1000))
    detail = {
        "tenant_queue_full": (
            "Shed before starting work: this tenant's queue "
            "is full, so the excess is shed against its own "
            "share instead of crowding out other tenants. "
            "Back off, or shed lower-priority work first."
        ),
        "global_queue_full": (
            "Shed before starting work: the shared queue is "
            "full for every tenant, including those inside "
            "their share, so no slot or downstream call was "
            "spent."
        ),
        "wait_exceeded": (
            "Shed before starting work: the queue wait "
            "passed the bound, so the caller is failed "
            "honestly instead of queueing forever."
        ),
    }[error.reason]
    return JSONResponse(
        status_code=error.status_code,
        headers={"Retry-After": str(retry_after_s)},
        content={
            "code": error.reason,
            "detail": detail,
            "tenant": error.tenant,
            "lane": error.lane,
            "tenant_queue_depth": error.tenant_queue_depth,
            "total_queue_depth": error.total_queue_depth,
            "tenant_in_flight": error.tenant_in_flight,
            "fair_share_slots": error.fair_share,
            "waited_ms": round(error.waited_ms, 1),
            "retry_after_ms": error.retry_after_ms,
            "downstream_calls": downstream["calls"],
        },
    )


@app.get("/")
async def index():
    return {
        "message": "Load shedding by tenant demo",
        "endpoints": [
            "/work?delay_ms=40 (headers X-Tenant-Id: acme, "
            "X-Priority-Lane: interactive)",
            "/burst?noisy=4&quiet=2&delay_ms=100 (POST)",
            "/stats",
            "/reset (POST)",
        ],
    }


@app.get("/work")
async def work(
    delay_ms: float = Query(default=40, ge=0, le=10_000),
    fail: bool = Query(default=False),
    x_tenant_id: str | None = Header(default=None),
    x_priority_lane: str | None = Header(default=None),
):
    """One call through the gate. Send X-Tenant-Id to name
    the tenant and X-Priority-Lane for its lane inside
    that tenant's share; omit the tenant for the shared
    anonymous tenant. In production the tenant comes from
    the authenticated credential and the lane is derived
    server-side — both headers here are demo stand-ins."""
    try:
        tenant = parse_tenant(x_tenant_id)
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={"code": "invalid_tenant_id",
                     "detail": str(error)},
        )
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
            _simulated_downstream(delay_ms, fail, tenant),
            tenant=tenant,
            lane=lane,
        )
    except TenantShedError as error:
        return _shed_response(error)
    except RuntimeError as error:
        return JSONResponse(
            status_code=502,
            content={"code": "downstream_failed",
                     "detail": str(error)},
        )
    return JSONResponse(
        headers={
            "X-Tenant-Id": result.tenant,
            "X-Priority-Lane": result.lane,
            "X-Queue-Wait-Ms": str(round(result.queue_wait_ms, 1)),
            "X-Fair-Share-Slots": str(result.fair_share_slots),
        },
        content={
            "status": "done",
            "result": result.value,
            "tenant": result.tenant,
            "requested_tenant": result.requested_tenant,
            "lane": result.lane,
            "queue_wait_ms": round(result.queue_wait_ms, 1),
            "service_ms": round(result.service_ms, 1),
            "weight": result.weight,
            "fair_share_slots": result.fair_share_slots,
            "tenant_in_flight_at_grant": (
                result.tenant_in_flight_at_grant
            ),
            "borrowed": result.borrowed,
            "folded_into_overflow": result.folded_into_overflow,
        },
    )


@app.post("/burst")
async def burst(
    noisy: int = Query(default=4, ge=0, le=100),
    quiet: int = Query(default=2, ge=0, le=100),
    noisy_tenant: str = Query(default="acme"),
    quiet_tenant: str = Query(default="globex"),
    noisy_lane: str = Query(default="batch"),
    quiet_lane: str = Query(default="interactive"),
    delay_ms: float = Query(default=100, ge=0, le=10_000),
    fail: bool = Query(default=False),
):
    """Fire a noisy burst from a single request. The noisy
    tenant's callers are submitted first, then the quiet
    tenant's — so the completion order shows fair shares
    reordering the queue, not arrival order winning."""
    try:
        noisy_name = parse_tenant(noisy_tenant)
        quiet_name = parse_tenant(quiet_tenant)
        noisy_lane_name = parse_lane(noisy_lane)
        quiet_lane_name = parse_lane(quiet_lane)
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={"code": "invalid_burst", "detail": str(error)},
        )
    if noisy_name == quiet_name:
        return JSONResponse(
            status_code=422,
            content={
                "code": "same_tenant",
                "detail": "noisy and quiet tenants must differ, "
                          "or there is no share to be fair about",
            },
        )
    calls = (
        [(f"{noisy_name}-{i + 1}", noisy_name, noisy_lane_name)
         for i in range(noisy)]
        + [(f"{quiet_name}-{i + 1}", quiet_name, quiet_lane_name)
           for i in range(quiet)]
    )
    if not calls:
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
                tenant=tenant,
                lane=lane,
            )
            for label, tenant, lane in calls
        ),
        return_exceptions=True,
    )
    per_tenant: dict = {}
    for (_, tenant, _), outcome in zip(calls, outcomes, strict=True):
        summary = per_tenant.setdefault(
            tenant, {"succeeded": 0, "shed": {}, "failed": 0,
                     "borrowed": 0}
        )
        if isinstance(outcome, TenantResult):
            summary["succeeded"] += 1
            if outcome.borrowed:
                summary["borrowed"] += 1
        elif isinstance(outcome, TenantShedError):
            shed = summary["shed"]
            shed[outcome.reason] = shed.get(outcome.reason, 0) + 1
        elif isinstance(outcome, RuntimeError):
            summary["failed"] += 1
    return {
        "requested": len(calls),
        "per_tenant": per_tenant,
        "completion_order": downstream["completion_order"][order_before:],
        "downstream_calls": downstream["calls"] - calls_before,
        "elapsed_ms": round((time.monotonic() - started_at) * 1000, 1),
    }


@app.get("/stats")
async def stats():
    return {
        "slots": gate.config.slots,
        "default_weight": gate.config.default_weight,
        "tenant_weights": gate.config.tenant_weights,
        "max_tenant_slots": gate.config.max_tenant_slots,
        "max_queue_per_tenant": gate.config.max_queue_per_tenant,
        "max_queue_total": gate.config.max_queue_total,
        "ageing_interval_ms": gate.config.ageing_interval_ms,
        "max_queue_wait_ms": gate.config.max_queue_wait_ms,
        "max_tracked_tenants": gate.config.max_tracked_tenants,
        "tracked_tenants": len(gate._tracked),
        "evicted_tenants": gate.evicted_tenants,
        "folded_requests": gate.folded_requests,
        "in_flight": gate.in_flight,
        "queued": gate.queued,
        "tenants": gate.snapshot(),
        "downstream_calls": downstream["calls"],
        "downstream_peak_in_flight": downstream["peak_in_flight"],
        "completion_order": downstream["completion_order"],
    }


@app.post("/reset")
async def reset(
    slots: int = Query(default=4, ge=1, le=1000),
    default_weight: float = Query(default=1, gt=0, le=1000),
    weights: str = Query(default=""),
    max_tenant_slots: int = Query(default=0, ge=0, le=1000),
    max_queue_per_tenant: int = Query(default=25, ge=0, le=10_000),
    max_queue_total: int = Query(default=100, ge=0, le=100_000),
    ageing_interval_ms: float = Query(default=100, gt=0, le=60_000),
    max_queue_wait_ms: float = Query(default=2000, gt=0, le=60_000),
    max_tracked_tenants: int = Query(default=1000, ge=1, le=100_000),
):
    """Demo-only: fresh gate and counters, optionally
    retuned so the walk-through above needs no restart.
    weights looks like ``acme:3,globex:1``;
    max_tenant_slots=0 means no hard cap (borrowing
    allowed)."""
    global gate
    try:
        config = TenantConfig(
            slots=slots,
            default_weight=default_weight,
            tenant_weights=parse_tenant_weights(weights),
            max_tenant_slots=max_tenant_slots or None,
            max_queue_per_tenant=max_queue_per_tenant,
            max_queue_total=max_queue_total,
            ageing_interval_ms=ageing_interval_ms,
            max_queue_wait_ms=max_queue_wait_ms,
            max_tracked_tenants=max_tracked_tenants,
        )
    except ValueError as error:
        return JSONResponse(
            status_code=422,
            content={"code": "bad_config", "detail": str(error)},
        )
    gate = TenantGate(config)
    downstream.update(
        {"calls": 0, "in_flight": 0, "peak_in_flight": 0,
         "completion_order": []}
    )
    return {
        "status": "reset",
        "slots": slots,
        "default_weight": default_weight,
        "tenant_weights": config.tenant_weights,
        "max_tenant_slots": config.max_tenant_slots,
        "max_queue_per_tenant": max_queue_per_tenant,
        "max_queue_total": max_queue_total,
        "ageing_interval_ms": ageing_interval_ms,
        "max_queue_wait_ms": max_queue_wait_ms,
        "max_tracked_tenants": max_tracked_tenants,
    }




# ---------------------------------------------------------------------------
# Tests (pytest 56_tenant_load_shedding.py -v)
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
        TenantConfig(slots=0)
    with pytest.raises(ValueError):
        TenantConfig(default_weight=0)
    with pytest.raises(ValueError):
        TenantConfig(tenant_weights={"acme": 0})
    with pytest.raises(ValueError):
        TenantConfig(tenant_weights={"not a tenant!": 2})
    # A hard cap above the bulkhead width caps nothing.
    with pytest.raises(ValueError):
        TenantConfig(slots=2, max_tenant_slots=3)
    with pytest.raises(ValueError):
        TenantConfig(max_queue_per_tenant=-1)
    with pytest.raises(ValueError):
        TenantConfig(rejoin_credit_after_ms=-1)
    # Ageing too slow to promote before the wait bound.
    with pytest.raises(ValueError):
        TenantConfig(ageing_interval_ms=1000, max_queue_wait_ms=2000)
    with pytest.raises(ValueError):
        TenantConfig(max_tracked_tenants=0)


def test_parse_tenant_lane_and_weights():
    assert parse_tenant(None) == "anonymous"
    assert parse_tenant(" Acme ") == "acme"
    assert parse_tenant("tenant-42_x") == "tenant-42_x"
    for bad in ("", "not a tenant!", "-acme", "a" * 65, "acme.inc"):
        with pytest.raises(ValueError):
            parse_tenant(bad)
    assert parse_lane(None) == "standard"
    assert parse_lane(" Batch ") == "batch"
    with pytest.raises(ValueError):
        parse_lane("urgent")
    assert parse_tenant_weights("") == {}
    assert parse_tenant_weights("acme:3, globex:1.5") == {
        "acme": 3.0,
        "globex": 1.5,
    }
    for bad in ("acme", "acme:0", "acme:heavy", "not a tenant!:2"):
        with pytest.raises(ValueError):
            parse_tenant_weights(bad)


def test_fair_share_and_tenant_score_arithmetic():
    # Alone in the system, a tenant is entitled to all of it.
    assert fair_share_slots(1.0, [1.0], 4) == 4.0
    # Equal tenants split evenly; weights split 3:1.
    assert fair_share_slots(1.0, [1.0, 1.0], 4) == 2.0
    assert fair_share_slots(3.0, [3.0, 1.0], 4) == 3.0
    assert fair_share_slots(1.0, [3.0, 1.0], 4) == 1.0
    # Equally served tenants have equal scores, whatever
    # their weights: completed service and held slots
    # count the same, per weight.
    assert tenant_score(1.0, 0, 3.0) == tenant_score(0.0, 1, 1.0) == 1.0
    assert tenant_score(0.0, 0, 1.0) < tenant_score(0.0, 1, 3.0)
    # Finishing short calls raises the score: three
    # completed calls at weight 1 score more than one
    # slot currently held.
    assert tenant_score(3.0, 0, 1.0) > tenant_score(0.0, 1, 1.0)


def test_quiet_tenant_takes_next_freed_slot_ahead_of_noisy_queue():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=2))
        started = []
        release_1, release_2 = asyncio.Event(), asyncio.Event()
        acme_1 = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release_1),
            tenant="acme", lane="batch"))
        acme_2 = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-2", release_2),
            tenant="acme", lane="batch"))
        await _settle()
        # Acme alone holds both slots; that is its fair
        # share while globex is absent, not borrowing.
        assert started == ["acme-1", "acme-2"]
        acme_3 = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-3"),
            tenant="acme", lane="batch"))
        release_3 = asyncio.Event()
        globex_1 = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1", release_3),
            tenant="globex", lane="interactive"))
        await _settle()
        assert gate_.queued_by_tenant() == {"acme": 1, "globex": 1}
        # One slot frees. Running work was not pre-empted,
        # but the freed slot goes to globex (nothing
        # running, under its share), not to acme's queued
        # call, even though acme arrived first.
        release_1.set()
        await _settle()
        assert started == ["acme-1", "acme-2", "globex-1"]
        release_2.set()
        release_3.set()
        results = await asyncio.gather(
            acme_1, acme_2, acme_3, globex_1)
        assert started[-1] == "acme-3"
        assert results[0].borrowed is False
        assert gate_.in_flight == 0
        assert gate_.queued == 0

    asyncio.run(scenario())


def test_borrowing_idle_capacity_past_fair_share():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=4))
        started = []
        release = asyncio.Event()
        globex = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1", release),
            tenant="globex"))
        await _settle()
        acme_tasks = []
        for i in range(3):
            acme_tasks.append(asyncio.create_task(gate_.run(
                _recording_factory(started, f"acme-{i + 1}", release),
                tenant="acme")))
            await _settle()
        # Equal weights, 4 slots: fair share is 2 each.
        # Globex holds 1, so acme's third call borrows the
        # idle slot instead of queueing beside it.
        assert started == ["globex-1", "acme-1", "acme-2", "acme-3"]
        release.set()
        globex_result, *acme_results = await asyncio.gather(
            globex, *acme_tasks)
        assert globex_result.borrowed is False
        assert [r.borrowed for r in acme_results] == [False, False, True]
        assert acme_results[-1].fair_share_slots == 2.0
        assert gate_.snapshot()["acme"]["borrowed"] == 1

    asyncio.run(scenario())


def test_hard_cap_leaves_slot_idle_for_other_tenants():
    async def scenario():
        gate_ = TenantGate(
            TenantConfig(slots=3, max_tenant_slots=1))
        started = []
        release = asyncio.Event()
        acme_1 = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme"))
        acme_2 = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-2"),
            tenant="acme"))
        await _settle()
        # Strict isolation: acme's second call queues even
        # though two slots are physically free.
        assert started == ["acme-1"]
        assert gate_.in_flight == 1
        # Another tenant is not blocked behind it.
        result = await gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex")
        assert result.value == "globex-1"
        release.set()
        await asyncio.gather(acme_1, acme_2)
        assert started[-1] == "acme-2"

    asyncio.run(scenario())


def test_weighted_tenants_split_a_freed_wave_by_weight():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=4, tenant_weights={"acme": 3.0, "globex": 1.0}))
        started = []
        releases = [asyncio.Event() for _ in range(4)]
        holders = [
            asyncio.create_task(gate_.run(
                _recording_factory(started, f"holder-{i}", releases[i]),
                tenant="holder"))
            for i in range(4)
        ]
        await _settle()
        queued = []
        for i in range(4):
            queued.append(asyncio.create_task(gate_.run(
                _recording_factory(started, f"acme-{i + 1}"),
                tenant="acme")))
        for i in range(2):
            queued.append(asyncio.create_task(gate_.run(
                _recording_factory(started, f"globex-{i + 1}"),
                tenant="globex")))
        await _settle()
        assert gate_.queued == 6
        for release in releases:
            release.set()
            await _settle()
        await asyncio.gather(*holders, *queued)
        # The first freed wave splits 3:1 by weight —
        # acme, globex, acme, acme — not 4:0 by arrival.
        wave = [label for label in started
                if not label.startswith("holder")]
        assert wave[:4] == ["acme-1", "globex-1", "acme-2", "acme-3"]
        assert sorted(wave[4:]) == ["acme-4", "globex-2"]

    asyncio.run(scenario())


def test_tenant_fairness_beats_lane_across_tenants():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=1))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-holder", release),
            tenant="acme"))
        await _settle()
        acme_interactive = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-interactive"),
            tenant="acme", lane="interactive"))
        globex_batch = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-batch"),
            tenant="globex", lane="batch"))
        await _settle()
        release.set()
        await asyncio.gather(holder, acme_interactive, globex_batch)
        # Acme is over its share and globex under its own,
        # so globex's batch call goes before acme's
        # interactive call: lane orders a tenant's own
        # work, it does not buy another tenant's share.
        assert started == [
            "acme-holder", "globex-batch", "acme-interactive"]

    asyncio.run(scenario())


def test_lane_orders_work_inside_a_tenants_share():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=1))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "holder", release),
            tenant="holder"))
        await _settle()
        batch = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-batch"),
            tenant="acme", lane="batch"))
        interactive = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-interactive"),
            tenant="acme", lane="interactive"))
        await _settle()
        release.set()
        await asyncio.gather(holder, batch, interactive)
        assert started == ["holder", "acme-interactive", "acme-batch"]

    asyncio.run(scenario())


def test_ageing_promotes_own_batch_past_fresh_interactive():
    async def scenario():
        clock = FakeClock()
        gate_ = TenantGate(TenantConfig(slots=1), clock=clock)
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "holder", release),
            tenant="holder"))
        await _settle()
        batch = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-batch"),
            tenant="acme", lane="batch"))
        await _settle()
        # Four ageing intervals: batch priority 1 + 4 = 5,
        # past fresh interactive work's 4 — inside acme's
        # share, batch is delayed, not starved.
        clock.advance_ms(400)
        interactive = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-interactive"),
            tenant="acme", lane="interactive"))
        await _settle()
        release.set()
        await asyncio.gather(holder, batch, interactive)
        assert started == ["holder", "acme-batch", "acme-interactive"]

    asyncio.run(scenario())


def test_tenant_queue_full_sheds_only_that_tenant_with_429():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=1, max_queue_per_tenant=1, max_queue_total=10))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme"))
        await _settle()
        queued = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-2"), tenant="acme"))
        await _settle()
        with pytest.raises(TenantShedError) as caught:
            await gate_.run(
                _recording_factory(started, "acme-3"), tenant="acme")
        error = caught.value
        assert error.reason == "tenant_queue_full"
        assert error.status_code == 429
        assert "acme-3" not in started  # never reached downstream
        # Globex still has its own queue space.
        globex = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex"))
        await _settle()
        release.set()
        await asyncio.gather(holder, queued, globex)
        assert gate_.snapshot()["acme"]["shed_tenant_queue_full"] == 1
        assert gate_.snapshot()["globex"]["admitted"] == 1

    asyncio.run(scenario())


def test_global_queue_full_sheds_with_503():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=1, max_queue_per_tenant=10, max_queue_total=1))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme"))
        await _settle()
        queued = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex"))
        await _settle()
        with pytest.raises(TenantShedError) as caught:
            await gate_.run(
                _recording_factory(started, "initech-1"),
                tenant="initech")
        error = caught.value
        # Initech is inside its own share; the service as a
        # whole is saturated, so this is a 503, not a 429.
        assert error.reason == "global_queue_full"
        assert error.status_code == 503
        assert "initech-1" not in started
        release.set()
        await asyncio.gather(holder, queued)

    asyncio.run(scenario())


def test_zero_queue_cap_means_no_queueing_not_no_service():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=1, max_queue_per_tenant=0, max_queue_total=0))
        started = []
        result = await gate_.run(
            _recording_factory(started, "acme-1"), tenant="acme")
        assert result.value == "acme-1"
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-2", release),
            tenant="acme"))
        await _settle()
        with pytest.raises(TenantShedError) as caught:
            await gate_.run(
                _recording_factory(started, "globex-1"),
                tenant="globex")
        assert caught.value.reason == "tenant_queue_full"
        release.set()
        await holder

    asyncio.run(scenario())


def test_wait_past_the_bound_is_shed_honestly():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=1, max_queue_wait_ms=30,
            ageing_interval_ms=5))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme"))
        await _settle()
        with pytest.raises(TenantShedError) as caught:
            await gate_.run(
                _recording_factory(started, "globex-1"),
                tenant="globex")
        error = caught.value
        assert error.reason == "wait_exceeded"
        assert error.status_code == 503
        assert error.waited_ms >= 30
        assert "globex-1" not in started
        release.set()
        await holder
        assert gate_.snapshot()["globex"]["shed_wait_exceeded"] == 1
        assert gate_.in_flight == 0

    asyncio.run(scenario())


def test_cancelling_queued_caller_leaks_no_slot():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=1))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme"))
        await _settle()
        queued = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex"))
        await _settle()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        release.set()
        await holder
        result = await gate_.run(
            _recording_factory(started, "globex-2"), tenant="globex")
        assert result.value == "globex-2"
        assert gate_.snapshot()["globex"]["cancelled"] == 1
        assert gate_.in_flight == 0
        assert gate_.queued == 0

    asyncio.run(scenario())


def test_failure_frees_the_slot_and_is_counted_per_tenant():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=1))
        started = []
        with pytest.raises(RuntimeError):
            await gate_.run(
                _recording_factory(started, "acme-1", fail=True),
                tenant="acme")
        result = await gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex")
        assert result.value == "globex-1"
        assert gate_.snapshot()["acme"]["failed"] == 1
        assert gate_.snapshot()["globex"]["completed"] == 1
        assert gate_.in_flight == 0

    asyncio.run(scenario())


def test_new_tenant_folds_into_overflow_when_table_is_full_and_busy():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=2, max_tracked_tenants=2))
        started = []
        release = asyncio.Event()
        holders = [
            asyncio.create_task(gate_.run(
                _recording_factory(started, f"{name}-1", release),
                tenant=name))
            for name in ("acme", "globex")
        ]
        await _settle()
        # Both tracked tenants are busy, so initech cannot
        # evict either and folds into the overflow bucket
        # instead of minting a fresh share.
        initech = asyncio.create_task(gate_.run(
            _recording_factory(started, "initech-1"),
            tenant="initech"))
        await _settle()
        assert gate_.queued_by_tenant() == {OVERFLOW_TENANT: 1}
        assert gate_.folded_requests == 1
        release.set()
        *_, initech_result = await asyncio.gather(*holders, initech)
        assert initech_result.tenant == OVERFLOW_TENANT
        assert initech_result.requested_tenant == "initech"
        assert initech_result.folded_into_overflow is True

    asyncio.run(scenario())


def test_idle_tenant_is_evicted_to_make_room_for_a_new_one():
    async def scenario():
        gate_ = TenantGate(TenantConfig(
            slots=2, max_tracked_tenants=2))
        started = []
        await gate_.run(
            _recording_factory(started, "acme-1"), tenant="acme")
        await gate_.run(
            _recording_factory(started, "globex-1"), tenant="globex")
        result = await gate_.run(
            _recording_factory(started, "initech-1"), tenant="initech")
        # Acme was idle and least recently used, so it was
        # evicted; initech is tracked under its own name.
        assert result.tenant == "initech"
        assert result.folded_into_overflow is False
        assert gate_.evicted_tenants == 1
        assert "acme" not in gate_.snapshot()
        assert "initech" in gate_.snapshot()

    asyncio.run(scenario())


def test_work_endpoint_tenant_header_default_and_invalid():
    assert client.post("/reset?slots=2").status_code == 200
    response = client.get(
        "/work?delay_ms=5",
        headers={"X-Tenant-Id": "acme",
                 "X-Priority-Lane": "interactive"})
    assert response.status_code == 200
    body = response.json()
    assert body["tenant"] == "acme"
    assert body["lane"] == "interactive"
    assert body["borrowed"] is False
    assert response.headers["x-tenant-id"] == "acme"
    assert "x-fair-share-slots" in response.headers
    # No tenant header: the shared anonymous tenant.
    response = client.get("/work?delay_ms=5")
    assert response.status_code == 200
    assert response.json()["tenant"] == "anonymous"
    # Malformed tenant and lane are 400s, not new shares.
    response = client.get(
        "/work", headers={"X-Tenant-Id": "not a tenant!"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_tenant_id"
    response = client.get(
        "/work", headers={"X-Tenant-Id": "acme",
                          "X-Priority-Lane": "urgent"})
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_priority_lane"


def test_burst_quiet_tenant_finishes_ahead_of_noisy_queue():
    assert client.post("/reset?slots=2").status_code == 200
    response = client.post("/burst?noisy=4&quiet=2&delay_ms=60")
    assert response.status_code == 200
    body = response.json()
    assert body["requested"] == 6
    assert body["per_tenant"]["acme"]["succeeded"] == 4
    assert body["per_tenant"]["globex"]["succeeded"] == 2
    assert body["downstream_calls"] == 6
    order = body["completion_order"]
    # Acme submitted first and sent twice as much, but
    # both globex calls finish before acme's last queued
    # call: the flood is shed against its own share of
    # the queue order, not globex's.
    assert order.index("globex-1") < order.index("acme-4")
    assert order.index("globex-2") < order.index("acme-4")


def test_burst_sheds_against_each_tenants_own_queue_cap():
    assert client.post(
        "/reset?slots=2&max_queue_per_tenant=1"
        "&max_queue_total=10").status_code == 200
    response = client.post("/burst?noisy=4&quiet=2&delay_ms=60")
    assert response.status_code == 200
    body = response.json()
    # Two acme calls run, one queues, one is shed against
    # acme's cap; one globex call queues, one is shed
    # against globex's. Shed work never reached downstream.
    assert body["per_tenant"]["acme"]["succeeded"] == 3
    assert body["per_tenant"]["acme"]["shed"] == {
        "tenant_queue_full": 1}
    assert body["per_tenant"]["globex"]["succeeded"] == 1
    assert body["per_tenant"]["globex"]["shed"] == {
        "tenant_queue_full": 1}
    assert body["downstream_calls"] == 4


def test_reset_stats_and_bad_config():
    response = client.post("/reset?slots=4&weights=acme:3,globex:1")
    assert response.status_code == 200
    assert response.json()["tenant_weights"] == {
        "acme": 3.0, "globex": 1.0}
    assert client.get(
        "/work?delay_ms=5",
        headers={"X-Tenant-Id": "acme"}).status_code == 200
    stats = client.get("/stats").json()
    assert stats["slots"] == 4
    assert stats["tenants"]["acme"]["admitted"] == 1
    assert stats["tenants"]["acme"]["weight"] == 3.0
    assert stats["tracked_tenants"] == 1
    # Bad weights and unreachable caps are 422s.
    assert client.post(
        "/reset?weights=acme:0").status_code == 422
    assert client.post(
        "/reset?ageing_interval_ms=1000&max_queue_wait_ms=2000"
    ).status_code == 422
    assert client.post(
        "/reset?slots=2&max_tenant_slots=3").status_code == 422


def test_works_under_hub_mount():
    hub = FastAPI()
    hub.mount("/56", app)
    hub_client = TestClient(hub)
    assert hub_client.post("/56/reset?slots=2").status_code == 200
    response = hub_client.get(
        "/56/work?delay_ms=5", headers={"X-Tenant-Id": "acme"})
    assert response.status_code == 200
    assert response.json()["tenant"] == "acme"
    assert hub_client.get("/56/stats").status_code == 200


def test_short_calls_do_not_starve_a_waiting_tenant():
    async def scenario():
        gate_ = TenantGate(TenantConfig(slots=1))
        started = []
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-1", release),
            tenant="acme", lane="batch"))
        await _settle()
        queued = [
            asyncio.create_task(gate_.run(
                _recording_factory(started, f"acme-{i}"),
                tenant="acme", lane="batch"))
            for i in (2, 3, 4)
        ]
        globex = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1"),
            tenant="globex", lane="batch"))
        await _settle()
        release.set()
        await asyncio.gather(holder, *queued, globex)
        # Same lane, acme queued first and sent more, but
        # each completed acme call raised acme's score, so
        # globex runs second instead of after acme's whole
        # queue drains.
        assert started[1] == "globex-1"
        assert started[0] == "acme-1"
        assert sorted(started[2:]) == ["acme-2", "acme-3", "acme-4"]

    asyncio.run(scenario())


def test_rejoin_credit_only_after_a_real_absence():
    async def scenario(absent_ms: float) -> list:
        clock = FakeClock()
        gate_ = TenantGate(
            TenantConfig(slots=1, rejoin_credit_after_ms=1000),
            clock=clock)
        started = []
        # Acme is served twice, then goes idle.
        for i in (1, 2):
            await gate_.run(
                _recording_factory(started, f"acme-{i}"),
                tenant="acme")
        release = asyncio.Event()
        holder = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-1", release),
            tenant="globex"))
        await _settle()
        globex_queued = asyncio.create_task(gate_.run(
            _recording_factory(started, "globex-2"), tenant="globex"))
        await _settle()
        clock.advance_ms(absent_ms)
        acme_return = asyncio.create_task(gate_.run(
            _recording_factory(started, "acme-3"), tenant="acme"))
        await _settle()
        release.set()
        await asyncio.gather(holder, globex_queued, acme_return)
        return started

    # A brief pause earns no credit: acme keeps its old
    # score and queues behind globex's waiting call.
    paused = asyncio.run(scenario(0))
    assert paused.index("globex-2") < paused.index("acme-3")
    # A real absence earns the one-unit credit: acme
    # rejoins below globex and takes the next slot.
    absent = asyncio.run(scenario(2000))
    assert absent.index("acme-3") < absent.index("globex-2")
