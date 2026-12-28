"""62 — Structured audit events: record who did what to
which resource, in a form you can defend later.

Module 38 added a request id and one JSON log line per
request, and module 61 added metrics and traces. Those
answer operator questions: is it up, is it slow, where did
this request spend its time. They do not answer the
accountability question: who changed this record, who
exported that list, who was refused, and can you prove the
record of it was not edited afterwards. That is an audit
log, and it is not just another log line:

- a request log is sampled, rotated, and written for
  debugging; an audit event is complete for the actions
  it covers, retained for a stated period, and written
  for a reviewer who was not there;
- a log line says a request happened; an audit event
  names an actor, an action, a resource, and an outcome,
  including the denied and failed attempts, which are
  often the ones that matter;
- logs are edited by nobody and trusted by habit; an
  audit trail is worth having only if tampering with it
  is detectable, so each event here carries a hash of
  its own canonical form chained to the previous event.

The demo is a small documents service. Creating, updating,
and deleting a document each append an audit event;
so does being refused (wrong role) and failing (no such
document). Reading or exporting the audit trail is itself
audited, because the trail is sensitive. Everything is
standard library only beyond FastAPI, so the mechanics —
canonical serialisation, hash chaining, redaction,
retention with a checkpoint — stay visible. In production
the store would be a database table or an object store
with append-only permissions; the event shape and the
rules below are what carry over.

(a) **An audit event is a fact with a fixed shape:
actor, action, resource, outcome.** Free-text messages
("user updated doc") cannot be queried, filtered, or
checked for completeness. Every event here carries a
monotonic ``seq`` (the ordering truth — wall clocks skew,
sequence numbers do not), a UTC timestamp, a schema
version, the actor (type ``user`` / ``service`` /
``system``, an id, and roles), a dotted action verb
(``document.update``, ``audit.export``), the resource
(type and id), the outcome (``success`` / ``failure`` /
``denied``), an optional reason, correlation ids
(``request_id`` / ``trace_id``) joining it to modules 38
and 61, and a redacted summary of what changed. Denied
and failed attempts are events too: a trail that only
records successes cannot show probing, and "no event"
must mean "it did not happen", not "it did not work".

(b) **Append-only, and tamper-evident by hash chaining.**
The store exposes append, query, export, verify, and a
retention sweep — there is no update and no delete for
individual events, and callers get copies, never the
stored objects. Each event's ``hash`` is SHA-256 over
the previous event's hash plus the canonical JSON of
this event (keys sorted, tight separators, the hash
field itself excluded); the first event chains to a
stated genesis value. Editing, deleting, reordering, or
inserting an event breaks every hash after it, and
``verify`` reports the first broken ``seq``. Be precise
about the guarantee: a hash chain makes tampering
*detectable* by anyone who can recompute it; it does not
make it *impossible*, and an attacker who can rewrite
the whole trail can recompute a consistent chain. That
is why real systems also anchor the chain head outside
the store (a periodic signed checkpoint in another
account, a transparency log) and give the application
append-only credentials. The chain is the cheap half of
the defence; the anchoring is the other half, and this
module says so rather than overselling the hash.

(c) **Redact before you store, because the audit log is
the most sensitive table you own.** It concentrates who
touched what, so it must never also concentrate secrets
and personal data. Changes and metadata pass through a
recursive redactor before hashing and storage: secret
keys (password, token, secret, api key, authorization,
cookie, card, tax file number, and friends) are replaced
outright, values that look like bearer tokens or keys
are replaced wherever they appear, and personal data
such as email addresses and phone numbers is masked to
a recognisable stub. Redaction happens *before* the
hash, so the stored event is exactly what was hashed —
redacting later would break the chain and look like
tampering. Size is capped too (depth, keys per object,
list length, string length): an audit event is a summary
of a change, not a copy of the payload, and an uncapped
one is a storage denial-of-service with a compliance
label. For document updates only the fields that
actually changed are recorded, as redacted before/after
pairs.

(d) **Fail closed for actions you must be able to prove,
and say which ones those are.** If the audit append
fails — store full, store unavailable — there are two
honest choices. Fail open and the action proceeds
unaudited: available, but the trail now has a silent
hole exactly when things are going wrong. Fail closed
and the action is refused until auditing works: a
smaller blast radius for accountability, a bigger one
for availability. This module defaults to fail closed
(``AUDIT_FAIL_CLOSED=true``) for writes, because a
documents service that cannot prove who deleted a
document should not delete documents; the setting exists
so the trade-off is a stated decision, not an accident,
and the stats count every append failure and every
action refused or allowed-unaudited because of one.
Retries are safe either way: a client-supplied
``event_id`` deduplicates — the same id with the same
content returns the stored event, the same id with
different content is an error, never a silent second
version of history.

(e) **Retention is a policy with a checkpoint, not a
delete key.** Keeping everything forever is its own
risk, and deleting old events naively breaks the chain
for everything after them. The sweep here exports first
(JSON Lines, one canonical event per line, verifiable
offline), then prunes events older than the retention
window, and records a checkpoint: the last pruned
``seq`` and its hash. Verification then starts from the
checkpoint instead of genesis, so the remaining trail
still proves itself. A legal hold stops the sweep
entirely — retention policy never outranks a hold.
Exporting and reading the trail are audited events
themselves, with the actor and the filter recorded, so
"who looked at the audit log" is answerable from the
audit log.

Run it:

    fastapi dev 62_audit_events.py
    # or, under the hub: fastapi dev  ->  /62/docs

Try it (actor headers stand in for real authentication;
module 14 is the JWT version — never trust a bare header
like this outside a demo):

    curl -X POST localhost:8000/documents \\
      -H 'X-Actor-Id: alice' -H 'X-Actor-Roles: editor' \\
      -H 'Content-Type: application/json' \\
      -d '{"title": "Q3 plan", "owner_email": "a@example.com"}'
    curl -X PATCH localhost:8000/documents/doc-1 \\
      -H 'X-Actor-Id: bob' -H 'X-Actor-Roles: viewer' \\
      -H 'Content-Type: application/json' \\
      -d '{"title": "Q3 plan v2"}'          # 403, and audited
    curl 'localhost:8000/audit' \\
      -H 'X-Actor-Id: carol' -H 'X-Actor-Roles: admin'
    curl localhost:8000/audit/verify
    curl localhost:8000/audit/export \\
      -H 'X-Actor-Id: carol' -H 'X-Actor-Roles: admin'
    curl localhost:8000/audit/stats
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Vocabulary and limits
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
GENESIS_HASH = "0" * 64
REDACTED = "[redacted]"

ActorType = Literal["user", "service", "system"]
Outcome = Literal["success", "failure", "denied"]

# Dotted lower-case verbs: document.update, audit.export.
# A closed shape keeps the action column queryable; free
# text would drift into documentUpdate / doc_updated / ...
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
RESOURCE_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Keys whose values never reach the trail, matched on the
# normalised key (lower-case, non-alphanumerics removed),
# so api_key, apiKey and api-key all match "apikey".
SECRET_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "accesstoken",
    "refreshtoken",
    "apikey",
    "authorization",
    "cookie",
    "setcookie",
    "privatekey",
    "cardnumber",
    "cvv",
    "taxfilenumber",
    "tfn",
    "ssn",
    "sessionid",
}
# Personal data: masked to a stub, not stored whole.
PERSONAL_KEYS = {"email", "owneremail", "phone", "mobile", "address"}

# Value shapes that are secrets wherever they appear, even
# under an innocent key name.
SECRET_VALUE_RES = [
    re.compile(r"^Bearer\s+\S+$", re.IGNORECASE),
    re.compile(r"^sk-[A-Za-z0-9_-]{8,}$"),
    re.compile(r"^gh[pousr]_[A-Za-z0-9]{8,}$"),
    re.compile(r"^\d{13,19}$"),  # card-like digit runs
]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Size caps: an event summarises a change, it does not
# copy the payload.
MAX_DEPTH = 4
MAX_KEYS = 32
MAX_LIST = 16
MAX_STRING = 256


class AuditError(Exception):
    """Base class for audit-store refusals."""


class AuditUnavailable(AuditError):
    """The event could not be appended (full / down)."""


class AuditConflict(AuditError):
    """An event_id was reused with different content."""


# ---------------------------------------------------------------------------
# Redaction and change summaries
# ---------------------------------------------------------------------------


def _normalise_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    head = local[:1] if local else ""
    return f"{head}***@{domain}" if domain else REDACTED


def _mask_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return f"***{digits[-3:]}" if len(digits) >= 3 else REDACTED


def redact(value: Any, *, _depth: int = 0) -> Any:
    """Return a copy of ``value`` safe to store and hash.

    Recursive, size-capped, and total: any JSON-shaped
    input comes back JSON-shaped, with secrets replaced,
    personal data masked, and oversize structures
    truncated with a visible marker instead of silently.
    """
    if _depth > MAX_DEPTH:
        return "[truncated: depth]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if any(pattern.match(value) for pattern in SECRET_VALUE_RES):
            return REDACTED
        if EMAIL_RE.match(value):
            return _mask_email(value)
        if len(value) > MAX_STRING:
            return value[:MAX_STRING] + f"…[+{len(value) - MAX_STRING} chars]"
        return value
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = list(value.items())
        for key, item in items[:MAX_KEYS]:
            name = str(key)
            normalised = _normalise_key(name)
            if normalised in SECRET_KEYS or normalised.endswith(
                ("token", "secret", "password", "apikey", "privatekey")
            ):
                out[name] = REDACTED
            elif normalised in PERSONAL_KEYS and isinstance(item, str):
                out[name] = (
                    _mask_email(item) if "@" in item else _mask_phone(item)
                )
            else:
                out[name] = redact(item, _depth=_depth + 1)
        if len(items) > MAX_KEYS:
            out["[truncated]"] = f"{len(items) - MAX_KEYS} more keys"
        return out
    if isinstance(value, (list, tuple)):
        out_list = [redact(item, _depth=_depth + 1) for item in value[:MAX_LIST]]
        if len(value) > MAX_LIST:
            out_list.append(f"[truncated: {len(value) - MAX_LIST} more items]")
        return out_list
    # Anything else (datetime, Decimal, custom objects) is
    # stored as its string form, capped like any string.
    return redact(str(value), _depth=_depth)


def diff_changes(
    before: Optional[dict[str, Any]], after: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Redacted before/after pairs for fields that changed.

    ``before=None`` is a creation, ``after=None`` a
    deletion. Unchanged fields are omitted: the event
    records the change, not the whole record, which keeps
    it small and keeps untouched personal data out.
    """
    before = before or {}
    after = after or {}
    changes: dict[str, Any] = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        changes[key] = {
            "before": redact({key: old})[key],
            "after": redact({key: new})[key],
        }
    return changes


def redact_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Redact a changes mapping without flattening diffs.

    A plain ``redact`` would replace a whole
    ``{"share_token": {"before": ..., "after": ...}}``
    entry with one redacted string, losing the shape.
    Here each field's before/after values are redacted
    under their field name, so secret fields stay
    redacted and the diff structure survives — including
    when ``append`` re-redacts an already-redacted diff,
    which it does so a caller cannot bypass redaction by
    handing in a raw changes dict.
    """
    out: dict[str, Any] = {}
    for key, entry in list(changes.items())[:MAX_KEYS]:
        if isinstance(entry, dict) and set(entry) <= {"before", "after"}:
            out[key] = {
                side: redact({key: value})[key]
                for side, value in entry.items()
            }
        else:
            out[key] = redact({key: entry})[key]
    if len(changes) > MAX_KEYS:
        out["[truncated]"] = f"{len(changes) - MAX_KEYS} more keys"
    return out


# ---------------------------------------------------------------------------
# The event and its hash
# ---------------------------------------------------------------------------


def canonical_json(payload: dict[str, Any]) -> str:
    """The one serialisation that gets hashed and exported.

    Sorted keys and tight separators, so the same event
    always produces the same bytes on any machine; the
    export format is these lines, so offline verification
    needs no other code than this function and SHA-256.
    """
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def compute_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    """SHA-256 over the previous hash and this event."""
    material = prev_hash + "\n" + canonical_json(payload)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Actor:
    type: ActorType
    id: str
    roles: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"type": self.type, "id": self.id, "roles": list(self.roles)}


@dataclass(frozen=True)
class Resource:
    type: str
    id: str

    def as_dict(self) -> dict[str, Any]:
        return {"type": self.type, "id": self.id}


@dataclass
class AuditEvent:
    seq: int
    event_id: str
    timestamp: str
    actor: Actor
    action: str
    resource: Resource
    outcome: Outcome
    reason: Optional[str]
    request_id: Optional[str]
    trace_id: Optional[str]
    changes: dict[str, Any]
    metadata: dict[str, Any]
    prev_hash: str
    hash: str

    def payload(self) -> dict[str, Any]:
        """Everything the hash covers (all but ``hash``)."""
        return {
            "v": SCHEMA_VERSION,
            "seq": self.seq,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "actor": self.actor.as_dict(),
            "action": self.action,
            "resource": self.resource.as_dict(),
            "outcome": self.outcome,
            "reason": self.reason,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "changes": self.changes,
            "metadata": self.metadata,
            "prev_hash": self.prev_hash,
        }

    def as_dict(self) -> dict[str, Any]:
        # Deep copy: callers must not be able to edit
        # history by mutating a nested dict they were given.
        return copy.deepcopy({**self.payload(), "hash": self.hash})


# ---------------------------------------------------------------------------
# Configuration: strict parsing, typos raise
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuditConfig:
    retention_days: int = 365
    max_events: int = 100_000
    fail_closed: bool = True

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None) -> "AuditConfig":
        env = os.environ if env is None else env
        retention = cls._positive_int(env, "AUDIT_RETENTION_DAYS", 365)
        max_events = cls._positive_int(env, "AUDIT_MAX_EVENTS", 100_000)
        raw = env.get("AUDIT_FAIL_CLOSED", "true").strip().lower()
        if raw in ("true", "1", "yes"):
            fail_closed = True
        elif raw in ("false", "0", "no"):
            fail_closed = False
        else:
            raise ValueError(
                f"AUDIT_FAIL_CLOSED must be true/false, got {raw!r}"
            )
        return cls(
            retention_days=retention,
            max_events=max_events,
            fail_closed=fail_closed,
        )

    @staticmethod
    def _positive_int(env: dict[str, str], name: str, default: int) -> int:
        raw = env.get(name)
        if raw is None:
            return default
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer, got {raw!r}") from None
        if value <= 0:
            raise ValueError(f"{name} must be positive, got {value}")
        return value


# ---------------------------------------------------------------------------
# The append-only store
# ---------------------------------------------------------------------------


@dataclass
class Checkpoint:
    """Where verification starts after a retention prune."""

    last_pruned_seq: int
    last_pruned_hash: str
    pruned_at: str
    exported_events: int


class AuditLog:
    """Append-only, hash-chained, in-memory audit store.

    One lock serialises appends, so ``seq`` is gapless and
    the chain is built in one order even under concurrent
    requests. Callers only ever receive copies
    (``as_dict``), so nothing outside can edit history by
    mutating a returned object. ``clock`` is injectable
    for tests; timestamps are clamped non-decreasing, and
    ``seq`` — not the timestamp — is the ordering truth.
    """

    def __init__(
        self,
        config: Optional[AuditConfig] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.config = config or AuditConfig()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._events: list[AuditEvent] = []
        self._by_id: dict[str, AuditEvent] = {}
        self._next_seq = 1
        self._last_timestamp: Optional[datetime] = None
        self._checkpoint: Optional[Checkpoint] = None
        self._legal_hold = False
        self._available = True  # demo switch: simulate an outage
        self.stats: Counter[str] = Counter()

    # -- append -----------------------------------------------------------

    def append(
        self,
        *,
        actor: Actor,
        action: str,
        resource: Resource,
        outcome: Outcome,
        reason: Optional[str] = None,
        request_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        changes: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
        event_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append one event; return a copy of it as stored.

        Raises ``AuditUnavailable`` when the store is down
        or full, ``AuditConflict`` when ``event_id`` was
        already used for different content, and
        ``ValueError`` for a malformed action/resource —
        a programming error, caught before anything is
        written, never recorded as a half-shaped event.
        """
        if not ACTION_RE.match(action):
            raise ValueError(f"action must be dotted lower-case, got {action!r}")
        if not RESOURCE_TYPE_RE.match(resource.type):
            raise ValueError(f"bad resource type {resource.type!r}")
        if not actor.id or not resource.id:
            raise ValueError("actor id and resource id are required")
        if outcome not in ("success", "failure", "denied"):
            raise ValueError(f"bad outcome {outcome!r}")

        safe_changes = redact_changes(changes or {})
        safe_metadata = redact(metadata or {})
        with self._lock:
            if event_id is not None and event_id in self._by_id:
                existing = self._by_id[event_id]
                same = (
                    existing.actor == actor
                    and existing.action == action
                    and existing.resource == resource
                    and existing.outcome == outcome
                    and existing.changes == safe_changes
                    and existing.metadata == safe_metadata
                )
                if not same:
                    self.stats["conflicts"] += 1
                    raise AuditConflict(
                        f"event_id {event_id!r} already used for other content"
                    )
                self.stats["deduplicated"] += 1
                return existing.as_dict()
            if not self._available:
                self.stats["append_failures"] += 1
                raise AuditUnavailable("audit store unavailable")
            if len(self._events) >= self.config.max_events:
                self.stats["append_failures"] += 1
                raise AuditUnavailable(
                    f"audit store full at {self.config.max_events} events; "
                    "export and prune before writing more"
                )
            now = self._clock()
            if self._last_timestamp is not None and now < self._last_timestamp:
                now = self._last_timestamp  # clamp clock skew
            self._last_timestamp = now
            prev_hash = self._events[-1].hash if self._events else (
                self._checkpoint.last_pruned_hash
                if self._checkpoint
                else GENESIS_HASH
            )
            event = AuditEvent(
                seq=self._next_seq,
                event_id=event_id or uuid.uuid4().hex,
                timestamp=now.astimezone(timezone.utc).isoformat(),
                actor=actor,
                action=action,
                resource=resource,
                outcome=outcome,
                reason=reason,
                request_id=request_id,
                trace_id=trace_id,
                changes=safe_changes,
                metadata=safe_metadata,
                prev_hash=prev_hash,
                hash="",  # filled below, over the payload
            )
            event.hash = compute_hash(prev_hash, event.payload())
            self._events.append(event)
            self._by_id[event.event_id] = event
            self._next_seq += 1
            self.stats["appended"] += 1
            self.stats[f"outcome_{outcome}"] += 1
            return event.as_dict()

    # -- query / export / verify ------------------------------------------

    def query(
        self,
        *,
        actor_id: Optional[str] = None,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
        outcome: Optional[str] = None,
        after_seq: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Filtered page of events, oldest first.

        ``after_seq`` is the cursor: pass the last ``seq``
        seen to get the next page. ``limit`` is capped so
        one query cannot pull the whole trail into memory.
        """
        limit = max(1, min(limit, 500))
        with self._lock:
            matched = [
                event
                for event in self._events
                if event.seq > after_seq
                and (actor_id is None or event.actor.id == actor_id)
                and (action is None or event.action == action)
                and (resource_type is None or event.resource.type == resource_type)
                and (resource_id is None or event.resource.id == resource_id)
                and (outcome is None or event.outcome == outcome)
            ]
            page = matched[:limit]
            return {
                "events": [event.as_dict() for event in page],
                "returned": len(page),
                "total_matched": len(matched),
                "next_after_seq": page[-1].seq if len(matched) > limit else None,
            }

    def export_jsonl(self) -> str:
        """The whole trail as canonical JSON Lines.

        First line is a checkpoint header when a prune has
        happened, so an offline verifier knows where the
        chain starts. Each following line is one event in
        exactly the bytes its hash covers, plus ``hash``.
        """
        with self._lock:
            lines = []
            if self._checkpoint:
                lines.append(
                    canonical_json(
                        {
                            "checkpoint": {
                                "last_pruned_seq": self._checkpoint.last_pruned_seq,
                                "last_pruned_hash": self._checkpoint.last_pruned_hash,
                                "pruned_at": self._checkpoint.pruned_at,
                            }
                        }
                    )
                )
            lines.extend(canonical_json(event.as_dict()) for event in self._events)
            return "\n".join(lines) + ("\n" if lines else "")

    def verify(self) -> dict[str, Any]:
        """Recompute the chain; report the first break, if any."""
        with self._lock:
            return self._verify_locked(list(self._events), self._checkpoint)

    @staticmethod
    def _verify_locked(
        events: list[AuditEvent], checkpoint: Optional[Checkpoint]
    ) -> dict[str, Any]:
        prev_hash = checkpoint.last_pruned_hash if checkpoint else GENESIS_HASH
        expected_seq = (checkpoint.last_pruned_seq + 1) if checkpoint else 1
        for event in events:
            if event.seq != expected_seq:
                return {
                    "ok": False,
                    "checked": expected_seq - 1,
                    "first_broken_seq": event.seq,
                    "problem": f"sequence gap: expected {expected_seq}",
                }
            if event.prev_hash != prev_hash:
                return {
                    "ok": False,
                    "checked": event.seq - 1,
                    "first_broken_seq": event.seq,
                    "problem": "prev_hash does not match the previous event",
                }
            if compute_hash(prev_hash, event.payload()) != event.hash:
                return {
                    "ok": False,
                    "checked": event.seq - 1,
                    "first_broken_seq": event.seq,
                    "problem": "hash does not match the event content",
                }
            prev_hash = event.hash
            expected_seq += 1
        return {
            "ok": True,
            "checked": len(events),
            "head_seq": events[-1].seq if events else expected_seq - 1,
            "head_hash": prev_hash,
            "from_checkpoint": checkpoint is not None,
        }

    @staticmethod
    def verify_export(text: str) -> dict[str, Any]:
        """Verify an exported JSONL trail, offline.

        This is the reviewer's tool: it trusts nothing but
        the bytes in the export and the checkpoint header.
        """
        prev_hash = GENESIS_HASH
        expected_seq = 1
        checked = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if "checkpoint" in record:
                prev_hash = record["checkpoint"]["last_pruned_hash"]
                expected_seq = record["checkpoint"]["last_pruned_seq"] + 1
                continue
            stored_hash = record.pop("hash", None)
            if record.get("seq") != expected_seq:
                return {"ok": False, "checked": checked,
                        "first_broken_seq": record.get("seq"),
                        "problem": f"sequence gap: expected {expected_seq}"}
            if record.get("prev_hash") != prev_hash:
                return {"ok": False, "checked": checked,
                        "first_broken_seq": record["seq"],
                        "problem": "prev_hash does not match the previous event"}
            if compute_hash(prev_hash, record) != stored_hash:
                return {"ok": False, "checked": checked,
                        "first_broken_seq": record["seq"],
                        "problem": "hash does not match the event content"}
            prev_hash = stored_hash
            expected_seq += 1
            checked += 1
        return {"ok": True, "checked": checked, "head_hash": prev_hash}

    # -- retention ----------------------------------------------------------

    def set_legal_hold(self, held: bool) -> None:
        with self._lock:
            self._legal_hold = held

    def prune_expired(self, *, now: Optional[datetime] = None) -> dict[str, Any]:
        """Export-then-prune events past the retention window.

        Returns the export text for the pruned segment
        (the caller archives it; pruning without keeping
        the export would be deletion, not retention), and
        leaves a checkpoint so the remaining chain still
        verifies. A legal hold refuses the sweep outright.
        Only a prefix is ever pruned — the chain has no
        holes in the middle.
        """
        now = now or self._clock()
        cutoff = now - timedelta(days=self.config.retention_days)
        with self._lock:
            if self._legal_hold:
                self.stats["prunes_refused_hold"] += 1
                return {"pruned": 0, "refused": "legal hold", "export": ""}
            keep_from = 0
            for index, event in enumerate(self._events):
                if datetime.fromisoformat(event.timestamp) < cutoff:
                    keep_from = index + 1
                else:
                    break
            if keep_from == 0:
                return {"pruned": 0, "refused": None, "export": ""}
            pruned = self._events[:keep_from]
            export = "\n".join(
                canonical_json(event.as_dict()) for event in pruned
            ) + "\n"
            last = pruned[-1]
            self._checkpoint = Checkpoint(
                last_pruned_seq=last.seq,
                last_pruned_hash=last.hash,
                pruned_at=now.astimezone(timezone.utc).isoformat(),
                exported_events=len(pruned),
            )
            self._events = self._events[keep_from:]
            for event in pruned:
                self._by_id.pop(event.event_id, None)
            self.stats["pruned"] += len(pruned)
            return {
                "pruned": len(pruned),
                "refused": None,
                "export": export,
                "checkpoint_seq": last.seq,
            }

    # -- demo controls / stats ----------------------------------------------

    def set_available(self, available: bool) -> None:
        """Simulate a store outage for the fail-closed demo."""
        with self._lock:
            self._available = available

    def stats_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "events_stored": len(self._events),
                "next_seq": self._next_seq,
                "head_hash": self._events[-1].hash if self._events else (
                    self._checkpoint.last_pruned_hash
                    if self._checkpoint else GENESIS_HASH
                ),
                "checkpoint_seq": (
                    self._checkpoint.last_pruned_seq if self._checkpoint else None
                ),
                "legal_hold": self._legal_hold,
                "available": self._available,
                "config": {
                    "retention_days": self.config.retention_days,
                    "max_events": self.config.max_events,
                    "fail_closed": self.config.fail_closed,
                },
                "counters": dict(self.stats),
            }


# ---------------------------------------------------------------------------
# Demo service: documents, with every outcome audited
# ---------------------------------------------------------------------------

app = FastAPI(title="62 — Structured Audit Events")
audit_log = AuditLog(AuditConfig.from_env())
documents: dict[str, dict[str, Any]] = {}
_document_counter = 0
_documents_lock = threading.Lock()

WRITE_ROLES = {"editor", "admin"}
READ_AUDIT_ROLES = {"admin"}


class DocumentIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    owner_email: Optional[str] = None
    # Accepted so the demo can prove redaction: this value
    # must never reach the audit trail or a response.
    share_token: Optional[str] = None


class DocumentPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    owner_email: Optional[str] = None
    share_token: Optional[str] = None


def _actor(
    x_actor_id: Optional[str], x_actor_roles: Optional[str]
) -> Actor:
    # Demo stand-in for authentication (module 14 does the
    # real JWT version). A bare header is never identity
    # proof outside this file.
    roles = tuple(
        role.strip() for role in (x_actor_roles or "").split(",") if role.strip()
    )
    return Actor(type="user", id=x_actor_id or "anonymous", roles=roles)


def _correlation(request: Request) -> dict[str, Optional[str]]:
    return {
        "request_id": request.headers.get("x-request-id"),
        "trace_id": request.headers.get("x-trace-id"),
    }


def _record(
    actor: Actor,
    action: str,
    resource: Resource,
    outcome: Outcome,
    request: Request,
    *,
    reason: Optional[str] = None,
    changes: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Append an event, applying the fail-closed policy.

    Returns the stored event, or ``None`` when auditing
    failed and the policy is fail-open (counted, never
    silent). Under fail-closed the ``AuditUnavailable``
    propagates and the caller must not perform the action.
    """
    try:
        return audit_log.append(
            actor=actor,
            action=action,
            resource=resource,
            outcome=outcome,
            reason=reason,
            changes=changes,
            metadata=metadata,
            **_correlation(request),
        )
    except AuditUnavailable:
        if audit_log.config.fail_closed:
            audit_log.stats["actions_refused_audit_down"] += 1
            raise
        audit_log.stats["actions_allowed_unaudited"] += 1
        return None


def _audit_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="audit log unavailable; action refused (fail closed)",
    )


def _public(document: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in document.items() if k != "share_token"}


@app.post("/documents", status_code=201)
def create_document(
    body: DocumentIn,
    request: Request,
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    actor = _actor(x_actor_id, x_actor_roles)
    global _document_counter
    with _documents_lock:
        _document_counter += 1
        document_id = f"doc-{_document_counter}"
    document = {"id": document_id, **body.model_dump(exclude_none=True)}
    resource = Resource(type="document", id=document_id)
    if not WRITE_ROLES.intersection(actor.roles):
        try:
            _record(actor, "document.create", resource, "denied", request,
                    reason="requires editor or admin role")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=403, detail="requires editor or admin")
    try:
        event = _record(
            actor, "document.create", resource, "success", request,
            changes=diff_changes(None, document),
        )
    except AuditUnavailable:
        raise _audit_unavailable() from None
    # The action happens only after the event is durable:
    # under fail-closed there is no unaudited write, and
    # no write whose audit record might still fail.
    documents[document_id] = document
    return {"document": _public(document),
            "audit_seq": event["seq"] if event else None}


@app.patch("/documents/{document_id}")
def update_document(
    document_id: str,
    body: DocumentPatch,
    request: Request,
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    actor = _actor(x_actor_id, x_actor_roles)
    resource = Resource(type="document", id=document_id)
    if not WRITE_ROLES.intersection(actor.roles):
        try:
            _record(actor, "document.update", resource, "denied", request,
                    reason="requires editor or admin role")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=403, detail="requires editor or admin")
    current = documents.get(document_id)
    if current is None:
        try:
            _record(actor, "document.update", resource, "failure", request,
                    reason="document not found")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=404, detail="document not found")
    updated = {**current, **body.model_dump(exclude_none=True)}
    try:
        event = _record(
            actor, "document.update", resource, "success", request,
            changes=diff_changes(current, updated),
        )
    except AuditUnavailable:
        raise _audit_unavailable() from None
    documents[document_id] = updated
    return {"document": _public(updated),
            "audit_seq": event["seq"] if event else None}


@app.delete("/documents/{document_id}")
def delete_document(
    document_id: str,
    request: Request,
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    actor = _actor(x_actor_id, x_actor_roles)
    resource = Resource(type="document", id=document_id)
    if "admin" not in actor.roles:
        try:
            _record(actor, "document.delete", resource, "denied", request,
                    reason="requires admin role")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=403, detail="requires admin")
    current = documents.get(document_id)
    if current is None:
        try:
            _record(actor, "document.delete", resource, "failure", request,
                    reason="document not found")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=404, detail="document not found")
    try:
        event = _record(
            actor, "document.delete", resource, "success", request,
            changes=diff_changes(current, None),
        )
    except AuditUnavailable:
        raise _audit_unavailable() from None
    del documents[document_id]
    return {"deleted": document_id,
            "audit_seq": event["seq"] if event else None}


@app.get("/audit")
def query_audit(
    request: Request,
    actor_id: Optional[str] = None,
    action: Optional[str] = None,
    resource_id: Optional[str] = None,
    outcome: Optional[str] = None,
    after_seq: int = 0,
    limit: int = Query(default=50, ge=1, le=500),
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    actor = _actor(x_actor_id, x_actor_roles)
    if not READ_AUDIT_ROLES.intersection(actor.roles):
        try:
            _record(actor, "audit.query", Resource("audit_log", "main"),
                    "denied", request, reason="requires admin role")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=403, detail="requires admin")
    result = audit_log.query(
        actor_id=actor_id, action=action, resource_id=resource_id,
        outcome=outcome, after_seq=after_seq, limit=limit,
    )
    # Reading the trail is itself audited. The event is
    # appended after the snapshot, so a query never
    # contains its own record; the next query shows it.
    try:
        _record(actor, "audit.query", Resource("audit_log", "main"),
                "success", request,
                metadata={"filters": {"actor_id": actor_id, "action": action,
                                      "resource_id": resource_id,
                                      "outcome": outcome},
                          "returned": result["returned"]})
    except AuditUnavailable:
        raise _audit_unavailable() from None
    return result


@app.get("/audit/verify")
def verify_audit() -> dict[str, Any]:
    return audit_log.verify()


@app.get("/audit/export")
def export_audit(
    request: Request,
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> PlainTextResponse:
    actor = _actor(x_actor_id, x_actor_roles)
    if not READ_AUDIT_ROLES.intersection(actor.roles):
        try:
            _record(actor, "audit.export", Resource("audit_log", "main"),
                    "denied", request, reason="requires admin role")
        except AuditUnavailable:
            raise _audit_unavailable() from None
        raise HTTPException(status_code=403, detail="requires admin")
    # Record first, then export, so the export contains
    # the record of its own taking — the copy a reviewer
    # holds proves who took it.
    try:
        _record(actor, "audit.export", Resource("audit_log", "main"),
                "success", request)
    except AuditUnavailable:
        raise _audit_unavailable() from None
    return PlainTextResponse(
        audit_log.export_jsonl(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="audit.jsonl"'},
    )


@app.get("/audit/stats")
def audit_stats() -> dict[str, Any]:
    return audit_log.stats_dict()


@app.post("/audit/retention/prune")
def prune_audit(
    request: Request,
    x_actor_id: Optional[str] = Header(default=None),
    x_actor_roles: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    actor = _actor(x_actor_id, x_actor_roles)
    if "admin" not in actor.roles:
        raise HTTPException(status_code=403, detail="requires admin")
    result = audit_log.prune_expired()
    if result["refused"]:
        return {"pruned": 0, "refused": result["refused"]}
    # The prune event lands after the checkpoint, chained
    # to it, so the remaining trail records its own
    # retention history.
    _record(actor, "audit.prune", Resource("audit_log", "main"),
            "success", request,
            metadata={"pruned": result["pruned"],
                      "checkpoint_seq": result.get("checkpoint_seq")})
    return {"pruned": result["pruned"],
            "checkpoint_seq": result.get("checkpoint_seq")}


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "audit_events": audit_log.stats_dict()["events_stored"]}


@app.post("/reset")
def reset() -> dict[str, str]:
    """Demo-only reset; a real audit log has no such route."""
    global audit_log, _document_counter
    audit_log = AuditLog(audit_log.config)
    documents.clear()
    _document_counter = 0
    return {"status": "reset"}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ALICE = Actor(type="user", id="alice", roles=("editor",))
CAROL = Actor(type="user", id="carol", roles=("admin",))
DOC = Resource(type="document", id="doc-1")
EDITOR = {"X-Actor-Id": "alice", "X-Actor-Roles": "editor"}
VIEWER = {"X-Actor-Id": "bob", "X-Actor-Roles": "viewer"}
ADMIN = {"X-Actor-Id": "carol", "X-Actor-Roles": "admin"}


def _log(**kwargs: Any) -> AuditLog:
    return AuditLog(AuditConfig(**kwargs))


def _append(log: AuditLog, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "actor": ALICE,
        "action": "document.update",
        "resource": DOC,
        "outcome": "success",
    }
    fields.update(overrides)
    return log.append(**fields)


def test_event_shape_and_genesis_chain() -> None:
    log = _log()
    first = _append(log)
    second = _append(log, action="document.delete", actor=CAROL)
    assert first["seq"] == 1 and second["seq"] == 2
    assert first["prev_hash"] == GENESIS_HASH
    assert second["prev_hash"] == first["hash"]
    assert first["v"] == SCHEMA_VERSION
    assert first["actor"] == {"type": "user", "id": "alice", "roles": ["editor"]}
    assert len(first["hash"]) == 64
    assert log.verify()["ok"] is True


def test_canonical_json_is_key_order_independent() -> None:
    assert canonical_json({"b": 1, "a": {"d": 2, "c": 3}}) == (
        '{"a":{"c":3,"d":2},"b":1}'
    )
    assert compute_hash(GENESIS_HASH, {"a": 1, "b": 2}) == compute_hash(
        GENESIS_HASH, {"b": 2, "a": 1}
    )


def test_tampering_with_content_is_detected() -> None:
    log = _log()
    _append(log)
    _append(log)
    _append(log)
    log._events[1].actor = Actor(type="user", id="mallory", roles=("admin",))
    result = log.verify()
    assert result["ok"] is False
    assert result["first_broken_seq"] == 2
    assert "hash" in result["problem"]


def test_deleting_or_reordering_events_is_detected() -> None:
    log = _log()
    for _ in range(3):
        _append(log)
    del log._events[1]
    assert log.verify()["ok"] is False

    log = _log()
    for _ in range(3):
        _append(log)
    log._events[1], log._events[2] = log._events[2], log._events[1]
    result = log.verify()
    assert result["ok"] is False
    assert result["first_broken_seq"] == 3


def test_returned_events_are_copies() -> None:
    log = _log()
    event = _append(log, metadata={"note": "original"})
    event["metadata"]["note"] = "edited"
    event["actor"]["id"] = "mallory"
    stored = log.query()["events"][0]
    assert stored["metadata"]["note"] == "original"
    assert stored["actor"]["id"] == "alice"
    assert log.verify()["ok"] is True


def test_redaction_removes_secrets_and_masks_personal_data() -> None:
    cleaned = redact(
        {
            "title": "Q3 plan",
            "password": "hunter2",
            "apiKey": "abc123",
            "nested": {"Authorization": "Bearer xyz", "note": "ok"},
            "owner_email": "alice@example.com",
            "phone": "+61 400 123 456",
            "innocent": "Bearer abc.def",
            "key_like": "sk-1234567890abcdef",
            "card": "4111111111111111",
        }
    )
    text = canonical_json(cleaned)
    for secret in ("hunter2", "abc123", "Bearer xyz", "alice@example.com",
                   "400 123", "abc.def", "sk-1234", "4111111111111111"):
        assert secret not in text
    assert cleaned["owner_email"] == "a***@example.com"
    assert cleaned["phone"] == "***456"
    assert cleaned["title"] == "Q3 plan"
    assert cleaned["nested"]["note"] == "ok"


def test_redaction_caps_size_visibly() -> None:
    cleaned = redact(
        {
            "long": "x" * 1000,
            "many": {f"k{i}": i for i in range(50)},
            "list": list(range(40)),
            "deep": {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}},
        }
    )
    assert "[+744 chars]" in cleaned["long"]
    assert "more keys" in cleaned["many"]["[truncated]"]
    assert "more items" in cleaned["list"][-1]
    assert "[truncated: depth]" in canonical_json(cleaned["deep"])


def test_diff_records_only_changed_fields_redacted() -> None:
    changes = diff_changes(
        {"title": "Old", "owner_email": "a@example.com", "share_token": "s1"},
        {"title": "New", "owner_email": "a@example.com", "share_token": "s2"},
    )
    assert set(changes) == {"title", "share_token"}
    assert changes["title"] == {"before": "Old", "after": "New"}
    assert changes["share_token"] == {"before": REDACTED, "after": REDACTED}
    assert diff_changes(None, {"title": "New"})["title"]["before"] is None
    assert diff_changes({"title": "Old"}, None)["title"]["after"] is None


def test_malformed_events_are_refused_before_writing() -> None:
    log = _log()
    with pytest.raises(ValueError):
        _append(log, action="DocumentUpdated")
    with pytest.raises(ValueError):
        _append(log, action="update")
    with pytest.raises(ValueError):
        _append(log, resource=Resource(type="Document", id="doc-1"))
    with pytest.raises(ValueError):
        _append(log, actor=Actor(type="user", id=""))
    with pytest.raises(ValueError):
        _append(log, outcome="ok")
    assert log.stats_dict()["events_stored"] == 0


def test_event_id_deduplicates_retries_and_conflicts_raise() -> None:
    log = _log()
    first = _append(log, event_id="evt-1", metadata={"n": 1})
    again = _append(log, event_id="evt-1", metadata={"n": 1})
    assert again["seq"] == first["seq"]
    assert log.stats_dict()["events_stored"] == 1
    with pytest.raises(AuditConflict):
        _append(log, event_id="evt-1", metadata={"n": 2})
    assert log.stats_dict()["events_stored"] == 1


def test_full_or_unavailable_store_refuses_appends() -> None:
    log = _log(max_events=2)
    _append(log)
    _append(log)
    with pytest.raises(AuditUnavailable):
        _append(log)
    log.set_available(False)
    with pytest.raises(AuditUnavailable):
        _append(log)
    assert log.stats["append_failures"] == 2
    assert log.verify()["ok"] is True


def test_query_filters_and_cursor_pagination() -> None:
    log = _log()
    _append(log)
    _append(log, actor=CAROL, action="document.delete", outcome="denied")
    _append(log, resource=Resource(type="document", id="doc-2"))
    assert log.query(actor_id="carol")["total_matched"] == 1
    assert log.query(outcome="denied")["events"][0]["action"] == "document.delete"
    assert log.query(resource_id="doc-2")["total_matched"] == 1
    page1 = log.query(limit=2)
    assert [e["seq"] for e in page1["events"]] == [1, 2]
    page2 = log.query(limit=2, after_seq=page1["next_after_seq"])
    assert [e["seq"] for e in page2["events"]] == [3]
    assert page2["next_after_seq"] is None


def test_export_round_trips_and_offline_verify_catches_edits() -> None:
    log = _log()
    _append(log, metadata={"note": "one"})
    _append(log, metadata={"note": "two"})
    exported = log.export_jsonl()
    assert AuditLog.verify_export(exported) == {
        "ok": True,
        "checked": 2,
        "head_hash": log.stats_dict()["head_hash"],
    }
    edited = exported.replace('"note":"one"', '"note":"edited"')
    result = AuditLog.verify_export(edited)
    assert result["ok"] is False and result["first_broken_seq"] == 1


def test_retention_prune_leaves_a_verifiable_checkpoint() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    clock = {"now": start}
    log = AuditLog(
        AuditConfig(retention_days=30), clock=lambda: clock["now"]
    )
    _append(log)
    _append(log)
    clock["now"] = start + timedelta(days=40)
    _append(log)  # fresh event, kept
    result = log.prune_expired(now=clock["now"])
    assert result["pruned"] == 2
    assert result["checkpoint_seq"] == 2
    assert len(result["export"].splitlines()) == 2
    verified = log.verify()
    assert verified["ok"] is True and verified["from_checkpoint"] is True
    # The export now carries the checkpoint header and
    # still verifies offline from it.
    exported = log.export_jsonl()
    assert '"checkpoint"' in exported.splitlines()[0]
    assert AuditLog.verify_export(exported)["ok"] is True
    # New appends chain from the kept head, seq continues.
    assert _append(log)["seq"] == 4
    assert log.verify()["ok"] is True


def test_legal_hold_refuses_the_retention_sweep() -> None:
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    log = AuditLog(AuditConfig(retention_days=1), clock=lambda: start)
    _append(log)
    log.set_legal_hold(True)
    result = log.prune_expired(now=start + timedelta(days=365))
    assert result == {"pruned": 0, "refused": "legal hold", "export": ""}
    assert log.stats_dict()["events_stored"] == 1


def test_timestamps_clamp_and_seq_is_the_ordering_truth() -> None:
    times = iter(
        [
            datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc),  # clock skew
        ]
    )
    log = AuditLog(clock=lambda: next(times))
    first = _append(log)
    second = _append(log)
    assert second["timestamp"] == first["timestamp"]
    assert second["seq"] == first["seq"] + 1


def test_config_parsing_is_strict() -> None:
    config = AuditConfig.from_env(
        {"AUDIT_RETENTION_DAYS": "90", "AUDIT_FAIL_CLOSED": "false"}
    )
    assert config.retention_days == 90 and config.fail_closed is False
    assert AuditConfig.from_env({}).fail_closed is True
    for bad in (
        {"AUDIT_RETENTION_DAYS": "soon"},
        {"AUDIT_RETENTION_DAYS": "0"},
        {"AUDIT_MAX_EVENTS": "-5"},
        {"AUDIT_FAIL_CLOSED": "maybe"},
    ):
        with pytest.raises(ValueError):
            AuditConfig.from_env(bad)


@pytest.fixture()
def client() -> TestClient:
    with TestClient(app) as test_client:
        test_client.post("/reset")
        yield test_client


def test_document_lifecycle_is_audited_end_to_end(client: TestClient) -> None:
    created = client.post(
        "/documents",
        json={"title": "Q3 plan", "owner_email": "alice@example.com",
              "share_token": "super-secret-value"},
        headers=EDITOR,
    )
    assert created.status_code == 201
    assert "share_token" not in created.text
    document_id = created.json()["document"]["id"]

    refused = client.patch(
        f"/documents/{document_id}", json={"title": "Hijack"}, headers=VIEWER
    )
    assert refused.status_code == 403
    missing = client.patch(
        "/documents/doc-999", json={"title": "Ghost"}, headers=EDITOR
    )
    assert missing.status_code == 404
    updated = client.patch(
        f"/documents/{document_id}", json={"title": "Q3 plan v2"}, headers=EDITOR
    )
    assert updated.status_code == 200
    deleted = client.delete(f"/documents/{document_id}", headers=ADMIN)
    assert deleted.status_code == 200

    trail = client.get("/audit", headers=ADMIN).json()["events"]
    assert [(e["action"], e["outcome"]) for e in trail] == [
        ("document.create", "success"),
        ("document.update", "denied"),
        ("document.update", "failure"),
        ("document.update", "success"),
        ("document.delete", "success"),
    ]
    assert trail[1]["actor"]["id"] == "bob"
    assert trail[1]["reason"] == "requires editor or admin role"
    create_changes = trail[0]["changes"]
    assert create_changes["owner_email"]["after"] == "a***@example.com"
    assert create_changes["share_token"]["after"] == REDACTED
    assert "super-secret-value" not in canonical_json(trail)
    update_changes = trail[3]["changes"]
    assert set(update_changes) == {"title"}  # only what changed
    assert client.get("/audit/verify").json()["ok"] is True


def test_reading_and_exporting_the_trail_are_audited(
    client: TestClient,
) -> None:
    client.post("/documents", json={"title": "Q3 plan"}, headers=EDITOR)
    denied = client.get("/audit", headers=VIEWER)
    assert denied.status_code == 403
    exported = client.get("/audit/export", headers=ADMIN)
    assert exported.status_code == 200
    assert AuditLog.verify_export(exported.text)["ok"] is True
    actions = [
        (e["action"], e["outcome"])
        for e in client.get("/audit", headers=ADMIN).json()["events"]
    ]
    assert ("audit.query", "denied") in actions
    assert ("audit.export", "success") in actions
    # The export contains the record of its own taking.
    assert '"action":"audit.export"' in exported.text


def test_fail_closed_refuses_writes_when_audit_is_down(
    client: TestClient,
) -> None:
    audit_log.set_available(False)
    try:
        response = client.post(
            "/documents", json={"title": "Unauditable"}, headers=EDITOR
        )
        assert response.status_code == 503
        assert documents == {}  # the write did not happen
    finally:
        audit_log.set_available(True)
    stats = client.get("/audit/stats").json()
    assert stats["counters"]["actions_refused_audit_down"] == 1
    assert stats["config"]["fail_closed"] is True


def test_correlation_ids_join_the_event_to_the_request(
    client: TestClient,
) -> None:
    client.post(
        "/documents",
        json={"title": "Q3 plan"},
        headers={**EDITOR, "X-Request-Id": "req-123", "X-Trace-Id": "abc123"},
    )
    event = client.get("/audit", headers=ADMIN).json()["events"][0]
    assert event["request_id"] == "req-123"
    assert event["trace_id"] == "abc123"


def test_works_under_hub_mount() -> None:
    hub = FastAPI()
    hub.mount("/62", app)
    with TestClient(hub) as client:
        client.post("/62/reset")
        created = client.post(
            "/62/documents", json={"title": "Mounted"}, headers=EDITOR
        )
        assert created.status_code == 201
        assert client.get("/62/audit/verify").json()["ok"] is True
        assert client.get("/62/health").json()["audit_events"] == 1
