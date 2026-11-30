"""34 — Custom APIRoute: per-request timing and slow-request logging.

A route class is the one place to add behaviour to *every* route
without touching any handler: timing, logging, a request id, a
shared header. Subclass ``APIRoute``, override ``get_route_handler``
to wrap the handler, and point the app's router at the class with
``app.router.route_class = TimedAPIRoute`` — before any route is
defined, because a route keeps the class it was created with.

What it does here: every response carries ``X-Process-Time`` (the
seconds the handler took, so a client — or a dashboard — can see
which endpoints are slow without a separate APM agent), and any
request slower than SLOW_THRESHOLD_SECONDS is logged with its
method, path and duration, so slow endpoints surface in the logs
instead of only in a user's complaint.

Run:
    fastapi dev 34_api_route_timing.py   # -> http://127.0.0.1:8000/docs
    curl -i http://127.0.0.1:8000/items
    curl -i http://127.0.0.1:8000/slow

Try the docs page, then the tests: pytest 34_api_route_timing.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

logger = logging.getLogger("timed-routes")

# A request slower than this is worth a log line. 0.25 s is a
# demo value — set it from the latency budget the API actually
# promises (see the AsyncUserRegisterApi p95 discussion), not from
# a round number.
SLOW_THRESHOLD_SECONDS = 0.25


class TimedAPIRoute(APIRoute):
    """An APIRoute that times every request and logs the slow ones.

    ``get_route_handler`` returns the callable FastAPI runs for the
    route. Wrapping it here — instead of in middleware — keeps the
    timing next to the route: it runs after routing (so the path
    and the handler are known) and it applies per route, so one
    router can have timed routes and another plain ones.
    """

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def timed_handler(request: Request):
            started = time.perf_counter()
            response = await original_handler(request)
            elapsed = time.perf_counter() - started
            # The header is set on the response the handler already
            # built, so the body is untouched — timing never changes
            # what the client receives, only what it can observe.
            response.headers["X-Process-Time"] = f"{elapsed:.6f}"
            if elapsed > SLOW_THRESHOLD_SECONDS:
                logger.warning(
                    "slow request: %s %s took %.3fs (over %.2fs)",
                    request.method,
                    request.url.path,
                    elapsed,
                    SLOW_THRESHOLD_SECONDS,
                )
            return response

        return timed_handler


app = FastAPI(title="34 — Timed routes")
# Set the class BEFORE defining routes. Routes created before this
# line keep the default APIRoute and get no timing — the most
# common mistake with route classes, and a silent one: the app
# still works, the header is just missing on the early routes.
app.router.route_class = TimedAPIRoute


@app.get("/items")
def list_items():
    """A fast endpoint — the header should be a small number."""
    return {"items": [{"id": 1, "name": "Stoneware Mug", "price_aud": 24}]}


@app.get("/slow")
async def slow_endpoint():
    """A deliberately slow endpoint — over the threshold, so it is
    logged as well as timed. asyncio.sleep, not time.sleep: this
    handler is async, and blocking the event loop would stall
    every other request, not just this one (see 32)."""
    await asyncio.sleep(SLOW_THRESHOLD_SECONDS + 0.1)
    return {"status": "finally here"}


@app.get("/boom")
def boom():
    """An endpoint that fails — the timing wrapper only sees
    responses, not exceptions: an unhandled exception never
    reaches timed_handler's return, so a failing route gets no
    X-Process-Time header. That is honest (there is no response
    to time), but it means the header cannot be used to count
    failures — use the error handler (see 10) for that."""
    raise ValueError("something broke")


# ---------------------------------------------------------------------------
# Tests — run: pytest 34_api_route_timing.py -v
# ---------------------------------------------------------------------------
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def test_every_response_carries_a_timing_header():
    response = client.get("/items")
    assert response.status_code == 200
    assert "x-process-time" in response.headers
    elapsed = float(response.headers["x-process-time"])
    assert elapsed >= 0


def test_slow_endpoint_reports_a_slow_time():
    response = client.get("/slow")
    assert response.status_code == 200
    elapsed = float(response.headers["x-process-time"])
    assert elapsed >= SLOW_THRESHOLD_SECONDS


def test_timing_does_not_change_the_body():
    response = client.get("/items")
    assert response.json() == {
        "items": [{"id": 1, "name": "Stoneware Mug", "price_aud": 24}]
    }


def test_failing_route_has_no_timing_header():
    response = client.get("/boom")
    assert response.status_code == 500
    assert "x-process-time" not in response.headers


def test_slow_request_is_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="timed-routes"):
        client.get("/slow")
    assert any("slow request: GET /slow" in record.message for record in caplog.records)
