"""38 — Request id + structured JSON logging middleware: trace one request.

File 15 introduced ``@app.middleware("http")`` and showed a
request id in passing; this file is the logging half of that
idea. When a shop, a clinic, or any service with more than one
moving part goes wrong in production, the question is never "did
something fail" — the error is already in the log. The question
is "which request was it, and what else did that request do".
A request id answers it: one id, attached to the request when it
arrives, echoed back to the caller, and stamped on every log
line that request produces. Grep for the id and you have the
whole story of one request, in order, across endpoints — and
across services, when the id is passed on in the next call.

Three pieces, each doing one job:

- **The id itself.** The client may send ``X-Request-Id`` (a
  load balancer, an API gateway, or the calling service usually
  does); when it does not, the middleware generates a ``uuid4``.
  The id is never validated or rejected — a strange-looking id
  from a caller is still a usable correlation key, and rejecting
  a request for a bad id would break callers for no benefit.
  The same id is echoed back in the response header, so the
  caller can quote it in a bug report ("my order failed, id
  9f2c…") and support can find the exact request.
- **One JSON line per request.** The middleware logs a single
  structured record — method, path, status, duration in
  milliseconds, request id — as one JSON object on one line.
  JSON, not a formatted sentence, because logs are read by
  machines first: a log aggregator can filter on
  ``status_code >= 500`` or group by ``path`` without parsing
  English. One line per request, not one per log call, so the
  request log stays a clean table of what the server did — the
  per-endpoint logs (below) are the detail, this line is the
  index.
- **The id inside endpoint code, via a contextvar.** Middleware
  runs outside the endpoint, so the endpoint cannot see a local
  variable the middleware set. A ``contextvars.ContextVar`` is
  the bridge: the middleware sets it for the duration of the
  request, the endpoint reads it through ``request_logger()``,
  and the value is reset when the request ends. A contextvar —
  not a global, not thread-local storage — because FastAPI runs
  async endpoints on one event loop: a global would leak one
  request's id into the next, and thread-local storage does not
  follow an ``async`` task when it awaits. The contextvar is
  scoped to the current task, so concurrent requests each keep
  their own id. (File 32 has the async-vs-sync background.)

Two things worth knowing:

- **Log the duration, not just the fact.** ``duration_ms`` is
  what turns the request log into a performance tool: sort by
  it and the slow endpoints surface; watch the p95 over a day
  and a regression shows up before users complain. The timer
  uses ``time.perf_counter`` (a monotonic clock — wall-clock
  time can jump backwards when the system clock is corrected,
  and a negative duration in the log is worse than no duration).
- **The log level follows the status.** A 2xx is info, a 4xx is
  a warning (the client asked for something wrong — worth
  noticing, not worth waking anyone), a 5xx is an error. The
  level is part of the record too: an alert on "error-level
  request lines" is a one-line rule in most log systems.

Run:
    fastapi dev 38_request_id_logging.py   # -> http://127.0.0.1:8000/docs

Try:
    GET  /items                            -> list, with an X-Request-Id header echoed back
    GET  /items/2                          -> one item
    GET  /items/99                         -> 404, still logged with its request id
    POST /checkout                         -> logs two lines with the same request id
    curl -H "X-Request-Id: order-123" http://127.0.0.1:8000/items
         -> the response carries X-Request-Id: order-123 back

Try the docs page, then the tests: pytest 38_request_id_logging.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="38 — Request id + structured JSON logging middleware")

# The request id for the request currently being handled, or "-"
# outside a request. A contextvar, not a global: each async task
# (each request) gets its own value, so concurrent requests never
# see each other's id. The middleware sets it; endpoint code
# reads it through request_logger().
REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)

# One logger for the per-request JSON lines. Kept separate from
# the endpoint loggers so a log aggregator can route the request
# table ("request_log") and the application detail ("38.checkout")
# to different places — or the same place, filtered by logger.
request_log = logging.getLogger("request_log")


def request_logger(name: str) -> logging.LoggerAdapter:
    """A logger that stamps every line with the current request id.

    Endpoint code logs through this instead of ``logging`` directly,
    so a line like "checkout started" carries the same id as the
    request line — grep for the id and both lines come back.
    """
    return logging.LoggerAdapter(
        logging.getLogger(name), {"request_id": REQUEST_ID.get()}
    )


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """Attach the request id, time the request, log one JSON line.

    The id comes from the ``X-Request-Id`` header when the caller
    sends one, otherwise a fresh ``uuid4``. The id is set on the
    contextvar for the whole request and reset afterwards, so a
    later request on the same task never inherits it. The response
    echoes the id back in the same header.
    """
    request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
    token = REQUEST_ID.set(request_id)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        # The id is reset even if the endpoint raised — a failed
        # request must not leave its id behind for the next one.
        REQUEST_ID.reset(token)
    duration_ms = round((time.perf_counter() - started) * 1000, 3)
    status_code = response.status_code
    record = {
        "event": "request",
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "status_code": status_code,
        "duration_ms": duration_ms,
    }
    level = (
        logging.ERROR if status_code >= 500
        else logging.WARNING if status_code >= 400
        else logging.INFO
    )
    request_log.log(level, json.dumps(record))
    response.headers["X-Request-Id"] = request_id
    return response


# In-memory items, guide-example style — the endpoints are only
# here so the middleware has something to log about.
ITEMS: list[dict] = [
    {"id": 1, "name": "Stoneware Mug", "price_aud": 24.00},
    {"id": 2, "name": "Linen Tea Towel", "price_aud": 12.00},
    {"id": 3, "name": "Serving Board", "price_aud": 68.00},
]


@app.get("/items")
async def list_items():
    """List the items. The request line is logged by the
    middleware; this endpoint logs nothing — most reads need no
    detail beyond the one request line."""
    return {"items": ITEMS}


@app.get("/items/{item_id}")
async def get_item(item_id: int):
    """One item, or a 404. The 404 is still a logged request line
    (at warning level) with the same request id — a missing item
    is a client mistake worth noticing in the log, not an
    invisible one."""
    for item in ITEMS:
        if item["id"] == item_id:
            return item
    return JSONResponse(status_code=404, content={"error": "item not found"})


@app.post("/checkout")
async def checkout():
    """A write that logs its own detail with the request id.

    Two lines, one id: "checkout started" when the work begins
    and "checkout finished" when it ends. In a real service the
    second line would carry the order id or the payment result;
    the point here is the shape — every line the endpoint writes
    can be tied back to the one request line the middleware
    wrote, by the id they share.
    """
    log = request_logger("38.checkout")
    log.info("checkout started")
    # The real work (charge, reserve stock, write the order)
    # would happen here; the log shape is the same either way.
    log.info("checkout finished")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Tests — run: pytest 38_request_id_logging.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _request_lines(caplog):
    """The middleware's JSON request lines captured by caplog,
    parsed back into dicts — the same shape a log aggregator
    would see."""
    lines = []
    for record in caplog.records:
        if record.name != "request_log":
            continue
        lines.append(json.loads(record.message))
    return lines


def test_supplied_request_id_is_echoed_back(caplog):
    with caplog.at_level(logging.INFO, logger="request_log"):
        response = client.get("/items", headers={"X-Request-Id": "order-123"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "order-123"
    lines = _request_lines(caplog)
    assert len(lines) == 1
    assert lines[0]["request_id"] == "order-123"
    assert lines[0]["method"] == "GET"
    assert lines[0]["path"] == "/items"
    assert lines[0]["status_code"] == 200
    assert lines[0]["duration_ms"] >= 0


def test_request_id_is_generated_when_absent(caplog):
    with caplog.at_level(logging.INFO, logger="request_log"):
        response = client.get("/items")
    assert response.status_code == 200
    generated = response.headers["x-request-id"]
    # A uuid4, not a counter or a timestamp — unguessable, and
    # unique across requests without any shared state.
    assert uuid.UUID(generated).version == 4
    assert _request_lines(caplog)[0]["request_id"] == generated


def test_two_requests_get_different_ids():
    first = client.get("/items").headers["x-request-id"]
    second = client.get("/items").headers["x-request-id"]
    assert first != second


def test_supplied_id_is_preserved_not_replaced():
    response = client.get(
        "/items", headers={"X-Request-Id": "trace-9f2c-abc"}
    )
    assert response.headers["x-request-id"] == "trace-9f2c-abc"


def test_a_404_is_still_logged_with_its_request_id(caplog):
    with caplog.at_level(logging.INFO, logger="request_log"):
        response = client.get("/items/99", headers={"X-Request-Id": "missing-1"})
    assert response.status_code == 404
    assert response.headers["x-request-id"] == "missing-1"
    lines = _request_lines(caplog)
    assert len(lines) == 1
    assert lines[0]["request_id"] == "missing-1"
    assert lines[0]["status_code"] == 404
    assert lines[0]["path"] == "/items/99"


def test_endpoint_logs_carry_the_same_request_id(caplog):
    with caplog.at_level(logging.INFO):
        response = client.post("/checkout", headers={"X-Request-Id": "checkout-7"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "checkout-7"
    endpoint_lines = [
        r for r in caplog.records if r.name == "38.checkout"
    ]
    assert [r.message for r in endpoint_lines] == [
        "checkout started",
        "checkout finished",
    ]
    # Both endpoint lines carry the request id the middleware set.
    assert all(r.request_id == "checkout-7" for r in endpoint_lines)
    # And the middleware's request line carries it too.
    lines = _request_lines(caplog)
    assert len(lines) == 1
    assert lines[0]["request_id"] == "checkout-7"
    assert lines[0]["status_code"] == 200


def test_request_id_does_not_leak_into_the_next_request(caplog):
    client.get("/items", headers={"X-Request-Id": "first-request"})
    with caplog.at_level(logging.INFO, logger="request_log"):
        response = client.get("/items")
    generated = response.headers["x-request-id"]
    assert generated != "first-request"
    assert _request_lines(caplog)[0]["request_id"] == generated
