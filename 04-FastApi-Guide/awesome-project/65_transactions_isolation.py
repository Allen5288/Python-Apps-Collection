"""65 — Transactions and isolation: keep concurrent
writes correct when two requests touch the same rows.

Module 64 changed the schema under running code. This
module is the runtime half of the same story: the schema
is stable, but two transfers, a rename, and a deposit can
all land on one account at the same moment, and the
balances still have to add up afterwards. The rules:

- a multi-statement change is one transaction: every
  statement lands, or none of them does — there is no
  state where the debit committed and the credit did not;
- read-modify-write in application code loses updates
  under concurrency; either let the database do the
  arithmetic in one statement, guard the write with a
  version column (optimistic locking), or lock the row
  first (pessimistic locking) — pick per contention, not
  by habit;
- isolation is a stated trade-off, not a default to
  accept blindly: know which anomalies your level allows
  (dirty read, non-repeatable read, phantom, write skew)
  and which of them your invariants can actually survive;
- deadlocks and serialization failures are normal events
  at scale, so the whole transaction is retried a bounded
  number of times — never one statement inside it, and
  never with side effects (email, HTTP calls) inside the
  transaction that a retry would repeat.

Everything is standard library ``sqlite3`` so the whole
mechanism is visible. SQLite serialises writers, which
makes it a clear teaching database and a forgiving one;
the notes below call out where Postgres — row locks,
``SELECT ... FOR UPDATE``, snapshot isolation, SSI —
behaves differently, because that is where most of these
bugs are met in production.

(a) **Atomicity: one transfer, one transaction, or
nothing.** A transfer here is four writes: debit one
account, credit the other, and append two ledger entries
recording the balance after each side. They run between
``BEGIN IMMEDIATE`` and ``COMMIT`` on one connection, and
any failure — insufficient funds, a missing account, the
demo's ``simulate_failure`` flag raised after the debit —
rolls all four back. The test proves it by checking the
balances *and* the entry count after a forced failure,
because "the balance looks right" alone would not catch a
half-written ledger. Money is integer cents everywhere,
never float, and the account table carries
``CHECK (balance_cents >= 0)`` so even a buggy code path
cannot commit a negative balance: the invariant lives in
the schema, not only in the service. Each transfer also
carries a client-supplied ``transfer_id`` recorded in the
same transaction, so retrying a transfer whose response
was lost returns the original result instead of moving
the money twice (module 40's idempotency idea, applied
to the write itself); reusing the id for a *different*
transfer is refused, not silently replayed.

(b) **Lost updates, and the three honest fixes.** The
classic bug: two requests read balance 100, each adds 10
in Python, each writes 110 — one deposit vanishes, and no
error is raised anywhere. Fix one is to not read at all:
``UPDATE accounts SET balance_cents = balance_cents + ?
WHERE id = ?`` lets the database apply both increments,
so concurrent deposits compose. Fix two is optimistic
locking for read-modify-write that genuinely needs the
old value (here, renaming an account a user is editing):
every row carries a ``version``, the update is
``... WHERE id = ? AND version = ?`` and bumps the
version, and zero rows updated means somebody else saved
first — the caller gets a 409 naming the current version
and re-reads, instead of silently overwriting. Optimistic
locking costs nothing when contention is rare and fails
loudly when it is not, which is the right shape for
human-paced edits. Fix three is pessimistic locking:
lock the rows you are about to change, then read and
write inside the lock. SQLite's ``BEGIN IMMEDIATE`` takes
the write lock up front (a second writer waits out its
``busy_timeout`` and then fails with ``database is
locked`` rather than interleaving); Postgres spells it
``SELECT ... FOR UPDATE`` per row, with ``NOWAIT`` to
fail fast instead of queueing and ``SKIP LOCKED`` for
job-queue workers that should take the next row rather
than wait for this one. Pessimistic locking is the right
tool when the read decides the write and contention is
expected — and a liability when the lock is held across
slow work, so transactions stay short and never contain
network calls, sleeps, or user think-time.

(c) **Isolation levels are a menu of allowed anomalies.**
``GET /isolation`` serves the table this module teaches
from. READ UNCOMMITTED allows dirty reads (seeing another
transaction's uncommitted writes, which may roll back);
READ COMMITTED (the Postgres and Oracle default) removes
dirty reads but a row can change between two reads in one
transaction (non-repeatable read) and new rows can appear
matching a repeated query (phantom); REPEATABLE READ
gives one snapshot for the whole transaction in Postgres,
so those two go away, but two transactions can still each
check a cross-row invariant, each pass, and together break
it (write skew — the classic case is two doctors each
checking "somebody else is on call" before both signing
off); SERIALIZABLE forbids that too, in Postgres via SSI,
which aborts one transaction with SQLSTATE 40001 and
expects the application to retry. The practical reading:
the default level is fine for most single-row work, the
dangerous cases are check-then-act across rows, and the
fixes are a constraint, a lock on a parent row, an atomic
conditional update, or serializable-plus-retry — chosen
for the invariant, not applied everywhere. SQLite maps
onto this loosely and honestly: readers see a snapshot,
writers serialise, ``BEGIN DEFERRED / IMMEDIATE /
EXCLUSIVE`` controls when the write lock is taken, and
there is no READ UNCOMMITTED worth using. Claiming a
level the database does not provide is worse than stating
the mapping.

(d) **Deadlocks: prevent by ordering, survive by bounded
retry.** Two transactions that lock account A then B, and
B then A, deadlock; the database picks a victim and aborts
it (Postgres SQLSTATE 40P01, SQLite ``database is
locked`` after the busy timeout). Prevention is boring
and effective: always lock rows in one global order —
this module sorts account ids before touching them, so
every transfer locks in the same sequence and the cycle
cannot form. Survival is a retry of the *whole*
transaction, bounded in attempts, with exponential
backoff and jitter (module 48's shape), and only for
errors that are actually transient: a serialization
failure or lock timeout retries, insufficient funds does
not, because retrying a deterministic refusal just fails
slower. The retry is safe here for two reasons worth
copying: the transaction contains no side effects outside
the database, and the ``transfer_id`` is fixed before the
first attempt, so even a retry after an ambiguous commit
cannot double-apply. Counters record retries and
exhaustions, because a rising retry rate is a contention
signal, not noise to hide.

(e) **Savepoints: partial rollback inside one
transaction.** A batch of transfers should not lose nine
good items to one bad one, but committing each item
separately would give up the batch's atomicity for the
items that do land. ``SAVEPOINT`` is the middle ground:
the batch opens one transaction, each item runs under its
own savepoint, a failing item rolls back to its savepoint
(its debit, credit, and entries vanish) while earlier
items stay, and the batch commits once at the end with a
per-item result list. Two honest limits: a savepoint is
not a nested transaction — nothing is durable until the
outer commit, so a crash mid-batch loses the whole batch,
which the caller must be able to resubmit (the per-item
``transfer_id`` makes that safe); and a lock or
serialization error is not an item error, so it aborts
the whole batch for the retry wrapper instead of being
recorded as one failed row. The same mechanism is how an
ORM's nested ``atomic()`` block works, and why catching a
database error inside a Postgres transaction without a
savepoint leaves the transaction aborted until rollback.

Run it:

    fastapi dev 65_transactions_isolation.py
    # or, under the hub: fastapi dev  ->  /65/docs

Try it. The demo ledger starts with three accounts:

    curl localhost:8000/accounts
    curl -X POST localhost:8000/transfers \\
      -H 'Content-Type: application/json' \\
      -d '{"from_account": "operating",
           "to_account": "savings", "amount_cents": 1500,
           "transfer_id": "rent-split-1"}'
    # send the same transfer again: replayed, not doubled
    curl -X POST localhost:8000/transfers \\
      -H 'Content-Type: application/json' \\
      -d '{"from_account": "operating",
           "to_account": "savings", "amount_cents": 1500,
           "transfer_id": "rent-split-1"}'
    curl localhost:8000/isolation
    curl localhost:8000/entries
    curl localhost:8000/stats
"""

from __future__ import annotations

import random
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Isolation levels: the anomalies each level allows.
# ---------------------------------------------------------------------------

ISOLATION_LEVELS: tuple[dict[str, Any], ...] = (
    {
        "level": "read_uncommitted",
        "dirty_read": True,
        "non_repeatable_read": True,
        "phantom": True,
        "write_skew": True,
        "note": "Sees other transactions' uncommitted writes, "
        "which may still roll back. Almost never worth it.",
    },
    {
        "level": "read_committed",
        "dirty_read": False,
        "non_repeatable_read": True,
        "phantom": True,
        "write_skew": True,
        "note": "Postgres/Oracle default. Each statement sees "
        "a fresh snapshot of committed data.",
    },
    {
        "level": "repeatable_read",
        "dirty_read": False,
        "non_repeatable_read": False,
        "phantom": False,
        "write_skew": True,
        "note": "One snapshot for the whole transaction in "
        "Postgres. Cross-row check-then-act can still skew.",
    },
    {
        "level": "serializable",
        "dirty_read": False,
        "non_repeatable_read": False,
        "phantom": False,
        "write_skew": False,
        "note": "As if transactions ran one at a time. "
        "Postgres SSI aborts a victim (40001); retry it.",
    },
)

MAX_AMOUNT_CENTS = 100_000_000
MAX_BATCH_ITEMS = 20
MAX_RETRY_ATTEMPTS = 5


class LedgerError(Exception):
    """A ledger operation cannot run as asked. Nothing
    has been committed when this is raised."""


class AccountNotFound(LedgerError):
    pass


class DuplicateAccount(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    pass


class TransferConflict(LedgerError):
    """A transfer_id was reused for a different transfer."""


class SimulatedFailure(LedgerError):
    """Demo-only failure raised after the debit, to prove
    the whole transfer rolls back."""


class SerializationFailure(LedgerError):
    """The database aborted the transaction to preserve
    isolation (Postgres 40001 / 40P01). Retry the whole
    transaction; this is expected under contention."""


class VersionConflict(LedgerError):
    """Optimistic locking lost the race: the row changed
    since the caller read it."""

    def __init__(self, account_id: str, current_version: int) -> None:
        super().__init__(
            f"account {account_id} is at version {current_version}; "
            "re-read and retry"
        )
        self.account_id = account_id
        self.current_version = current_version


class RetryExhausted(LedgerError):
    pass


def _is_retryable(exc: BaseException) -> bool:
    """Only transient contention retries. A deterministic
    refusal (insufficient funds, a version conflict the
    caller must resolve) would fail identically on retry."""
    if isinstance(exc, SerializationFailure):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        return "locked" in message or "busy" in message
    return False


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE accounts (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    balance_cents INTEGER NOT NULL CHECK (balance_cents >= 0),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE transfers (
    transfer_id TEXT PRIMARY KEY,
    from_account TEXT NOT NULL REFERENCES accounts (id),
    to_account TEXT NOT NULL REFERENCES accounts (id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0)
);
CREATE TABLE ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transfer_id TEXT NOT NULL REFERENCES transfers (transfer_id),
    account_id TEXT NOT NULL REFERENCES accounts (id),
    delta_cents INTEGER NOT NULL,
    balance_after_cents INTEGER NOT NULL
);
"""

SEED_ACCOUNTS = (
    ("operating", "Operating", 100_00),
    ("savings", "Savings", 50_00),
    ("payroll", "Payroll", 25_00),
)


class Ledger:
    """Accounts, transfers, and ledger entries in SQLite.

    One shared in-memory database (unique URI name per
    instance, so tests and resets never see each other's
    data) with a fresh connection per operation: a
    connection is never shared across requests, because a
    transaction belongs to exactly one connection and
    sharing one would merge unrelated requests into a
    single transaction. ``isolation_level=None`` turns
    off the driver's implicit BEGIN/COMMIT so every
    transaction boundary below is explicit in the code.
    """

    def __init__(self, busy_timeout_ms: int = 250) -> None:
        self.busy_timeout_ms = busy_timeout_ms
        self._uri = f"file:ledger-{uuid.uuid4().hex}?mode=memory&cache=shared"
        # The keeper connection holds the shared in-memory
        # database open; without it the database would
        # vanish when the last operation connection closes.
        self._keeper = self._connect()
        self._keeper.executescript(SCHEMA)
        for account_id, display_name, balance in SEED_ACCOUNTS:
            self._keeper.execute(
                "INSERT INTO accounts (id, display_name, balance_cents)"
                " VALUES (?, ?, ?)",
                (account_id, display_name, balance),
            )
        self.counters: Counter[str] = Counter()
        self._counter_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._uri,
            uri=True,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,  # explicit BEGIN/COMMIT below
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _count(self, name: str) -> None:
        with self._counter_lock:
            self.counters[name] += 1

    def close(self) -> None:
        self._keeper.close()

    # -- accounts ----------------------------------------------------

    @staticmethod
    def _account_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "display_name": row["display_name"],
            "balance_cents": row["balance_cents"],
            "version": row["version"],
        }

    def create_account(
        self, account_id: str, display_name: str, opening_balance_cents: int
    ) -> dict[str, Any]:
        if not account_id.strip() or not display_name.strip():
            raise LedgerError("account id and display name are required")
        if opening_balance_cents < 0:
            raise LedgerError("opening balance cannot be negative")
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO accounts (id, display_name, balance_cents)"
                " VALUES (?, ?, ?)",
                (account_id, display_name, opening_balance_cents),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateAccount(f"account {account_id} already exists") from exc
        finally:
            conn.close()
        return self.get_account(account_id)

    def get_account(self, account_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise AccountNotFound(f"no account {account_id}")
        return self._account_dict(row)

    def list_accounts(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        return [self._account_dict(row) for row in rows]

    def list_entries(
        self, account_id: Optional[str] = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if account_id is None:
                rows = conn.execute(
                    "SELECT * FROM ledger_entries ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE account_id = ?"
                    " ORDER BY id DESC LIMIT ?",
                    (account_id, limit),
                ).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    # -- optimistic locking and atomic increments ---------------------

    def rename_account(
        self, account_id: str, display_name: str, expected_version: int
    ) -> dict[str, Any]:
        """Read-modify-write guarded by the version column.

        The UPDATE only lands if the row is still at the
        version the caller read; zero rows means a
        concurrent save won, and the caller re-reads
        instead of overwriting it."""
        if not display_name.strip():
            raise LedgerError("display name is required")
        conn = self._connect()
        try:
            cursor = conn.execute(
                "UPDATE accounts SET display_name = ?, version = version + 1"
                " WHERE id = ? AND version = ?",
                (display_name, account_id, expected_version),
            )
            if cursor.rowcount == 0:
                row = conn.execute(
                    "SELECT version FROM accounts WHERE id = ?",
                    (account_id,),
                ).fetchone()
                if row is None:
                    raise AccountNotFound(f"no account {account_id}")
                self._count("version_conflicts")
                raise VersionConflict(account_id, row["version"])
        finally:
            conn.close()
        self._count("renames")
        return self.get_account(account_id)

    def deposit(
        self,
        account_id: str,
        amount_cents: int,
        expected_version: Optional[int] = None,
    ) -> dict[str, Any]:
        """Add money without a lost update.

        Without ``expected_version`` the database does the
        arithmetic in one statement, so concurrent deposits
        compose. With it, the deposit is version-guarded
        like the rename, for callers whose decision depended
        on the balance they read."""
        if amount_cents <= 0:
            raise LedgerError("deposit amount must be positive")
        conn = self._connect()
        try:
            if expected_version is None:
                cursor = conn.execute(
                    "UPDATE accounts"
                    " SET balance_cents = balance_cents + ?,"
                    "     version = version + 1"
                    " WHERE id = ?",
                    (amount_cents, account_id),
                )
            else:
                cursor = conn.execute(
                    "UPDATE accounts"
                    " SET balance_cents = balance_cents + ?,"
                    "     version = version + 1"
                    " WHERE id = ? AND version = ?",
                    (amount_cents, account_id, expected_version),
                )
            if cursor.rowcount == 0:
                row = conn.execute(
                    "SELECT version FROM accounts WHERE id = ?",
                    (account_id,),
                ).fetchone()
                if row is None:
                    raise AccountNotFound(f"no account {account_id}")
                self._count("version_conflicts")
                raise VersionConflict(account_id, row["version"])
        finally:
            conn.close()
        self._count("deposits")
        return self.get_account(account_id)

    # -- transfers -----------------------------------------------------

    @staticmethod
    def _validate_transfer(
        from_account: str, to_account: str, amount_cents: int
    ) -> None:
        if isinstance(amount_cents, bool) or amount_cents <= 0:
            raise LedgerError("transfer amount must be positive")
        if amount_cents > MAX_AMOUNT_CENTS:
            raise LedgerError("transfer amount is too large")
        if from_account == to_account:
            raise LedgerError("cannot transfer to the same account")

    def _transfer_in_txn(
        self,
        conn: sqlite3.Connection,
        from_account: str,
        to_account: str,
        amount_cents: int,
        transfer_id: str,
        simulate_failure: bool = False,
    ) -> dict[str, Any]:
        """The four writes, inside a transaction the caller
        owns. Single transfers and savepoint batches share
        this so the rules cannot drift between them."""
        existing = conn.execute(
            "SELECT * FROM transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        if existing is not None:
            if (
                existing["from_account"] != from_account
                or existing["to_account"] != to_account
                or existing["amount_cents"] != amount_cents
            ):
                raise TransferConflict(
                    f"transfer_id {transfer_id} was already used for a "
                    "different transfer"
                )
            self._count("transfer_replays")
            return {
                "transfer_id": transfer_id,
                "from_account": from_account,
                "to_account": to_account,
                "amount_cents": amount_cents,
                "replayed": True,
            }

        # Lock ordering: always touch rows in one global
        # order (sorted ids), so two transfers between the
        # same pair in opposite directions cannot deadlock.
        # In Postgres each SELECT here would end with
        # FOR UPDATE to take the row lock before reading.
        rows: dict[str, sqlite3.Row] = {}
        for account_id in sorted((from_account, to_account)):
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if row is None:
                raise AccountNotFound(f"no account {account_id}")
            rows[account_id] = row

        source = rows[from_account]
        target = rows[to_account]
        if source["balance_cents"] < amount_cents:
            self._count("insufficient_funds")
            raise InsufficientFunds(
                f"account {from_account} has {source['balance_cents']} "
                f"cents, transfer needs {amount_cents}"
            )

        # The balance guard repeats in the UPDATE itself:
        # the check above decided, this one enforces, so
        # the invariant does not depend on the read.
        cursor = conn.execute(
            "UPDATE accounts SET balance_cents = balance_cents - ?,"
            " version = version + 1"
            " WHERE id = ? AND balance_cents >= ?",
            (amount_cents, from_account, amount_cents),
        )
        if cursor.rowcount != 1:  # pragma: no cover - guarded above
            raise InsufficientFunds(f"account {from_account} cannot cover it")
        if simulate_failure:
            # The debit has happened inside the transaction.
            # Raising here must erase it — that is the whole
            # point of the demo flag.
            raise SimulatedFailure("simulated failure after debit")
        conn.execute(
            "UPDATE accounts SET balance_cents = balance_cents + ?,"
            " version = version + 1 WHERE id = ?",
            (amount_cents, to_account),
        )
        conn.execute(
            "INSERT INTO transfers"
            " (transfer_id, from_account, to_account, amount_cents)"
            " VALUES (?, ?, ?, ?)",
            (transfer_id, from_account, to_account, amount_cents),
        )
        conn.execute(
            "INSERT INTO ledger_entries"
            " (transfer_id, account_id, delta_cents, balance_after_cents)"
            " VALUES (?, ?, ?, ?)",
            (
                transfer_id,
                from_account,
                -amount_cents,
                source["balance_cents"] - amount_cents,
            ),
        )
        conn.execute(
            "INSERT INTO ledger_entries"
            " (transfer_id, account_id, delta_cents, balance_after_cents)"
            " VALUES (?, ?, ?, ?)",
            (
                transfer_id,
                to_account,
                amount_cents,
                target["balance_cents"] + amount_cents,
            ),
        )
        return {
            "transfer_id": transfer_id,
            "from_account": from_account,
            "to_account": to_account,
            "amount_cents": amount_cents,
            "from_balance_cents": source["balance_cents"] - amount_cents,
            "to_balance_cents": target["balance_cents"] + amount_cents,
            "replayed": False,
        }

    def transfer(
        self,
        from_account: str,
        to_account: str,
        amount_cents: int,
        transfer_id: Optional[str] = None,
        simulate_failure: bool = False,
    ) -> dict[str, Any]:
        """One transfer as one transaction.

        ``BEGIN IMMEDIATE`` takes SQLite's write lock before
        the reads, so the balance checked is the balance
        debited; a concurrent writer waits out its busy
        timeout and then fails loudly for the retry wrapper
        instead of interleaving."""
        self._validate_transfer(from_account, to_account, amount_cents)
        tid = transfer_id or uuid.uuid4().hex
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = self._transfer_in_txn(
                conn,
                from_account,
                to_account,
                amount_cents,
                tid,
                simulate_failure=simulate_failure,
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            self._count("transfers_rolled_back")
            raise
        finally:
            conn.close()
        if not result["replayed"]:
            self._count("transfers_committed")
        return result

    def batch_transfer(
        self, items: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Many transfers, one transaction, a savepoint per
        item: a bad item rolls back to its savepoint, the
        good items still commit together at the end."""
        if not items:
            raise LedgerError("batch needs at least one item")
        if len(items) > MAX_BATCH_ITEMS:
            raise LedgerError(f"batch is capped at {MAX_BATCH_ITEMS} items")
        results: list[dict[str, Any]] = []
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for index, item in enumerate(items):
                # Savepoint names come from the loop index,
                # never from caller input.
                savepoint = f"batch_{index}"
                conn.execute(f"SAVEPOINT {savepoint}")
                try:
                    self._validate_transfer(
                        item["from_account"],
                        item["to_account"],
                        item["amount_cents"],
                    )
                    result = self._transfer_in_txn(
                        conn,
                        item["from_account"],
                        item["to_account"],
                        item["amount_cents"],
                        item.get("transfer_id") or uuid.uuid4().hex,
                        simulate_failure=bool(
                            item.get("simulate_failure", False)
                        ),
                    )
                except LedgerError as exc:
                    # Item-level failure: undo this item only.
                    # ROLLBACK TO keeps the transaction (and
                    # earlier items) alive; RELEASE then
                    # discards the savepoint itself.
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    self._count("savepoint_rollbacks")
                    results.append(
                        {
                            "index": index,
                            "status": "failed",
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        }
                    )
                else:
                    conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                    results.append(
                        {"index": index, "status": "committed", **result}
                    )
            conn.execute("COMMIT")
        except BaseException:
            # A lock/serialization error is not an item
            # error: the whole batch aborts so the caller
            # can retry it as a unit.
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            self._count("batches_rolled_back")
            raise
        finally:
            conn.close()
        committed = sum(1 for r in results if r["status"] == "committed")
        self._count("batches_committed")
        return {
            "results": results,
            "committed": committed,
            "failed": len(results) - committed,
        }

    # -- bounded retry --------------------------------------------------

    def run_with_retry(
        self,
        operation: Callable[[], Any],
        max_attempts: int = 3,
        base_delay_seconds: float = 0.01,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
    ) -> Any:
        """Retry a whole transaction on transient contention.

        Bounded attempts, exponential backoff with jitter,
        and only for retryable errors. The operation must
        be safe to re-run from the top: no side effects
        outside the transaction, and a stable idempotency
        key (module 40) if the commit outcome is ambiguous."""
        if not 1 <= max_attempts <= MAX_RETRY_ATTEMPTS:
            raise LedgerError(
                f"max_attempts must be 1..{MAX_RETRY_ATTEMPTS}"
            )
        last_error: Optional[BaseException] = None
        for attempt in range(1, max_attempts + 1):
            try:
                return operation()
            except BaseException as exc:
                if not _is_retryable(exc):
                    raise
                last_error = exc
                if attempt == max_attempts:
                    break
                self._count("transaction_retries")
                delay = base_delay_seconds * (2 ** (attempt - 1))
                sleep(delay + jitter(0, base_delay_seconds))
        self._count("retry_exhaustions")
        raise RetryExhausted(
            f"transaction did not commit in {max_attempts} attempts: "
            f"{last_error}"
        ) from last_error

    def transfer_with_retry(
        self,
        from_account: str,
        to_account: str,
        amount_cents: int,
        transfer_id: Optional[str] = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        # The id is fixed before the first attempt, so a
        # retry after an ambiguous commit replays the
        # original transfer instead of applying a second one.
        tid = transfer_id or uuid.uuid4().hex
        return self.run_with_retry(
            lambda: self.transfer(
                from_account, to_account, amount_cents, transfer_id=tid
            ),
            max_attempts=max_attempts,
        )

    @contextmanager
    def hold_write_lock(self) -> Iterator[None]:
        """Hold the write lock open, for tests and demos of
        what a second writer sees. A real service never
        exposes this; it exists so the locked behaviour is
        observable instead of described."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE accounts SET version = version WHERE id = 'operating'"
            )
            yield
            conn.execute("ROLLBACK")
        finally:
            conn.close()

    # -- reporting -------------------------------------------------------

    def isolation_report(self) -> dict[str, Any]:
        return {
            "levels": [dict(level) for level in ISOLATION_LEVELS],
            "sqlite_mapping": (
                "Readers see a snapshot, writers serialise. "
                "BEGIN DEFERRED takes the write lock at the first "
                "write, BEGIN IMMEDIATE takes it up front, BEGIN "
                "EXCLUSIVE also blocks readers. There is no "
                "READ UNCOMMITTED worth using."
            ),
            "guidance": [
                "Default to the database default; raise the level "
                "for a named invariant, not everywhere.",
                "Check-then-act across rows needs a constraint, "
                "a parent-row lock, an atomic conditional update, "
                "or serializable plus bounded retry.",
                "Keep transactions short and free of network "
                "calls; lock rows in one global order.",
            ],
        }

    def stats(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            accounts = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(balance_cents), 0) AS total"
                " FROM accounts"
            ).fetchone()
            transfers = conn.execute(
                "SELECT COUNT(*) AS n FROM transfers"
            ).fetchone()["n"]
            entries = conn.execute(
                "SELECT COUNT(*) AS n FROM ledger_entries"
            ).fetchone()["n"]
        finally:
            conn.close()
        return {
            "accounts": accounts["n"],
            "total_balance_cents": accounts["total"],
            "transfers": transfers,
            "ledger_entries": entries,
            "counters": dict(self.counters),
        }


# ---------------------------------------------------------------------------
# Demo service
# ---------------------------------------------------------------------------

ledger = Ledger()
_state_lock = threading.Lock()


def _http_error(exc: LedgerError) -> HTTPException:
    if isinstance(exc, AccountNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, VersionConflict):
        return HTTPException(
            status_code=409,
            detail={
                "error": str(exc),
                "account_id": exc.account_id,
                "current_version": exc.current_version,
            },
        )
    if isinstance(exc, SimulatedFailure):
        return HTTPException(status_code=500, detail=str(exc))
    if isinstance(
        exc, (DuplicateAccount, InsufficientFunds, TransferConflict)
    ):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


app = FastAPI(title="65 — Transactions and Isolation")

ACCOUNT_ID = Field(pattern=r"^[a-z][a-z0-9_-]{1,63}$")


class AccountIn(BaseModel):
    id: str = ACCOUNT_ID
    display_name: str = Field(min_length=1, max_length=100)
    opening_balance_cents: int = Field(default=0, ge=0, le=MAX_AMOUNT_CENTS)


class TransferIn(BaseModel):
    from_account: str = ACCOUNT_ID
    to_account: str = ACCOUNT_ID
    amount_cents: int = Field(gt=0, le=MAX_AMOUNT_CENTS)
    transfer_id: Optional[str] = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
    )
    simulate_failure: bool = False


class BatchIn(BaseModel):
    items: list[TransferIn] = Field(min_length=1, max_length=MAX_BATCH_ITEMS)


class RenameIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)
    expected_version: int = Field(ge=1)


class DepositIn(BaseModel):
    amount_cents: int = Field(gt=0, le=MAX_AMOUNT_CENTS)
    expected_version: Optional[int] = Field(default=None, ge=1)


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "module": "65_transactions_isolation",
        "try": [
            "/health",
            "/accounts",
            "POST /accounts",
            "POST /transfers",
            "POST /transfers/batch (savepoints)",
            "PATCH /accounts/{id} (optimistic locking)",
            "POST /accounts/{id}/deposit",
            "/entries",
            "/isolation",
            "/stats",
        ],
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "accounts": ledger.stats()["accounts"]}


@app.get("/accounts")
def accounts() -> dict[str, Any]:
    return {"accounts": ledger.list_accounts()}


@app.post("/accounts", status_code=201)
def create_account(body: AccountIn) -> dict[str, Any]:
    try:
        return ledger.create_account(
            body.id, body.display_name, body.opening_balance_cents
        )
    except LedgerError as exc:
        raise _http_error(exc) from exc


@app.get("/accounts/{account_id}")
def get_account(account_id: str) -> dict[str, Any]:
    try:
        return ledger.get_account(account_id)
    except LedgerError as exc:
        raise _http_error(exc) from exc


@app.patch("/accounts/{account_id}")
def rename_account(account_id: str, body: RenameIn) -> dict[str, Any]:
    """Optimistic locking: send the version you read; a
    stale version is a 409 naming the current one."""
    try:
        return ledger.rename_account(
            account_id, body.display_name, body.expected_version
        )
    except LedgerError as exc:
        raise _http_error(exc) from exc


@app.post("/accounts/{account_id}/deposit")
def deposit(account_id: str, body: DepositIn) -> dict[str, Any]:
    try:
        return ledger.deposit(
            account_id, body.amount_cents, body.expected_version
        )
    except LedgerError as exc:
        raise _http_error(exc) from exc


@app.post("/transfers")
def transfer(body: TransferIn) -> JSONResponse:
    """One atomic transfer. A replayed transfer_id answers
    200 with ``replayed: true``; a fresh one answers 201."""
    try:
        result = ledger.transfer_with_retry(
            body.from_account,
            body.to_account,
            body.amount_cents,
            transfer_id=body.transfer_id,
        ) if not body.simulate_failure else ledger.transfer(
            body.from_account,
            body.to_account,
            body.amount_cents,
            transfer_id=body.transfer_id,
            simulate_failure=True,
        )
    except LedgerError as exc:
        raise _http_error(exc) from exc
    return JSONResponse(result, status_code=200 if result["replayed"] else 201)


@app.post("/transfers/batch")
def batch_transfer(body: BatchIn) -> dict[str, Any]:
    """Savepoint per item: good items commit together,
    bad items roll back alone, results are per item."""
    try:
        return ledger.batch_transfer(
            [item.model_dump() for item in body.items]
        )
    except LedgerError as exc:
        raise _http_error(exc) from exc


@app.get("/entries")
def entries(
    account_id: Optional[str] = None, limit: int = 100
) -> dict[str, Any]:
    return {
        "entries": ledger.list_entries(
            account_id=account_id, limit=max(1, min(limit, 500))
        )
    }


@app.get("/isolation")
def isolation() -> dict[str, Any]:
    return ledger.isolation_report()


@app.get("/stats")
def stats() -> dict[str, Any]:
    return ledger.stats()


@app.post("/reset")
def reset() -> dict[str, str]:
    """Demo-only reset to the seed accounts; a real
    service has no such route."""
    global ledger
    with _state_lock:
        old = ledger
        ledger = Ledger()
        old.close()
    return {"status": "reset"}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def total_cents(book: Ledger) -> int:
    return sum(a["balance_cents"] for a in book.list_accounts())


def test_transfer_moves_money_and_writes_both_entries() -> None:
    book = Ledger()
    before_total = total_cents(book)
    result = book.transfer("operating", "savings", 1500, transfer_id="t-1")
    assert result["replayed"] is False
    assert result["from_balance_cents"] == 100_00 - 1500
    assert result["to_balance_cents"] == 50_00 + 1500
    assert book.get_account("operating")["version"] == 2
    assert book.get_account("savings")["version"] == 2
    entries = book.list_entries()
    assert len(entries) == 2
    assert {e["delta_cents"] for e in entries} == {-1500, 1500}
    # A transfer moves money; it never creates or destroys it.
    assert total_cents(book) == before_total


def test_insufficient_funds_rolls_back_everything() -> None:
    book = Ledger()
    with pytest.raises(InsufficientFunds):
        book.transfer("payroll", "savings", 999_00, transfer_id="t-big")
    assert book.get_account("payroll")["balance_cents"] == 25_00
    assert book.get_account("savings")["balance_cents"] == 50_00
    assert book.list_entries() == []
    assert book.stats()["transfers"] == 0


def test_failure_after_debit_rolls_back_the_debit() -> None:
    book = Ledger()
    with pytest.raises(SimulatedFailure):
        book.transfer(
            "operating",
            "savings",
            1500,
            transfer_id="t-fail",
            simulate_failure=True,
        )
    # The debit happened inside the transaction and is gone.
    assert book.get_account("operating")["balance_cents"] == 100_00
    assert book.get_account("operating")["version"] == 1
    assert book.list_entries() == []
    # The rolled-back transfer_id is free to use for real.
    result = book.transfer("operating", "savings", 1500, transfer_id="t-fail")
    assert result["replayed"] is False


def test_transfer_validation_and_missing_accounts() -> None:
    book = Ledger()
    with pytest.raises(LedgerError):
        book.transfer("operating", "operating", 100)
    with pytest.raises(LedgerError):
        book.transfer("operating", "savings", 0)
    with pytest.raises(LedgerError):
        book.transfer("operating", "savings", -5)
    with pytest.raises(AccountNotFound):
        book.transfer("operating", "nope", 100)
    assert book.list_entries() == []


def test_transfer_id_replays_instead_of_double_applying() -> None:
    book = Ledger()
    first = book.transfer("operating", "savings", 700, transfer_id="t-dup")
    second = book.transfer("operating", "savings", 700, transfer_id="t-dup")
    assert first["replayed"] is False
    assert second["replayed"] is True
    assert book.get_account("savings")["balance_cents"] == 50_00 + 700
    assert len(book.list_entries()) == 2
    assert book.counters["transfer_replays"] == 1


def test_transfer_id_reused_for_a_different_transfer_is_refused() -> None:
    book = Ledger()
    book.transfer("operating", "savings", 700, transfer_id="t-x")
    with pytest.raises(TransferConflict):
        book.transfer("operating", "savings", 701, transfer_id="t-x")
    with pytest.raises(TransferConflict):
        book.transfer("savings", "operating", 700, transfer_id="t-x")
    assert book.get_account("savings")["balance_cents"] == 50_00 + 700


def test_optimistic_locking_rename_and_stale_version_conflict() -> None:
    book = Ledger()
    read = book.get_account("operating")
    renamed = book.rename_account(
        "operating", "Operating Account", read["version"]
    )
    assert renamed["display_name"] == "Operating Account"
    assert renamed["version"] == read["version"] + 1
    # A second editor still holding the old version loses
    # loudly instead of overwriting the first save.
    with pytest.raises(VersionConflict) as caught:
        book.rename_account("operating", "Stale Edit", read["version"])
    assert caught.value.current_version == renamed["version"]
    assert book.get_account("operating")["display_name"] == "Operating Account"
    with pytest.raises(AccountNotFound):
        book.rename_account("nope", "Name", 1)


def test_deposit_is_atomic_and_optionally_version_guarded() -> None:
    book = Ledger()
    # No version: the database does the arithmetic, so
    # deposits compose instead of overwriting each other.
    book.deposit("savings", 100)
    book.deposit("savings", 250)
    account = book.get_account("savings")
    assert account["balance_cents"] == 50_00 + 350
    guarded = book.deposit(
        "savings", 50, expected_version=account["version"]
    )
    assert guarded["balance_cents"] == 50_00 + 400
    with pytest.raises(VersionConflict):
        book.deposit("savings", 50, expected_version=account["version"])
    with pytest.raises(LedgerError):
        book.deposit("savings", 0)


def test_batch_savepoints_commit_good_items_and_drop_bad_ones() -> None:
    book = Ledger()
    before_total = total_cents(book)
    outcome = book.batch_transfer(
        [
            {
                "from_account": "operating",
                "to_account": "savings",
                "amount_cents": 1000,
                "transfer_id": "b-1",
            },
            {
                "from_account": "payroll",
                "to_account": "savings",
                "amount_cents": 999_00,
                "transfer_id": "b-2",
            },
            {
                "from_account": "operating",
                "to_account": "payroll",
                "amount_cents": 500,
                "transfer_id": "b-3",
                "simulate_failure": True,
            },
            {
                "from_account": "savings",
                "to_account": "payroll",
                "amount_cents": 300,
                "transfer_id": "b-4",
            },
        ]
    )
    assert outcome["committed"] == 2
    assert outcome["failed"] == 2
    statuses = [r["status"] for r in outcome["results"]]
    assert statuses == ["committed", "failed", "failed", "committed"]
    assert outcome["results"][1]["error_type"] == "InsufficientFunds"
    assert outcome["results"][2]["error_type"] == "SimulatedFailure"
    # Only b-1 and b-4 landed; b-3's debit was undone by
    # its savepoint, not by rolling back the batch.
    assert book.get_account("operating")["balance_cents"] == 100_00 - 1000
    assert book.get_account("savings")["balance_cents"] == 50_00 + 1000 - 300
    assert book.get_account("payroll")["balance_cents"] == 25_00 + 300
    assert len(book.list_entries()) == 4
    assert total_cents(book) == before_total
    assert book.counters["savepoint_rollbacks"] == 2


def test_batch_limits_are_enforced() -> None:
    book = Ledger()
    with pytest.raises(LedgerError):
        book.batch_transfer([])
    too_many = [
        {
            "from_account": "operating",
            "to_account": "savings",
            "amount_cents": 1,
        }
    ] * (MAX_BATCH_ITEMS + 1)
    with pytest.raises(LedgerError):
        book.batch_transfer(too_many)
    assert book.list_entries() == []


def test_second_writer_fails_loudly_while_write_lock_is_held() -> None:
    book = Ledger(busy_timeout_ms=10)
    with book.hold_write_lock():
        with pytest.raises(sqlite3.OperationalError) as caught:
            book.transfer("operating", "savings", 100, transfer_id="t-lock")
        assert "locked" in str(caught.value).lower()
    # Once the lock is released the same transfer lands.
    result = book.transfer("operating", "savings", 100, transfer_id="t-lock")
    assert result["replayed"] is False
    assert book.get_account("savings")["balance_cents"] == 50_00 + 100


def test_retry_recovers_from_transient_serialization_failures() -> None:
    book = Ledger()
    attempts = {"n": 0}
    sleeps: list[float] = []

    def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise SerializationFailure("could not serialize access")
        return "committed"

    result = book.run_with_retry(
        flaky,
        max_attempts=3,
        base_delay_seconds=0.01,
        sleep=sleeps.append,
        jitter=lambda low, high: 0.0,
    )
    assert result == "committed"
    assert attempts["n"] == 3
    # Exponential backoff: base, then double.
    assert sleeps == [0.01, 0.02]
    assert book.counters["transaction_retries"] == 2


def test_retry_is_bounded_and_skips_deterministic_refusals() -> None:
    book = Ledger()

    def always_locked() -> None:
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(RetryExhausted):
        book.run_with_retry(
            always_locked,
            max_attempts=2,
            sleep=lambda seconds: None,
            jitter=lambda low, high: 0.0,
        )
    assert book.counters["retry_exhaustions"] == 1

    attempts = {"n": 0}

    def refused() -> None:
        attempts["n"] += 1
        raise InsufficientFunds("not enough")

    with pytest.raises(InsufficientFunds):
        book.run_with_retry(refused, sleep=lambda seconds: None)
    # Retrying a deterministic refusal would only fail slower.
    assert attempts["n"] == 1
    with pytest.raises(LedgerError):
        book.run_with_retry(lambda: None, max_attempts=99)


def test_isolation_table_is_monotonic() -> None:
    # Stronger levels allow a subset of the anomalies:
    # no level may re-allow something a weaker one forbids.
    anomalies = (
        "dirty_read",
        "non_repeatable_read",
        "phantom",
        "write_skew",
    )
    for weaker, stronger in zip(ISOLATION_LEVELS, ISOLATION_LEVELS[1:]):
        for anomaly in anomalies:
            if not weaker[anomaly]:
                assert not stronger[anomaly]
    assert ISOLATION_LEVELS[0]["level"] == "read_uncommitted"
    assert not any(ISOLATION_LEVELS[-1][a] for a in anomalies)
    report = Ledger().isolation_report()
    assert "BEGIN IMMEDIATE" in report["sqlite_mapping"]


@pytest.fixture()
def client() -> Any:
    with TestClient(app) as test_client:
        test_client.post("/reset")
        yield test_client


def test_http_transfer_replay_and_conflicts(client: TestClient) -> None:
    created = client.post(
        "/transfers",
        json={
            "from_account": "operating",
            "to_account": "savings",
            "amount_cents": 1500,
            "transfer_id": "http-1",
        },
    )
    assert created.status_code == 201
    assert created.json()["replayed"] is False

    replay = client.post(
        "/transfers",
        json={
            "from_account": "operating",
            "to_account": "savings",
            "amount_cents": 1500,
            "transfer_id": "http-1",
        },
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True

    conflict = client.post(
        "/transfers",
        json={
            "from_account": "operating",
            "to_account": "savings",
            "amount_cents": 1501,
            "transfer_id": "http-1",
        },
    )
    assert conflict.status_code == 409

    too_big = client.post(
        "/transfers",
        json={
            "from_account": "payroll",
            "to_account": "savings",
            "amount_cents": 999_00,
        },
    )
    assert too_big.status_code == 409

    missing = client.post(
        "/transfers",
        json={
            "from_account": "operating",
            "to_account": "nope",
            "amount_cents": 100,
        },
    )
    assert missing.status_code == 404

    failed = client.post(
        "/transfers",
        json={
            "from_account": "operating",
            "to_account": "savings",
            "amount_cents": 100,
            "simulate_failure": True,
        },
    )
    assert failed.status_code == 500
    operating = client.get("/accounts/operating").json()
    assert operating["balance_cents"] == 100_00 - 1500


def test_http_optimistic_locking_batch_and_isolation(
    client: TestClient,
) -> None:
    account = client.get("/accounts/operating").json()
    renamed = client.patch(
        "/accounts/operating",
        json={
            "display_name": "Operating Account",
            "expected_version": account["version"],
        },
    )
    assert renamed.status_code == 200
    stale = client.patch(
        "/accounts/operating",
        json={
            "display_name": "Stale Edit",
            "expected_version": account["version"],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_version"] == (
        account["version"] + 1
    )

    duplicate = client.post(
        "/accounts",
        json={"id": "operating", "display_name": "Copy"},
    )
    assert duplicate.status_code == 409

    batch = client.post(
        "/transfers/batch",
        json={
            "items": [
                {
                    "from_account": "operating",
                    "to_account": "payroll",
                    "amount_cents": 2000,
                    "transfer_id": "hb-1",
                },
                {
                    "from_account": "payroll",
                    "to_account": "savings",
                    "amount_cents": 999_00,
                    "transfer_id": "hb-2",
                },
            ]
        },
    )
    assert batch.status_code == 200
    assert batch.json()["committed"] == 1
    assert batch.json()["failed"] == 1

    isolation = client.get("/isolation").json()
    levels = [level["level"] for level in isolation["levels"]]
    assert levels == [
        "read_uncommitted",
        "read_committed",
        "repeatable_read",
        "serializable",
    ]
    stats = client.get("/stats").json()
    assert stats["accounts"] == 3
    assert stats["transfers"] == 1
    assert stats["counters"]["savepoint_rollbacks"] == 1
    entries = client.get("/entries", params={"account_id": "payroll"})
    assert entries.json()["entries"][0]["delta_cents"] == 2000


def test_works_under_hub_mount() -> None:
    hub = FastAPI()
    hub.mount("/65", app)
    with TestClient(hub) as mounted:
        mounted.post("/65/reset")
        assert mounted.get("/65/health").json()["status"] == "ok"
        moved = mounted.post(
            "/65/transfers",
            json={
                "from_account": "operating",
                "to_account": "savings",
                "amount_cents": 250,
                "transfer_id": "hub-1",
            },
        )
        assert moved.status_code == 201
        assert mounted.get("/65/accounts/savings").json()[
            "balance_cents"
        ] == 50_00 + 250
