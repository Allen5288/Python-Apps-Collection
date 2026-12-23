"""57 — Graceful degradation: serve a cheaper answer
instead of an error, and say so in the response.

Modules 47-56 decide what runs, in what order, and what
is shed: deadlines (47), retries (48), a circuit breaker
(49), bulkheads (50), hedged requests (51), coalescing
(52), adaptive limits (53), deadline-aware admission
(54), priority lanes (55), and load shedding by tenant
(56). Every one of those answers overload the same way
in the end — with an error. Sometimes that is right.
But a product page whose reviews service is slow is not
down; it is a product page without reviews. A price
checked thirty seconds ago, labelled as thirty seconds
old, is often worth more to a shopper than a 503. This
module is the other half of shedding: a fidelity ladder
the service walks down under pressure, one rung at a
time, with a hard floor below which an honest 503 beats
serving something misleading.

The demo is a product page assembled from four sections:
``core`` (name, price, stock — the part a purchase
decision rests on) and three optional sections
(``reviews``, ``recommendations``, ``delivery``). Each
section is a separate downstream call with its own
latency and failure mode, which is what makes the
sections independently droppable.

(a) **Decide the ladder before the incident, section by
section.** Degradation is a product decision written in
code, not an improvisation at 3 a.m. Each section is
classified up front: core is essential and is never
fabricated, never defaulted, and never silently old;
optional sections may be reduced or omitted. The ladder
here, from best to worst, is:

- ``full`` — every section fresh from its downstream.
- ``reduced`` — core fresh; reviews collapse to a count
  and average (no review bodies), recommendations
  truncate to the top item. Cheaper to build and to
  render, still true.
- ``partial`` — core fresh; optional sections omitted
  entirely and named in ``omitted``.
- ``stale`` — the last complete snapshot, served from
  cache inside a stated freshness bound, with its age
  in the response. No downstream is called at all.
- shed — 503 with ``Retry-After``. The floor.

The order matters: dropping optional work keeps the
core fresh, so it comes before serving anything old.
Stale is the last rung before the floor because it
trades correctness-in-time for availability, and that
trade needs the tightest bound of all.

(b) **Pressure moves you down the ladder; failure moves
you down it too, but only as far as the failure
reaches.** Two different triggers share the ladder.
Load pressure is measured here as requests in flight
against stated thresholds: past ``reduced_at`` the
optional sections shrink, past ``partial_at`` they are
dropped, past ``stale_at`` a usable cache snapshot is
served instead of calling downstream at all. That is
load shedding (modules 50/55/56) with a softer landing:
the work shed is the optional work first, and the
caller still gets an answer. Failure is narrower: an
optional section that errors or misses its own timeout
degrades the response to ``partial`` and names the
section — it never fails the page, and it never touches
the core. A core failure is the serious one: fall back
to a stale snapshot if one is inside the bound,
otherwise the floor, 503. A slow optional section must
not be allowed to hold the page hostage either, so
every section gets its own timeout budget (module 47's
deadline, applied per section): optional sections that
miss theirs are omitted, not awaited.

(c) **Stale is a contract, not a hope.** Three rules
keep stale serving honest. First, a bound:
``max_stale_seconds`` is the oldest snapshot that may
ever be served, checked against a monotonic clock at
serve time; one second past it, the answer is 503, not
an older page. Second, a label: every response carries
a ``degradation`` block (level, reasons, omitted
sections, snapshot age, where it was served from) and
an ``X-Degradation`` header, so a caller — or a shopper
looking at a price — can tell a degraded answer from a
full one without guessing. A degraded answer that looks
identical to a full one is not degradation, it is a
lie with good uptime. Third, a scope: stale data may
inform browsing, never a transaction. The price and
stock in a stale snapshot must be revalidated at
checkout; this module serves pages, and anything that
charges a card re-checks the core first. Callers who
cannot use a degraded answer at all say so
(``require=fresh``) and get the honest 503 instead —
degradation is offered, never imposed on a caller who
has declared they need the truth.

(d) **Never let a degraded answer poison the cache.**
Only a complete, full-fidelity snapshot is stored.
A partial response is not cached as if the omitted
sections were empty — "reviews were down" and "this
product has no reviews" are different facts, and
caching the first as the second serves the lie long
after the outage ends. A reduced response is not
cached either: a truncated recommendation list is not
the list. And a stale serve does not refresh the
snapshot's timestamp, because that would quietly extend
the freshness bound every time someone looked — the
age in the response must keep growing until a real
full fetch replaces the snapshot. The cache itself is
capped with least-recently-used eviction, like module
56's tenant table: product ids are unbounded input,
and the fallback store must not become the memory bug.

(e) **Count degradation by level and reason, or you
will not notice living on a lower rung.** A service
that quietly serves ``partial`` for a week has an
outage nobody paged on. ``/stats`` counts responses by
level and by reason (pressure, section failure, section
timeout, core failure), omitted sections by name, stale
serves with the oldest age served, and sheds at the
floor. The alert worth having is not "errors are up" —
degradation exists to keep errors down — it is "the
share of full responses dropped", which is the same
incident seen from the customer's side.

When to use this: read-heavy pages and APIs assembled
from several downstreams, where some sections are
clearly optional and slightly-old data inside a stated
bound is genuinely useful — catalogues, dashboards,
feeds, search results with facets dropped before
results are. When not to: anything transactional or
safety-relevant (balances, stock reservation, dosage,
permissions), where a stale or partial answer acted on
as current is worse than an error; single-downstream
services with nothing optional to drop (the breaker in
module 49 and the bulkhead in module 50 are the whole
answer); and as a substitute for capacity, because a
ladder you live on permanently is just a smaller
product with extra steps.

Honest limits: pressure here is requests in flight in
one process, a demo stand-in — a real signal blends
downstream latency, error rate and queue depth (module
53's gradient is one input), and per-process counts
understate fleet-wide pressure exactly as in modules
50/53/54/55/56. The cache is per-process too, so a
stale snapshot exists only on replicas that fetched the
product while healthy; a cold replica sheds at the
floor where a warm one degrades. Thresholds and the
stale bound are product judgements — how old a price
may be is a business and possibly legal question, not
a number the code can discover. And degradation hides
pain by design: without the level metrics in (e), the
first symptom of a dying reviews service is a customer
asking why reviews vanished last Tuesday.

The downstreams here are simulated section stubs with
settable latency and failure, and every call is counted,
so "the degraded path never called that section" is
directly visible in ``/stats``.

Run:
    fastapi dev 57_graceful_degradation.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /57/, /57/product/<id>, /57/stats, /57/reset.

Try:
    # A full page: every section fresh, level "full".
    curl -X POST http://127.0.0.1:8000/reset
    curl -i http://127.0.0.1:8000/product/sku-1
    # Reviews down: still 200, level "partial",
    # omitted ["reviews"], X-Degradation: partial.
    curl -X POST 'http://127.0.0.1:8000/reset?fail=reviews'
    curl -i http://127.0.0.1:8000/product/sku-1
    # Core down, but sku-1 was fetched while healthy:
    # prime the cache, break the core, age the snapshot.
    curl -X POST http://127.0.0.1:8000/reset
    curl http://127.0.0.1:8000/product/sku-1
    curl -X POST 'http://127.0.0.1:8000/reset?fail=core&keep_cache=true'
    curl -X POST 'http://127.0.0.1:8000/advance-clock?seconds=45'
    curl -i http://127.0.0.1:8000/product/sku-1
         -> level "stale", age_seconds about 45
    # Past the bound (default max stale 120s) the floor:
    curl -X POST 'http://127.0.0.1:8000/advance-clock?seconds=120'
    curl -i http://127.0.0.1:8000/product/sku-1
         -> 503, Retry-After, no invented price
    # A caller who needs the truth opts out of stale:
    curl -i 'http://127.0.0.1:8000/product/sku-1?require=fresh'
    curl http://127.0.0.1:8000/stats
         -> responses by level and reason, section calls

Try the docs page, then the tests:
pytest 57_graceful_degradation.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="57 — Graceful degradation")

CORE = "core"
OPTIONAL_SECTIONS = ("reviews", "recommendations", "delivery")
ALL_SECTIONS = (CORE,) + OPTIONAL_SECTIONS

LEVEL_FULL = "full"
LEVEL_REDUCED = "reduced"
LEVEL_PARTIAL = "partial"
LEVEL_STALE = "stale"
# Worst-first ordering, for "the lower of two rungs".
LEVEL_RANK = {
    LEVEL_FULL: 0,
    LEVEL_REDUCED: 1,
    LEVEL_PARTIAL: 2,
    LEVEL_STALE: 3,
}


def _worse(a: str, b: str) -> str:
    return a if LEVEL_RANK[a] >= LEVEL_RANK[b] else b


@dataclass
class DegradationConfig:
    """The ladder, stated as numbers a product owner set.

    Pressure thresholds are requests in flight (including
    the request being decided): at ``reduced_at`` the
    optional sections shrink, at ``partial_at`` they are
    dropped, at ``stale_at`` a usable snapshot is served
    without calling downstream. ``fresh_ttl_seconds`` is
    how long a snapshot may be served as current;
    ``max_stale_seconds`` is the hard floor — no snapshot
    older than that is ever served. Section timeouts are
    per-section budgets: optional sections that miss
    theirs are omitted, a core that misses its falls
    back to stale or the floor.
    """

    reduced_at: int = 4
    partial_at: int = 8
    stale_at: int = 16
    fresh_ttl_seconds: float = 5.0
    max_stale_seconds: float = 120.0
    core_timeout_seconds: float = 0.5
    optional_timeout_seconds: float = 0.2
    retry_after_seconds: int = 5
    max_cached_products: int = 128

    def __post_init__(self) -> None:
        if not 1 <= self.reduced_at <= self.partial_at <= self.stale_at:
            raise ValueError(
                "thresholds must satisfy "
                "1 <= reduced_at <= partial_at <= stale_at"
            )
        if self.fresh_ttl_seconds < 0:
            raise ValueError("fresh_ttl_seconds must be >= 0")
        if self.max_stale_seconds < self.fresh_ttl_seconds:
            raise ValueError(
                "max_stale_seconds must be >= fresh_ttl_seconds: "
                "the floor cannot sit above the fresh window"
            )
        if self.core_timeout_seconds <= 0:
            raise ValueError("core_timeout_seconds must be > 0")
        if self.optional_timeout_seconds <= 0:
            raise ValueError("optional_timeout_seconds must be > 0")
        if self.retry_after_seconds < 1:
            raise ValueError("retry_after_seconds must be >= 1")
        if self.max_cached_products < 1:
            raise ValueError("max_cached_products must be >= 1")

    def pressure_level(self, in_flight: int) -> str:
        """Rung pressure alone puts this request on."""
        if in_flight >= self.stale_at:
            return LEVEL_STALE
        if in_flight >= self.partial_at:
            return LEVEL_PARTIAL
        if in_flight >= self.reduced_at:
            return LEVEL_REDUCED
        return LEVEL_FULL


class SectionError(Exception):
    """One downstream section failed; carries its name."""

    def __init__(self, section: str, kind: str) -> None:
        super().__init__(f"{section}: {kind}")
        self.section = section
        self.kind = kind  # "error" or "timeout"


class ShedError(Exception):
    """The floor: no honest answer exists for this caller."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_fail_sections(raw: str | None) -> frozenset[str]:
    """Parse ``fail=reviews,core``; unknown names are a 400.

    A typo'd section name in a demo control must fail
    loudly, not silently simulate a healthy downstream.
    """
    if not raw:
        return frozenset()
    names = frozenset(part.strip() for part in raw.split(",") if part.strip())
    unknown = names - frozenset(ALL_SECTIONS)
    if unknown:
        raise ValueError(
            f"unknown section(s): {', '.join(sorted(unknown))}; "
            f"expected any of {', '.join(ALL_SECTIONS)}"
        )
    return names


class SectionStub:
    """Simulated per-section downstreams, calls counted.

    Deterministic content per product, a ``version`` on
    the core that increments per successful fetch (so a
    stale snapshot is visibly an older version), settable
    latency per section kind, and a set of sections that
    fail. Counting every call is what lets tests and
    ``/stats`` prove a degraded path never called a
    section it claims to have skipped.
    """

    def __init__(
        self,
        *,
        core_latency_seconds: float = 0.01,
        optional_latency_seconds: float = 0.01,
        fail: frozenset[str] = frozenset(),
    ) -> None:
        if core_latency_seconds < 0 or optional_latency_seconds < 0:
            raise ValueError("latencies must be >= 0")
        self.core_latency_seconds = core_latency_seconds
        self.optional_latency_seconds = optional_latency_seconds
        self.fail = fail
        self.calls: dict[str, int] = {name: 0 for name in ALL_SECTIONS}
        self._core_version: dict[str, int] = {}

    async def fetch(self, section: str, product_id: str) -> dict:
        self.calls[section] += 1
        latency = (
            self.core_latency_seconds
            if section == CORE
            else self.optional_latency_seconds
        )
        if latency:
            await asyncio.sleep(latency)
        if section in self.fail:
            raise SectionError(section, "error")
        if section == CORE:
            version = self._core_version.get(product_id, 0) + 1
            self._core_version[product_id] = version
            return {
                "id": product_id,
                "name": f"Product {product_id}",
                "price_cents": 4999,
                "stock": 7,
                "version": version,
            }
        if section == "reviews":
            return {
                "count": 3,
                "average": 4.5,
                "items": [
                    {"stars": 5, "text": "Sturdy and quiet."},
                    {"stars": 4, "text": "Good value."},
                    {"stars": 4, "text": "Arrived early."},
                ],
            }
        if section == "recommendations":
            return {
                "items": [
                    {"id": f"{product_id}-case", "name": "Carry case"},
                    {"id": f"{product_id}-stand", "name": "Desk stand"},
                    {"id": f"{product_id}-cable", "name": "Spare cable"},
                ]
            }
        return {"estimate_days": 2, "carrier": "standard post"}


def reduce_section(section: str, payload: dict) -> dict:
    """The reduced-fidelity form of an optional section.

    Reviews keep their count and average but lose the
    bodies; recommendations keep only the top item;
    delivery is already small and passes through. Every
    reduced payload is marked, so a client rendering it
    knows it is looking at a summary, not the whole.
    """
    if section == "reviews":
        return {
            "count": payload["count"],
            "average": payload["average"],
            "items": [],
            "reduced": True,
        }
    if section == "recommendations":
        return {"items": payload["items"][:1], "reduced": True}
    return payload


@dataclass
class Snapshot:
    """One complete page, stored only at full fidelity."""

    sections: dict[str, dict]
    stored_at: float


@dataclass
class PageResult:
    product_id: str
    level: str
    sections: dict[str, dict]
    reasons: list[str] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)
    served_from: str = "downstream"  # or "cache"
    age_seconds: float | None = None

    def body(self) -> dict:
        return {
            "product_id": self.product_id,
            "sections": self.sections,
            "degradation": {
                "level": self.level,
                "reasons": self.reasons,
                "omitted": self.omitted,
                "served_from": self.served_from,
                "age_seconds": (
                    None
                    if self.age_seconds is None
                    else round(self.age_seconds, 3)
                ),
            },
        }


class ProductPageService:
    """Assembles product pages down a fidelity ladder.

    ``clock`` is injectable so freshness bounds are
    tested without sleeping; the endpoint layer passes a
    monotonic clock plus a demo offset. All counters live
    here so ``/stats`` reports the ladder as customers
    experienced it, not as the downstreams logged it.
    """

    def __init__(
        self,
        config: DegradationConfig | None = None,
        stub: SectionStub | None = None,
        clock=time.monotonic,
    ) -> None:
        self.config = config or DegradationConfig()
        self.stub = stub or SectionStub()
        self.clock = clock
        self.in_flight = 0
        self._cache: OrderedDict[str, Snapshot] = OrderedDict()
        self.by_level: dict[str, int] = {
            LEVEL_FULL: 0,
            LEVEL_REDUCED: 0,
            LEVEL_PARTIAL: 0,
            LEVEL_STALE: 0,
            "shed": 0,
        }
        self.by_reason: dict[str, int] = {}
        self.omitted_counts: dict[str, int] = {
            name: 0 for name in OPTIONAL_SECTIONS
        }
        self.oldest_stale_age_seconds = 0.0
        self.cache_evictions = 0

    # -- cache -----------------------------------------------------

    def _snapshot(self, product_id: str) -> Snapshot | None:
        snap = self._cache.get(product_id)
        if snap is not None:
            self._cache.move_to_end(product_id)
        return snap

    def _store(self, product_id: str, sections: dict[str, dict]) -> None:
        """Store a full snapshot; cap with LRU eviction.

        Called only with every section present and fresh —
        the cache-poisoning rule in the docstring is this
        method's precondition, enforced by the caller.
        """
        self._cache[product_id] = Snapshot(
            sections=sections, stored_at=self.clock()
        )
        self._cache.move_to_end(product_id)
        while len(self._cache) > self.config.max_cached_products:
            self._cache.popitem(last=False)
            self.cache_evictions += 1

    def _usable_snapshot(
        self, product_id: str, *, max_age: float
    ) -> tuple[Snapshot, float] | None:
        snap = self._snapshot(product_id)
        if snap is None:
            return None
        age = self.clock() - snap.stored_at
        if age > max_age:
            return None
        return snap, age

    # -- section fetch ---------------------------------------------

    async def _fetch(self, section: str, product_id: str) -> dict:
        timeout = (
            self.config.core_timeout_seconds
            if section == CORE
            else self.config.optional_timeout_seconds
        )
        try:
            return await asyncio.wait_for(
                self.stub.fetch(section, product_id), timeout
            )
        except TimeoutError:
            raise SectionError(section, "timeout") from None

    # -- the ladder --------------------------------------------------

    def _record(self, result: PageResult) -> PageResult:
        self.by_level[result.level] += 1
        for reason in result.reasons:
            self.by_reason[reason] = self.by_reason.get(reason, 0) + 1
        for name in result.omitted:
            self.omitted_counts[name] += 1
        if result.level == LEVEL_STALE and result.age_seconds is not None:
            self.oldest_stale_age_seconds = max(
                self.oldest_stale_age_seconds, result.age_seconds
            )
        return result

    def _shed(self, reason: str) -> ShedError:
        self.by_level["shed"] += 1
        self.by_reason[reason] = self.by_reason.get(reason, 0) + 1
        return ShedError(reason)

    def _from_snapshot(
        self,
        product_id: str,
        snap: Snapshot,
        age: float,
        level: str,
        reasons: list[str],
    ) -> PageResult:
        # A stale serve must not refresh stored_at: the age
        # keeps growing until a real full fetch replaces
        # the snapshot, or the bound means nothing.
        return self._record(
            PageResult(
                product_id=product_id,
                level=level,
                sections=dict(snap.sections),
                reasons=reasons,
                served_from="cache",
                age_seconds=age,
            )
        )

    async def get_page(
        self, product_id: str, *, require_fresh: bool = False
    ) -> PageResult:
        self.in_flight += 1
        try:
            return await self._get_page(product_id, require_fresh)
        finally:
            self.in_flight -= 1

    async def _get_page(
        self, product_id: str, require_fresh: bool
    ) -> PageResult:
        cfg = self.config
        pressure = cfg.pressure_level(self.in_flight)

        # Inside the fresh window the snapshot *is* current:
        # serving it is caching (module 39), not
        # degradation, and it costs no downstream calls.
        fresh = (
            self._usable_snapshot(
                product_id, max_age=cfg.fresh_ttl_seconds
            )
            if cfg.fresh_ttl_seconds > 0
            else None  # a zero fresh window means always fetch
        )
        if fresh is not None:
            snap, age = fresh
            return self._from_snapshot(
                product_id, snap, age, LEVEL_FULL, ["fresh_cache"]
            )

        # Highest pressure: do not call downstream at all
        # if a snapshot inside the stale bound exists. With
        # no usable snapshot, fall through and try — a
        # reduced/partial fresh page still beats a 503,
        # and the core fetch is the only call that matters.
        if pressure == LEVEL_STALE and not require_fresh:
            usable = self._usable_snapshot(
                product_id, max_age=cfg.max_stale_seconds
            )
            if usable is not None:
                snap, age = usable
                return self._from_snapshot(
                    product_id, snap, age, LEVEL_STALE, ["pressure"]
                )

        reasons: list[str] = []
        omitted: list[str] = []
        level = LEVEL_FULL
        if pressure in (LEVEL_REDUCED, LEVEL_PARTIAL, LEVEL_STALE):
            # Stale pressure with no usable snapshot lands
            # here: shed the optional work, keep core fresh.
            level = (
                LEVEL_PARTIAL if pressure == LEVEL_STALE else pressure
            )
            reasons.append("pressure")

        try:
            core = await self._fetch(CORE, product_id)
        except SectionError as exc:
            # The core is essential: stale inside the bound,
            # or the floor. Never a fabricated price.
            if not require_fresh:
                usable = self._usable_snapshot(
                    product_id, max_age=cfg.max_stale_seconds
                )
                if usable is not None:
                    snap, age = usable
                    return self._from_snapshot(
                        product_id,
                        snap,
                        age,
                        LEVEL_STALE,
                        [f"core_{exc.kind}"],
                    )
            raise self._shed(
                "core_unavailable_no_usable_snapshot"
                if not require_fresh
                else "core_unavailable_fresh_required"
            ) from None

        sections: dict[str, dict] = {CORE: core}
        if level == LEVEL_PARTIAL:
            omitted.extend(OPTIONAL_SECTIONS)
        else:
            # Optional sections in parallel, each on its own
            # budget; a failure or timeout omits that
            # section and names it, never the page.
            outcomes = await asyncio.gather(
                *(
                    self._fetch(name, product_id)
                    for name in OPTIONAL_SECTIONS
                ),
                return_exceptions=True,
            )
            for name, outcome in zip(
                OPTIONAL_SECTIONS, outcomes, strict=True
            ):
                if isinstance(outcome, SectionError):
                    omitted.append(name)
                    reasons.append(f"{name}_{outcome.kind}")
                    level = _worse(level, LEVEL_PARTIAL)
                elif isinstance(outcome, BaseException):
                    raise outcome
                elif level == LEVEL_REDUCED:
                    sections[name] = reduce_section(name, outcome)
                else:
                    sections[name] = outcome

        if require_fresh and level != LEVEL_FULL:
            # The caller declared a degraded answer is no
            # use to them; the honest error beats a page
            # they would have to distrust section by section.
            raise self._shed("fresh_required_but_degraded")

        result = PageResult(
            product_id=product_id,
            level=level,
            sections=sections,
            reasons=reasons,
            omitted=omitted,
        )
        if level == LEVEL_FULL:
            # Only a complete page is stored. Partial and
            # reduced pages never overwrite a good snapshot
            # and never become one.
            self._store(product_id, dict(sections))
        return self._record(result)

    def stats(self) -> dict:
        return {
            "in_flight": self.in_flight,
            "responses_by_level": dict(self.by_level),
            "responses_by_reason": dict(self.by_reason),
            "omitted_by_section": dict(self.omitted_counts),
            "oldest_stale_age_seconds": round(
                self.oldest_stale_age_seconds, 3
            ),
            "section_calls": dict(self.stub.calls),
            "cached_products": len(self._cache),
            "cache_evictions": self.cache_evictions,
            "config": {
                "reduced_at": self.config.reduced_at,
                "partial_at": self.config.partial_at,
                "stale_at": self.config.stale_at,
                "fresh_ttl_seconds": self.config.fresh_ttl_seconds,
                "max_stale_seconds": self.config.max_stale_seconds,
            },
        }


# ---------------------------------------------------------------------------
# Endpoints. One module-level service; /reset rebuilds it so the demo
# (and the tests) can set thresholds, latencies and failures, and
# /advance-clock moves the demo clock so snapshot ages are visible
# without waiting. The clock offset is demo scaffolding, stated as
# such: production ages come from the monotonic clock alone.
# ---------------------------------------------------------------------------

_clock_offset = 0.0


def _demo_clock() -> float:
    return time.monotonic() + _clock_offset


service = ProductPageService(clock=_demo_clock)


@app.get("/")
def index() -> dict:
    return {
        "module": "57 — Graceful degradation",
        "ladder": [LEVEL_FULL, LEVEL_REDUCED, LEVEL_PARTIAL, LEVEL_STALE],
        "floor": "503 with Retry-After; core data is never fabricated",
        "try": [
            "GET /product/sku-1",
            "POST /reset?fail=reviews",
            "POST /reset?fail=core&keep_cache=true",
            "POST /advance-clock?seconds=45",
            "GET /product/sku-1?require=fresh",
            "GET /stats",
        ],
    }


@app.get("/product/{product_id}")
async def product(
    product_id: str,
    require: str | None = Query(default=None),
):
    if require not in (None, "fresh"):
        return JSONResponse(
            status_code=400,
            content={
                "error": "invalid_require",
                "detail": "require must be omitted or 'fresh'",
            },
        )
    try:
        result = await service.get_page(
            product_id, require_fresh=(require == "fresh")
        )
    except ShedError as exc:
        return JSONResponse(
            status_code=503,
            headers={
                "Retry-After": str(service.config.retry_after_seconds),
                "X-Degradation": "shed",
            },
            content={
                "error": "no_honest_answer_available",
                "reason": exc.reason,
                "product_id": product_id,
            },
        )
    headers = {"X-Degradation": result.level}
    if result.age_seconds is not None:
        headers["Age"] = str(int(result.age_seconds))
    if result.level != LEVEL_FULL:
        # A degraded page must not be stored by a shared
        # cache and replayed as if it were the full page.
        headers["Cache-Control"] = "no-store"
    return JSONResponse(content=result.body(), headers=headers)


@app.post("/advance-clock")
def advance_clock(seconds: float = Query(gt=0, le=86400)) -> dict:
    global _clock_offset
    _clock_offset += seconds
    return {"clock_offset_seconds": _clock_offset}


@app.get("/stats")
def stats() -> dict:
    return service.stats()


@app.post("/reset")
def reset(
    reduced_at: int = Query(default=4, ge=1),
    partial_at: int = Query(default=8, ge=1),
    stale_at: int = Query(default=16, ge=1),
    fresh_ttl_seconds: float = Query(default=5.0, ge=0),
    max_stale_seconds: float = Query(default=120.0, ge=0),
    core_latency_ms: float = Query(default=10.0, ge=0),
    optional_latency_ms: float = Query(default=10.0, ge=0),
    core_timeout_ms: float = Query(default=500.0, gt=0),
    optional_timeout_ms: float = Query(default=200.0, gt=0),
    fail: str | None = Query(default=None),
    keep_cache: bool = Query(default=False),
):
    global service, _clock_offset
    try:
        fail_set = parse_fail_sections(fail)
        config = DegradationConfig(
            reduced_at=reduced_at,
            partial_at=partial_at,
            stale_at=stale_at,
            fresh_ttl_seconds=fresh_ttl_seconds,
            max_stale_seconds=max_stale_seconds,
            core_timeout_seconds=core_timeout_ms / 1000,
            optional_timeout_seconds=optional_timeout_ms / 1000,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"error": "invalid_config", "detail": str(exc)},
        )
    old_cache = service._cache if keep_cache else None
    _clock_offset = 0.0
    service = ProductPageService(
        config=config,
        stub=SectionStub(
            core_latency_seconds=core_latency_ms / 1000,
            optional_latency_seconds=optional_latency_ms / 1000,
            fail=fail_set,
        ),
        clock=_demo_clock,
    )
    if old_cache is not None:
        # Demo scaffolding for "prime while healthy, then
        # break the core": snapshots keep their original
        # timestamps, so ages stay honest across the reset.
        service._cache = old_cache
    return {"reset": True, "fail": sorted(fail_set), "keep_cache": keep_cache}


# ---------------------------------------------------------------------------
# Tests (pytest 57_graceful_degradation.py -v). A fake clock makes
# freshness bounds exact; stub call counts prove which sections a
# degraded path did and did not call.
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


def make_service(clock=None, stub=None, **config_kwargs):
    config_kwargs.setdefault("fresh_ttl_seconds", 0.0)
    return ProductPageService(
        config=DegradationConfig(**config_kwargs),
        stub=stub or SectionStub(
            core_latency_seconds=0, optional_latency_seconds=0
        ),
        clock=clock or FakeClock(),
    )


def run(coro):
    return asyncio.run(coro)


def test_config_rejects_nonsense():
    with pytest.raises(ValueError):
        DegradationConfig(reduced_at=9, partial_at=8)
    with pytest.raises(ValueError):
        DegradationConfig(partial_at=17, stale_at=16)
    with pytest.raises(ValueError):
        DegradationConfig(fresh_ttl_seconds=10, max_stale_seconds=5)
    with pytest.raises(ValueError):
        DegradationConfig(core_timeout_seconds=0)
    with pytest.raises(ValueError):
        DegradationConfig(max_cached_products=0)


def test_pressure_level_thresholds():
    cfg = DegradationConfig(reduced_at=4, partial_at=8, stale_at=16)
    assert cfg.pressure_level(1) == LEVEL_FULL
    assert cfg.pressure_level(4) == LEVEL_REDUCED
    assert cfg.pressure_level(8) == LEVEL_PARTIAL
    assert cfg.pressure_level(16) == LEVEL_STALE
    assert cfg.pressure_level(100) == LEVEL_STALE


def test_parse_fail_sections():
    assert parse_fail_sections(None) == frozenset()
    assert parse_fail_sections("reviews, core") == {"reviews", "core"}
    with pytest.raises(ValueError):
        parse_fail_sections("reviewz")


def test_full_page_calls_every_section_and_caches():
    svc = make_service()
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_FULL
    assert set(result.sections) == set(ALL_SECTIONS)
    assert result.omitted == []
    assert svc.stub.calls == {name: 1 for name in ALL_SECTIONS}
    assert svc.stats()["cached_products"] == 1


def test_fresh_cache_serves_without_downstream_calls():
    clock = FakeClock()
    svc = make_service(clock=clock, fresh_ttl_seconds=30)
    run(svc.get_page("sku-1"))
    clock.advance(10)
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_FULL
    assert result.served_from == "cache"
    assert result.age_seconds == 10
    assert svc.stub.calls[CORE] == 1  # no second fetch


def test_optional_failure_is_partial_and_names_the_section():
    svc = make_service(stub=SectionStub(
        core_latency_seconds=0,
        optional_latency_seconds=0,
        fail=frozenset({"reviews"}),
    ))
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_PARTIAL
    assert result.omitted == ["reviews"]
    assert "reviews_error" in result.reasons
    assert result.sections[CORE]["price_cents"] == 4999
    assert "recommendations" in result.sections


def test_optional_timeout_omits_instead_of_holding_the_page():
    svc = make_service(
        stub=SectionStub(
            core_latency_seconds=0, optional_latency_seconds=0.3
        ),
        optional_timeout_seconds=0.05,
    )
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_PARTIAL
    assert set(result.omitted) == set(OPTIONAL_SECTIONS)
    assert "reviews_timeout" in result.reasons


def test_core_failure_without_snapshot_is_the_floor():
    svc = make_service(stub=SectionStub(
        core_latency_seconds=0,
        optional_latency_seconds=0,
        fail=frozenset({CORE}),
    ))
    with pytest.raises(ShedError):
        run(svc.get_page("sku-1"))
    assert svc.by_level["shed"] == 1


def test_core_failure_serves_stale_inside_the_bound_labelled():
    clock = FakeClock()
    svc = make_service(clock=clock, max_stale_seconds=120)
    run(svc.get_page("sku-1"))  # prime while healthy
    svc.stub.fail = frozenset({CORE})
    clock.advance(45)
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_STALE
    assert result.age_seconds == 45
    assert result.reasons == ["core_error"]
    # The snapshot is visibly the older core version.
    assert result.sections[CORE]["version"] == 1


def test_stale_past_the_bound_sheds_instead_of_serving_older():
    clock = FakeClock()
    svc = make_service(clock=clock, max_stale_seconds=120)
    run(svc.get_page("sku-1"))
    svc.stub.fail = frozenset({CORE})
    clock.advance(121)
    with pytest.raises(ShedError):
        run(svc.get_page("sku-1"))


def test_stale_serve_does_not_refresh_the_snapshot_age():
    clock = FakeClock()
    svc = make_service(clock=clock, max_stale_seconds=120)
    run(svc.get_page("sku-1"))
    svc.stub.fail = frozenset({CORE})
    clock.advance(100)
    assert run(svc.get_page("sku-1")).age_seconds == 100
    clock.advance(30)  # 130 from the real fetch, not 30
    with pytest.raises(ShedError):
        run(svc.get_page("sku-1"))


def test_partial_page_never_poisons_or_overwrites_the_cache():
    clock = FakeClock()
    svc = make_service(clock=clock, max_stale_seconds=120)
    run(svc.get_page("sku-1"))  # full snapshot, reviews present
    clock.advance(10)
    svc.stub.fail = frozenset({"reviews"})
    partial = run(svc.get_page("sku-1"))
    assert partial.level == LEVEL_PARTIAL
    # Core now fails too: the stale fallback must be the
    # original full snapshot, reviews and all — not the
    # partial page cached as "no reviews".
    svc.stub.fail = frozenset({CORE, "reviews"})
    stale = run(svc.get_page("sku-1"))
    assert stale.level == LEVEL_STALE
    assert stale.sections["reviews"]["count"] == 3
    assert stale.age_seconds == 10


def test_require_fresh_refuses_stale_and_partial():
    clock = FakeClock()
    svc = make_service(clock=clock, max_stale_seconds=120)
    run(svc.get_page("sku-1"))
    svc.stub.fail = frozenset({CORE})
    clock.advance(30)
    with pytest.raises(ShedError):
        run(svc.get_page("sku-1", require_fresh=True))

    svc2 = make_service(stub=SectionStub(
        core_latency_seconds=0,
        optional_latency_seconds=0,
        fail=frozenset({"delivery"}),
    ))
    with pytest.raises(ShedError):
        run(svc2.get_page("sku-1", require_fresh=True))


def test_pressure_reduced_shrinks_optional_sections():
    svc = make_service(reduced_at=1, partial_at=8, stale_at=16)
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_REDUCED
    assert result.reasons == ["pressure"]
    assert result.sections["reviews"]["count"] == 3
    assert result.sections["reviews"]["items"] == []
    assert len(result.sections["recommendations"]["items"]) == 1
    assert result.sections[CORE]["price_cents"] == 4999
    # Reduced pages are not cached as full snapshots.
    assert svc.stats()["cached_products"] == 0


def test_pressure_partial_skips_optional_calls_entirely():
    svc = make_service(reduced_at=1, partial_at=1, stale_at=16)
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_PARTIAL
    assert set(result.omitted) == set(OPTIONAL_SECTIONS)
    for name in OPTIONAL_SECTIONS:
        assert svc.stub.calls[name] == 0
    assert svc.stub.calls[CORE] == 1


def test_pressure_stale_serves_snapshot_without_any_calls():
    clock = FakeClock()
    svc = make_service(
        clock=clock, reduced_at=1, partial_at=1, stale_at=1,
        max_stale_seconds=120,
    )
    # Prime by hand: at stale pressure a cold cache falls
    # through to a partial fetch (next test), so store a
    # full snapshot the way a healthy fetch would.
    svc._store("sku-1", {name: {"ok": True} for name in ALL_SECTIONS})
    clock.advance(20)
    result = run(svc.get_page("sku-1"))
    assert result.level == LEVEL_STALE
    assert result.reasons == ["pressure"]
    assert result.age_seconds == 20
    assert all(count == 0 for count in svc.stub.calls.values())


def test_pressure_stale_without_snapshot_still_tries_core():
    svc = make_service(reduced_at=1, partial_at=1, stale_at=1)
    result = run(svc.get_page("sku-1"))
    # No snapshot to serve, so a fresh core with optional
    # sections shed beats a 503.
    assert result.level == LEVEL_PARTIAL
    assert svc.stub.calls[CORE] == 1
    assert all(svc.stub.calls[name] == 0 for name in OPTIONAL_SECTIONS)


def test_concurrent_burst_walks_down_the_ladder():
    svc = make_service(
        stub=SectionStub(
            core_latency_seconds=0.05, optional_latency_seconds=0.05
        ),
        reduced_at=3, partial_at=5, stale_at=50,
    )

    async def burst():
        return await asyncio.gather(
            *(svc.get_page(f"sku-{i}") for i in range(6))
        )

    results = run(burst())
    levels = [r.level for r in results]
    assert levels[0] == LEVEL_FULL
    assert LEVEL_REDUCED in levels
    assert LEVEL_PARTIAL in levels
    assert svc.in_flight == 0


def test_cache_is_capped_with_lru_eviction():
    svc = make_service(max_cached_products=2)
    for product_id in ("sku-1", "sku-2", "sku-3"):
        run(svc.get_page(product_id))
    assert svc.stats()["cached_products"] == 2
    assert svc.cache_evictions == 1
    svc.stub.fail = frozenset({CORE})
    with pytest.raises(ShedError):
        run(svc.get_page("sku-1"))  # evicted: no fallback
    assert run(svc.get_page("sku-3")).level == LEVEL_STALE


def test_stats_count_levels_reasons_and_omissions():
    svc = make_service(stub=SectionStub(
        core_latency_seconds=0,
        optional_latency_seconds=0,
        fail=frozenset({"reviews"}),
    ))
    run(svc.get_page("sku-1"))
    run(svc.get_page("sku-2"))
    stats = svc.stats()
    assert stats["responses_by_level"][LEVEL_PARTIAL] == 2
    assert stats["responses_by_reason"]["reviews_error"] == 2
    assert stats["omitted_by_section"]["reviews"] == 2
    assert stats["section_calls"][CORE] == 2


def test_endpoint_full_partial_stale_and_floor():
    client = TestClient(app)
    assert client.post("/reset").status_code == 200
    full = client.get("/product/sku-1")
    assert full.status_code == 200
    assert full.headers["x-degradation"] == "full"
    assert full.json()["degradation"]["level"] == "full"

    client.post("/reset", params={"fail": "reviews"})
    partial = client.get("/product/sku-1")
    assert partial.status_code == 200
    assert partial.headers["x-degradation"] == "partial"
    assert partial.headers["cache-control"] == "no-store"
    assert partial.json()["degradation"]["omitted"] == ["reviews"]

    client.post("/reset")
    client.get("/product/sku-1")  # prime
    client.post(
        "/reset", params={"fail": "core", "keep_cache": "true"}
    )
    client.post("/advance-clock", params={"seconds": 45})
    stale = client.get("/product/sku-1")
    assert stale.status_code == 200
    assert stale.headers["x-degradation"] == "stale"
    assert stale.json()["degradation"]["age_seconds"] >= 45

    client.post("/advance-clock", params={"seconds": 200})
    floor = client.get("/product/sku-1")
    assert floor.status_code == 503
    assert floor.headers["retry-after"] == "5"
    assert "price_cents" not in floor.text


def test_endpoint_rejects_bad_require_and_bad_config():
    client = TestClient(app)
    client.post("/reset")
    assert client.get(
        "/product/sku-1", params={"require": "whatever"}
    ).status_code == 400
    bad = client.post(
        "/reset", params={"reduced_at": 9, "partial_at": 8}
    )
    assert bad.status_code == 422
    bad_fail = client.post("/reset", params={"fail": "reviewz"})
    assert bad_fail.status_code == 422


def test_works_under_hub_mount():
    from fastapi import FastAPI as HubFastAPI

    hub = HubFastAPI()
    hub.mount("/57", app)
    client = TestClient(hub)
    client.post("/57/reset")
    response = client.get("/57/product/sku-1")
    assert response.status_code == 200
    assert response.json()["degradation"]["level"] == "full"
