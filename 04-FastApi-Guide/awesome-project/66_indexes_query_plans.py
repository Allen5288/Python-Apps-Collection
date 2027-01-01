"""66 — Indexes and query plans: make the reads fast
on purpose, and prove it with the plan instead of a hunch.

Modules 64 and 65 kept schema changes and concurrent
writes correct. This module is the read side: the same
orders table, queried the ways a real shop queries it —
one customer's recent orders, the open orders, a feed of
the latest orders, a customer by email — and the indexes
that turn each of those from reading the whole table into
jumping straight to the rows. The rules:

- an index is a sorted copy of some columns, kept up to
  date on every write; it trades write cost and disk for
  read speed, so every index needs a query that earns it;
- the database chooses the access path, not the code:
  ``EXPLAIN`` shows the choice, and "it feels faster" is
  not evidence — the plan changing from scan to search,
  with the same rows returned, is;
- column order inside a composite index is the design:
  equality columns first, then the range or sort column,
  and a query that skips the leading column cannot seek;
- the fastest query is often the one that never runs:
  the N+1 shape an ORM hides costs one query per row,
  and no index fixes a thousand round trips.

Everything is standard library ``sqlite3`` so the plans
are real. SQLite's planner is simpler than Postgres's —
it has no parallel scans and its cost model is coarser —
so the notes call out where Postgres (``EXPLAIN ANALYZE``,
sequential scans chosen on purpose, ``CREATE INDEX
CONCURRENTLY``) behaves differently, because that is
where most of these decisions are made in production.

(a) **B-tree indexes, and scan versus search.** A B-tree
index keeps its keys sorted, so finding one customer's
orders is a walk down the tree to the first matching key
and a short scan of neighbours, instead of reading every
row in the table. ``EXPLAIN QUERY PLAN`` says which
happened in its first word: ``SCAN`` reads the whole
table (or the whole index — still every entry), ``SEARCH``
seeks. The demo starts with no secondary indexes, so
every shape scans; applying an index from the catalogue
and explaining again shows the same query, returning the
same rows, as a search. That before/after pair — plan
plus identical results — is the unit of evidence for an
index change, and the scan-vs-search experiment endpoint
runs it on an isolated table of a chosen size so the
growth story is visible: the scan's work grows with the
table, the search's work grows with the rows matched.
Primary keys are indexes too: ``customers.id`` lookups
search from the start, which is why nobody notices them.

(b) **Composite indexes: column order is the design.**
An index on ``(customer_id, status, created_at)`` is
sorted by customer, then status within a customer, then
time within a status. It seeks for ``customer_id = ?``,
for ``customer_id = ? AND status = ?``, and it returns
those rows already in ``created_at`` order — but a query
on ``status`` alone cannot seek, because statuses are
scattered across every customer; the planner falls back
to scanning, sometimes scanning the index itself because
it is narrower than the table, which is still a scan.
Order also decides sorting: with ``(customer_id, status,
created_at DESC)``, one customer's orders come back
grouped by status, so "recent orders for this customer"
still needs a sort step (``USE TEMP B-TREE FOR ORDER
BY`` in the plan), while ``(customer_id, created_at
DESC, ...)`` returns them in time order directly. The
working rule is equality columns first, then the one
range or sort column — a B-tree can seek on a prefix of
equality columns and then walk one ordered run, and it
cannot do that trick twice. Both orderings are in the
catalogue here because both queries are real; keeping
both is a deliberate write-cost decision, not a default.

(c) **Covering indexes: answer from the index alone.**
If every column a query selects is in the index, the
database never touches the table rows — SQLite says
``USING COVERING INDEX``, Postgres calls it an index-only
scan. The recent-orders index carries ``status`` and
``total_cents`` after the sort column for exactly this
reason. The catch is visible too: selecting the wide
``note`` column breaks covering, and each matched row
costs a second lookup into the table — fine for twenty
rows, the dominant cost for twenty thousand. Covering
columns widen the index (more disk, more write work,
more cache pressure), so they earn their place only for
hot, narrow queries. The honest alternatives are
selecting fewer columns, or accepting the lookups.

(d) **Partial and expression indexes: index the rows and
the shape you actually query.** Most orders here are
paid and finished; the ones anyone lists are the open
ones. A partial index ``... WHERE status = 'open'``
indexes only that slice, so it is a fraction of the size
and cheaper to maintain — but it only serves queries
whose predicate implies the index predicate, so the
paid-orders query cannot use it and must not be expected
to. An expression index does the same for computed
shapes: ``UNIQUE (lower(email))`` makes case-insensitive
email lookup a search and, being unique, enforces "one
account per email, ignoring case" in the schema rather
than in application checks that race. Two honest limits:
building a unique index over data that already violates
it fails, which is a data-cleanup task before it is an
index task; and in Postgres a new index on a live table
is built with ``CREATE INDEX CONCURRENTLY`` so writes are
not blocked for the duration (module 64's migration
discipline applies — the index is a schema change).

(e) **Reading a plan, selectivity, and planner
statistics.** ``GET /explain`` returns the raw plan lines
plus parsed flags — full scan, index search, covering,
sort step, automatic index — because reading plans is a
skill with a vocabulary: ``SCAN`` versus ``SEARCH``, the
index named, the columns bound in parentheses, ``USE
TEMP B-TREE`` for a sort or grouping the index did not
provide, ``SCAN ... USING COVERING INDEX`` for reading an
index in order (the latest-orders feed: SQLite calls it a
scan even though ``LIMIT`` stops after the first page and
no table rows are touched), and ``AUTOMATIC`` for an index
the planner built
on the fly for a join, which usually means a real index
is missing. Whether an index *should* be used is
selectivity: the fraction of rows a predicate matches.
One customer of 240 matches about 0.4% of orders, so
seeking wins easily; ``status = 'paid'`` matches 85%, so
in Postgres the planner will often choose a sequential
scan on purpose — reading the table once in order beats
eighty-five thousand scattered index lookups — and that
scan is the correct plan, not a failure. SQLite's planner
is more index-happy and will still search here, which
the module states rather than hides. Planners decide
from statistics (``ANALYZE`` writes them; SQLite keeps
them in ``sqlite_stat1``), so stale statistics after a
bulk load are a real cause of bad plans, and ``POST
/analyze`` shows the numbers the planner sees. Timings
in this module are medians of repeated runs and are
labelled noisy: the plan is the proof, the stopwatch is
supporting evidence, and on a laptop-sized table both
are small.

(f) **Write cost, unused indexes, and the N+1 shape.**
Every index is maintained on every insert and on every
update of its columns, so the write-cost experiment
inserts the same rows with and without the catalogue
indexes and reports both times and the index bytes
(``dbstat`` where available). An index no query uses is
pure tax: it slows writes, takes disk and cache, and
still has to be rebuilt in migrations — production
practice is to check the database's own usage counters
(Postgres ``pg_stat_user_indexes``) and drop the unused
ones, one at a time, watching the plans that matter.
The last shape is not an index problem at all. Listing
customers with their recent orders the ORM way — load
customers, then lazily load each one's orders — is
``1 + N`` queries: one for the list, one per customer.
Each query is fast and indexed, and the endpoint is
still slow, because round trips and per-query overhead
dominate. The fixes return identical results in a
counted number of queries here: batch loading (``WHERE
customer_id IN (...)`` with a window function keeping
the latest few per customer — the ``selectinload`` /
``prefetch_related`` shape) in 2 queries, or one join in
1. Counting queries in tests, as this module does with
SQLite's trace callback, is how the shape stays fixed:
an endpoint's query count should not grow with its page
size unless somebody decided it should.

Run it:

    fastapi dev 66_indexes_query_plans.py
    # or, under the hub: fastapi dev  ->  /66/docs

Try it. The demo shop starts with 240 customers and
6,000 orders and no secondary indexes:

    curl 'localhost:8000/explain?shape=recent_by_customer'
    curl -X POST localhost:8000/indexes/idx_orders_customer_recent
    curl 'localhost:8000/explain?shape=recent_by_customer'
    # same rows, SCAN becomes SEARCH ... COVERING INDEX
    curl 'localhost:8000/customers/recent-orders?strategy=n_plus_one'
    curl 'localhost:8000/customers/recent-orders?strategy=batch'
    curl localhost:8000/selectivity
    curl localhost:8000/indexes
    curl localhost:8000/stats
"""

from __future__ import annotations

import re
import sqlite3
import statistics
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Catalogues: the only indexes and query shapes this module will run.
# Names come from the caller, SQL never does — an explain endpoint that
# accepted arbitrary SQL would be an injection hole with a docs page.
# ---------------------------------------------------------------------------

ORDER_STATUSES = ("open", "paid", "cancelled", "refunded")
DEFAULT_CUSTOMERS = 240
DEFAULT_ORDERS = 6_000
MAX_CUSTOMERS = 2_000
MAX_ORDERS = 50_000
MAX_LIMIT = 200
MAX_REPEATS = 50

INDEX_CATALOGUE: tuple[dict[str, Any], ...] = (
    {
        "name": "idx_orders_customer_recent",
        "table": "orders",
        "kind": "composite covering",
        "ddl": "CREATE INDEX IF NOT EXISTS idx_orders_customer_recent"
        " ON orders (customer_id, created_at DESC, id DESC, status, total_cents)",
        "serves": "recent_by_customer",
        "note": "Equality column first, then the sort column, then the"
        " selected columns so the query is answered from the index.",
    },
    {
        "name": "idx_orders_customer_status_recent",
        "table": "orders",
        "kind": "composite covering",
        "ddl": "CREATE INDEX IF NOT EXISTS idx_orders_customer_status_recent"
        " ON orders (customer_id, status, created_at DESC, id DESC, total_cents)",
        "serves": "customer_status_recent",
        "note": "Two equality columns, then time. A status-only query"
        " cannot seek on it: status is not the leading column.",
    },
    {
        "name": "idx_orders_open_recent",
        "table": "orders",
        "kind": "partial covering",
        "ddl": "CREATE INDEX IF NOT EXISTS idx_orders_open_recent"
        " ON orders (customer_id, created_at DESC, id DESC, total_cents)"
        " WHERE status = 'open'",
        "serves": "open_orders_for_customer",
        "note": "Indexes only the open slice, so it stays small."
        " Queries must imply status = 'open' to use it.",
    },
    {
        "name": "idx_orders_status_recent",
        "table": "orders",
        "kind": "composite covering",
        "ddl": "CREATE INDEX IF NOT EXISTS idx_orders_status_recent"
        " ON orders (status, created_at DESC, id DESC, customer_id, total_cents)",
        "serves": "orders_by_status",
        "note": "For rare statuses this is a search; for 'paid' (85% of"
        " rows) Postgres would often seq-scan on purpose instead.",
    },
    {
        "name": "idx_orders_created_recent",
        "table": "orders",
        "kind": "composite covering",
        "ddl": "CREATE INDEX IF NOT EXISTS idx_orders_created_recent"
        " ON orders (created_at DESC, id DESC, customer_id, status, total_cents)",
        "serves": "recent_feed",
        "note": "The global latest-orders feed reads the first page of"
        " the index and stops; no scan, no sort.",
    },
    {
        "name": "idx_customers_email_lower",
        "table": "customers",
        "kind": "unique expression",
        "ddl": "CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_email_lower"
        " ON customers (lower(email))",
        "serves": "customer_by_email",
        "note": "Case-insensitive lookup as a search, and one account"
        " per email ignoring case, enforced by the schema.",
    },
)

INDEX_BY_NAME = {entry["name"]: entry for entry in INDEX_CATALOGUE}

QUERY_SHAPES: dict[str, dict[str, Any]] = {
    "recent_by_customer": {
        "sql": "SELECT id, status, total_cents, created_at FROM orders"
        " WHERE customer_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("customer_id", "limit"),
        "suggested_index": "idx_orders_customer_recent",
        "description": "One customer's latest orders, newest first.",
    },
    "customer_status_recent": {
        "sql": "SELECT id, total_cents, created_at FROM orders"
        " WHERE customer_id = ? AND status = ?"
        " ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("customer_id", "status", "limit"),
        "suggested_index": "idx_orders_customer_status_recent",
        "description": "One customer's orders in one status, newest first.",
    },
    "open_orders_for_customer": {
        "sql": "SELECT id, total_cents, created_at FROM orders"
        " WHERE customer_id = ? AND status = 'open'"
        " ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("customer_id", "limit"),
        "suggested_index": "idx_orders_open_recent",
        "description": "One customer's open orders; the partial index"
        " holds only these rows.",
    },
    "orders_by_status": {
        "sql": "SELECT id, customer_id, total_cents, created_at FROM orders"
        " WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("status", "limit"),
        "suggested_index": "idx_orders_status_recent",
        "description": "Latest orders in a status, across all customers.",
    },
    "recent_feed": {
        "sql": "SELECT id, customer_id, status, total_cents, created_at"
        " FROM orders ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("limit",),
        "suggested_index": "idx_orders_created_recent",
        "description": "The global latest-orders feed, first page only.",
    },
    "order_detail_with_note": {
        "sql": "SELECT id, note, created_at FROM orders"
        " WHERE customer_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        "params": ("customer_id", "limit"),
        "suggested_index": "idx_orders_customer_recent",
        "description": "Recent orders including the wide note column:"
        " the same seek, but no longer covering.",
    },
    "customer_by_email": {
        "sql": "SELECT id, email, name FROM customers"
        " WHERE lower(email) = lower(?)",
        "params": ("email",),
        "suggested_index": "idx_customers_email_lower",
        "description": "Case-insensitive customer lookup by email.",
    },
}

DEFAULT_PARAMS: dict[str, Any] = {
    "customer_id": 7,
    "status": "paid",
    "email": "user7@example.com",
    "limit": 20,
}


class ShopError(Exception):
    """A request cannot run as asked. Nothing was changed."""


class UnknownIndex(ShopError):
    pass


class UnknownShape(ShopError):
    pass


class IndexBuildError(ShopError):
    """Creating the index failed, usually because existing
    data violates a unique index. Clean the data first."""


class DuplicateEmail(ShopError):
    pass


class CustomerNotFound(ShopError):
    pass


# ---------------------------------------------------------------------------
# Plan reading
# ---------------------------------------------------------------------------

_INDEX_NAME_RE = re.compile(r"USING (?:COVERING )?INDEX (\S+)")


def parse_plan(lines: list[str]) -> dict[str, Any]:
    """Turn EXPLAIN QUERY PLAN detail lines into the flags
    worth asserting on. Substring checks, not exact strings:
    plan wording varies between database versions, and a
    test that breaks on a wording change teaches nothing."""
    upper = [line.upper() for line in lines]
    indexes_used = []
    for line in lines:
        match = _INDEX_NAME_RE.search(line)
        if match and match.group(1) not in indexes_used:
            indexes_used.append(match.group(1))
    full_scan = any(line.startswith("SCAN") for line in upper)
    index_scan = any(
        line.startswith("SCAN") and "USING" in line and "INDEX" in line
        for line in upper
    )
    index_search = any(line.startswith("SEARCH") for line in upper)
    covering = any("COVERING INDEX" in line for line in upper)
    sort_step = any(
        "TEMP B-TREE" in line and "ORDER BY" in line for line in upper
    )
    automatic = any("AUTOMATIC" in line for line in upper)
    if automatic:
        verdict = (
            "The planner built a throwaway index for this query;"
            " a real index is probably missing."
        )
    elif full_scan and index_scan and not index_search:
        verdict = (
            "Index scan in order: entries are read in index order,"
            " which serves ORDER BY ... LIMIT by stopping early;"
            " without a limit it still reads every entry. SQLite"
            " labels this SCAN even though no table rows are touched"
            " when the index covers the query."
        )
    elif full_scan and not index_search:
        verdict = (
            "Full scan: every row (or every index entry) is read."
            " Fine on a small table, the first thing to check on a"
            " large one — unless the predicate matches most rows,"
            " where a scan is the right plan."
        )
    elif index_search and covering and not sort_step:
        verdict = (
            "Index search, answered from the index alone, rows"
            " already in the requested order."
        )
    elif index_search and sort_step:
        verdict = (
            "Index search, but a sort step remains: the index"
            " column order does not provide the requested order."
        )
    elif index_search:
        verdict = (
            "Index search with table lookups for columns the index"
            " does not carry."
        )
    else:
        verdict = "No table access in the plan."
    return {
        "full_scan": full_scan,
        "index_scan": index_scan,
        "index_search": index_search,
        "covering_index": covering,
        "sort_step": sort_step,
        "automatic_index": automatic,
        "indexes_used": indexes_used,
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# The shop: customers and orders, seeded deterministically.
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    region TEXT NOT NULL
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers (id),
    status TEXT NOT NULL CHECK (status IN ('open', 'paid', 'cancelled', 'refunded')),
    total_cents INTEGER NOT NULL CHECK (total_cents >= 0),
    created_at TEXT NOT NULL,
    note TEXT NOT NULL
);
"""

REGIONS = ("Sydney", "Melbourne", "Brisbane", "Perth", "Adelaide")
_SEED_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _status_for(i: int) -> str:
    """Deterministic status mix: 85% paid, 8% open, 4%
    cancelled, 3% refunded — one dominant status is what
    makes selectivity worth discussing."""
    bucket = i % 100
    if bucket < 8:
        return "open"
    if bucket < 12:
        return "cancelled"
    if bucket < 15:
        return "refunded"
    return "paid"


def _order_row(i: int, customers: int) -> tuple[Any, ...]:
    created = _SEED_EPOCH + timedelta(minutes=37 * i)
    return (
        (i % customers) + 1,
        _status_for(i),
        500 + (i * 37) % 20_000,
        created.strftime("%Y-%m-%dT%H:%M:%S"),
        f"order note {i} " + "x" * 60,
    )


def _seed(conn: sqlite3.Connection, customers: int, orders: int) -> None:
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO customers (id, email, name, region) VALUES (?, ?, ?, ?)",
        [
            (
                i,
                f"user{i}@example.com",
                f"Customer {i}",
                REGIONS[i % len(REGIONS)],
            )
            for i in range(1, customers + 1)
        ],
    )
    conn.executemany(
        "INSERT INTO orders (customer_id, status, total_cents, created_at, note)"
        " VALUES (?, ?, ?, ?, ?)",
        [_order_row(i, customers) for i in range(orders)],
    )


class Shop:
    """Customers and orders in SQLite, with no secondary
    indexes until the caller applies one from the catalogue.

    Same connection discipline as module 65: one shared
    in-memory database with a unique URI per instance, a
    fresh connection per operation, a keeper connection
    holding the database open. Seeding is deterministic, so
    plans and row counts in tests are exact, not sampled.
    """

    def __init__(
        self,
        customers: int = DEFAULT_CUSTOMERS,
        orders: int = DEFAULT_ORDERS,
    ) -> None:
        self._uri = f"file:shop-{uuid.uuid4().hex}?mode=memory&cache=shared"
        self._keeper = self._connect()
        self.counters: Counter[str] = Counter()
        self._counter_lock = threading.Lock()
        self._build(customers, orders)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._uri,
            uri=True,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _build(self, customers: int, orders: int) -> None:
        if not 1 <= customers <= MAX_CUSTOMERS:
            raise ShopError(f"customers must be 1..{MAX_CUSTOMERS}")
        if not 0 <= orders <= MAX_ORDERS:
            raise ShopError(f"orders must be 0..{MAX_ORDERS}")
        self._keeper.executescript(
            "DROP TABLE IF EXISTS orders; DROP TABLE IF EXISTS customers;"
        )
        _seed(self._keeper, customers, orders)
        self.customers_seeded = customers
        self.orders_seeded = orders

    def reset(
        self,
        customers: int = DEFAULT_CUSTOMERS,
        orders: int = DEFAULT_ORDERS,
    ) -> dict[str, Any]:
        """Rebuild from the seed. Applied indexes go with the
        old tables, which is the point: every demonstration
        starts from scans."""
        self._build(customers, orders)
        self._count("resets")
        return {"status": "reset", "customers": customers, "orders": orders}

    def close(self) -> None:
        self._keeper.close()

    def _count(self, name: str, by: int = 1) -> None:
        with self._counter_lock:
            self.counters[name] += by

    # -- indexes -----------------------------------------------------

    def _applied_index_names(self, conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'index'"
        ).fetchall()
        return {row["name"] for row in rows}

    def _index_sizes(self, conn: sqlite3.Connection) -> dict[str, int]:
        """Index bytes from the dbstat virtual table where
        the SQLite build provides it; empty where it does
        not, and the caller reports null rather than a
        made-up number."""
        try:
            rows = conn.execute(
                "SELECT name, SUM(pgsize) AS bytes FROM dbstat"
                " GROUP BY name"
            ).fetchall()
        except sqlite3.Error:
            return {}
        return {row["name"]: row["bytes"] for row in rows}

    def list_indexes(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            applied = self._applied_index_names(conn)
            sizes = self._index_sizes(conn)
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        finally:
            conn.close()
        catalogue = []
        for entry in INDEX_CATALOGUE:
            catalogue.append(
                {
                    "name": entry["name"],
                    "table": entry["table"],
                    "kind": entry["kind"],
                    "serves": entry["serves"],
                    "note": entry["note"],
                    "applied": entry["name"] in applied,
                    "size_bytes": sizes.get(entry["name"]),
                }
            )
        return {
            "indexes": catalogue,
            "applied": sorted(applied & set(INDEX_BY_NAME)),
            "database_bytes": page_count * page_size,
            "note": "Every applied index is maintained on every write."
            " An index no query uses is pure tax: drop it.",
        }

    def apply_index(self, name: str) -> dict[str, Any]:
        entry = INDEX_BY_NAME.get(name)
        if entry is None:
            raise UnknownIndex(f"no catalogue index named {name}")
        conn = self._connect()
        try:
            already = name in self._applied_index_names(conn)
            if not already:
                try:
                    conn.execute(entry["ddl"])
                except sqlite3.IntegrityError as exc:
                    raise IndexBuildError(
                        f"cannot build {name}: existing data violates it"
                        f" ({exc}). Clean the data, then build the index."
                    ) from exc
            sizes = self._index_sizes(conn)
        finally:
            conn.close()
        self._count("indexes_applied" if not already else "index_apply_noops")
        return {
            "name": name,
            "created": not already,
            "already_applied": already,
            "size_bytes": sizes.get(name),
            "serves": entry["serves"],
        }

    def drop_index(self, name: str) -> dict[str, Any]:
        if name not in INDEX_BY_NAME:
            raise UnknownIndex(f"no catalogue index named {name}")
        conn = self._connect()
        try:
            existed = name in self._applied_index_names(conn)
            if existed:
                # Name is from the allowlist above, never raw input.
                conn.execute(f"DROP INDEX {name}")
        finally:
            conn.close()
        self._count("indexes_dropped" if existed else "index_drop_noops")
        return {"name": name, "dropped": existed}

    # -- query shapes, plans, benchmarks ------------------------------

    def _shape_params(
        self, shape: str, overrides: dict[str, Any]
    ) -> tuple[dict[str, Any], tuple[Any, ...]]:
        spec = QUERY_SHAPES.get(shape)
        if spec is None:
            raise UnknownShape(f"no query shape named {shape}")
        values = dict(DEFAULT_PARAMS)
        for key, value in overrides.items():
            if value is not None:
                values[key] = value
        if values["status"] not in ORDER_STATUSES:
            raise ShopError(
                f"status must be one of {', '.join(ORDER_STATUSES)}"
            )
        if not 1 <= int(values["limit"]) <= MAX_LIMIT:
            raise ShopError(f"limit must be 1..{MAX_LIMIT}")
        if int(values["customer_id"]) < 1:
            raise ShopError("customer_id must be positive")
        return spec, tuple(values[name] for name in spec["params"])

    @staticmethod
    def _plan_lines(
        conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]
    ) -> list[str]:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        return [row["detail"] for row in rows]

    def explain(
        self, shape: str, **overrides: Any
    ) -> dict[str, Any]:
        spec, params = self._shape_params(shape, overrides)
        conn = self._connect()
        try:
            lines = self._plan_lines(conn, spec["sql"], params)
            applied = self._applied_index_names(conn)
        finally:
            conn.close()
        self._count("explains")
        return {
            "shape": shape,
            "description": spec["description"],
            "sql": spec["sql"],
            "params": dict(zip(spec["params"], params)),
            "plan": lines,
            **parse_plan(lines),
            "suggested_index": spec["suggested_index"],
            "suggested_index_applied": spec["suggested_index"] in applied,
        }

    def run_shape(
        self, shape: str, **overrides: Any
    ) -> list[dict[str, Any]]:
        spec, params = self._shape_params(shape, overrides)
        conn = self._connect()
        try:
            rows = conn.execute(spec["sql"], params).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    def benchmark(
        self, shape: str, repeats: int = 10, **overrides: Any
    ) -> dict[str, Any]:
        """Median of repeated runs, one warm-up first. The
        plan is the proof; the timing is supporting evidence
        and is labelled noisy because it is."""
        if not 1 <= repeats <= MAX_REPEATS:
            raise ShopError(f"repeats must be 1..{MAX_REPEATS}")
        spec, params = self._shape_params(shape, overrides)
        conn = self._connect()
        try:
            lines = self._plan_lines(conn, spec["sql"], params)
            rows = conn.execute(spec["sql"], params).fetchall()
            samples_ms = []
            for _ in range(repeats):
                start = time.perf_counter()
                conn.execute(spec["sql"], params).fetchall()
                samples_ms.append((time.perf_counter() - start) * 1000)
        finally:
            conn.close()
        self._count("benchmarks")
        return {
            "shape": shape,
            "rows_returned": len(rows),
            "repeats": repeats,
            "median_ms": round(statistics.median(samples_ms), 3),
            "min_ms": round(min(samples_ms), 3),
            "plan": lines,
            **parse_plan(lines),
            "timing_note": "Median of repeated runs on this machine;"
            " compare plans first, timings second.",
        }

    def selectivity(self) -> dict[str, Any]:
        """The fractions the planner is choosing between."""
        conn = self._connect()
        try:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM orders"
            ).fetchone()["n"]
            by_status = conn.execute(
                "SELECT status, COUNT(*) AS n FROM orders"
                " GROUP BY status ORDER BY n DESC"
            ).fetchall()
            per_customer = conn.execute(
                "SELECT AVG(n) AS avg_n, MAX(n) AS max_n FROM"
                " (SELECT COUNT(*) AS n FROM orders GROUP BY customer_id)"
            ).fetchone()
            customers = conn.execute(
                "SELECT COUNT(*) AS n FROM customers"
            ).fetchone()["n"]
        finally:
            conn.close()
        return {
            "orders": total,
            "customers": customers,
            "by_status": [
                {
                    "status": row["status"],
                    "orders": row["n"],
                    "fraction": round(row["n"] / total, 4) if total else 0,
                }
                for row in by_status
            ],
            "orders_per_customer_avg": (
                round(per_customer["avg_n"], 2)
                if per_customer["avg_n"] is not None
                else 0
            ),
            "orders_per_customer_max": per_customer["max_n"] or 0,
            "reading": "A predicate matching a small fraction (one"
            " customer) should seek. One matching most rows ('paid')"
            " is often read as a scan on purpose in Postgres;"
            " SQLite's planner still searches, which is stated"
            " rather than hidden.",
        }

    def analyze(self) -> dict[str, Any]:
        """Refresh planner statistics and show them. Stale
        statistics after a bulk load are a real cause of bad
        plans; ANALYZE is the fix, not a new index."""
        conn = self._connect()
        try:
            conn.execute("ANALYZE")
            try:
                rows = conn.execute(
                    "SELECT tbl, idx, stat FROM sqlite_stat1 ORDER BY tbl, idx"
                ).fetchall()
                stats = [dict(row) for row in rows]
            except sqlite3.Error:
                stats = []
        finally:
            conn.close()
        self._count("analyzes")
        return {
            "statistics": stats,
            "reading": "stat reads as: rows in table, then average rows"
            " sharing each prefix of the index. Smaller prefix numbers"
            " mean a more selective seek.",
        }

    # -- writes ---------------------------------------------------------

    def create_customer(self, email: str, name: str) -> dict[str, Any]:
        if "@" not in email or not email.strip():
            raise ShopError("a valid email is required")
        if not name.strip():
            raise ShopError("name is required")
        conn = self._connect()
        try:
            cursor = conn.execute(
                "INSERT INTO customers (email, name, region)"
                " VALUES (?, ?, ?)",
                (email.strip(), name.strip(), REGIONS[0]),
            )
            customer_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmail(
                f"email {email} is already registered (ignoring case)"
            ) from exc
        finally:
            conn.close()
        self._count("customers_created")
        return {"id": customer_id, "email": email.strip(), "name": name.strip()}

    def insert_order(
        self, customer_id: int, status: str, total_cents: int
    ) -> dict[str, Any]:
        if status not in ORDER_STATUSES:
            raise ShopError(
                f"status must be one of {', '.join(ORDER_STATUSES)}"
            )
        if total_cents < 0:
            raise ShopError("total_cents cannot be negative")
        conn = self._connect()
        try:
            exists = conn.execute(
                "SELECT 1 FROM customers WHERE id = ?", (customer_id,)
            ).fetchone()
            if exists is None:
                raise CustomerNotFound(f"no customer {customer_id}")
            created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            cursor = conn.execute(
                "INSERT INTO orders"
                " (customer_id, status, total_cents, created_at, note)"
                " VALUES (?, ?, ?, ?, ?)",
                (customer_id, status, total_cents, created, "placed via API"),
            )
            order_id = cursor.lastrowid
        finally:
            conn.close()
        self._count("orders_inserted")
        return {
            "id": order_id,
            "customer_id": customer_id,
            "status": status,
            "total_cents": total_cents,
            "created_at": created,
        }

    # -- the N+1 shape ----------------------------------------------------

    def customers_with_recent_orders(
        self,
        strategy: str = "batch",
        limit_customers: int = 25,
        per_customer: int = 3,
    ) -> dict[str, Any]:
        """Same result, three query counts. Queries are
        counted with SQLite's trace callback on the one
        connection doing the work, so the count is measured,
        not asserted from the code shape."""
        if strategy not in ("n_plus_one", "batch", "join"):
            raise ShopError("strategy must be n_plus_one, batch, or join")
        if not 1 <= limit_customers <= 100:
            raise ShopError("limit_customers must be 1..100")
        if not 1 <= per_customer <= 10:
            raise ShopError("per_customer must be 1..10")

        conn = self._connect()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        try:
            if strategy == "n_plus_one":
                customers = conn.execute(
                    "SELECT id, email, name FROM customers"
                    " ORDER BY id LIMIT ?",
                    (limit_customers,),
                ).fetchall()
                result = []
                for customer in customers:
                    orders = conn.execute(
                        "SELECT id, status, total_cents, created_at"
                        " FROM orders WHERE customer_id = ?"
                        " ORDER BY created_at DESC, id DESC LIMIT ?",
                        (customer["id"], per_customer),
                    ).fetchall()
                    result.append(
                        {
                            "id": customer["id"],
                            "email": customer["email"],
                            "name": customer["name"],
                            "recent_orders": [dict(row) for row in orders],
                        }
                    )
            elif strategy == "batch":
                customers = conn.execute(
                    "SELECT id, email, name FROM customers"
                    " ORDER BY id LIMIT ?",
                    (limit_customers,),
                ).fetchall()
                ids = [customer["id"] for customer in customers]
                placeholders = ", ".join("?" for _ in ids)
                orders = conn.execute(
                    "SELECT id, customer_id, status, total_cents, created_at"
                    " FROM ("
                    "   SELECT *, ROW_NUMBER() OVER ("
                    "     PARTITION BY customer_id"
                    "     ORDER BY created_at DESC, id DESC"
                    "   ) AS rn FROM orders"
                    f"   WHERE customer_id IN ({placeholders})"
                    " ) WHERE rn <= ?"
                    " ORDER BY customer_id, created_at DESC, id DESC",
                    (*ids, per_customer),
                ).fetchall()
                by_customer: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for row in orders:
                    entry = dict(row)
                    entry.pop("customer_id")
                    by_customer[row["customer_id"]].append(entry)
                result = [
                    {
                        "id": customer["id"],
                        "email": customer["email"],
                        "name": customer["name"],
                        "recent_orders": by_customer[customer["id"]],
                    }
                    for customer in customers
                ]
            else:  # join
                rows = conn.execute(
                    "SELECT c.id AS customer_id, c.email, c.name,"
                    " o.id AS order_id, o.status, o.total_cents, o.created_at"
                    " FROM (SELECT id, email, name FROM customers"
                    "       ORDER BY id LIMIT ?) c"
                    " LEFT JOIN ("
                    "   SELECT *, ROW_NUMBER() OVER ("
                    "     PARTITION BY customer_id"
                    "     ORDER BY created_at DESC, id DESC"
                    "   ) AS rn FROM orders"
                    " ) o ON o.customer_id = c.id AND o.rn <= ?"
                    " ORDER BY c.id, o.created_at DESC, o.id DESC",
                    (limit_customers, per_customer),
                ).fetchall()
                result = []
                current: Optional[dict[str, Any]] = None
                for row in rows:
                    if current is None or current["id"] != row["customer_id"]:
                        current = {
                            "id": row["customer_id"],
                            "email": row["email"],
                            "name": row["name"],
                            "recent_orders": [],
                        }
                        result.append(current)
                    if row["order_id"] is not None:
                        current["recent_orders"].append(
                            {
                                "id": row["order_id"],
                                "status": row["status"],
                                "total_cents": row["total_cents"],
                                "created_at": row["created_at"],
                            }
                        )
        finally:
            conn.set_trace_callback(None)
            conn.close()

        query_count = sum(
            1
            for statement in statements
            if statement.lstrip().upper().startswith(("SELECT", "WITH"))
        )
        self._count(f"recent_orders_{strategy}")
        notes = {
            "n_plus_one": "1 + N queries: one for the customers, one per"
            " customer for their orders. Each query is indexed and"
            " fast; the count is the problem, and it grows with the"
            " page size. This is what ORM lazy loading does by"
            " default.",
            "batch": "2 queries at any page size: customers, then one"
            " IN (...) query with a window function keeping the"
            " latest few per customer. The selectinload /"
            " prefetch_related shape.",
            "join": "1 query: the windowed orders joined onto the"
            " customer page. Fewest round trips; the joined rows"
            " repeat customer columns, which is the trade.",
        }
        return {
            "strategy": strategy,
            "query_count": query_count,
            "customers_returned": len(result),
            "per_customer": per_customer,
            "customers": result,
            "note": notes[strategy],
        }

    # -- experiments on isolated tables -----------------------------------

    def experiment_scan_vs_search(
        self, rows: int = 20_000, shape: str = "recent_by_customer"
    ) -> dict[str, Any]:
        """Before/after on an isolated table: same query,
        same rows, plan flips from scan to search when the
        suggested index is built. The demo shop is untouched."""
        if not 500 <= rows <= MAX_ORDERS:
            raise ShopError(f"rows must be 500..{MAX_ORDERS}")
        spec, params = self._shape_params(shape, {})
        index_name = spec["suggested_index"]
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            _seed(conn, DEFAULT_CUSTOMERS, rows)
            before_plan = self._plan_lines(conn, spec["sql"], params)
            before_rows = [
                dict(row) for row in conn.execute(spec["sql"], params)
            ]
            conn.execute(INDEX_BY_NAME[index_name]["ddl"])
            after_plan = self._plan_lines(conn, spec["sql"], params)
            after_rows = [
                dict(row) for row in conn.execute(spec["sql"], params)
            ]
        finally:
            conn.close()
        self._count("scan_vs_search_experiments")
        return {
            "shape": shape,
            "table_rows": rows,
            "index": index_name,
            "before": {"plan": before_plan, **parse_plan(before_plan)},
            "after": {"plan": after_plan, **parse_plan(after_plan)},
            "rows_identical": before_rows == after_rows,
            "rows_returned": len(after_rows),
            "reading": "The scan's work grows with the table; the"
            " search's work grows with the rows matched. Same rows"
            " either way — an index changes the path, never the"
            " answer.",
        }

    def experiment_write_cost(self, rows: int = 10_000) -> dict[str, Any]:
        """Insert identical rows with no indexes and with the
        orders catalogue indexes. Timings are single runs and
        noisy; the index bytes are exact."""
        if not 500 <= rows <= MAX_ORDERS:
            raise ShopError(f"rows must be 500..{MAX_ORDERS}")
        order_indexes = [
            entry for entry in INDEX_CATALOGUE if entry["table"] == "orders"
        ]
        outcomes: dict[str, Any] = {}
        for label, with_indexes in (("no_indexes", False), ("with_indexes", True)):
            conn = sqlite3.connect(":memory:", isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                _seed(conn, DEFAULT_CUSTOMERS, 0)
                if with_indexes:
                    for entry in order_indexes:
                        conn.execute(entry["ddl"])
                payload = [_order_row(i, DEFAULT_CUSTOMERS) for i in range(rows)]
                start = time.perf_counter()
                conn.execute("BEGIN")
                conn.executemany(
                    "INSERT INTO orders"
                    " (customer_id, status, total_cents, created_at, note)"
                    " VALUES (?, ?, ?, ?, ?)",
                    payload,
                )
                conn.execute("COMMIT")
                elapsed_ms = (time.perf_counter() - start) * 1000
                sizes = self._index_sizes(conn)
                count = conn.execute(
                    "SELECT COUNT(*) AS n FROM orders"
                ).fetchone()["n"]
            finally:
                conn.close()
            outcomes[label] = {
                "rows_inserted": count,
                "elapsed_ms": round(elapsed_ms, 2),
                "index_bytes": sum(
                    sizes.get(entry["name"], 0) for entry in order_indexes
                ),
                "indexes_maintained": len(order_indexes) if with_indexes else 0,
            }
        self._count("write_cost_experiments")
        return {
            "rows": rows,
            **outcomes,
            "reading": "Every index is updated on every insert, so"
            " writes pay for reads. Keep the indexes a real query"
            " earns; drop the rest. Single-run timings are noisy —"
            " the direction and the bytes are the lesson.",
        }

    def stats(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            customers = conn.execute(
                "SELECT COUNT(*) AS n FROM customers"
            ).fetchone()["n"]
            orders = conn.execute(
                "SELECT COUNT(*) AS n FROM orders"
            ).fetchone()["n"]
            applied = sorted(
                self._applied_index_names(conn) & set(INDEX_BY_NAME)
            )
        finally:
            conn.close()
        return {
            "customers": customers,
            "orders": orders,
            "applied_indexes": applied,
            "catalogue_indexes": len(INDEX_CATALOGUE),
            "query_shapes": sorted(QUERY_SHAPES),
            "counters": dict(self.counters),
        }


# ---------------------------------------------------------------------------
# Demo service
# ---------------------------------------------------------------------------

shop = Shop()
_state_lock = threading.Lock()


def _http_error(exc: ShopError) -> HTTPException:
    if isinstance(exc, (UnknownIndex, UnknownShape, CustomerNotFound)):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (DuplicateEmail, IndexBuildError)):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


app = FastAPI(title="66 — Indexes and Query Plans")


class BenchmarkIn(BaseModel):
    shape: str = "recent_by_customer"
    customer_id: Optional[int] = None
    status: Optional[str] = None
    email: Optional[str] = None
    limit: Optional[int] = Field(default=None, ge=1, le=MAX_LIMIT)
    repeats: int = Field(default=10, ge=1, le=MAX_REPEATS)


class CustomerIn(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    name: str = Field(min_length=1, max_length=100)


class OrderIn(BaseModel):
    customer_id: int = Field(ge=1)
    status: str = "open"
    total_cents: int = Field(ge=0)


class ScanVsSearchIn(BaseModel):
    rows: int = Field(default=20_000, ge=500, le=MAX_ORDERS)
    shape: str = "recent_by_customer"


class WriteCostIn(BaseModel):
    rows: int = Field(default=10_000, ge=500, le=MAX_ORDERS)


class ResetIn(BaseModel):
    customers: int = Field(default=DEFAULT_CUSTOMERS, ge=1, le=MAX_CUSTOMERS)
    orders: int = Field(default=DEFAULT_ORDERS, ge=0, le=MAX_ORDERS)


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "module": "66 — Indexes and Query Plans",
        "try": [
            "GET /explain?shape=recent_by_customer",
            "POST /indexes/idx_orders_customer_recent",
            "GET /explain?shape=recent_by_customer",
            "GET /customers/recent-orders?strategy=n_plus_one",
            "GET /customers/recent-orders?strategy=batch",
            "GET /selectivity",
            "GET /indexes",
        ],
        "shapes": sorted(QUERY_SHAPES),
        "indexes": [entry["name"] for entry in INDEX_CATALOGUE],
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/stats")
def stats() -> dict[str, Any]:
    return shop.stats()


@app.get("/indexes")
def indexes() -> dict[str, Any]:
    return shop.list_indexes()


@app.post("/indexes/{name}")
def apply_index(name: str) -> JSONResponse:
    with _state_lock:
        try:
            result = shop.apply_index(name)
        except ShopError as exc:
            raise _http_error(exc) from exc
    return JSONResponse(
        status_code=201 if result["created"] else 200, content=result
    )


@app.delete("/indexes/{name}")
def drop_index(name: str) -> dict[str, Any]:
    with _state_lock:
        try:
            return shop.drop_index(name)
        except ShopError as exc:
            raise _http_error(exc) from exc


@app.get("/shapes")
def shapes() -> dict[str, Any]:
    return {
        "shapes": [
            {
                "name": name,
                "description": spec["description"],
                "sql": spec["sql"],
                "suggested_index": spec["suggested_index"],
            }
            for name, spec in QUERY_SHAPES.items()
        ]
    }


@app.get("/explain")
def explain(
    shape: str = "recent_by_customer",
    customer_id: Optional[int] = Query(default=None, ge=1),
    status: Optional[str] = None,
    email: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=MAX_LIMIT),
) -> dict[str, Any]:
    try:
        return shop.explain(
            shape,
            customer_id=customer_id,
            status=status,
            email=email,
            limit=limit,
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


@app.post("/benchmark")
def benchmark(body: BenchmarkIn) -> dict[str, Any]:
    try:
        return shop.benchmark(
            body.shape,
            repeats=body.repeats,
            customer_id=body.customer_id,
            status=body.status,
            email=body.email,
            limit=body.limit,
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


@app.get("/selectivity")
def selectivity() -> dict[str, Any]:
    return shop.selectivity()


@app.post("/analyze")
def analyze() -> dict[str, Any]:
    with _state_lock:
        return shop.analyze()


@app.post("/experiments/scan-vs-search")
def scan_vs_search(body: ScanVsSearchIn) -> dict[str, Any]:
    try:
        return shop.experiment_scan_vs_search(rows=body.rows, shape=body.shape)
    except ShopError as exc:
        raise _http_error(exc) from exc


@app.post("/experiments/write-cost")
def write_cost(body: WriteCostIn) -> dict[str, Any]:
    try:
        return shop.experiment_write_cost(rows=body.rows)
    except ShopError as exc:
        raise _http_error(exc) from exc


@app.get("/customers/recent-orders")
def customers_recent_orders(
    strategy: str = "batch",
    limit: int = Query(default=25, ge=1, le=100),
    per_customer: int = Query(default=3, ge=1, le=10),
) -> dict[str, Any]:
    try:
        return shop.customers_with_recent_orders(
            strategy=strategy,
            limit_customers=limit,
            per_customer=per_customer,
        )
    except ShopError as exc:
        raise _http_error(exc) from exc


@app.post("/customers", status_code=201)
def create_customer(body: CustomerIn) -> dict[str, Any]:
    with _state_lock:
        try:
            return shop.create_customer(body.email, body.name)
        except ShopError as exc:
            raise _http_error(exc) from exc


@app.post("/orders", status_code=201)
def create_order(body: OrderIn) -> dict[str, Any]:
    with _state_lock:
        try:
            return shop.insert_order(
                body.customer_id, body.status, body.total_cents
            )
        except ShopError as exc:
            raise _http_error(exc) from exc


@app.post("/reset")
def reset(body: Optional[ResetIn] = None) -> dict[str, Any]:
    global shop
    with _state_lock:
        old = shop
        shop = Shop(
            customers=body.customers if body else DEFAULT_CUSTOMERS,
            orders=body.orders if body else DEFAULT_ORDERS,
        )
        old.close()
        return {
            "status": "reset",
            "customers": shop.customers_seeded,
            "orders": shop.orders_seeded,
        }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def test_seed_is_deterministic_with_stated_status_mix() -> None:
    store = Shop()
    result = store.selectivity()
    assert result["customers"] == 240
    assert result["orders"] == 6_000
    by_status = {row["status"]: row for row in result["by_status"]}
    assert by_status["paid"]["orders"] == 5_100
    assert by_status["paid"]["fraction"] == 0.85
    assert by_status["open"]["orders"] == 480
    assert result["orders_per_customer_avg"] == 25.0
    assert store.stats()["applied_indexes"] == []


def test_recent_by_customer_scan_becomes_covering_search() -> None:
    store = Shop()
    before_rows = store.run_shape("recent_by_customer")
    before = store.explain("recent_by_customer")
    assert before["full_scan"] is True
    assert before["index_search"] is False
    assert before["sort_step"] is True

    applied = store.apply_index("idx_orders_customer_recent")
    assert applied["created"] is True

    after = store.explain("recent_by_customer")
    assert after["full_scan"] is False
    assert after["index_search"] is True
    assert after["covering_index"] is True
    assert after["sort_step"] is False
    assert after["indexes_used"] == ["idx_orders_customer_recent"]
    # An index changes the path, never the answer.
    assert store.run_shape("recent_by_customer") == before_rows
    assert len(before_rows) == 20


def test_composite_column_order_decides_seek_and_sort() -> None:
    store = Shop()
    store.apply_index("idx_orders_customer_status_recent")

    both = store.explain("customer_status_recent")
    assert both["index_search"] is True
    assert both["covering_index"] is True
    assert both["sort_step"] is False

    # Status is not the leading column, so a status-only
    # query cannot seek on this index.
    status_only = store.explain("orders_by_status", status="cancelled")
    assert status_only["full_scan"] is True
    assert status_only["index_search"] is False

    # Within one customer the index is ordered by status
    # before time, so recent-first still needs a sort step.
    recent = store.explain("recent_by_customer")
    assert recent["index_search"] is True
    assert recent["sort_step"] is True


def test_selecting_a_wide_column_breaks_covering() -> None:
    store = Shop()
    store.apply_index("idx_orders_customer_recent")
    covering = store.explain("recent_by_customer")
    with_note = store.explain("order_detail_with_note")
    assert covering["covering_index"] is True
    assert with_note["index_search"] is True
    assert with_note["covering_index"] is False


def test_partial_index_serves_only_its_predicate_and_stays_small() -> None:
    store = Shop()
    store.apply_index("idx_orders_open_recent")
    open_plan = store.explain("open_orders_for_customer")
    assert open_plan["index_search"] is True
    assert open_plan["indexes_used"] == ["idx_orders_open_recent"]

    paid_plan = store.explain("customer_status_recent", status="paid")
    assert "idx_orders_open_recent" not in paid_plan["indexes_used"]
    assert paid_plan["full_scan"] is True

    sizes = {
        entry["name"]: entry["size_bytes"]
        for entry in store.list_indexes()["indexes"]
    }
    store.apply_index("idx_orders_status_recent")
    sizes = {
        entry["name"]: entry["size_bytes"]
        for entry in store.list_indexes()["indexes"]
    }
    if sizes["idx_orders_open_recent"] is not None:
        # 480 open rows indexed, not 6,000.
        assert sizes["idx_orders_open_recent"] < sizes["idx_orders_status_recent"]


def test_unique_expression_index_enforces_email_ignoring_case() -> None:
    store = Shop()
    # Before the index, a case-variant duplicate is allowed
    # and lookup scans.
    store.create_customer("USER7@example.com", "Duplicate Seven")
    assert store.explain("customer_by_email")["full_scan"] is True
    # Building the unique index over violating data fails.
    with pytest.raises(IndexBuildError):
        store.apply_index("idx_customers_email_lower")

    clean = Shop()
    clean.apply_index("idx_customers_email_lower")
    found = clean.run_shape("customer_by_email", email="User7@EXAMPLE.com")
    assert [row["id"] for row in found] == [7]
    assert clean.explain("customer_by_email")["index_search"] is True
    with pytest.raises(DuplicateEmail):
        clean.create_customer("user7@Example.com", "Copy")


def test_apply_and_drop_are_idempotent_and_allowlisted() -> None:
    store = Shop()
    assert store.apply_index("idx_orders_created_recent")["created"] is True
    again = store.apply_index("idx_orders_created_recent")
    assert again["created"] is False
    assert again["already_applied"] is True
    feed = store.explain("recent_feed")
    # SQLite calls reading the index in order a SCAN, even
    # though ORDER BY ... LIMIT stops after the first page
    # and no table rows are touched.
    assert feed["full_scan"] is True
    assert feed["index_scan"] is True
    assert feed["covering_index"] is True
    assert feed["sort_step"] is False
    assert feed["indexes_used"] == ["idx_orders_created_recent"]

    assert store.drop_index("idx_orders_created_recent")["dropped"] is True
    assert store.drop_index("idx_orders_created_recent")["dropped"] is False
    assert store.explain("recent_feed")["full_scan"] is True

    with pytest.raises(UnknownIndex):
        store.apply_index("idx_orders; DROP TABLE orders")
    with pytest.raises(UnknownShape):
        store.explain("orders; DROP TABLE orders")
    with pytest.raises(ShopError):
        store.explain("recent_by_customer", status="shipped")
    with pytest.raises(ShopError):
        store.explain("recent_by_customer", limit=0)


def test_parse_plan_flags() -> None:
    parsed = parse_plan(
        [
            "SEARCH orders USING COVERING INDEX idx_x (customer_id=?)",
            "USE TEMP B-TREE FOR ORDER BY",
        ]
    )
    assert parsed["index_search"] is True
    assert parsed["covering_index"] is True
    assert parsed["sort_step"] is True
    assert parsed["indexes_used"] == ["idx_x"]

    scanned = parse_plan(["SCAN orders USING COVERING INDEX idx_x"])
    assert scanned["full_scan"] is True
    assert scanned["index_scan"] is True
    assert scanned["index_search"] is False
    assert scanned["covering_index"] is True

    automatic = parse_plan(
        ["SEARCH o USING AUTOMATIC COVERING INDEX (customer_id=?)"]
    )
    assert automatic["automatic_index"] is True


def test_benchmark_reports_plan_and_median() -> None:
    store = Shop()
    store.apply_index("idx_orders_customer_recent")
    result = store.benchmark("recent_by_customer", repeats=5)
    assert result["rows_returned"] == 20
    assert result["median_ms"] >= 0
    assert result["index_search"] is True
    with pytest.raises(ShopError):
        store.benchmark("recent_by_customer", repeats=0)
    with pytest.raises(ShopError):
        store.benchmark("recent_by_customer", repeats=MAX_REPEATS + 1)


def test_scan_vs_search_experiment_flips_plan_same_rows() -> None:
    store = Shop()
    result = store.experiment_scan_vs_search(rows=2_000)
    assert result["before"]["full_scan"] is True
    assert result["after"]["index_search"] is True
    assert result["after"]["covering_index"] is True
    assert result["rows_identical"] is True
    # The demo shop itself is untouched by the experiment.
    assert store.stats()["applied_indexes"] == []
    with pytest.raises(ShopError):
        store.experiment_scan_vs_search(rows=10)


def test_write_cost_experiment_counts_rows_and_index_bytes() -> None:
    store = Shop()
    result = store.experiment_write_cost(rows=2_000)
    assert result["no_indexes"]["rows_inserted"] == 2_000
    assert result["with_indexes"]["rows_inserted"] == 2_000
    assert result["no_indexes"]["index_bytes"] == 0
    assert result["with_indexes"]["indexes_maintained"] == 5
    # dbstat is present in most builds; where it is, the
    # maintained indexes occupy real bytes. Timing order is
    # deliberately not asserted: single runs are noisy.
    if result["with_indexes"]["index_bytes"]:
        assert result["with_indexes"]["index_bytes"] > 0


def test_n_plus_one_batch_and_join_agree_with_counted_queries() -> None:
    store = Shop()
    store.apply_index("idx_orders_customer_recent")
    lazy = store.customers_with_recent_orders(
        strategy="n_plus_one", limit_customers=10, per_customer=3
    )
    batch = store.customers_with_recent_orders(
        strategy="batch", limit_customers=10, per_customer=3
    )
    joined = store.customers_with_recent_orders(
        strategy="join", limit_customers=10, per_customer=3
    )
    assert lazy["query_count"] == 11
    assert batch["query_count"] == 2
    assert joined["query_count"] == 1
    assert lazy["customers"] == batch["customers"] == joined["customers"]
    assert all(
        len(customer["recent_orders"]) == 3
        for customer in batch["customers"]
    )
    # Query count does not grow with page size for batch.
    bigger = store.customers_with_recent_orders(
        strategy="batch", limit_customers=50, per_customer=3
    )
    assert bigger["query_count"] == 2
    with pytest.raises(ShopError):
        store.customers_with_recent_orders(strategy="lazy-ish")


def test_analyze_publishes_planner_statistics() -> None:
    store = Shop()
    store.apply_index("idx_orders_customer_recent")
    result = store.analyze()
    by_index = {row["idx"]: row["stat"] for row in result["statistics"]}
    assert "idx_orders_customer_recent" in by_index
    # 6,000 rows, about 25 orders per customer prefix.
    assert by_index["idx_orders_customer_recent"].split()[0] == "6000"


def test_insert_order_validates_and_counts() -> None:
    store = Shop()
    placed = store.insert_order(7, "open", 12_50)
    assert placed["customer_id"] == 7
    assert store.stats()["orders"] == 6_001
    with pytest.raises(CustomerNotFound):
        store.insert_order(999_999, "open", 100)
    with pytest.raises(ShopError):
        store.insert_order(7, "shipped", 100)
    with pytest.raises(ShopError):
        store.insert_order(7, "open", -1)


@pytest.fixture()
def client() -> Any:
    with TestClient(app) as test_client:
        test_client.post("/reset", json={})
        yield test_client


def test_http_index_flow_and_query_counts(client: TestClient) -> None:
    before = client.get(
        "/explain", params={"shape": "recent_by_customer"}
    ).json()
    assert before["full_scan"] is True
    assert before["suggested_index_applied"] is False

    applied = client.post("/indexes/idx_orders_customer_recent")
    assert applied.status_code == 201
    assert applied.json()["created"] is True
    again = client.post("/indexes/idx_orders_customer_recent")
    assert again.status_code == 200
    assert again.json()["already_applied"] is True

    after = client.get(
        "/explain", params={"shape": "recent_by_customer"}
    ).json()
    assert after["index_search"] is True
    assert after["covering_index"] is True

    bench = client.post(
        "/benchmark", json={"shape": "recent_by_customer", "repeats": 3}
    )
    assert bench.status_code == 200
    assert bench.json()["rows_returned"] == 20

    lazy = client.get(
        "/customers/recent-orders",
        params={"strategy": "n_plus_one", "limit": 5},
    ).json()
    batch = client.get(
        "/customers/recent-orders",
        params={"strategy": "batch", "limit": 5},
    ).json()
    assert lazy["query_count"] == 6
    assert batch["query_count"] == 2
    assert lazy["customers"] == batch["customers"]

    assert client.post("/indexes/nope").status_code == 404
    assert client.get("/explain", params={"shape": "nope"}).status_code == 404
    assert (
        client.get(
            "/explain",
            params={"shape": "orders_by_status", "status": "shipped"},
        ).status_code
        == 422
    )
    dropped = client.delete("/indexes/idx_orders_customer_recent")
    assert dropped.json()["dropped"] is True


def test_http_email_uniqueness_and_experiments(client: TestClient) -> None:
    assert client.post("/indexes/idx_customers_email_lower").status_code == 201
    duplicate = client.post(
        "/customers", json={"email": "USER7@example.com", "name": "Copy"}
    )
    assert duplicate.status_code == 409
    created = client.post(
        "/customers", json={"email": "new@example.com", "name": "New"}
    )
    assert created.status_code == 201

    experiment = client.post(
        "/experiments/scan-vs-search", json={"rows": 1000}
    )
    assert experiment.status_code == 200
    assert experiment.json()["rows_identical"] is True
    assert experiment.json()["after"]["index_search"] is True

    selectivity = client.get("/selectivity").json()
    assert selectivity["orders"] == 6_000
    stats = client.get("/stats").json()
    assert stats["applied_indexes"] == ["idx_customers_email_lower"]


def test_works_under_hub_mount() -> None:
    hub = FastAPI()
    hub.mount("/66", app)
    with TestClient(hub) as mounted:
        mounted.post("/66/reset", json={})
        assert mounted.get("/66/health").json()["status"] == "ok"
        assert mounted.post("/66/indexes/idx_orders_customer_recent").status_code == 201
        plan = mounted.get(
            "/66/explain", params={"shape": "recent_by_customer"}
        ).json()
        assert plan["index_search"] is True
        batch = mounted.get(
            "/66/customers/recent-orders",
            params={"strategy": "batch", "limit": 3},
        ).json()
        assert batch["query_count"] == 2
