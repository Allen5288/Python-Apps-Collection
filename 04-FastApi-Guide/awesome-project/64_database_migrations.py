"""64 — Database migrations and schema evolution:
change a live schema without breaking the code that is
already running against it.

Module 17 created tables with SQLModel and module 63
refused to start without a database URL. Neither answers
the harder question: the table exists, it has data, old
and new code will both run against it during a rolling
deploy, and now a column has to be renamed. Editing the
model and restarting works on a laptop and breaks in
production, because for a while there are two versions
of the code and only one database. The rules:

- schema changes are versioned, ordered, recorded
  migrations, applied once, in order, under a lock —
  never hand-run SQL that only one person remembers;
- every change is split so old code keeps working on
  the new schema and new code keeps working on the old
  one (expand, migrate data, contract), because a deploy
  is a window where both run, not an instant;
- data moves in small, idempotent, resumable batches,
  never in one statement that locks the table for as
  long as the backfill takes;
- rollback is planned honestly: some steps reverse
  cleanly, some destroy data, and the tooling says which
  before it runs them, not after.

Everything is standard library ``sqlite3`` so the whole
mechanism is visible. In a larger app Alembic (module
03's template) or Django migrations generate and run the
same steps; the expand/contract discipline, locking,
checksums, and backfill rules are identical, and the
notes below call out where Postgres differs.

(a) **Migrations are code: numbered, checksummed,
recorded, applied once.** Each migration has a version,
a name, up SQL, and down SQL. A ``schema_migrations``
table records what was applied, when, and a SHA-256
checksum of the migration definition. Re-running the
migrator is idempotent: applied versions are skipped and
reported as skipped, so "run migrations on every deploy"
is safe. Editing an already-applied migration is
refused — its checksum no longer matches the record —
because two databases would then claim the same version
with different schemas; the fix is always a new
migration, never a quiet edit. Definitions are validated
before anything runs: versions must be contiguous from
1 and names unique, so a gap cannot strand a database
between versions nobody can reproduce. Each migration
runs in one transaction together with its bookkeeping
row, so a failure halfway leaves the database at the
previous version, not half-migrated. (Postgres mostly
allows transactional DDL too; the famous exception is
``CREATE INDEX CONCURRENTLY``, which cannot run inside a
transaction block and needs its own non-transactional
step.)

(b) **One migrator at a time: a lock with an owner and
an expiry.** Two replicas starting together must not both
apply version 4. Applying takes a single-row lock naming
its owner and an expiry; a second migrator is refused
loudly (``MigrationLocked``) instead of racing, and the
refusal is counted. The expiry matters as much as the
lock: a migrator that crashes mid-run must not wedge
every future deploy, so an expired lock can be taken over
— visibly, counted as a steal — while a live lock never
is. Only the owner can release its lock, so a slow
migrator cannot unlock somebody else's run. In Postgres
the same idea is usually an advisory lock
(``pg_advisory_lock``) held on one connection for the
whole run; the ownership and expiry reasoning is the
same.

(c) **Expand, backfill, contract: rename a column in
three deploys, not one.** The demo renames
``customers.full_name`` to ``display_name``. Version 2
only *expands*: it adds ``display_name`` as a nullable
column, which old code ignores and new code can write.
Then a backfill copies existing rows across in batches
(see (d)), while the application *dual-writes* — every
create writes both columns — and *dual-reads*, preferring
``display_name`` and falling back to ``full_name`` for
rows not yet backfilled. Only when verification shows
zero missing and zero mismatched rows does version 3
*contract*: it drops ``full_name``, and its precondition
refuses to run while any row is still unbackfilled, so
the order cannot be skipped by accident. Contracting is
the step that breaks old code, which is why it ships
last, after every replica runs code that no longer reads
the old column. The deploy order is the design:
expand migration, dual-write code, backfill, verify,
contract migration, cleanup code. Adding a column is
expand; adding a ``NOT NULL`` constraint, dropping, or
renaming in place are contract steps and must wait their
turn. Version 4 adds an ``email`` column with a partial
unique index (unique where present, many NULLs allowed)
as a second, smaller expand.

(d) **Backfills are batches: bounded, idempotent,
resumable, verified.** The backfill updates at most
``batch_size`` rows per statement, only where
``display_name IS NULL``, so re-running it after a crash
or a deploy simply continues — finished rows are never
rewritten, and progress is just "how many NULLs remain".
A ``max_batches`` bound lets an operator (or a cron job)
do a slice at a time and stop; between batches a real
backfill sleeps briefly or checks replica lag, because
the goal is to finish without becoming the load incident.
It reports batches, rows updated, rows remaining, and
whether it is complete. Verification is separate from
the backfill and read-only: total rows, missing values,
and mismatches where both columns exist but differ —
a mismatch means something wrote only the old column
during the window, and it is reported, never silently
overwritten, because deciding which value is truth is a
human call. Rows created during the window are covered
by dual-write, so the backfill only ever chases rows
that existed before it started.

(e) **Rollback is honest about what cannot be undone.**
Every migration here has a down step, but they are not
all equal. Dropping the expanded ``display_name``
(version 2 down) loses only a copy; re-adding
``full_name`` after the contract (version 3 down) copies
values back from ``display_name``, so both reverse
cleanly. Dropping ``email`` (version 4 down) or the
whole table (version 1 down) destroys data that exists
nowhere else, so those migrations are marked
irreversible and the migrator refuses to cross them
downwards unless the caller explicitly passes
``allow_data_loss=True`` — the plan endpoint names the
data-losing steps before anything runs. A dry-run plan
(``GET /migrations/plan?target=N``) shows the exact steps
up or down without touching the database. In production
the honest version of rollback is usually roll *forward*
with a fixing migration, plus a tested backup restore
for the truly bad day; a down migration that has never
been run against production-shaped data is a hope, not a
plan. Readiness ties it together (module 41):
``/ready`` answers 503 while migrations are pending or
a lock is held, so a replica that is behind the schema
does not take traffic it cannot serve.

Run it:

    fastapi dev 64_database_migrations.py
    # or, under the hub: fastapi dev  ->  /64/docs

Try it (admin header stands in for real authentication;
module 14 is the JWT version). The demo database starts
at version 1 with seed customers:

    curl localhost:8000/migrations/status
    curl 'localhost:8000/migrations/plan?target=4'
    curl -X POST localhost:8000/migrations/apply \\
      -H 'X-Actor-Roles: admin' -H 'Content-Type: application/json' \\
      -d '{"target": 2}'
    curl -X POST localhost:8000/migrations/backfill \\
      -H 'X-Actor-Roles: admin' -H 'Content-Type: application/json' \\
      -d '{"batch_size": 2}'
    curl localhost:8000/customers
    curl -X POST localhost:8000/migrations/apply \\
      -H 'X-Actor-Roles: admin' -H 'Content-Type: application/json' \\
      -d '{"target": 4}'
    curl localhost:8000/ready
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Migration definitions
# ---------------------------------------------------------------------------


class MigrationError(Exception):
    """A migration cannot run as asked. The message says
    why; nothing has been changed when this is raised."""


class MigrationLocked(MigrationError):
    """Another migrator holds the lock and it has not
    expired. Refusing is the feature: two migrators
    racing is how schemas end up half-applied."""


@dataclass(frozen=True)
class Migration:
    """One versioned schema step.

    ``irreversible`` means the *down* step destroys data
    that exists nowhere else. It does not mean "no down
    SQL" — the SQL exists, but crossing it downwards
    requires an explicit ``allow_data_loss=True``.
    ``requires_backfill`` marks the contract step: it
    refuses to run while the expand/backfill window it
    closes is still incomplete.
    """

    version: int
    name: str
    up: tuple[str, ...]
    down: tuple[str, ...]
    irreversible: bool = False
    requires_backfill: bool = False

    @property
    def checksum(self) -> str:
        """Hash of the definition as written. Recorded at
        apply time; if the definition is edited later the
        checksums diverge and the migrator refuses,
        because the same version would then mean two
        different schemas on two databases."""
        payload = "\n".join(
            [str(self.version), self.name, *self.up, "-- down --", *self.down]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# The demo evolution: rename full_name -> display_name the
# expand/backfill/contract way, then add email.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="create_customers",
        up=(
            "CREATE TABLE customers ("
            " id INTEGER PRIMARY KEY,"
            " full_name TEXT NOT NULL"
            ")",
        ),
        # Dropping the table destroys every customer row.
        down=("DROP TABLE customers",),
        irreversible=True,
    ),
    Migration(
        version=2,
        name="expand_display_name",
        # Expand only: a new nullable column. Old code
        # ignores it; new code dual-writes it. Nothing is
        # renamed or constrained yet, so both code versions
        # run happily against this schema.
        up=("ALTER TABLE customers ADD COLUMN display_name TEXT",),
        # Reversible: display_name is only a copy while
        # full_name still exists.
        down=("ALTER TABLE customers DROP COLUMN display_name",),
    ),
    Migration(
        version=3,
        name="contract_drop_full_name",
        # Contract: the old column goes. This breaks code
        # that still reads full_name, so it ships last,
        # after the backfill verifies clean and every
        # replica runs dual-read code.
        up=("ALTER TABLE customers DROP COLUMN full_name",),
        # Reversible here only because display_name kept
        # the values: re-add the column and copy back.
        down=(
            "ALTER TABLE customers ADD COLUMN full_name TEXT",
            "UPDATE customers SET full_name = display_name",
        ),
        requires_backfill=True,
    ),
    Migration(
        version=4,
        name="add_customer_email",
        # A smaller expand: nullable column plus a partial
        # unique index — unique where an email is present,
        # any number of NULLs allowed. (On a big Postgres
        # table the index would be CREATE INDEX
        # CONCURRENTLY, outside a transaction.)
        up=(
            "ALTER TABLE customers ADD COLUMN email TEXT",
            "CREATE UNIQUE INDEX customers_email_unique"
            " ON customers (email) WHERE email IS NOT NULL",
        ),
        # Dropping the column destroys the only copy of
        # every email address.
        down=(
            "DROP INDEX customers_email_unique",
            "ALTER TABLE customers DROP COLUMN email",
        ),
        irreversible=True,
    ),
)

LATEST_VERSION = MIGRATIONS[-1].version
DEFAULT_LOCK_TTL_SECONDS = 300
MAX_BATCH_SIZE = 10_000


def validate_definitions(migrations: tuple[Migration, ...]) -> None:
    """Definitions must be contiguous from 1 with unique
    names. A gap or a duplicate means some database can
    reach a state no other database can reproduce."""
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise MigrationError(
            f"migration versions must be contiguous from 1, got {versions}"
        )
    names = [m.name for m in migrations]
    if len(set(names)) != len(names):
        raise MigrationError("migration names must be unique")


# ---------------------------------------------------------------------------
# The migrator
# ---------------------------------------------------------------------------


class Migrator:
    """Applies migrations to one SQLite database.

    Holds one connection (``check_same_thread=False`` plus
    a lock, so the demo app can share it across request
    threads). A real service would open a short-lived
    connection per migrator run; the bookkeeping, locking,
    and checksums are the same.
    """

    def __init__(
        self,
        database: str = ":memory:",
        migrations: tuple[Migration, ...] = MIGRATIONS,
    ) -> None:
        validate_definitions(migrations)
        self.migrations = migrations
        self._conn = sqlite3.connect(database, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # Autocommit mode: transactions are stated explicitly
        # below, so "one migration = one transaction" is
        # visible in the code instead of implied by the
        # driver's defaults.
        self._conn.isolation_level = None
        self._lock = threading.Lock()
        self.counters: Counter = Counter()
        self._ensure_bookkeeping()

    # -- bookkeeping ----------------------------------------------------

    def _ensure_bookkeeping(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY,"
            " name TEXT NOT NULL,"
            " checksum TEXT NOT NULL,"
            " applied_at TEXT NOT NULL"
            ")"
        )
        # Single-row lock table: id is pinned to 1, so at
        # most one owner can ever be recorded.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS migration_lock ("
            " id INTEGER PRIMARY KEY CHECK (id = 1),"
            " owner TEXT NOT NULL,"
            " acquired_at TEXT NOT NULL,"
            " expires_at TEXT NOT NULL"
            ")"
        )

    def _applied(self) -> dict[int, sqlite3.Row]:
        rows = self._conn.execute(
            "SELECT version, name, checksum, applied_at"
            " FROM schema_migrations ORDER BY version"
        ).fetchall()
        return {row["version"]: row for row in rows}

    def current_version(self) -> int:
        applied = self._applied()
        return max(applied) if applied else 0

    def _check_checksums(self) -> None:
        """Refuse if an applied migration's definition was
        edited afterwards. The recorded checksum is the
        truth about what actually ran."""
        applied = self._applied()
        for migration in self.migrations:
            row = applied.get(migration.version)
            if row is not None and row["checksum"] != migration.checksum:
                raise MigrationError(
                    f"migration {migration.version} ({migration.name}) "
                    "was edited after being applied; write a new "
                    "migration instead of changing this one"
                )
        unknown = sorted(set(applied) - {m.version for m in self.migrations})
        if unknown:
            raise MigrationError(
                f"database has applied versions this code does not "
                f"know: {unknown}; deploy code that knows them first"
            )

    def columns(self, table: str = "customers") -> list[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [row["name"] for row in rows]

    # -- the lock ---------------------------------------------------------

    def _lock_row(self) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT owner, acquired_at, expires_at FROM migration_lock"
            " WHERE id = 1"
        ).fetchone()

    def acquire_lock(
        self,
        owner: str,
        *,
        ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Take the migration lock or raise
        ``MigrationLocked``. An expired lock (its owner
        crashed or hung) may be taken over, counted as a
        steal so the takeover is visible in stats."""
        moment = now or datetime.now(timezone.utc)
        expires = moment + timedelta(seconds=ttl_seconds)
        # BEGIN IMMEDIATE takes the database write lock up
        # front, so check-then-insert cannot race another
        # connection doing the same.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._lock_row()
            stole = False
            if row is not None and row["owner"] != owner:
                held_until = datetime.fromisoformat(row["expires_at"])
                if moment < held_until:
                    self.counters["lock_conflicts"] += 1
                    raise MigrationLocked(
                        "another migrator holds the lock until "
                        f"{row['expires_at']}; refusing to race it"
                    )
                stole = True
            self._conn.execute(
                "INSERT OR REPLACE INTO migration_lock"
                " (id, owner, acquired_at, expires_at) VALUES (1, ?, ?, ?)",
                (owner, moment.isoformat(), expires.isoformat()),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        if stole:
            self.counters["lock_steals"] += 1
        return {
            "owner": owner,
            "acquired_at": moment.isoformat(),
            "expires_at": expires.isoformat(),
            "stole_expired_lock": stole,
        }

    def release_lock(self, owner: str) -> bool:
        """Only the owner can release. A migrator that
        overran its TTL and lost the lock to a steal must
        not unlock the new owner's run."""
        cursor = self._conn.execute(
            "DELETE FROM migration_lock WHERE id = 1 AND owner = ?",
            (owner,),
        )
        return cursor.rowcount == 1

    def lock_status(
        self, *, now: Optional[datetime] = None
    ) -> dict[str, Any]:
        moment = now or datetime.now(timezone.utc)
        row = self._lock_row()
        if row is None:
            return {"held": False}
        return {
            "held": True,
            "owner": row["owner"],
            "acquired_at": row["acquired_at"],
            "expires_at": row["expires_at"],
            "expired": moment >= datetime.fromisoformat(row["expires_at"]),
        }

    # -- plan and status --------------------------------------------------

    def plan(self, target: Optional[int] = None) -> dict[str, Any]:
        """Dry run: the exact steps to reach ``target``
        (default latest), changing nothing. Down steps
        that destroy data are named as such."""
        self._check_checksums()
        goal = LATEST_VERSION if target is None else target
        if not 0 <= goal <= len(self.migrations):
            raise MigrationError(
                f"target must be between 0 and {len(self.migrations)}"
            )
        current = self.current_version()
        steps: list[dict[str, Any]] = []
        if goal > current:
            direction = "up"
            for migration in self.migrations[current:goal]:
                steps.append(
                    {
                        "version": migration.version,
                        "name": migration.name,
                        "direction": "up",
                        "requires_backfill": migration.requires_backfill,
                    }
                )
        elif goal < current:
            direction = "down"
            for migration in reversed(self.migrations[goal:current]):
                steps.append(
                    {
                        "version": migration.version,
                        "name": migration.name,
                        "direction": "down",
                        "destroys_data": migration.irreversible,
                    }
                )
        else:
            direction = "none"
        return {
            "current_version": current,
            "target_version": goal,
            "direction": direction,
            "steps": steps,
            "data_losing_steps": [
                step["version"] for step in steps if step.get("destroys_data")
            ],
        }

    def status(self) -> dict[str, Any]:
        self._check_checksums()
        applied = self._applied()
        current = self.current_version()
        return {
            "current_version": current,
            "latest_version": len(self.migrations),
            "applied": [
                {
                    "version": row["version"],
                    "name": row["name"],
                    "applied_at": row["applied_at"],
                    "checksum": row["checksum"][:12],
                }
                for row in applied.values()
            ],
            "pending": [
                {"version": m.version, "name": m.name}
                for m in self.migrations
                if m.version not in applied
            ],
            "customers_columns": self.columns(),
            "backfill": self.verify_backfill(),
            "lock": self.lock_status(),
        }

    # -- backfill ---------------------------------------------------------

    def verify_backfill(self) -> dict[str, Any]:
        """Read-only check of the rename window: how many
        rows still lack ``display_name``, and how many
        disagree with ``full_name``. A mismatch is
        reported, never auto-fixed — which value is truth
        is a human decision."""
        columns = self.columns()
        if "customers" not in self._tables():
            return {"state": "no_table"}
        if "display_name" not in columns:
            return {"state": "not_expanded"}
        if "full_name" not in columns:
            total = self._conn.execute(
                "SELECT COUNT(*) AS n FROM customers"
            ).fetchone()["n"]
            return {"state": "contracted", "total": total, "complete": True}
        row = self._conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(display_name IS NULL) AS missing,"
            " SUM(display_name IS NOT NULL"
            "     AND display_name <> full_name) AS mismatched"
            " FROM customers"
        ).fetchone()
        missing = row["missing"] or 0
        mismatched = row["mismatched"] or 0
        return {
            "state": "in_window",
            "total": row["total"],
            "missing": missing,
            "mismatched": mismatched,
            "complete": missing == 0 and mismatched == 0,
        }

    def _tables(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {row["name"] for row in rows}

    def backfill_display_name(
        self,
        *,
        batch_size: int = 100,
        max_batches: Optional[int] = None,
    ) -> dict[str, Any]:
        """Copy ``full_name`` to ``display_name`` in bounded
        batches. Only NULL targets are touched, so the job
        is idempotent and resumable: run it, stop it, run
        it again — finished rows are never rewritten.
        ``max_batches`` bounds one invocation; a real
        backfill also sleeps between batches or watches
        replica lag so it never becomes the incident."""
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise MigrationError(
                f"batch_size must be between 1 and {MAX_BATCH_SIZE}"
            )
        if max_batches is not None and max_batches < 1:
            raise MigrationError("max_batches must be at least 1")
        columns = self.columns()
        if "display_name" not in columns:
            raise MigrationError(
                "display_name does not exist yet; apply the expand "
                "migration (version 2) before backfilling"
            )
        if "full_name" not in columns:
            # Already contracted: nothing left to copy.
            return {
                "batches": 0,
                "rows_updated": 0,
                "remaining": 0,
                "complete": True,
                "note": "already contracted; nothing to backfill",
            }
        batches = 0
        updated = 0
        while max_batches is None or batches < max_batches:
            # One bounded statement per batch. The IN (SELECT
            # ... LIMIT) shape works on SQLite and Postgres;
            # MySQL needs a join or id-range paging instead.
            cursor = self._conn.execute(
                "UPDATE customers SET display_name = full_name"
                " WHERE id IN ("
                "   SELECT id FROM customers"
                "   WHERE display_name IS NULL ORDER BY id LIMIT ?"
                " )",
                (batch_size,),
            )
            if cursor.rowcount == 0:
                break
            batches += 1
            updated += cursor.rowcount
            self.counters["backfill_batches"] += 1
            self.counters["backfill_rows"] += cursor.rowcount
            if cursor.rowcount < batch_size:
                break
        check = self.verify_backfill()
        return {
            "batches": batches,
            "rows_updated": updated,
            "remaining": check.get("missing", 0),
            "mismatched": check.get("mismatched", 0),
            "complete": check.get("complete", False),
        }

    # -- applying ---------------------------------------------------------

    def _run_one(
        self,
        migration: Migration,
        direction: str,
        *,
        now: datetime,
    ) -> None:
        """One migration, one transaction, bookkeeping
        included: either the schema change and its record
        both land, or neither does."""
        statements = migration.up if direction == "up" else migration.down
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                self._conn.execute(statement)
            if direction == "up":
                self._conn.execute(
                    "INSERT INTO schema_migrations"
                    " (version, name, checksum, applied_at)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        migration.version,
                        migration.name,
                        migration.checksum,
                        now.isoformat(),
                    ),
                )
            else:
                self._conn.execute(
                    "DELETE FROM schema_migrations WHERE version = ?",
                    (migration.version,),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            self.counters["migration_failures"] += 1
            raise

    def migrate(
        self,
        target: Optional[int] = None,
        *,
        allow_data_loss: bool = False,
        owner: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Move to ``target`` (default latest) under the
        lock. Already-applied versions are skipped, so
        calling this on every deploy is the intended use.
        Crossing an irreversible step downwards requires
        ``allow_data_loss=True``; the contract step
        requires a verified-complete backfill."""
        moment = now or datetime.now(timezone.utc)
        planned = self.plan(target)
        goal = planned["target_version"]
        if planned["direction"] == "none":
            self.counters["migrate_noops"] += 1
            return {
                "current_version": goal,
                "applied": [],
                "rolled_back": [],
                "skipped": [m.version for m in self.migrations[:goal]],
                "note": "already at target; nothing to do",
            }
        if planned["data_losing_steps"] and not allow_data_loss:
            raise MigrationError(
                "rolling back past version(s) "
                f"{planned['data_losing_steps']} destroys data; "
                "pass allow_data_loss=True only if that is "
                "really intended (a fixing migration forwards "
                "is usually the better rollback)"
            )
        lock_owner = owner or f"migrator-{uuid.uuid4().hex[:8]}"
        self.acquire_lock(lock_owner, now=moment)
        applied_now: list[int] = []
        rolled_back: list[int] = []
        try:
            # Re-check inside the lock: the world may have
            # moved between plan and lock acquisition.
            self._check_checksums()
            current = self.current_version()
            if goal > current:
                for migration in self.migrations[current:goal]:
                    if migration.requires_backfill:
                        check = self.verify_backfill()
                        if not check.get("complete"):
                            raise MigrationError(
                                f"version {migration.version} "
                                f"({migration.name}) is the contract "
                                "step and the backfill is not "
                                f"complete: {check}; finish and "
                                "verify the backfill first"
                            )
                    self._run_one(migration, "up", now=moment)
                    applied_now.append(migration.version)
                    self.counters["migrations_applied"] += 1
            else:
                for migration in reversed(self.migrations[goal:current]):
                    self._run_one(migration, "down", now=moment)
                    rolled_back.append(migration.version)
                    self.counters["migrations_rolled_back"] += 1
        finally:
            self.release_lock(lock_owner)
        return {
            "current_version": self.current_version(),
            "applied": applied_now,
            "rolled_back": rolled_back,
            "skipped": [
                m.version
                for m in self.migrations[:goal]
                if m.version not in applied_now
            ],
        }

    # -- demo data access: dual-write / dual-read ------------------------

    def create_customer(
        self,
        name: str,
        email: Optional[str] = None,
    ) -> dict[str, Any]:
        """Write a customer correctly for whatever schema
        version is live. During the rename window both
        columns are written (dual-write), so neither old
        nor new readers miss the row; after the contract
        only ``display_name`` exists. An email before
        version 4 is refused loudly instead of silently
        dropped."""
        columns = self.columns()
        if not columns:
            raise MigrationError(
                "customers table does not exist yet; apply "
                "version 1 first"
            )
        if email is not None and "email" not in columns:
            raise MigrationError(
                "email is not supported by the current schema "
                f"version {self.current_version()}; apply "
                "version 4 first"
            )
        values: dict[str, Any] = {}
        if "full_name" in columns:
            values["full_name"] = name
        if "display_name" in columns:
            values["display_name"] = name
        if "email" in columns:
            values["email"] = email
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        try:
            cursor = self._conn.execute(
                f"INSERT INTO customers ({names}) VALUES ({marks})",
                tuple(values.values()),
            )
        except sqlite3.IntegrityError as exc:
            raise MigrationError(
                "a customer with that email already exists"
            ) from exc
        return self.get_customer(int(cursor.lastrowid))

    def get_customer(self, customer_id: int) -> dict[str, Any]:
        rows = self.list_customers()
        for row in rows:
            if row["id"] == customer_id:
                return row
        raise MigrationError(f"customer {customer_id} not found")

    def list_customers(self) -> list[dict[str, Any]]:
        """Dual-read: prefer ``display_name``, fall back to
        ``full_name`` for rows the backfill has not reached
        yet. The response shape stays stable across every
        schema version, which is the point of the window."""
        columns = self.columns()
        if not columns:
            return []
        rows = self._conn.execute(
            "SELECT * FROM customers ORDER BY id"
        ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            display = data.get("display_name") or data.get("full_name")
            result.append(
                {
                    "id": data["id"],
                    "display_name": display,
                    "email": data.get("email"),
                    "schema_version": self.current_version(),
                }
            )
        return result


# ---------------------------------------------------------------------------
# Demo service
# ---------------------------------------------------------------------------

SEED_CUSTOMERS = ("Ada Lovelace", "Grace Hopper", "Edsger Dijkstra",
                  "Barbara Liskov", "Donald Knuth")


def _fresh_demo() -> Migrator:
    """Start at version 1 with seed rows, so the whole
    expand/backfill/contract walk is available to try."""
    demo = Migrator()
    demo.migrate(1)
    for name in SEED_CUSTOMERS:
        demo.create_customer(name)
    return demo


migrator = _fresh_demo()
_state_lock = threading.Lock()


def _require_admin(x_actor_roles: Optional[str]) -> None:
    # Demo stand-in for authentication (module 14 does the
    # real JWT version). Running migrations is an operator
    # action, never something an anonymous caller triggers.
    roles = {
        role.strip() for role in (x_actor_roles or "").split(",") if role.strip()
    }
    if "admin" not in roles:
        raise HTTPException(status_code=403, detail="admin role required")


app = FastAPI(title="64 — Database Migrations")


class MigrateIn(BaseModel):
    target: Optional[int] = Field(default=None, ge=0, le=LATEST_VERSION)
    allow_data_loss: bool = False


class BackfillIn(BaseModel):
    batch_size: int = Field(default=100, ge=1, le=MAX_BATCH_SIZE)
    max_batches: Optional[int] = Field(default=None, ge=1)


class CustomerIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: Optional[str] = Field(default=None, max_length=320)


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "module": "64_database_migrations",
        "current_version": migrator.current_version(),
        "latest_version": LATEST_VERSION,
        "try": [
            "/health",
            "/ready",
            "/migrations/status",
            "/migrations/plan?target=4",
            "POST /migrations/apply (admin)",
            "POST /migrations/backfill (admin)",
            "/customers",
            "/stats",
        ],
    }


@app.get("/health")
def health() -> dict[str, Any]:
    """Liveness: the process is up. Schema state is
    reported, but a behind-schema replica is a readiness
    problem, not a reason to restart it (module 41)."""
    return {
        "status": "ok",
        "schema_version": migrator.current_version(),
        "latest_version": LATEST_VERSION,
    }


@app.get("/ready")
def ready() -> JSONResponse:
    """Readiness: 503 while migrations are pending or a
    migrator holds the lock, so traffic only reaches
    replicas whose schema matches the code."""
    current = migrator.current_version()
    lock = migrator.lock_status()
    is_ready = current == LATEST_VERSION and not (
        lock["held"] and not lock["expired"]
    )
    body = {
        "ready": is_ready,
        "schema_version": current,
        "latest_version": LATEST_VERSION,
        "migration_lock_held": lock["held"],
    }
    return JSONResponse(body, status_code=200 if is_ready else 503)


@app.get("/migrations/status")
def migrations_status() -> dict[str, Any]:
    return migrator.status()


@app.get("/migrations/plan")
def migrations_plan(target: Optional[int] = None) -> dict[str, Any]:
    """Dry run. Safe to call any time; changes nothing."""
    try:
        return migrator.plan(target)
    except MigrationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/migrations/apply")
def migrations_apply(
    body: MigrateIn,
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    with _state_lock:
        try:
            return migrator.migrate(
                body.target, allow_data_loss=body.allow_data_loss
            )
        except MigrationLocked as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except MigrationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/migrations/backfill")
def migrations_backfill(
    body: BackfillIn,
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_admin(x_actor_roles)
    with _state_lock:
        try:
            return migrator.backfill_display_name(
                batch_size=body.batch_size, max_batches=body.max_batches
            )
        except MigrationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/customers")
def customers() -> dict[str, Any]:
    return {
        "schema_version": migrator.current_version(),
        "customers": migrator.list_customers(),
    }


@app.post("/customers", status_code=201)
def create_customer(body: CustomerIn) -> dict[str, Any]:
    with _state_lock:
        try:
            return migrator.create_customer(body.name, body.email)
        except MigrationError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/stats")
def stats() -> dict[str, Any]:
    return {
        "schema_version": migrator.current_version(),
        "latest_version": LATEST_VERSION,
        "backfill": migrator.verify_backfill(),
        "lock": migrator.lock_status(),
        "counters": dict(migrator.counters),
    }


@app.post("/reset")
def reset() -> dict[str, str]:
    """Demo-only reset to version 1 with seed rows; a
    real service has no such route."""
    global migrator
    with _state_lock:
        migrator = _fresh_demo()
    return {"status": "reset"}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Actor-Roles": "admin"}


def seeded() -> Migrator:
    demo = Migrator()
    demo.migrate(1)
    for name in SEED_CUSTOMERS:
        demo.create_customer(name)
    return demo


def test_definitions_must_be_contiguous_with_unique_names() -> None:
    gap = (MIGRATIONS[0], MIGRATIONS[2])
    with pytest.raises(MigrationError):
        Migrator(migrations=gap)
    duplicate_name = (
        MIGRATIONS[0],
        Migration(version=2, name=MIGRATIONS[0].name, up=(), down=()),
    )
    with pytest.raises(MigrationError):
        Migrator(migrations=duplicate_name)


def test_migrate_up_records_versions_and_is_idempotent() -> None:
    demo = seeded()
    result = demo.migrate(2)
    assert result["applied"] == [2]
    assert result["skipped"] == [1]
    status = demo.status()
    assert [row["version"] for row in status["applied"]] == [1, 2]
    assert status["pending"][0] == {
        "version": 3,
        "name": "contract_drop_full_name",
    }
    again = demo.migrate(2)
    assert again["applied"] == []
    assert demo.counters["migrate_noops"] == 1


def test_plan_is_a_dry_run_and_names_data_losing_steps() -> None:
    demo = seeded()
    plan = demo.plan(4)
    assert plan["direction"] == "up"
    assert [step["version"] for step in plan["steps"]] == [2, 3, 4]
    assert plan["steps"][1]["requires_backfill"] is True
    assert demo.current_version() == 1  # nothing ran

    demo.migrate(2)
    demo.backfill_display_name()
    demo.migrate(4)
    down_plan = demo.plan(1)
    assert down_plan["direction"] == "down"
    assert [step["version"] for step in down_plan["steps"]] == [4, 3, 2]
    assert down_plan["data_losing_steps"] == [4]
    with pytest.raises(MigrationError):
        demo.plan(99)


def test_contract_refuses_until_backfill_verifies_complete() -> None:
    demo = seeded()
    demo.migrate(2)
    with pytest.raises(MigrationError) as excinfo:
        demo.migrate(3)
    assert "backfill is not complete" in str(excinfo.value)
    assert demo.current_version() == 2
    assert "full_name" in demo.columns()

    demo.backfill_display_name(batch_size=2)
    demo.migrate(3)
    assert demo.columns() == ["id", "display_name"]
    names = [row["display_name"] for row in demo.list_customers()]
    assert names == list(SEED_CUSTOMERS)


def test_backfill_batches_are_bounded_idempotent_and_resumable() -> None:
    demo = seeded()
    with pytest.raises(MigrationError):
        demo.backfill_display_name()  # not expanded yet
    demo.migrate(2)

    first = demo.backfill_display_name(batch_size=2, max_batches=1)
    assert first == {
        "batches": 1,
        "rows_updated": 2,
        "remaining": 3,
        "mismatched": 0,
        "complete": False,
    }
    rest = demo.backfill_display_name(batch_size=2)
    assert rest["batches"] == 2
    assert rest["rows_updated"] == 3
    assert rest["complete"] is True
    # Idempotent: a re-run updates nothing.
    rerun = demo.backfill_display_name(batch_size=2)
    assert rerun["rows_updated"] == 0
    assert rerun["complete"] is True


def test_dual_write_and_dual_read_during_the_window() -> None:
    demo = seeded()
    demo.migrate(2)
    # Not backfilled yet: reads fall back to full_name.
    assert demo.list_customers()[0]["display_name"] == SEED_CUSTOMERS[0]
    created = demo.create_customer("Katherine Johnson")
    assert created["display_name"] == "Katherine Johnson"
    check = demo.verify_backfill()
    assert check["missing"] == len(SEED_CUSTOMERS)  # new row not missing
    demo.backfill_display_name()
    assert demo.verify_backfill()["complete"] is True


def test_mismatch_is_reported_not_silently_overwritten() -> None:
    demo = seeded()
    demo.migrate(2)
    demo.backfill_display_name()
    # Something wrote only the old column during the window.
    demo._conn.execute(
        "UPDATE customers SET full_name = 'Changed Elsewhere' WHERE id = 1"
    )
    check = demo.verify_backfill()
    assert check["mismatched"] == 1
    assert check["complete"] is False
    with pytest.raises(MigrationError):
        demo.migrate(3)


def test_edited_applied_migration_is_refused_by_checksum() -> None:
    demo = seeded()
    demo._conn.execute(
        "UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1"
    )
    with pytest.raises(MigrationError) as excinfo:
        demo.migrate(2)
    assert "edited after being applied" in str(excinfo.value)
    assert demo.current_version() == 1


def test_lock_refuses_a_second_migrator_and_expired_lock_is_stolen() -> None:
    demo = seeded()
    start = datetime(2026, 12, 31, tzinfo=timezone.utc)
    demo.acquire_lock("migrator-a", ttl_seconds=60, now=start)
    with pytest.raises(MigrationLocked):
        demo.acquire_lock("migrator-b", now=start)
    with pytest.raises(MigrationLocked):
        demo.migrate(2, owner="migrator-b", now=start)
    assert demo.current_version() == 1
    assert demo.counters["lock_conflicts"] == 2
    # Only the owner can release.
    assert demo.release_lock("migrator-b") is False
    assert demo.lock_status(now=start)["held"] is True
    # After expiry the lock can be taken over, visibly.
    later = start + timedelta(seconds=61)
    taken = demo.acquire_lock("migrator-b", now=later)
    assert taken["stole_expired_lock"] is True
    assert demo.counters["lock_steals"] == 1
    assert demo.release_lock("migrator-a") is False
    assert demo.release_lock("migrator-b") is True


def test_failed_migration_rolls_back_atomically() -> None:
    broken = (
        MIGRATIONS[0],
        Migration(
            version=2,
            name="broken_step",
            up=(
                "ALTER TABLE customers ADD COLUMN nickname TEXT",
                "ALTER TABLE no_such_table ADD COLUMN x TEXT",
            ),
            down=(),
        ),
    )
    demo = Migrator(migrations=broken)
    demo.migrate(1)
    with pytest.raises(sqlite3.OperationalError):
        demo.migrate(2)
    # Neither the partial DDL nor a bookkeeping row landed.
    assert demo.current_version() == 1
    assert "nickname" not in demo.columns()
    assert demo.counters["migration_failures"] == 1
    assert demo.lock_status()["held"] is False


def test_rollback_reversible_steps_and_data_loss_gate() -> None:
    demo = seeded()
    demo.migrate(2)
    demo.backfill_display_name()
    demo.migrate(4)
    demo.create_customer("Radia Perlman", "radia@example.com")

    # Crossing version 4 downwards destroys emails: refused
    # without the explicit flag, and nothing changes.
    with pytest.raises(MigrationError) as excinfo:
        demo.migrate(3)
    assert "destroys data" in str(excinfo.value)
    assert demo.current_version() == 4

    result = demo.migrate(2, allow_data_loss=True)
    assert result["rolled_back"] == [4, 3]
    # Version 3 down copied values back into full_name.
    assert demo.columns() == ["id", "display_name", "full_name"] or set(
        demo.columns()
    ) == {"id", "full_name", "display_name"}
    names = [row["display_name"] for row in demo.list_customers()]
    assert "Radia Perlman" in names
    # Version 2 down drops only the copy.
    demo.migrate(1)
    assert demo.columns() == ["id", "full_name"]
    assert demo.list_customers()[0]["display_name"] == SEED_CUSTOMERS[0]


def test_email_needs_version_4_and_is_unique_where_present() -> None:
    demo = seeded()
    with pytest.raises(MigrationError):
        demo.create_customer("Early Email", "early@example.com")
    demo.migrate(2)
    demo.backfill_display_name()
    demo.migrate(4)
    demo.create_customer("One", "one@example.com")
    demo.create_customer("No Email A")
    demo.create_customer("No Email B")  # many NULLs are fine
    with pytest.raises(MigrationError):
        demo.create_customer("Copy", "one@example.com")


@pytest.fixture()
def client() -> Any:
    with TestClient(app) as test_client:
        test_client.post("/reset")
        yield test_client


def test_http_walk_expand_backfill_contract(client: TestClient) -> None:
    assert client.get("/health").json()["schema_version"] == 1
    assert client.get("/ready").status_code == 503  # behind schema
    plan = client.get("/migrations/plan", params={"target": 4}).json()
    assert [step["version"] for step in plan["steps"]] == [2, 3, 4]

    # Applying is an operator action.
    assert client.post("/migrations/apply", json={"target": 2}).status_code == 403
    applied = client.post(
        "/migrations/apply", json={"target": 2}, headers=ADMIN
    )
    assert applied.json()["applied"] == [2]

    # Contract before backfill is refused over HTTP too.
    refused = client.post(
        "/migrations/apply", json={"target": 3}, headers=ADMIN
    )
    assert refused.status_code == 409

    backfilled = client.post(
        "/migrations/backfill", json={"batch_size": 2}, headers=ADMIN
    ).json()
    assert backfilled["complete"] is True
    assert backfilled["rows_updated"] == len(SEED_CUSTOMERS)

    done = client.post(
        "/migrations/apply", json={"target": 4}, headers=ADMIN
    ).json()
    assert done["applied"] == [3, 4]
    assert client.get("/ready").status_code == 200
    status = client.get("/migrations/status").json()
    assert status["current_version"] == 4
    assert status["customers_columns"] == ["id", "display_name", "email"]
    assert status["pending"] == []

    created = client.post(
        "/customers",
        json={"name": "Margaret Hamilton", "email": "m@example.com"},
    )
    assert created.status_code == 201
    assert created.json()["email"] == "m@example.com"
    duplicate = client.post(
        "/customers",
        json={"name": "Copy", "email": "m@example.com"},
    )
    assert duplicate.status_code == 409


def test_http_rollback_gate_and_stats(client: TestClient) -> None:
    client.post("/migrations/apply", json={"target": 2}, headers=ADMIN)
    client.post("/migrations/backfill", json={}, headers=ADMIN)
    client.post("/migrations/apply", json={"target": 4}, headers=ADMIN)
    refused = client.post(
        "/migrations/apply", json={"target": 1}, headers=ADMIN
    )
    assert refused.status_code == 409
    assert "destroys data" in refused.json()["detail"]
    stats = client.get("/stats").json()
    assert stats["schema_version"] == 4
    assert stats["counters"]["migrations_applied"] == 4
    assert stats["counters"]["backfill_rows"] == len(SEED_CUSTOMERS)


def test_works_under_hub_mount() -> None:
    hub = FastAPI()
    hub.mount("/64", app)
    with TestClient(hub) as mounted:
        mounted.post("/64/reset")
        assert mounted.get("/64/health").json()["schema_version"] == 1
        assert mounted.get("/64/customers").json()["customers"]
        applied = mounted.post(
            "/64/migrations/apply", json={"target": 2}, headers=ADMIN
        )
        assert applied.json()["applied"] == [2]
