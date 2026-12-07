"""41 — Health and readiness probes: liveness vs readiness.

Every service behind a load balancer or in Kubernetes needs two
different answers to two different questions, and mixing them up
is one of the most common ways a small outage turns into a big
one. Liveness asks "is this process alive?" — if the answer is
no, restart it. Readiness asks "can this process serve traffic
right now?" — if the answer is no, stop sending it traffic, but
do *not* restart it: a healthy process with a briefly sick
database will recover on its own, while a restart just adds a
cold start to the outage. This module implements both probes the
way a load balancer or a Kubernetes kubelet would call them:
``/healthz`` (liveness, cheap, no dependencies) and ``/readyz``
(readiness, checks every dependency with its own timeout), plus
the ``/health`` and ``/ready`` spellings as aliases.

(a) **Liveness is cheap on purpose — it checks nothing.**
``/healthz`` does no I/O, touches no database, and calls no other
service. It just proves the process is up and its event loop is
answering. That is the whole point: if the process cannot even
answer a trivial handler, it is stuck or dead, and restarting it
is the right move. A liveness probe that checks the database
would restart the process every time the database blipped — the
database comes back in seconds, the restart takes longer, and
the restart storm can take down the whole fleet. If the process
is truly wedged, ``/healthz`` fails by never answering at all
(connection refused, or the probe times out), which is exactly
the signal a restarter needs. Nothing in the handler has to
fail explicitly.

(b) **Readiness checks every dependency, concurrently, with a
timeout each.** ``/readyz`` runs one check per dependency —
here a database, a cache, and an upstream API — and answers
200 with ``{"status": "ready"}`` only when every check passed.
Any failure gives 503 with ``{"status": "not_ready"}`` and a
per-check report (``ok``, ``latency_ms``, ``detail``), so an
operator can see *which* dependency is down without guessing.
The checks run together with ``asyncio.gather``: a slow cache
must not delay the database check, and the total probe time is
the slowest check, not the sum. Each check is wrapped in
``asyncio.wait_for`` with its own timeout (1 second here), because
a readiness check without a timeout is worse than no check at
all — a hung dependency would make the probe hang, and the
probe itself becomes the outage. A check that times out is
reported as failed with ``"check timed out after 1.0s"``.

(c) **200 vs 503, and why not 500.** A failed readiness probe
returns 503 Service Unavailable, not 500. The code is the
message: 500 says "something went wrong with this request",
503 says "this instance cannot serve traffic right now, try
another one" — which is precisely what a load balancer does
with it. The per-check detail is what makes the 503 useful
instead of mysterious: the load balancer only needs the code,
but the human on call needs to know it was the cache, not the
database. Liveness, by contrast, never returns 503 from this
module: it is 200 or nothing, because a process that can still
answer "I'm alive" is alive, whatever its dependencies say.

(d) **What a load balancer or Kubernetes should hit.**
Point the load balancer's health check — or the Kubernetes
``readinessProbe`` — at ``/readyz``, and the ``livenessProbe``
at ``/healthz``, never the other way round. A readiness probe
wired as liveness restarts healthy processes during every
dependency blip; a liveness probe wired as readiness keeps
sending traffic to a dead process that will never answer.
Typical Kubernetes config for this app:

    livenessProbe:
      httpGet: { path: /healthz, port: 8000 }
      initialDelaySeconds: 5
      periodSeconds: 10
    readinessProbe:
      httpGet: { path: /readyz, port: 8000 }
      initialDelaySeconds: 5
      periodSeconds: 5
      failureThreshold: 3

``initialDelaySeconds`` matters: the app needs a few seconds
after start before its first readiness check, or Kubernetes
pulls a just-started instance out of rotation before it ever
serves a request. The demo controls under ``/admin`` (fail /
recover / slow a dependency) exist so you can watch the probes
flip live — they are demo-only, not something to ship: in
production the dependency flags live in your real clients, not
in an endpoint. And the in-memory dependency table is the same
honest limitation as the stores in 39 and 40: the *logic* is
production-shaped, the store is not.

Run:
    fastapi dev 41_health_readiness_probes.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /41/healthz, /41/readyz.

Try:
    curl -i http://127.0.0.1:8000/healthz
         -> 200 {"status": "ok", ...} — the process is alive
    curl -i http://127.0.0.1:8000/readyz
         -> 200 {"status": "ready", "checks": {...}} — every dependency healthy
    curl -i -X POST http://127.0.0.1:8000/admin/dependencies/cache/fail
         -> 200, the cache is now "down"
    curl -i http://127.0.0.1:8000/readyz
         -> 503 {"status": "not_ready", "checks": {"cache": {"ok": false, ...}}}
    curl -i http://127.0.0.1:8000/healthz
         -> still 200 — liveness does not care about the cache
    curl -i http://127.0.0.1:8000/items
         -> still 200 — the app keeps serving; only new traffic is steered away
    curl -i -X POST http://127.0.0.1:8000/admin/dependencies/upstream_api/slow
         -> 200, the upstream now takes 5s to answer (probe timeout is 1s)
    curl -i http://127.0.0.1:8000/readyz
         -> 503, upstream_api: "check timed out after 1.0s"
    curl -i -X POST http://127.0.0.1:8000/admin/dependencies/cache/recover
    curl -i -X POST http://127.0.0.1:8000/admin/dependencies/upstream_api/recover
    curl -i http://127.0.0.1:8000/readyz
         -> 200 again — recovery is visible in the probe, no restart needed
    GET  /health  -> same as /healthz   GET  /ready  -> same as /readyz

Try the docs page, then the tests: pytest 41_health_readiness_probes.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="41 — Health and readiness probes")

# The app's dependencies, demo style. Each one has three knobs:
# `available` flips it between healthy and failed, `latency_s`
# simulates a slow dependency, and `timeout_s` is how long the
# readiness probe waits for it before giving up. The timeout is
# per dependency on purpose: a fast local cache deserves a
# shorter leash than a remote API. In a real service these
# settings would not exist — the checks would call your real
# database / cache / upstream clients instead.
DEPENDENCIES: dict[str, dict[str, bool | float]] = {
    "database": {"available": True, "latency_s": 0.0, "timeout_s": 1.0},
    "cache": {"available": True, "latency_s": 0.0, "timeout_s": 1.0},
    "upstream_api": {"available": True, "latency_s": 0.0, "timeout_s": 1.0},
}

# A pristine copy, so tests (and the recover endpoint) can reset
# every dependency to healthy without remembering the defaults.
_DEFAULT_DEPENDENCIES: dict[str, dict[str, bool | float]] = {
    name: dict(settings) for name, settings in DEPENDENCIES.items()
}

# The app's real work — deliberately trivial, so the point stays
# visible: /items keeps answering while /readyz is 503. Readiness
# steers *new* traffic away; it does not shut the process down.
ITEMS = [
    {"id": 1, "name": "Ceramic Vase", "price_cents": 4500},
    {"id": 2, "name": "Stoneware Mug", "price_cents": 2400},
]


async def _probe_dependency(name: str) -> dict:
    """One dependency check: wait out its simulated latency, then
    report healthy or failed. This function never times out on
    its own — the caller wraps it in ``asyncio.wait_for`` — so a
    hung dependency is the caller's problem to bound, not this
    function's to guess at."""
    settings = DEPENDENCIES[name]
    await asyncio.sleep(float(settings["latency_s"]))
    if not settings["available"]:
        return {"ok": False, "detail": f"{name} is unavailable"}
    return {"ok": True, "detail": f"{name} responded"}


async def _check_dependency(name: str) -> dict:
    """One check, timed. Returns a small report with the latency
    in milliseconds — the number you actually watch in
    production, because a dependency that answers in 900ms is
    healthy today and a warning sign tomorrow. A check that
    overruns its timeout is reported as failed with the timeout
    in the detail, and the slow probe is cancelled, so the
    readiness endpoint itself never hangs."""
    settings = DEPENDENCIES[name]
    timeout = float(settings["timeout_s"])
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(_probe_dependency(name), timeout=timeout)
    except TimeoutError:
        return {
            "ok": False,
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "detail": f"check timed out after {timeout}s",
        }
    result["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
    return result


async def _readiness_report() -> tuple[dict, bool]:
    """Run every dependency check at once (``asyncio.gather``,
    not one after another — a slow dependency must not delay
    the others) and summarise: ready only when every check
    passed. The per-check detail stays in the report, so the
    503 names the dependency that failed."""
    results = await asyncio.gather(
        *(_check_dependency(name) for name in DEPENDENCIES)
    )
    checks = dict(zip(DEPENDENCIES, results))
    ready = all(check["ok"] for check in checks.values())
    return {"status": "ready" if ready else "not_ready", "checks": checks}, ready


# ---------------------------------------------------------------------------
# Liveness — /healthz (and /health). Cheap, no I/O, no dependencies.
# ---------------------------------------------------------------------------
@app.get("/healthz")
async def liveness():
    """Liveness: is this process alive? Always 200 when the
    process can answer at all — if it cannot, the probe fails
    by timeout or connection refused, which is the signal a
    restarter needs. Nothing here touches a dependency, so a
    sick database can never make a healthy process look dead."""
    return {"status": "ok", "service": "41-health-readiness-probes"}


@app.get("/health")
async def liveness_alias():
    """``/health`` is the same liveness answer under the shorter
    name some load balancers and teams prefer. One probe, two
    spellings — the behaviour is identical, so pick one and
    use it everywhere."""
    return await liveness()


# ---------------------------------------------------------------------------
# Readiness — /readyz (and /ready). 200 when every dependency is
# healthy, 503 with a per-check report when any of them is not.
# ---------------------------------------------------------------------------
@app.get("/readyz")
async def readiness():
    """Readiness: can this process serve traffic right now? 200
    with ``status: "ready"`` when every dependency check passed,
    503 with ``status: "not_ready"`` and a per-check report when
    any failed. 503, not 500: it means "try another instance",
    which is exactly what a load balancer does with it."""
    report, ready = await _readiness_report()
    return JSONResponse(status_code=200 if ready else 503, content=report)


@app.get("/ready")
async def readiness_alias():
    """``/ready`` is the same readiness answer under the shorter
    name. Same checks, same 200/503 rule, same per-check report."""
    return await readiness()


@app.get("/items")
async def list_items():
    """The app's real work. It keeps answering while /readyz is
    503 — readiness steers new traffic away, it does not shut
    the process down, and in-flight work is unaffected."""
    return {"items": ITEMS}


# ---------------------------------------------------------------------------
# Demo controls — flip a dependency between healthy / failed /
# slow so the probes can be watched live. Demo-only: in a real
# service the dependency state comes from your real clients,
# not from an endpoint that lets anyone break the probe.
# ---------------------------------------------------------------------------
@app.post("/admin/dependencies/{name}/fail")
async def fail_dependency(name: str):
    """Mark a dependency failed: the next /readyz is 503 and
    names it. Unknown dependency: 404, so a typo cannot
    silently do nothing."""
    if name not in DEPENDENCIES:
        return JSONResponse(
            status_code=404, content={"error": f"unknown dependency: {name}"}
        )
    DEPENDENCIES[name]["available"] = False
    return {"dependency": name, "available": False}


@app.post("/admin/dependencies/{name}/recover")
async def recover_dependency(name: str):
    """Mark a dependency healthy again (and clear any simulated
    slowness): the next /readyz is 200, no restart needed.
    Recovery showing up in the probe is the point — a process
    that recovers on its own should never have been restarted."""
    if name not in DEPENDENCIES:
        return JSONResponse(
            status_code=404, content={"error": f"unknown dependency: {name}"}
        )
    DEPENDENCIES[name].update(_DEFAULT_DEPENDENCIES[name])
    return {"dependency": name, "available": True}


@app.post("/admin/dependencies/{name}/slow")
async def slow_dependency(name: str):
    """Make a dependency slow (5s latency, probe timeout 1s):
    the next /readyz is 503 with "check timed out" for it.
    This is the timeout demo — without the timeout the probe
    would hang for 5 seconds instead of failing fast."""
    if name not in DEPENDENCIES:
        return JSONResponse(
            status_code=404, content={"error": f"unknown dependency: {name}"}
        )
    DEPENDENCIES[name]["latency_s"] = 5.0
    return {"dependency": name, "latency_s": 5.0}


# ---------------------------------------------------------------------------
# Tests — run: pytest 41_health_readiness_probes.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset_dependencies():
    """Each test starts with every dependency healthy and fast,
    so a failure staged in one test cannot leak into the next."""
    for name, settings in _DEFAULT_DEPENDENCIES.items():
        DEPENDENCIES[name].update(settings)
    yield
    for name, settings in _DEFAULT_DEPENDENCIES.items():
        DEPENDENCIES[name].update(settings)


def test_liveness_returns_200_with_status_ok():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "41-health-readiness-probes",
    }


def test_liveness_alias_health_matches():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    # Same answer under both spellings — pick one and use it
    # everywhere, but a client using the other still works.
    assert response.json() == client.get("/healthz").json()


def test_readiness_200_when_all_healthy():
    response = client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    # Every dependency reported, each with a latency — the
    # number an operator watches for a dependency going slow.
    assert set(body["checks"]) == {"database", "cache", "upstream_api"}
    for check in body["checks"].values():
        assert check["ok"] is True
        assert isinstance(check["latency_ms"], float)
        assert check["latency_ms"] >= 0
        assert "detail" in check


def test_readiness_alias_ready_matches():
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    # Same answer under both spellings — same checks, same
    # verdict. (Only latency_ms may differ between the two
    # calls, so compare the stable parts, not the timings.)
    other = client.get("/readyz").json()
    assert other["status"] == "ready"
    assert set(other["checks"]) == set(response.json()["checks"])
    for name, check in response.json()["checks"].items():
        assert other["checks"][name]["ok"] == check["ok"]
        assert other["checks"][name]["detail"] == check["detail"]


def test_readiness_503_when_database_down():
    client.post("/admin/dependencies/database/fail")
    response = client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    # The 503 names the failed dependency — the human on call
    # does not have to guess which one it was.
    assert body["checks"]["database"]["ok"] is False
    assert body["checks"]["database"]["detail"] == "database is unavailable"
    # The healthy ones still report healthy.
    assert body["checks"]["cache"]["ok"] is True
    assert body["checks"]["upstream_api"]["ok"] is True


def test_readiness_503_on_slow_dependency_timeout():
    # A dependency that answers in 5s with a 0.05s probe timeout:
    # the probe fails fast instead of hanging for 5 seconds.
    DEPENDENCIES["upstream_api"]["latency_s"] = 5.0
    DEPENDENCIES["upstream_api"]["timeout_s"] = 0.05
    response = client.get("/readyz")
    assert response.status_code == 503
    check = response.json()["checks"]["upstream_api"]
    assert check["ok"] is False
    assert check["detail"] == "check timed out after 0.05s"
    # Failed fast: the probe took ~0.05s, not 5s.
    assert check["latency_ms"] < 1000


def test_liveness_stays_200_while_dependency_down():
    client.post("/admin/dependencies/cache/fail")
    assert client.get("/readyz").status_code == 503
    # Liveness does not care about the cache: the process is
    # alive, so no restart. This is the distinction that stops
    # a database blip turning into a restart storm.
    assert client.get("/healthz").status_code == 200
    assert client.get("/health").status_code == 200


def test_items_still_served_while_not_ready():
    client.post("/admin/dependencies/database/fail")
    assert client.get("/readyz").status_code == 503
    # Readiness steers *new* traffic away; it does not shut the
    # process down, and work already in flight is unaffected.
    response = client.get("/items")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [1, 2]


def test_fail_and_recover_via_admin_endpoints():
    failed = client.post("/admin/dependencies/cache/fail")
    assert failed.status_code == 200
    assert failed.json() == {"dependency": "cache", "available": False}
    assert client.get("/readyz").status_code == 503
    recovered = client.post("/admin/dependencies/cache/recover")
    assert recovered.status_code == 200
    assert recovered.json() == {"dependency": "cache", "available": True}
    # Recovery shows up in the probe with no restart: the
    # process healed itself, which is the whole point of
    # keeping readiness separate from liveness.
    assert client.get("/readyz").status_code == 200
    assert client.get("/readyz").json()["status"] == "ready"


def test_slow_admin_endpoint_triggers_timeout():
    slowed = client.post("/admin/dependencies/upstream_api/slow")
    assert slowed.status_code == 200
    assert slowed.json() == {"dependency": "upstream_api", "latency_s": 5.0}
    # 5s latency against the 1s probe timeout: 503, timed out.
    # The probe itself returns after ~1s, not 5s.
    response = client.get("/readyz")
    assert response.status_code == 503
    check = response.json()["checks"]["upstream_api"]
    assert check["ok"] is False
    assert check["detail"] == "check timed out after 1.0s"
    # And recover clears the slowness too.
    client.post("/admin/dependencies/upstream_api/recover")
    assert client.get("/readyz").status_code == 200


def test_admin_unknown_dependency_404():
    for action in ("fail", "recover", "slow"):
        response = client.post(f"/admin/dependencies/not_a_dep/{action}")
        assert response.status_code == 404
        assert response.json() == {"error": "unknown dependency: not_a_dep"}
    # A typo in the admin call changed nothing: still ready.
    assert client.get("/readyz").status_code == 200
