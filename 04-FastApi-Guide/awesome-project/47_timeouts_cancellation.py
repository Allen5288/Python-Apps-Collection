"""47 — Request timeouts and cancellation.

A request with no deadline can hold a worker, a connection and a
database transaction for as long as the slowest thing it touches
feels like taking. One stuck downstream then queues every request
behind it, and the client gave up long before the server noticed.
A deadline is the fix: every request gets a budget, work that
overruns it is cancelled, and the client gets a prompt, honest
504 instead of a hung socket. This module builds that deadline
as pure-ASGI middleware and shows what cancellation does — and
does not — do to the work underneath.

(a) **One budget, propagated, not restarted.** The middleware
stamps a monotonic deadline into the ASGI scope and enforces it
with ``asyncio.timeout`` around the whole downstream app. Code
that calls a downstream service should spend from the *remaining*
budget (``remaining_ms`` below), never start a fresh full timeout
of its own: three nested 5-second timeouts inside a 5-second
request deadline guarantee the outer one fires first and the inner
error handling never runs. Pick the layers so they nest — client
timeout longest, then load balancer, then this server deadline,
then each downstream call shortest — and leave headroom between
them for serialisation and the trip back. A timeout also does not
make slow code fast; it only stops one slow request from taking
the service with it. The ``X-Request-Timeout-Ms`` header here is
a demo knob, clamped to 50 ms–5 s: in production the deadline is
server policy per route, not something a client may raise.

(b) **Cancellation is cooperative, and must be re-raised.** When
the deadline fires, ``asyncio.timeout`` cancels the task running
the endpoint. The cancellation arrives as ``CancelledError`` at
the next ``await`` — so async code can clean up (roll back,
release a lock, record the abort) in ``except``/``finally``, and
then *must re-raise*: swallowing ``CancelledError`` defeats the
timeout and can hang shutdown. Two hard limits follow. A sync
``def`` endpoint runs in a threadpool and threads cannot be
cancelled at all — the 504 goes out, the thread keeps running to
completion, so blocking work needs its own timeouts at the socket
or driver level. And CPU-bound async code that never awaits never
sees the cancellation until it yields. ``asyncio.shield`` is the
deliberate exception: it protects a short critical section (the
final write of a payment) so the client still gets its 504 on
time while that section finishes in the background — keep a
strong reference to the detached task, or the event loop may
garbage-collect it mid-flight, and use it sparingly, because
shielded work is work your deadline no longer controls.

(c) **504 before headers, silence after.** If the deadline fires
before the response has started, the middleware can still choose
the status: 504 Gateway Timeout with a machine-readable ``code``
(``request_deadline_exceeded`` here, ``downstream_timeout`` when a
downstream call's own budget ran out first — the distinction tells
the client, and your dashboards, whose budget died). 504, not 408:
408 means the *client* was too slow sending its request. But once
``http.response.start`` has been sent — a streaming response
already flowing — the status is on the wire and cannot become a
504. All the middleware can do is cancel the generator and close
the stream early, which is why streams need their own per-chunk
or idle timeouts, and why long work belongs behind the 202 +
polling pattern of module 36 rather than one heroic request.
Retrying after a 504 is only safe for idempotent operations
(module 40): the original may still have committed.

(d) **Client disconnect is the other cancellation source.** When
the client hangs up, continuing to compute its answer is pure
waste — and for expensive work, a denial-of-service gift. Polling
``request.is_disconnected()`` between steps lets an endpoint stop
early, as ``/disconnect-aware`` shows. Two cautions: it consumes
from the ASGI receive channel, so check it only once the request
body has been read (or when there is no body); and there is
nobody left to receive a status code — 499 is a log convention,
not a response anyone sees. Just stop, clean up, and count it.
Health checks are exempt from the deadline here: a probe that
times out because the deadline middleware was slow to say so
tells the load balancer nothing useful (module 41).

Run:
    fastapi dev 47_timeouts_cancellation.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /47/,
    # /47/work, /47/downstream, /47/shielded, /47/stream, /47/stats.

Try:
    curl -i 'http://127.0.0.1:8000/work?delay_ms=100'
         -> 200, header x-timeout-ms: 1000 (the default budget)
    curl -i 'http://127.0.0.1:8000/work?delay_ms=2000'
         -> 504 {"code": "request_deadline_exceeded", ...} after
            ~1s; /stats shows the work was cancelled, not finished
    curl -i -H 'X-Request-Timeout-Ms: 100' \\
         'http://127.0.0.1:8000/work?delay_ms=500'
         -> 504 after ~100ms (demo header, clamped 50-5000)
    curl -i 'http://127.0.0.1:8000/downstream?delay_ms=500&timeout_ms=100'
         -> 504 {"code": "downstream_timeout", ...} — the inner
            budget died first, the endpoint handled it itself
    curl -i -H 'X-Request-Timeout-Ms: 100' \\
         'http://127.0.0.1:8000/shielded?delay_ms=400'
         -> 504 at ~100ms, yet /stats critical_completed still
            increments at ~400ms: shielded work outlives the reply
    curl -i -H 'X-Request-Timeout-Ms: 150' http://127.0.0.1:8000/stream
         -> 200 with the first chunk, then the stream just ends:
            headers were already sent, no 504 is possible
    curl http://127.0.0.1:8000/budget
         -> remaining_ms counting down from the stamped deadline
    curl http://127.0.0.1:8000/stats
         -> started / completed / cancelled / timed_out counters

Try the docs page, then the tests: pytest 47_timeouts_cancellation.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

logger = logging.getLogger(__name__)

app = FastAPI(title="47 — Request timeouts and cancellation")

# Demo deadline policy. In production these numbers are per-route
# server policy; the header exists here so the examples (and the
# tests) can use millisecond budgets instead of real seconds.
DEFAULT_TIMEOUT_MS = 1000
MIN_TIMEOUT_MS = 50
MAX_TIMEOUT_MS = 5000
TIMEOUT_HEADER = "x-request-timeout-ms"
# Probes stay exempt: a health check must answer cheaply even
# when everything else is timing out (see module 41).
EXEMPT_PATHS = {"/health"}

# Counters the examples and tests observe. A real service exports
# these as metrics; here /stats simply returns them.
STATS = {
    "started": 0,
    "completed": 0,
    "cancelled": 0,
    "timed_out": 0,
    "downstream_timeouts": 0,
    "shielded_detached": 0,
    "critical_completed": 0,
    "disconnected": 0,
    "stream_cleanups": 0,
}

# Strong references to shielded tasks that outlive their request.
# Without this set a detached task can be garbage-collected
# mid-flight; the done-callback drops each reference on finish.
BACKGROUND_TASKS: set[asyncio.Task] = set()


def remaining_ms(request: Request) -> float | None:
    """Milliseconds left in this request's budget, or None when
    no deadline was stamped (exempt route, or no middleware).
    Downstream calls should cap their own timeout at this value
    instead of starting a fresh full-length one."""
    deadline = request.scope.get("state", {}).get("deadline_monotonic")
    if deadline is None:
        return None
    return max(0.0, (deadline - time.monotonic()) * 1000)


class DeadlineMiddleware:
    """Pure-ASGI deadline enforcement.

    Pure ASGI (not BaseHTTPMiddleware) so streaming responses,
    background tasks and context variables behave exactly as they
    do without middleware, and so the middleware can see whether
    ``http.response.start`` has already been sent — the fact that
    decides whether a 504 is still possible.
    """

    def __init__(self, app, default_timeout_ms: int = DEFAULT_TIMEOUT_MS):
        self.app = app
        self.default_timeout_ms = default_timeout_ms

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Under the hub this app is mounted at /47, so scope["path"]
        # is /47/health while root_path is /47. Exemptions must
        # compare the route path, or they silently stop matching
        # when mounted (the same trap as module 45).
        root_path = scope.get("root_path", "")
        path = scope["path"]
        route_path = path[len(root_path):] if root_path and path.startswith(root_path) else path
        if route_path in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        raw = headers.get(TIMEOUT_HEADER.encode())
        if raw is None:
            timeout_ms = self.default_timeout_ms
        else:
            try:
                requested = int(raw.decode("latin-1"))
            except (ValueError, UnicodeDecodeError):
                await self._send_json(send, 400, {
                    "code": "invalid_timeout_header",
                    "detail": f"{TIMEOUT_HEADER} must be an integer number of milliseconds.",
                })
                return
            # Clamp, never trust: a client may ask for less time,
            # never for more than the server's ceiling.
            timeout_ms = max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, requested))

        # Stamp the deadline where endpoints can read the
        # remaining budget. monotonic, never wall-clock: NTP steps
        # must not extend or eat a request's budget.
        scope.setdefault("state", {})["deadline_monotonic"] = (
            time.monotonic() + timeout_ms / 1000
        )
        scope["state"]["timeout_ms"] = timeout_ms

        response_started = False

        async def send_with_deadline_header(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                # Tell the client which budget applied, so a 504
                # (or a slow 200) is debuggable from its side too.
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-timeout-ms", str(timeout_ms).encode()),
                    ],
                }
            await send(message)

        try:
            async with asyncio.timeout(timeout_ms / 1000):
                await self.app(scope, receive, send_with_deadline_header)
        except TimeoutError:
            STATS["timed_out"] += 1
            logger.warning(
                "deadline exceeded path=%s timeout_ms=%s started=%s",
                path, timeout_ms, response_started,
            )
            if response_started:
                # Status and headers are already on the wire; a
                # 504 is impossible. Returning closes the stream
                # early — the client sees a truncated body, which
                # is exactly why streams need their own timeouts.
                return
            await self._send_json(send, 504, {
                "code": "request_deadline_exceeded",
                "detail": f"Request did not finish within {timeout_ms} ms.",
                "timeout_ms": timeout_ms,
                "path": path,
            }, extra_headers=[(b"x-timeout-ms", str(timeout_ms).encode())])

    @staticmethod
    async def _send_json(send, status: int, body: dict, extra_headers=()):
        payload = json.dumps(body).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                *extra_headers,
            ],
        })
        await send({"type": "http.response.body", "body": payload})


app.add_middleware(DeadlineMiddleware)


@app.get("/")
async def index():
    return {
        "message": "Request timeouts and cancellation demo",
        "default_timeout_ms": DEFAULT_TIMEOUT_MS,
        "endpoints": [
            "/work?delay_ms=100", "/downstream", "/shielded",
            "/stream", "/disconnect-aware", "/budget", "/stats",
            "/health",
        ],
    }


@app.get("/health")
async def health():
    """Exempt from the deadline: probes answer even under load."""
    return {"status": "ok"}


@app.get("/work")
async def work(delay_ms: int = Query(default=100, ge=0, le=10_000)):
    """Simulated async work. On deadline expiry the sleep is
    cancelled, the cleanup runs, and CancelledError is re-raised
    so asyncio.timeout can convert it into the middleware's 504.
    Swallowing it here would defeat the deadline entirely."""
    STATS["started"] += 1
    try:
        await asyncio.sleep(delay_ms / 1000)
    except asyncio.CancelledError:
        STATS["cancelled"] += 1
        logger.info("work cancelled after deadline delay_ms=%s", delay_ms)
        raise
    STATS["completed"] += 1
    return {"status": "done", "delay_ms": delay_ms}


@app.get("/downstream")
async def downstream(
    request: Request,
    delay_ms: int = Query(default=500, ge=0, le=10_000),
    timeout_ms: int = Query(default=100, ge=1, le=10_000),
):
    """A downstream call with its own, shorter budget. The inner
    timeout is capped by the request's remaining budget, so the
    layers nest instead of racing; when the inner one fires the
    endpoint answers 504 itself, with a code that says whose
    budget died."""
    remaining = remaining_ms(request)
    budget_ms = timeout_ms if remaining is None else min(timeout_ms, remaining)
    try:
        async with asyncio.timeout(budget_ms / 1000):
            await asyncio.sleep(delay_ms / 1000)  # the downstream call
    except TimeoutError:
        STATS["downstream_timeouts"] += 1
        return JSONResponse(
            status_code=504,
            content={
                "code": "downstream_timeout",
                "detail": f"Downstream did not answer within {round(budget_ms)} ms.",
                "timeout_ms": round(budget_ms),
            },
        )
    return {"status": "done", "delay_ms": delay_ms}


async def _critical_section(delay_ms: int):
    """The short write that must not be abandoned halfway."""
    await asyncio.sleep(delay_ms / 1000)
    STATS["critical_completed"] += 1


@app.get("/shielded")
async def shielded(delay_ms: int = Query(default=400, ge=0, le=10_000)):
    """Shielded critical section: if the deadline fires, the
    client still gets its 504 on time, but the critical work
    keeps running to completion in the background. The task is
    kept in BACKGROUND_TASKS so it cannot be collected early."""
    task = asyncio.ensure_future(_critical_section(delay_ms))
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        STATS["shielded_detached"] += 1
        raise
    return {"status": "done", "delay_ms": delay_ms}


@app.get("/stream")
async def stream():
    """Headers go out with the first chunk, so a deadline firing
    mid-stream cannot become a 504 — the generator is cancelled,
    its finally cleanup runs, and the body simply ends early."""
    async def generate():
        try:
            yield "chunk-1\n"
            await asyncio.sleep(10)  # a slow second chunk
            yield "chunk-2\n"
        finally:
            STATS["stream_cleanups"] += 1

    return StreamingResponse(generate(), media_type="text/plain")


class ClientDisconnected(Exception):
    """The client hung up; stop spending work on its answer."""


async def wait_or_disconnect(request: Request, delay_ms: int, poll_ms: int = 10):
    """Sleep in small steps, bailing out as soon as the client is
    gone. is_disconnected() consumes from the receive channel, so
    only poll it once the request body has been read."""
    waited = 0
    while waited < delay_ms:
        if await request.is_disconnected():
            raise ClientDisconnected
        step = min(poll_ms, delay_ms - waited)
        await asyncio.sleep(step / 1000)
        waited += step


@app.get("/disconnect-aware")
async def disconnect_aware(
    request: Request,
    delay_ms: int = Query(default=100, ge=0, le=10_000),
):
    """Expensive work that stops when the client disconnects.
    The 499 body is for logs and tests; a real disconnected
    client never receives it."""
    try:
        await wait_or_disconnect(request, delay_ms)
    except ClientDisconnected:
        STATS["disconnected"] += 1
        return JSONResponse(
            status_code=499,
            content={"code": "client_disconnected", "detail": "Client went away."},
        )
    return {"status": "done", "delay_ms": delay_ms}


@app.get("/budget")
async def budget(request: Request):
    """The remaining budget, read from the stamped deadline —
    what a downstream call should cap its own timeout at."""
    remaining = remaining_ms(request)
    return {
        "timeout_ms": request.scope.get("state", {}).get("timeout_ms"),
        "remaining_ms": None if remaining is None else round(remaining),
    }


@app.get("/stats")
async def stats():
    return dict(STATS)


# ---------------------------------------------------------------------------
# Tests — run: pytest 47_timeouts_cancellation.py -v
# ---------------------------------------------------------------------------
import time as time_module  # noqa: E402

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def reset_stats():
    for key in STATS:
        STATS[key] = 0
    yield


def test_fast_work_succeeds_and_reports_budget():
    response = client.get("/work", params={"delay_ms": 10})
    assert response.status_code == 200
    assert response.json() == {"status": "done", "delay_ms": 10}
    assert response.headers["x-timeout-ms"] == str(DEFAULT_TIMEOUT_MS)
    assert STATS["completed"] == 1
    assert STATS["cancelled"] == 0


def test_slow_work_gets_504_and_is_cancelled_not_completed():
    started = time_module.monotonic()
    response = client.get(
        "/work", params={"delay_ms": 5000},
        headers={"X-Request-Timeout-Ms": "100"},
    )
    elapsed = time_module.monotonic() - started
    assert response.status_code == 504
    body = response.json()
    assert body["code"] == "request_deadline_exceeded"
    assert body["timeout_ms"] == 100
    assert response.headers["x-timeout-ms"] == "100"
    # Answered at the deadline, not after the 5s of work.
    assert elapsed < 2
    # Cancellation reached the endpoint and its cleanup ran.
    assert STATS["cancelled"] == 1
    assert STATS["completed"] == 0
    assert STATS["timed_out"] == 1


def test_timeout_header_is_clamped_to_server_ceiling():
    # Asking for an hour gets the 5s ceiling, shown in the header.
    response = client.get(
        "/work", params={"delay_ms": 10},
        headers={"X-Request-Timeout-Ms": "3600000"},
    )
    assert response.status_code == 200
    assert response.headers["x-timeout-ms"] == str(MAX_TIMEOUT_MS)


def test_invalid_timeout_header_is_400():
    response = client.get(
        "/work", headers={"X-Request-Timeout-Ms": "soon"},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_timeout_header"
    assert STATS["started"] == 0  # rejected before the endpoint


def test_downstream_timeout_has_its_own_code():
    # Inner budget (100ms) dies long before the request deadline.
    response = client.get(
        "/downstream", params={"delay_ms": 5000, "timeout_ms": 100},
    )
    assert response.status_code == 504
    assert response.json()["code"] == "downstream_timeout"
    assert STATS["downstream_timeouts"] == 1
    assert STATS["timed_out"] == 0  # middleware never fired


def test_downstream_within_budget_succeeds():
    response = client.get(
        "/downstream", params={"delay_ms": 10, "timeout_ms": 500},
    )
    assert response.status_code == 200
    assert STATS["downstream_timeouts"] == 0


def test_shielded_work_outlives_the_504():
    # The context manager keeps one event loop alive across calls;
    # without it TestClient closes the loop after each request and
    # the detached task would be cancelled with it. A real server
    # loop, of course, keeps running — that is the point.
    with TestClient(app, raise_server_exceptions=False) as live:
        response = live.get(
            "/shielded", params={"delay_ms": 400},
            headers={"X-Request-Timeout-Ms": "100"},
        )
        assert response.status_code == 504
        assert STATS["shielded_detached"] == 1
        assert STATS["critical_completed"] == 0  # not yet
        # The shielded section keeps running after the reply;
        # poll /stats until it lands.
        deadline = time_module.monotonic() + 3
        while time_module.monotonic() < deadline:
            if live.get("/stats").json()["critical_completed"] == 1:
                break
            time_module.sleep(0.05)
        assert STATS["critical_completed"] == 1


def test_stream_deadline_after_headers_truncates_not_504():
    response = client.get(
        "/stream", headers={"X-Request-Timeout-Ms": "150"},
    )
    # Headers were already sent with chunk-1: status stays 200
    # and the body just ends; chunk-2 never arrives.
    assert response.status_code == 200
    assert "chunk-1" in response.text
    assert "chunk-2" not in response.text
    assert STATS["stream_cleanups"] == 1
    assert STATS["timed_out"] == 1


def test_budget_counts_down_from_stamped_deadline():
    response = client.get(
        "/budget", headers={"X-Request-Timeout-Ms": "2000"},
    )
    body = response.json()
    assert body["timeout_ms"] == 2000
    assert 0 < body["remaining_ms"] <= 2000


def test_health_is_exempt_from_deadline():
    response = client.get(
        "/health", headers={"X-Request-Timeout-Ms": "50"},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "x-timeout-ms" not in response.headers


def test_disconnect_aware_completes_when_client_stays():
    response = client.get("/disconnect-aware", params={"delay_ms": 30})
    assert response.status_code == 200
    assert STATS["disconnected"] == 0


def test_wait_or_disconnect_bails_when_client_gone():
    class FakeRequest:
        async def is_disconnected(self):
            return True

    with pytest.raises(ClientDisconnected):
        asyncio.run(wait_or_disconnect(FakeRequest(), delay_ms=5000))


def test_deadline_and_exemption_work_under_hub_mount():
    # Mounted at /47 the path is /47/work; the deadline must
    # still fire and /47/health must still be exempt — the
    # root_path handling is what makes both true.
    hub = FastAPI()
    hub.mount("/47", app)
    mounted = TestClient(hub, raise_server_exceptions=False)
    slow = mounted.get(
        "/47/work", params={"delay_ms": 5000},
        headers={"X-Request-Timeout-Ms": "100"},
    )
    assert slow.status_code == 504
    assert slow.json()["path"] == "/47/work"
    health = mounted.get("/47/health")
    assert health.status_code == 200
    assert "x-timeout-ms" not in health.headers
