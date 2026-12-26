"""60 — Feature flags and kill switches: change runtime
behaviour without a deploy, and know which flags are
still alive.

Modules 47-59 harden the service against overload and
stopping: deadlines (47), retries (48), a circuit
breaker (49), bulkheads (50), hedged requests (51),
coalescing (52), adaptive limits (53), deadline-aware
admission (54), priority lanes (55), load shedding by
tenant (56), graceful degradation (57), backpressure
(58), and graceful shutdown (59). All of those are
decisions made in code and shipped in a deploy. This
module adds the missing runtime control: a feature
flag decides, per request and without a deploy, whether
a feature is on, who gets it, and — when it misbehaves
in production at 2am — how to turn it off in seconds
instead of waiting for a rollback build.

The demo is a small search service with three flags:
``new_search_ranking`` rolling out by percentage,
``recommendations_panel`` on for an allowlist, and
``payments_v2`` fully on but carrying a kill switch.
``GET /search?subject_id=...`` shows which path a given
subject gets and why; the ``/flags`` endpoints show and
change flag state; ``/stats`` counts evaluations by
reason and lists flags that look stale.

(a) **A flag is a decision with a safe default, not a
boolean in a config file.** Every flag here is defined
in code with a name, an owner, a description, and a
``default`` — the answer when nothing else applies.
The default for a new feature is off, so a missing,
misspelt, or not-yet-loaded flag fails closed to the
old, known-good path instead of crashing the request
or silently enabling unfinished work. Evaluating an
unknown flag name returns off with reason
``unknown_flag`` and increments a counter in
``/stats``: a typo'd flag name is a bug you want to
see in a dashboard, not a 500 in a checkout. The flip
side is just as important — the code path behind a
flag must be safe to run for everyone the moment the
flag flips, because flipping is the easy part.

(b) **Percentage rollout must be deterministic, stable,
and monotonic.** ``random() < 0.1`` per request gives
the same user the new search ranking on one page load
and the old one on the next, makes bug reports
unreproducible, and re-rolls the dice on every retry.
Instead the subject is bucketed by a stable hash:
``sha256(flag_name + ":" + subject_id)`` mapped to a
bucket in 0..9999, enabled when
``bucket < rollout_percent * 100``. The same subject
gets the same answer on every request, every replica,
and every restart, with no stored assignment table.
Including the flag name in the hash makes flags
independent — being in the first 10% for one feature
says nothing about another. And because the bucket
never changes, raising the percentage only ever adds
subjects: everyone enabled at 10% is still enabled at
25%, so a rollout can be widened without reshuffling
who already has the feature. (Lowering the percentage
does remove the highest buckets — that is the honest
behaviour, and it is why a kill switch exists for
"everyone off, now".) Never use Python's built-in
``hash()`` for this: it is salted per process
(``PYTHONHASHSEED``), so replicas would disagree.
Anonymous subjects have no stable id to bucket, so a
percentage rollout answers with the flag's default for
them rather than inventing a random assignment —
if anonymous users must be in the rollout, give them
a stable anonymous id cookie first and bucket on that.

(c) **Precedence is stated, and the kill switch wins
over everything.** Evaluation here checks, in order:
global kill switch, the flag's own kill switch,
blocklist, allowlist, percentage rollout, default.
That order is a policy decision, written down and
tested, not an accident of if-statement nesting. The
kill switch sits above the allowlist on purpose: when
``payments_v2`` is corrupting orders, "off for
everyone including the beta testers and the CEO demo
account" is the only correct answer, and an emergency
control that a stale allowlist entry can override is
not an emergency control. Blocklist above allowlist
means an explicit exclusion (a tenant that asked out,
an account under investigation) cannot be undone by
being added to a beta list. Every decision carries its
reason — ``kill_switch``, ``blocklisted``,
``allowlisted``, ``rollout_in``, ``rollout_out``,
``default``, ``anonymous_default``, ``unknown_flag`` —
because "the flag was off" is not enough to debug a
support ticket; "off because blocklisted" is. The
demo endpoints put the decision in response headers
(``X-Feature-Flag``, ``X-Flag-Reason``) and counts by
reason in ``/stats``.

(d) **Config comes from the environment, reloads are
atomic, and bad config never half-applies.** Flags are
defined in code (so the default and owner are reviewed
like code), and the environment overrides the runtime
knobs: ``FEATURE_FLAGS_JSON`` for a whole set, or
``FLAG_<NAME>=on|off|kill|25%`` for one flag. Parsing
is strict — an unparseable value raises at startup
rather than being guessed at, because a silently
ignored ``FLAG_PAYMENTS_V2=kill`` typo is worse than a
failed deploy. A reload validates the entire new
configuration before swapping it in and bumping a
generation counter; if validation fails, the previous
configuration keeps serving untouched and the error is
reported. Half-applied flag state — new rollout
percent, old kill switch — is how incidents get
confusing. ``/stats`` reports the generation and the
source of each flag's current state (``code``,
``env``, ``runtime``) so "why is this on?" has an
answer that is not archaeology.

(e) **Flags are temporary, and stale flags are debt
with interest.** Every flag here carries an owner, a
creation date, and a review-by date. ``/stats`` lists
a flag as stale when it is past its review date, when
it has sat at 100% rollout (the old path is dead code
waiting to be deleted), when its kill switch has been
engaged long enough that the feature is effectively
removed, or when nothing has evaluated it at all (the
call site is probably gone). A flag that lives forever
doubles the paths through the code that must be
tested, and two long-lived flags interacting is four
paths, three is eight. The lifecycle is: ship dark,
roll out by percentage watching the metrics that
matter, reach 100%, then delete the flag and the old
path in the same change that would otherwise leave
them to rot. Expiry here is a review deadline, not an
automatic flip — a flag silently turning itself off
on a date nobody remembered is its own incident.

(f) **A flag is not authorisation, and not an
experiment platform.** Flags decide whether a feature
is offered; they must never decide whether a caller is
allowed to see data — that is authentication and
authorisation (module 14), checked on the server for
every request regardless of flag state. Hiding a
button behind a flag while the endpoint stays open is
a UI preference, not a control. Likewise, percentage
rollout gives you gradual exposure, not a valid A/B
test: real experiments need assignment logging,
exposure events, and statistics this module does not
pretend to provide. And a flag is the wrong tool for
ordinary configuration (timeouts, limits, copy) that
never needs a per-subject decision or an emergency
off — plain config is simpler and does not leave a
branch in the code.

When to use this: shipping risky changes dark and
rolling them out gradually, beta access for named
tenants, and any feature whose failure mode is bad
enough to need an off switch faster than a deploy.
When not to: as a substitute for testing (the flag
does not make untested code safe, it only limits the
blast radius), for long-lived product tiers (that is
entitlements/billing logic), or when the team will not
delete flags after rollout — an undeleted flag system
is worse than none.

Honest limits: flag state here lives in one process.
Runtime flips (kill switch, rollout change) apply to
this replica only; a real deployment needs the state
in a shared store or config service that every replica
polls or subscribes to, and must accept that replicas
converge eventually, not instantly — during a kill,
some replicas serve the feature for a few more seconds,
which is still vastly better than a rollback deploy.
The toggle endpoints are demo controls with no
authentication; in production they sit behind admin
auth and an audit log, because whoever can flip
``payments_v2`` can cause the incident the switch
exists to stop. Evaluation counts are in memory and
reset on restart. The search results are simulated;
no real ranking or payment code runs.

Run:
    fastapi dev 60_feature_flags.py
    # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at
    # /60/, /60/flags, /60/search, /60/stats, /60/reset.

Try:
    # Who gets the new ranking? Same subject, same answer.
    curl 'http://127.0.0.1:8000/search?subject_id=user-42'
    curl 'http://127.0.0.1:8000/search?subject_id=user-42'
    curl -i 'http://127.0.0.1:8000/search?subject_id=user-7'
         # -> X-Flag-Reason: rollout_in / rollout_out
    # Widen the rollout, then kill payments_v2 outright:
    curl -X POST http://127.0.0.1:8000/flags/new_search_ranking/rollout \
      -H 'content-type: application/json' \
      -d '{"percent": 50, "reason": "metrics clean at 25%"}'
    curl -X POST http://127.0.0.1:8000/flags/payments_v2/kill \
      -H 'content-type: application/json' \
      -d '{"reason": "duplicate charges reported"}'
    curl 'http://127.0.0.1:8000/checkout?subject_id=beta-tenant'
         # -> legacy path, reason kill_switch, allowlist or not
    curl http://127.0.0.1:8000/stats
         # -> counts by reason, stale flags, generation

Try the docs page, then the tests:
pytest 60_feature_flags.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="60 — Feature Flags")

_FLAG_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}$")

# Decision reasons. Every evaluation returns one of these
# so support and stats can say *why*, not just on/off.
REASON_GLOBAL_KILL = "global_kill_switch"
REASON_KILL = "kill_switch"
REASON_BLOCKLISTED = "blocklisted"
REASON_ALLOWLISTED = "allowlisted"
REASON_ROLLOUT_IN = "rollout_in"
REASON_ROLLOUT_OUT = "rollout_out"
REASON_DEFAULT = "default"
REASON_ANONYMOUS = "anonymous_default"
REASON_UNKNOWN = "unknown_flag"


def bucket_for(flag_name: str, subject_id: str) -> int:
    """Stable bucket in 0..9999 for (flag, subject).

    sha256, never the built-in hash(): the built-in is
    salted per process, so replicas would bucket the
    same subject differently. The flag name is part of
    the input so flags bucket independently.
    """
    digest = hashlib.sha256(
        f"{flag_name}:{subject_id}".encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") % 10_000


@dataclass
class Flag:
    """One flag: reviewed definition plus runtime knobs.

    ``default`` is the safe answer when nothing else
    applies. ``rollout_percent`` of None means "no
    percentage rollout configured", which is different
    from 0 ("rollout configured, nobody in yet") only
    in what the reason code reports. ``source`` records
    where the current runtime state came from: code,
    env, or a runtime flip.
    """

    name: str
    description: str
    owner: str
    default: bool = False
    rollout_percent: float | None = None
    kill_switch: bool = False
    allowlist: frozenset[str] = frozenset()
    blocklist: frozenset[str] = frozenset()
    created_on: date = field(default_factory=date.today)
    review_by: date | None = None
    source: str = "code"
    changed_at: float | None = None  # monotonic, for kill age

    def __post_init__(self) -> None:
        if not _FLAG_NAME_RE.match(self.name):
            raise ValueError(f"bad flag name: {self.name!r}")
        if not self.description.strip():
            raise ValueError(f"flag {self.name}: description required")
        if not self.owner.strip():
            raise ValueError(f"flag {self.name}: owner required")
        if self.rollout_percent is not None and not (
            0 <= self.rollout_percent <= 100
        ):
            raise ValueError(
                f"flag {self.name}: rollout_percent must be "
                "in [0, 100]"
            )
        for subject in self.allowlist | self.blocklist:
            if not _SUBJECT_RE.match(subject):
                raise ValueError(
                    f"flag {self.name}: bad subject id {subject!r}"
                )
        if self.review_by is not None and (
            self.review_by < self.created_on
        ):
            raise ValueError(
                f"flag {self.name}: review_by before created_on"
            )

    def state(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "owner": self.owner,
            "default": self.default,
            "rollout_percent": self.rollout_percent,
            "kill_switch": self.kill_switch,
            "allowlist": sorted(self.allowlist),
            "blocklist": sorted(self.blocklist),
            "created_on": self.created_on.isoformat(),
            "review_by": (
                self.review_by.isoformat() if self.review_by else None
            ),
            "source": self.source,
        }


@dataclass(frozen=True)
class Decision:
    flag: str
    enabled: bool
    reason: str
    bucket: int | None = None

    def body(self) -> dict:
        return {
            "flag": self.flag,
            "enabled": self.enabled,
            "reason": self.reason,
            "bucket": self.bucket,
        }


@dataclass
class FlagConfig:
    """Registry-wide settings."""

    stale_after_days: int = 90
    kill_stale_after_seconds: float = 7 * 24 * 3600
    max_audit_events: int = 100

    def __post_init__(self) -> None:
        if self.stale_after_days < 1:
            raise ValueError("stale_after_days must be >= 1")
        if self.kill_stale_after_seconds <= 0:
            raise ValueError("kill_stale_after_seconds must be > 0")
        if self.max_audit_events < 1:
            raise ValueError("max_audit_events must be >= 1")


class FlagRegistry:
    """Flag definitions, evaluation, and the audit trail.

    One instance owns the flags, the global kill switch,
    evaluation counts by reason, and a bounded audit log
    of state changes. ``today`` and ``clock`` are
    injectable so staleness and kill-switch age are
    testable without sleeping.
    """

    def __init__(
        self,
        flags: list[Flag],
        config: FlagConfig | None = None,
        today=date.today,
        clock=time.monotonic,
    ) -> None:
        self.config = config or FlagConfig()
        self._today = today
        self._clock = clock
        self._flags: dict[str, Flag] = {}
        for flag in flags:
            if flag.name in self._flags:
                raise ValueError(f"duplicate flag: {flag.name}")
            self._flags[flag.name] = flag
        self.global_kill_switch = False
        self.generation = 1
        self.evaluations = 0
        self.by_reason: dict[str, int] = {}
        self.by_flag: dict[str, dict[str, int]] = {}
        self.unknown_evaluations = 0
        self._audit: deque[dict] = deque(
            maxlen=self.config.max_audit_events
        )
        self._audit_event("registry_loaded", f"{len(flags)} flags")

    # -- evaluation ---------------------------------------------

    def evaluate(
        self, name: str, subject_id: str | None = None
    ) -> Decision:
        """Decide one flag for one subject, with the reason.

        Precedence, highest first: global kill switch,
        flag kill switch, blocklist, allowlist,
        percentage rollout, default. Unknown flags fail
        closed (off) and are counted, never raised into
        the request path.
        """
        if subject_id is not None and not _SUBJECT_RE.match(
            subject_id
        ):
            raise ValueError(f"bad subject id: {subject_id!r}")
        flag = self._flags.get(name)
        if flag is None:
            decision = Decision(name, False, REASON_UNKNOWN)
            self.unknown_evaluations += 1
            self._count(decision)
            return decision
        if self.global_kill_switch:
            decision = Decision(name, False, REASON_GLOBAL_KILL)
        elif flag.kill_switch:
            decision = Decision(name, False, REASON_KILL)
        elif subject_id is not None and subject_id in flag.blocklist:
            decision = Decision(name, False, REASON_BLOCKLISTED)
        elif subject_id is not None and subject_id in flag.allowlist:
            decision = Decision(name, True, REASON_ALLOWLISTED)
        elif flag.rollout_percent is not None:
            if subject_id is None:
                # No stable id to bucket: the safe default,
                # not a coin flip per request.
                decision = Decision(
                    name, flag.default, REASON_ANONYMOUS
                )
            else:
                bucket = bucket_for(name, subject_id)
                inside = bucket < flag.rollout_percent * 100
                decision = Decision(
                    name,
                    inside,
                    REASON_ROLLOUT_IN if inside else REASON_ROLLOUT_OUT,
                    bucket=bucket,
                )
        else:
            decision = Decision(name, flag.default, REASON_DEFAULT)
        self._count(decision)
        return decision

    def _count(self, decision: Decision) -> None:
        self.evaluations += 1
        self.by_reason[decision.reason] = (
            self.by_reason.get(decision.reason, 0) + 1
        )
        per_flag = self.by_flag.setdefault(decision.flag, {})
        per_flag[decision.reason] = per_flag.get(decision.reason, 0) + 1

    def is_enabled(
        self, name: str, subject_id: str | None = None
    ) -> bool:
        return self.evaluate(name, subject_id).enabled

    # -- state changes (demo admin; auth in production) ---------

    def get(self, name: str) -> Flag | None:
        return self._flags.get(name)

    def _get(self, name: str) -> Flag:
        flag = self._flags.get(name)
        if flag is None:
            raise KeyError(name)
        return flag

    def set_kill_switch(
        self, name: str, engaged: bool, reason: str
    ) -> Flag:
        if not reason.strip():
            raise ValueError("a reason is required to flip a flag")
        flag = self._get(name)
        flag.kill_switch = engaged
        flag.source = "runtime"
        flag.changed_at = self._clock()
        self.generation += 1
        self._audit_event(
            "kill_switch_engaged" if engaged else "kill_switch_released",
            f"{name}: {reason.strip()}",
        )
        logger.warning(
            "flag %s kill switch %s: %s",
            name,
            "engaged" if engaged else "released",
            reason.strip(),
        )
        return flag

    def set_rollout(
        self, name: str, percent: float, reason: str
    ) -> Flag:
        if not reason.strip():
            raise ValueError("a reason is required to flip a flag")
        if not 0 <= percent <= 100:
            raise ValueError("percent must be in [0, 100]")
        flag = self._get(name)
        flag.rollout_percent = percent
        flag.source = "runtime"
        flag.changed_at = self._clock()
        self.generation += 1
        self._audit_event(
            "rollout_changed", f"{name} -> {percent}%: {reason.strip()}"
        )
        return flag

    def set_global_kill(self, engaged: bool, reason: str) -> None:
        if not reason.strip():
            raise ValueError("a reason is required to flip a flag")
        self.global_kill_switch = engaged
        self.generation += 1
        self._audit_event(
            "global_kill_engaged" if engaged else "global_kill_released",
            reason.strip(),
        )
        logger.warning(
            "global kill switch %s: %s",
            "engaged" if engaged else "released",
            reason.strip(),
        )

    def apply_overrides(
        self, overrides: dict[str, dict], source: str
    ) -> None:
        """Atomically apply validated runtime overrides.

        Every override is validated against a copy first;
        only when the whole set is valid does it swap in
        and bump the generation. A bad entry therefore
        leaves the previous configuration serving
        untouched instead of half-applying.
        """
        staged: dict[str, Flag] = {}
        for name, changes in overrides.items():
            flag = self._flags.get(name)
            if flag is None:
                raise ValueError(f"override for unknown flag: {name}")
            unknown = set(changes) - {
                "default",
                "rollout_percent",
                "kill_switch",
                "allowlist",
                "blocklist",
            }
            if unknown:
                raise ValueError(
                    f"flag {name}: unknown override keys "
                    f"{sorted(unknown)}"
                )
            for key in ("default", "kill_switch"):
                if key in changes and not isinstance(
                    changes[key], bool
                ):
                    raise ValueError(
                        f"flag {name}: {key} must be a boolean"
                    )
            if "rollout_percent" in changes and changes[
                "rollout_percent"
            ] is not None and (
                not isinstance(
                    changes["rollout_percent"], (int, float)
                )
                or isinstance(changes["rollout_percent"], bool)
            ):
                raise ValueError(
                    f"flag {name}: rollout_percent must be a "
                    "number or null"
                )
            merged = dict(changes)
            for key in ("allowlist", "blocklist"):
                if key in merged and (
                    not isinstance(merged[key], (list, tuple, set, frozenset))
                    or not all(
                        isinstance(x, str) for x in merged[key]
                    )
                ):
                    raise ValueError(
                        f"flag {name}: {key} must be a list of "
                        "subject ids"
                    )
                if key in merged:
                    merged[key] = frozenset(merged[key])
            # replace() re-runs __post_init__ validation.
            staged[name] = replace(
                flag, **merged, source=source,
                changed_at=self._clock(),
            )
        self._flags.update(staged)
        self.generation += 1
        self._audit_event(
            "config_reloaded",
            f"{len(staged)} flag(s) from {source}, "
            f"generation {self.generation}",
        )

    # -- reporting ------------------------------------------------

    def _audit_event(self, event: str, detail: str) -> None:
        self._audit.append({"event": event, "detail": detail})

    def stale_flags(self) -> list[dict]:
        """Flags that look finished, forgotten, or dead.

        Stale means: past the review-by date (or older
        than ``stale_after_days`` with no review date),
        at 100% rollout (delete the old path), kill
        switch engaged past the grace period (the
        feature is effectively removed), or never
        evaluated (the call site is probably gone).
        """
        today = self._today()
        stale = []
        for flag in self._flags.values():
            reasons = []
            deadline = flag.review_by or (
                flag.created_on
                + timedelta(days=self.config.stale_after_days)
            )
            if today > deadline:
                reasons.append(
                    f"past review date {deadline.isoformat()}"
                )
            if flag.rollout_percent == 100 and not flag.kill_switch:
                reasons.append(
                    "rollout at 100%: delete flag and old path"
                )
            if flag.kill_switch and flag.changed_at is not None:
                age = self._clock() - flag.changed_at
                if age > self.config.kill_stale_after_seconds:
                    reasons.append(
                        "kill switch engaged past grace period: "
                        "remove the feature or revive it"
                    )
            if flag.name not in self.by_flag:
                reasons.append("never evaluated")
            if reasons:
                stale.append(
                    {
                        "flag": flag.name,
                        "owner": flag.owner,
                        "reasons": reasons,
                    }
                )
        return stale

    def stats(self) -> dict:
        return {
            "generation": self.generation,
            "global_kill_switch": self.global_kill_switch,
            "flags": {
                name: flag.state()
                for name, flag in sorted(self._flags.items())
            },
            "evaluations": self.evaluations,
            "evaluations_by_reason": dict(self.by_reason),
            "evaluations_by_flag": {
                name: dict(counts)
                for name, counts in sorted(self.by_flag.items())
            },
            "unknown_evaluations": self.unknown_evaluations,
            "stale_flags": self.stale_flags(),
            "audit_log": list(self._audit),
        }


def default_flags(today: date | None = None) -> list[Flag]:
    """The demo registry: one flag of each kind."""
    created = today or date.today()
    return [
        Flag(
            name="new_search_ranking",
            description="Ranking v2 for search results",
            owner="search-team",
            default=False,
            rollout_percent=25,
            created_on=created,
            review_by=created + timedelta(days=30),
        ),
        Flag(
            name="recommendations_panel",
            description="Recommendations panel on product pages",
            owner="growth-team",
            default=False,
            allowlist=frozenset({"beta-tenant", "internal-dogfood"}),
            blocklist=frozenset({"opted-out-tenant"}),
            created_on=created,
            review_by=created + timedelta(days=45),
        ),
        Flag(
            name="payments_v2",
            description="New payment provider integration",
            owner="payments-team",
            default=True,
            allowlist=frozenset({"beta-tenant"}),
            created_on=created,
            review_by=created + timedelta(days=14),
        ),
    ]


def parse_env_overrides(env: dict[str, str]) -> dict[str, dict]:
    """Parse flag overrides from environment variables.

    Two forms, strict parsing — anything unparseable
    raises instead of being guessed at:

    - ``FEATURE_FLAGS_JSON``: a JSON object mapping flag
      name to override fields, e.g.
      ``{"new_search_ranking": {"rollout_percent": 50}}``
    - ``FLAG_<NAME>``: ``on`` / ``off`` (sets default),
      ``kill`` (engages the kill switch), or ``25%``
      (sets the rollout percentage).

    Per-flag variables win over the JSON blob for the
    same flag, being the more specific override.
    """
    overrides: dict[str, dict] = {}
    raw_json = env.get("FEATURE_FLAGS_JSON")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"FEATURE_FLAGS_JSON is not valid JSON: {exc}"
            ) from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(v, dict) for v in parsed.values()
        ):
            raise ValueError(
                "FEATURE_FLAGS_JSON must map flag names to objects"
            )
        overrides.update(parsed)
    for key, value in env.items():
        if not key.startswith("FLAG_") or key == "FEATURE_FLAGS_JSON":
            continue
        name = key[len("FLAG_"):].lower()
        text = value.strip().lower()
        if text == "on":
            change = {"default": True}
        elif text == "off":
            change = {"default": False}
        elif text == "kill":
            change = {"kill_switch": True}
        elif text.endswith("%"):
            try:
                percent = float(text[:-1])
            except ValueError:
                raise ValueError(
                    f"{key}={value!r}: not a percentage"
                ) from None
            change = {"rollout_percent": percent}
        else:
            raise ValueError(
                f"{key}={value!r}: expected on, off, kill, or NN%"
            )
        overrides.setdefault(name, {}).update(change)
    return overrides


def build_registry(env: dict[str, str] | None = None) -> FlagRegistry:
    """Registry from code definitions plus env overrides.

    Bad env config raises here, at startup, so a typo'd
    kill switch fails the deploy loudly instead of being
    silently ignored while the feature stays on.
    """
    registry = FlagRegistry(default_flags())
    overrides = parse_env_overrides(
        dict(os.environ) if env is None else env
    )
    if overrides:
        registry.apply_overrides(overrides, source="env")
    return registry


registry = build_registry()


# -- demo endpoints -----------------------------------------------
#
# The toggle/reload/reset endpoints are demo controls with
# no authentication. In production they belong behind
# admin auth with an audit log; the audit log here records
# what changed and why, but not who — there is no "who"
# without auth, and inventing one would be worse.


def _decision_response(body: dict, decision: Decision) -> JSONResponse:
    return JSONResponse(
        body,
        headers={
            "X-Feature-Flag": decision.flag,
            "X-Flag-Enabled": str(decision.enabled).lower(),
            "X-Flag-Reason": decision.reason,
        },
    )


def _bad_request(detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=400)


@app.get("/")
def index() -> dict:
    return {
        "module": "60 — Feature Flags",
        "try": [
            "/search?subject_id=user-42",
            "/checkout?subject_id=beta-tenant",
            "/flags",
            "/evaluate?flag=new_search_ranking&subject_id=user-42",
            "/stats",
        ],
    }


@app.get("/search")
def search(
    subject_id: str | None = Query(default=None, max_length=128),
    q: str = Query(default="running shoes", max_length=200),
):
    """Simulated search: ranking path decided by the flag."""
    try:
        decision = registry.evaluate("new_search_ranking", subject_id)
        panel = registry.evaluate("recommendations_panel", subject_id)
    except ValueError as exc:
        return _bad_request(str(exc))
    ranking = "v2" if decision.enabled else "v1"
    body = {
        "query": q,
        "subject_id": subject_id,
        "ranking": ranking,
        "results": [f"{q} — result {i} (ranking {ranking})"
                    for i in range(1, 4)],
        "recommendations_panel": panel.enabled,
        "decisions": [decision.body(), panel.body()],
    }
    return _decision_response(body, decision)


@app.get("/checkout")
def checkout(
    subject_id: str | None = Query(default=None, max_length=128),
):
    """Simulated checkout: payments_v2 or the legacy path.

    The legacy path is the point of the kill switch: it
    must stay working for as long as the switch exists,
    or flipping it trades one outage for another.
    """
    try:
        decision = registry.evaluate("payments_v2", subject_id)
    except ValueError as exc:
        return _bad_request(str(exc))
    body = {
        "subject_id": subject_id,
        "payment_path": "payments_v2" if decision.enabled else "legacy",
        "decision": decision.body(),
    }
    return _decision_response(body, decision)


@app.get("/flags")
def list_flags() -> dict:
    stats = registry.stats()
    return {
        "generation": stats["generation"],
        "global_kill_switch": stats["global_kill_switch"],
        "flags": stats["flags"],
    }


@app.get("/flags/{name}")
def get_flag(name: str):
    flag = registry.get(name)
    if flag is None:
        return JSONResponse(
            {"detail": f"unknown flag: {name}"}, status_code=404
        )
    return flag.state()


@app.get("/evaluate")
def evaluate(
    flag: str = Query(max_length=64),
    subject_id: str | None = Query(default=None, max_length=128),
):
    """Evaluate any flag for any subject (debugging aid).

    Unknown flag names answer off/unknown_flag with 200,
    matching evaluate() semantics; /flags/{name} is the
    endpoint that 404s, because there the caller asked
    for a definition that does not exist.
    """
    try:
        decision = registry.evaluate(flag, subject_id)
    except ValueError as exc:
        return _bad_request(str(exc))
    return _decision_response(decision.body(), decision)


async def _json_body(request: Request) -> dict | JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return _bad_request("body must be a JSON object")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    return body


@app.post("/flags/{name}/kill")
async def kill_flag(name: str, request: Request):
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        flag = registry.set_kill_switch(
            name,
            engaged=bool(body.get("engaged", True)),
            reason=str(body.get("reason", "")),
        )
    except KeyError:
        return JSONResponse(
            {"detail": f"unknown flag: {name}"}, status_code=404
        )
    except ValueError as exc:
        return _bad_request(str(exc))
    return {"flag": flag.state(), "generation": registry.generation}


@app.post("/flags/{name}/rollout")
async def rollout_flag(name: str, request: Request):
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    percent = body.get("percent")
    if not isinstance(percent, (int, float)) or isinstance(
        percent, bool
    ):
        return _bad_request("percent must be a number in [0, 100]")
    try:
        flag = registry.set_rollout(
            name,
            percent=float(percent),
            reason=str(body.get("reason", "")),
        )
    except KeyError:
        return JSONResponse(
            {"detail": f"unknown flag: {name}"}, status_code=404
        )
    except ValueError as exc:
        return _bad_request(str(exc))
    return {"flag": flag.state(), "generation": registry.generation}


@app.post("/kill-all")
async def kill_all(request: Request):
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        registry.set_global_kill(
            engaged=bool(body.get("engaged", True)),
            reason=str(body.get("reason", "")),
        )
    except ValueError as exc:
        return _bad_request(str(exc))
    return {
        "global_kill_switch": registry.global_kill_switch,
        "generation": registry.generation,
    }


@app.post("/config/reload")
async def reload_config(request: Request):
    """Apply a whole override set atomically (demo).

    Body: {"overrides": {"flag_name": {...fields...}}}.
    An invalid set changes nothing and answers 400 with
    the reason; the generation only moves on success.
    """
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    overrides = body.get("overrides")
    if not isinstance(overrides, dict) or not all(
        isinstance(v, dict) for v in overrides.values()
    ):
        return _bad_request(
            "overrides must map flag names to objects"
        )
    try:
        registry.apply_overrides(overrides, source="runtime")
    except ValueError as exc:
        return _bad_request(str(exc))
    return {"generation": registry.generation, "applied": sorted(overrides)}


@app.get("/stats")
def stats() -> dict:
    return registry.stats()


@app.post("/reset")
def reset() -> dict:
    """Demo control: fresh registry from code definitions."""
    global registry
    registry = FlagRegistry(default_flags())
    return {"reset": True, "generation": registry.generation}


# -- tests ---------------------------------------------------------
#
# pytest 60_feature_flags.py -v


def make_registry(**kwargs) -> FlagRegistry:
    return FlagRegistry(default_flags(date(2026, 12, 27)), **kwargs)


def test_flag_definition_validation():
    base = {"name": "ok_flag", "description": "d", "owner": "team"}
    Flag(**base)
    for changes in (
        {"name": "Bad Name"},
        {"name": "9lives"},
        {"description": "  "},
        {"owner": ""},
        {"rollout_percent": -1},
        {"rollout_percent": 100.1},
        {"allowlist": frozenset({"bad subject!"})},
        {
            "created_on": date(2026, 1, 2),
            "review_by": date(2026, 1, 1),
        },
    ):
        try:
            Flag(**{**base, **changes})
        except ValueError:
            continue
        raise AssertionError(f"accepted bad flag {changes}")
    try:
        FlagRegistry([Flag(**base), Flag(**base)])
    except ValueError:
        pass
    else:
        raise AssertionError("duplicate flag accepted")


def test_bucket_is_stable_and_flag_scoped():
    first = bucket_for("new_search_ranking", "user-42")
    assert first == bucket_for("new_search_ranking", "user-42")
    assert 0 <= first < 10_000
    # A different flag buckets the same subject independently:
    # over many subjects the two bucketings must not agree
    # everywhere (they would if the flag name were omitted).
    agreements = sum(
        bucket_for("flag_a", f"user-{i}")
        == bucket_for("flag_b", f"user-{i}")
        for i in range(200)
    )
    assert agreements < 20


def test_rollout_decision_is_deterministic_across_instances():
    one, two = make_registry(), make_registry()
    for i in range(200):
        subject = f"user-{i}"
        a = one.evaluate("new_search_ranking", subject)
        b = two.evaluate("new_search_ranking", subject)
        assert (a.enabled, a.reason, a.bucket) == (
            b.enabled,
            b.reason,
            b.bucket,
        )


def test_rollout_percentage_is_approximately_honoured():
    registry = make_registry()
    registry.set_rollout("new_search_ranking", 25, "test")
    enabled = sum(
        registry.is_enabled("new_search_ranking", f"user-{i}")
        for i in range(4000)
    )
    # Deterministic hashing: 25% of 4000 subjects, with
    # hash-distribution slack, never a coin flip per call.
    assert 900 <= enabled <= 1100


def test_widening_rollout_only_adds_subjects():
    registry = make_registry()
    subjects = [f"user-{i}" for i in range(1000)]
    registry.set_rollout("new_search_ranking", 10, "test")
    at_10 = {
        s for s in subjects
        if registry.is_enabled("new_search_ranking", s)
    }
    registry.set_rollout("new_search_ranking", 50, "test")
    at_50 = {
        s for s in subjects
        if registry.is_enabled("new_search_ranking", s)
    }
    assert at_10 < at_50  # strict subset: nobody was removed
    registry.set_rollout("new_search_ranking", 100, "test")
    assert all(
        registry.is_enabled("new_search_ranking", s) for s in subjects
    )
    registry.set_rollout("new_search_ranking", 0, "test")
    assert not any(
        registry.is_enabled("new_search_ranking", s) for s in subjects
    )


def test_kill_switch_overrides_allowlist_and_rollout():
    registry = make_registry()
    registry.set_rollout("payments_v2", 100, "test")
    assert registry.is_enabled("payments_v2", "beta-tenant")
    registry.set_kill_switch(
        "payments_v2", True, "duplicate charges reported"
    )
    for subject in ("beta-tenant", "user-1", None):
        decision = registry.evaluate("payments_v2", subject)
        assert not decision.enabled
        assert decision.reason == REASON_KILL
    registry.set_kill_switch("payments_v2", False, "fixed, verified")
    assert registry.is_enabled("payments_v2", "beta-tenant")


def test_global_kill_switch_overrides_everything():
    registry = make_registry()
    registry.set_global_kill(True, "bad deploy, freeze features")
    for name in (
        "new_search_ranking",
        "recommendations_panel",
        "payments_v2",
    ):
        decision = registry.evaluate(name, "beta-tenant")
        assert not decision.enabled
        assert decision.reason == REASON_GLOBAL_KILL
    registry.set_global_kill(False, "all clear")
    assert registry.is_enabled("payments_v2", "beta-tenant")


def test_blocklist_beats_allowlist():
    registry = FlagRegistry([
        Flag(
            name="beta_feature",
            description="d",
            owner="team",
            allowlist=frozenset({"tenant-a", "tenant-b"}),
            blocklist=frozenset({"tenant-b"}),
        )
    ])
    assert registry.evaluate("beta_feature", "tenant-a").reason == (
        REASON_ALLOWLISTED
    )
    decision = registry.evaluate("beta_feature", "tenant-b")
    assert not decision.enabled
    assert decision.reason == REASON_BLOCKLISTED
    # Neither list: falls through to the safe default.
    decision = registry.evaluate("beta_feature", "tenant-c")
    assert not decision.enabled
    assert decision.reason == REASON_DEFAULT


def test_anonymous_subject_gets_default_not_a_coin_flip():
    registry = make_registry()
    registry.set_rollout("new_search_ranking", 100, "test")
    decision = registry.evaluate("new_search_ranking", None)
    assert not decision.enabled  # default is off
    assert decision.reason == REASON_ANONYMOUS
    assert decision.bucket is None


def test_unknown_flag_fails_closed_and_is_counted():
    registry = make_registry()
    decision = registry.evaluate("new_search_rankng", "user-1")
    assert not decision.enabled
    assert decision.reason == REASON_UNKNOWN
    stats = registry.stats()
    assert stats["unknown_evaluations"] == 1
    assert stats["evaluations_by_reason"][REASON_UNKNOWN] == 1


def test_bad_subject_id_rejected():
    registry = make_registry()
    try:
        registry.evaluate("payments_v2", "bad subject!")
    except ValueError:
        pass
    else:
        raise AssertionError("bad subject id accepted")


def test_env_overrides_parse_all_forms():
    overrides = parse_env_overrides({
        "FEATURE_FLAGS_JSON": (
            '{"new_search_ranking": {"rollout_percent": 50}}'
        ),
        "FLAG_PAYMENTS_V2": "kill",
        "FLAG_RECOMMENDATIONS_PANEL": "on",
        "FLAG_NEW_SEARCH_RANKING": "75%",
        "UNRELATED": "ignored",
    })
    assert overrides["payments_v2"] == {"kill_switch": True}
    assert overrides["recommendations_panel"] == {"default": True}
    # Per-flag variable wins over the JSON blob.
    assert overrides["new_search_ranking"] == {"rollout_percent": 75.0}
    assert parse_env_overrides({}) == {}


def test_bad_env_config_raises_instead_of_being_ignored():
    for env in (
        {"FEATURE_FLAGS_JSON": "not json"},
        {"FEATURE_FLAGS_JSON": '["a list"]'},
        {"FLAG_PAYMENTS_V2": "maybe"},
        {"FLAG_PAYMENTS_V2": "lots%"},
    ):
        try:
            parse_env_overrides(env)
        except ValueError:
            continue
        raise AssertionError(f"accepted bad env {env}")
    # A typo'd flag name in env fails registry build loudly.
    try:
        build_registry({"FLAG_PAYMENTS_V3": "kill"})
    except ValueError:
        pass
    else:
        raise AssertionError("env override for unknown flag accepted")


def test_env_kill_switch_applies_at_build():
    registry = build_registry({"FLAG_PAYMENTS_V2": "kill"})
    decision = registry.evaluate("payments_v2", "beta-tenant")
    assert not decision.enabled
    assert decision.reason == REASON_KILL
    assert registry.get("payments_v2").source == "env"


def test_reload_is_atomic_bad_set_changes_nothing():
    registry = make_registry()
    generation = registry.generation
    try:
        registry.apply_overrides(
            {
                "new_search_ranking": {"rollout_percent": 90},
                "payments_v2": {"rollout_percent": 150},  # invalid
            },
            source="runtime",
        )
    except ValueError:
        pass
    else:
        raise AssertionError("invalid override set applied")
    # The valid half did not leak in, generation unmoved.
    assert registry.get("new_search_ranking").rollout_percent == 25
    assert registry.generation == generation
    registry.apply_overrides(
        {"new_search_ranking": {"rollout_percent": 90}},
        source="runtime",
    )
    assert registry.get("new_search_ranking").rollout_percent == 90
    assert registry.generation == generation + 1


def test_reload_rejects_unknown_keys_and_wrong_types():
    registry = make_registry()
    for overrides in (
        {"payments_v2": {"kill_swich": True}},  # typo'd key
        {"payments_v2": {"kill_switch": "yes"}},
        {"payments_v2": {"allowlist": "beta-tenant"}},
        {"nope": {"default": True}},
    ):
        try:
            registry.apply_overrides(overrides, source="runtime")
        except ValueError:
            continue
        raise AssertionError(f"accepted bad overrides {overrides}")


def test_flip_requires_a_reason_and_audits_it():
    registry = make_registry()
    for flip in (
        lambda: registry.set_kill_switch("payments_v2", True, " "),
        lambda: registry.set_rollout("payments_v2", 10, ""),
        lambda: registry.set_global_kill(True, ""),
    ):
        try:
            flip()
        except ValueError:
            continue
        raise AssertionError("flag flipped without a reason")
    registry.set_kill_switch("payments_v2", True, "incident 123")
    audit = registry.stats()["audit_log"]
    assert audit[-1]["event"] == "kill_switch_engaged"
    assert "incident 123" in audit[-1]["detail"]


def test_stale_flag_detection():
    now = [1000.0]
    registry = FlagRegistry(
        [
            Flag(
                name="fresh_flag",
                description="d",
                owner="team",
                created_on=date(2026, 12, 1),
                review_by=date(2027, 1, 15),
            ),
            Flag(
                name="overdue_flag",
                description="d",
                owner="team",
                created_on=date(2026, 9, 1),
                review_by=date(2026, 10, 1),
            ),
            Flag(
                name="finished_rollout",
                description="d",
                owner="team",
                rollout_percent=100,
                created_on=date(2026, 12, 1),
                review_by=date(2027, 1, 15),
            ),
            Flag(
                name="long_killed",
                description="d",
                owner="team",
                default=True,
                created_on=date(2026, 12, 1),
                review_by=date(2027, 1, 15),
            ),
        ],
        today=lambda: date(2026, 12, 27),
        clock=lambda: now[0],
    )
    for name in ("fresh_flag", "overdue_flag", "finished_rollout",
                 "long_killed"):
        registry.evaluate(name, "user-1")
    registry.set_kill_switch("long_killed", True, "incident")
    assert registry.stale_flags() == [
        {
            "flag": "overdue_flag",
            "owner": "team",
            "reasons": ["past review date 2026-10-01"],
        },
        {
            "flag": "finished_rollout",
            "owner": "team",
            "reasons": ["rollout at 100%: delete flag and old path"],
        },
    ]
    # A kill switch left engaged past the grace period
    # makes the flag stale too.
    now[0] += 8 * 24 * 3600
    stale = {entry["flag"]: entry["reasons"]
             for entry in registry.stale_flags()}
    assert any("kill switch" in r for r in stale["long_killed"])
    assert "fresh_flag" not in stale


def test_never_evaluated_flag_is_stale():
    registry = make_registry()
    stale = {entry["flag"] for entry in registry.stale_flags()}
    assert stale == {
        "new_search_ranking",
        "recommendations_panel",
        "payments_v2",
    }
    for name in list(stale):
        registry.evaluate(name, "user-1")
    assert registry.stale_flags() == []


def test_stats_counts_by_reason_and_flag():
    registry = make_registry()
    registry.evaluate("payments_v2", "beta-tenant")   # allowlisted
    registry.evaluate("payments_v2", "user-1")        # default on
    registry.evaluate("recommendations_panel", "opted-out-tenant")
    stats = registry.stats()
    assert stats["evaluations"] == 3
    assert stats["evaluations_by_reason"] == {
        REASON_ALLOWLISTED: 1,
        REASON_DEFAULT: 1,
        REASON_BLOCKLISTED: 1,
    }
    assert stats["evaluations_by_flag"]["payments_v2"] == {
        REASON_ALLOWLISTED: 1,
        REASON_DEFAULT: 1,
    }
    assert stats["generation"] == 1
    assert stats["global_kill_switch"] is False


def test_endpoints_search_checkout_and_kill_flow():
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.post("/reset").status_code == 200

    first = client.get("/search", params={"subject_id": "user-42"})
    second = client.get("/search", params={"subject_id": "user-42"})
    assert first.status_code == 200
    assert first.json()["ranking"] == second.json()["ranking"]
    assert first.headers["x-feature-flag"] == "new_search_ranking"
    assert first.headers["x-flag-reason"] in (
        REASON_ROLLOUT_IN,
        REASON_ROLLOUT_OUT,
    )

    checkout = client.get(
        "/checkout", params={"subject_id": "beta-tenant"}
    )
    assert checkout.json()["payment_path"] == "payments_v2"

    killed = client.post(
        "/flags/payments_v2/kill",
        json={"reason": "duplicate charges reported"},
    )
    assert killed.status_code == 200
    assert killed.json()["flag"]["kill_switch"] is True
    checkout = client.get(
        "/checkout", params={"subject_id": "beta-tenant"}
    )
    assert checkout.json()["payment_path"] == "legacy"
    assert checkout.headers["x-flag-reason"] == REASON_KILL

    released = client.post(
        "/flags/payments_v2/kill",
        json={"engaged": False, "reason": "fixed and verified"},
    )
    assert released.status_code == 200
    checkout = client.get(
        "/checkout", params={"subject_id": "beta-tenant"}
    )
    assert checkout.json()["payment_path"] == "payments_v2"

    stats = client.get("/stats").json()
    assert stats["evaluations_by_reason"][REASON_KILL] == 1
    assert stats["flags"]["payments_v2"]["source"] == "runtime"


def test_endpoints_rollout_reload_and_errors():
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.post("/reset").status_code == 200

    widened = client.post(
        "/flags/new_search_ranking/rollout",
        json={"percent": 100, "reason": "metrics clean"},
    )
    assert widened.status_code == 200
    search = client.get("/search", params={"subject_id": "anyone"})
    assert search.json()["ranking"] == "v2"

    # Invalid reload: 400, and nothing changed.
    generation = client.get("/stats").json()["generation"]
    bad = client.post(
        "/config/reload",
        json={"overrides": {"payments_v2": {"rollout_percent": 150}}},
    )
    assert bad.status_code == 400
    assert client.get("/stats").json()["generation"] == generation

    good = client.post(
        "/config/reload",
        json={
            "overrides": {
                "recommendations_panel": {
                    "allowlist": ["beta-tenant", "tenant-z"]
                }
            }
        },
    )
    assert good.status_code == 200
    decision = client.get(
        "/evaluate",
        params={
            "flag": "recommendations_panel",
            "subject_id": "tenant-z",
        },
    ).json()
    assert decision["enabled"] is True
    assert decision["reason"] == REASON_ALLOWLISTED

    # Unknown flag: definition 404s, evaluation fails closed.
    assert client.get("/flags/nope").status_code == 404
    unknown = client.get("/evaluate", params={"flag": "nope"})
    assert unknown.status_code == 200
    assert unknown.json()["reason"] == REASON_UNKNOWN
    assert client.post(
        "/flags/nope/kill", json={"reason": "x"}
    ).status_code == 404
    # A flip without a reason is refused.
    assert client.post(
        "/flags/payments_v2/kill", json={}
    ).status_code == 400
    assert client.post(
        "/flags/new_search_ranking/rollout",
        json={"percent": "lots", "reason": "x"},
    ).status_code == 400
    # Bad subject id is a 400, not a silent default.
    assert client.get(
        "/search", params={"subject_id": "bad subject!"}
    ).status_code == 400


def test_works_under_hub_mount():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    hub = FastAPI()
    hub.mount("/60", app)
    client = TestClient(hub)
    assert client.post("/60/reset").status_code == 200
    response = client.get(
        "/60/search", params={"subject_id": "user-42"}
    )
    assert response.status_code == 200
    assert response.headers["x-feature-flag"] == "new_search_ranking"
    assert client.get("/60/stats").status_code == 200
