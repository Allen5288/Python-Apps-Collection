"""43 — Streaming responses: NDJSON streams, cleanup, disconnects, backpressure.

A normal endpoint builds its whole answer, then sends it. A streaming
endpoint sends the answer piece by piece, as each piece is produced —
the client can start reading before the server has finished
generating. That is the difference between "here are 10,000 rows"
(one big JSON list, buffered in full on both sides) and "here are
10,000 rows, one per line" (NDJSON: each line parsed as it arrives,
memory flat on both sides). This module is about the mechanics of
streaming itself — 19 already streams JSON Lines and 37 already
streams a CSV download; here the stream is the subject, not the
format.

(a) **NDJSON: one JSON object per line.** ``/events`` returns a
``StreamingResponse`` over an async generator that yields one line
at a time: ``{"seq": 1, "sku": "SKU-0001", ...}\\n``. The media
type is ``application/x-ndjson`` so a client knows to split on
newlines instead of parsing one big document. Nothing is ever
collected into a list — the generator produces record ``n`` only
when the transport is ready to send it, so a 1,000-record stream
holds one record in memory at a time. Compare with returning a
``list[Event]``: FastAPI would serialise the whole list before
sending a byte, and the client would wait for the last record
before seeing the first. NDJSON is the shape to reach for when
the answer is a sequence — export rows, log tails, progress
updates — and either side would rather process it incrementally.

(b) **A slow generator must clean up when the client goes away.**
``/events/slow`` yields one record every 50 ms, and the generator
is wrapped in ``try/finally``: whatever happens — the stream
finishes, the client disconnects, or the server cancels the task —
the ``finally`` block records the outcome in ``CLEANUP_LOG``. Two
mechanisms make that work, and they cover different runtimes.
First, the generator polls ``await request.is_disconnected()``
before each record. That call is cheap and non-blocking in current
Starlette (it returns immediately when no disconnect message is
waiting), so it is safe to call in a tight loop — and it is the
only way to notice a gone client *between* sends. Second, if the
server cancels the streaming task (uvicorn does this on
disconnect), the ``await asyncio.sleep(...)`` raises
``CancelledError``; the generator catches it, records
``"client-gone"``, and re-raises. Put real cleanup in that
``finally``: close the database cursor, the file handle, the
temporary file. A generator that opens a resource and never
closes it on disconnect leaks one resource per abandoned stream,
and abandoned streams are exactly what slow endpoints attract.
``GET /cleanup-log`` exposes the log so the disconnect is visible
without reading test output: start a slow stream, stop it with
Ctrl-C, then read the log.

(c) **A file-download stream is the same shape with a header.**
``/download/events.jsonl`` streams the same NDJSON, but with
``Content-Disposition: attachment; filename="events.jsonl"``, so
the browser saves it instead of displaying it. The one rule from
37 still applies: validate *before* streaming starts. Once the
first chunk is sent the status code and headers are fixed, so a
``count`` over the cap is a 422 up front, never a half-downloaded
file that turns out to be an error. The download and the live
stream share one generator (``_event_stream``) — the difference
between "watch it arrive" and "save it to disk" is a header, not
a second implementation.

(d) **Bound the stream, and let backpressure do its job.**
``count`` is capped at 1,000 by ``Query(le=MAX_EVENTS)`` before
any generation happens — an unbounded stream is a denial of
service the caller gives themselves, and the cap is enforced
before streaming starts, not after 100,000 records. Backpressure
is the other half: ``StreamingResponse`` awaits the transport
after each chunk, so the generator only produces as fast as the
client reads. Production is demand-driven — a slow client pauses
generation automatically, with no queue growing in between. Two
things defeat that: building the whole answer in a list first
(the buffer you were trying to avoid), and doing expensive work
per item without checking ``is_disconnected()`` (generating
records nobody is reading). A sync generator also works — Starlette
runs it in a threadpool, so it never blocks the event loop — but
an async generator like the ones here is the natural fit when
generation itself awaits (a database cursor, another service).

Run:
    fastapi dev 43_streaming_responses.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /43/events,
    # /43/events/slow, /43/download/events.jsonl, /43/limits.

Try:
    curl -N http://127.0.0.1:8000/events?count=5
         -> five NDJSON lines, {"seq": 1, ...} through {"seq": 5, ...}
    curl -N http://127.0.0.1:8000/events/slow?count=5
         -> the same five lines, one every ~50 ms — watch them arrive
    curl -N http://127.0.0.1:8000/events/slow?count=1000 --max-time 1
         -> Ctrl-C / timeout after ~1 s, then:
    curl http://127.0.0.1:8000/cleanup-log
         -> {"entries": [{"endpoint": "/events/slow", "outcome": "client-gone", ...}]}
            — the generator noticed the disconnect and cleaned up
    curl -i http://127.0.0.1:8000/download/events.jsonl?count=3
         -> 200, Content-Disposition: attachment; filename="events.jsonl",
            three NDJSON lines in the body
    curl http://127.0.0.1:8000/events?count=1001
         -> 422 — the cap is enforced before streaming starts
    curl http://127.0.0.1:8000/limits
         -> 200 {"max_events": 1000, "default_events": 10, ...}

Try the docs page, then the tests: pytest 43_streaming_responses.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI, Query, Request
from fastapi.responses import StreamingResponse

app = FastAPI(title="43 — Streaming responses")

# Bounds (constants, not env vars: they describe what each
# endpoint accepts, so changing one is changing the API).
MAX_EVENTS = 1000  # /events, /events/slow, /download: hard cap per stream
DEFAULT_EVENTS = 10  # /events with no ?count=
SLOW_DEFAULT_EVENTS = 20  # /events/slow with no ?count=
SLOW_DELAY_SECONDS = 0.05  # pause between records on /events/slow
DOWNLOAD_DEFAULT_EVENTS = 100  # /download/events.jsonl with no ?count=

# In-memory record of what the slow generator did, so the
# disconnect cleanup is observable live via GET /cleanup-log
# (and asserted in the tests). One entry per finished stream:
# {"endpoint": "/events/slow", "outcome": "finished" |
# "client-gone", "sent": <records yielded>}.
CLEANUP_LOG: list[dict] = []


def _event(n: int) -> dict:
    """One generated record: deterministic, so the tests can
    assert the first and last line exactly."""
    return {"seq": n, "sku": f"SKU-{n:04d}", "qty": n % 5 + 1, "price_cents": 100 * n}


def _ndjson_line(n: int) -> str:
    return json.dumps(_event(n)) + "\n"


async def _event_stream(count: int):
    """Yield `count` NDJSON lines, one at a time. Nothing is
    collected into a list: the next record is produced only when
    the transport asks for it, so memory stays flat no matter
    how large `count` is (up to the MAX_EVENTS cap)."""
    for n in range(1, count + 1):
        yield _ndjson_line(n)


async def _slow_event_stream(request: Request, count: int):
    """The same stream, one record every SLOW_DELAY_SECONDS, with
    cleanup. The `try/finally` runs on every exit path: the
    stream finishes, the client disconnects (noticed by the
    `is_disconnected()` poll, which is non-blocking in current
    Starlette), or the server cancels the streaming task (the
    `CancelledError` from the sleep is recorded and re-raised).
    Real cleanup — close the cursor, the file, the temp file —
    belongs in that `finally`, not after the loop."""
    sent = 0
    outcome = "finished"
    try:
        for n in range(1, count + 1):
            # Cheap, non-blocking poll: if the client is already
            # gone, stop generating instead of producing records
            # nobody will read.
            if await request.is_disconnected():
                outcome = "client-gone"
                break
            await asyncio.sleep(SLOW_DELAY_SECONDS)
            yield _ndjson_line(n)
            sent += 1
    except asyncio.CancelledError:
        # uvicorn cancels the streaming task on disconnect; the
        # sleep above is where the cancellation lands.
        outcome = "client-gone"
        raise
    finally:
        CLEANUP_LOG.append(
            {"endpoint": "/events/slow", "outcome": outcome, "sent": sent}
        )


@app.get("/events")
async def stream_events(
    count: int = Query(default=DEFAULT_EVENTS, ge=1, le=MAX_EVENTS),
):
    """Stream `count` generated records as NDJSON. `count` is
    validated (1..1000) before streaming starts — after the
    first chunk the status code can no longer change, so a bad
    count must be a 422 up front, not an error mid-stream."""
    return StreamingResponse(_event_stream(count), media_type="application/x-ndjson")


@app.get("/events/slow")
async def stream_events_slow(
    request: Request,
    count: int = Query(default=SLOW_DEFAULT_EVENTS, ge=1, le=MAX_EVENTS),
):
    """The slow stream: one record every 50 ms, so the streaming
    itself is visible — and so a client that disconnects early
    leaves a "client-gone" entry in the cleanup log. Pass the
    request in so the generator can poll `is_disconnected()`."""
    return StreamingResponse(
        _slow_event_stream(request, count), media_type="application/x-ndjson"
    )


@app.get("/download/events.jsonl")
async def download_events(
    count: int = Query(default=DOWNLOAD_DEFAULT_EVENTS, ge=1, le=MAX_EVENTS),
):
    """The same NDJSON as a file download: the only difference
    from /events is the Content-Disposition header, which tells
    the browser to save it as events.jsonl instead of showing it.
    Same cap, same up-front validation."""
    return StreamingResponse(
        _event_stream(count),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="events.jsonl"'},
    )


@app.get("/cleanup-log")
async def cleanup_log():
    """What the slow generator did: one entry per finished
    stream, so a disconnect is observable without reading test
    output — start a slow stream, stop it, then read this."""
    return {"entries": CLEANUP_LOG}


@app.get("/limits")
async def limits():
    """Report the configured bounds, so a client can check what
    it is allowed to ask for before it asks."""
    return {
        "max_events": MAX_EVENTS,
        "default_events": DEFAULT_EVENTS,
        "slow_default_events": SLOW_DEFAULT_EVENTS,
        "slow_delay_seconds": SLOW_DELAY_SECONDS,
        "download_default_events": DOWNLOAD_DEFAULT_EVENTS,
        "media_type": "application/x-ndjson",
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 43_streaming_responses.py -v
# ---------------------------------------------------------------------------
import time  # noqa: E402

import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _read_ndjson(response):
    """Parse a streamed NDJSON body back into a list of dicts —
    the same split-on-newlines a real client does, so a missing
    trailing newline or a malformed line shows up here."""
    assert response.status_code == 200
    assert "application/x-ndjson" in response.headers["content-type"]
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_events_returns_ndjson_in_order():
    rows = _read_ndjson(client.get("/events?count=5"))
    assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5]
    assert rows[0] == {"seq": 1, "sku": "SKU-0001", "qty": 2, "price_cents": 100}
    assert rows[-1] == {"seq": 5, "sku": "SKU-0005", "qty": 1, "price_cents": 500}


def test_events_defaults_to_ten_records():
    rows = _read_ndjson(client.get("/events"))
    assert len(rows) == DEFAULT_EVENTS
    assert rows[-1]["seq"] == DEFAULT_EVENTS


def test_events_bounds_count_up_front():
    # The cap is enforced before streaming starts: a bad count
    # is a 422 with no body streamed, never an error mid-stream.
    assert client.get("/events?count=0").status_code == 422
    assert client.get("/events?count=1001").status_code == 422
    assert client.get("/events?count=1000").status_code == 200


def test_events_streams_chunk_by_chunk():
    # client.stream reads the body as it arrives, so the chunk
    # boundaries are visible instead of one buffered string.
    with client.stream("GET", "/events?count=5") as response:
        assert response.status_code == 200
        text = "".join(chunk for chunk in response.iter_text())
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert [row["seq"] for row in rows] == [1, 2, 3, 4, 5]


def test_slow_stream_finishes_and_logs_cleanup():
    CLEANUP_LOG.clear()
    rows = _read_ndjson(client.get("/events/slow?count=3"))
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert CLEANUP_LOG == [
        {"endpoint": "/events/slow", "outcome": "finished", "sent": 3}
    ]


def test_slow_stream_disconnect_cancels_generator():
    # Read two lines, then close the stream: the generator must
    # notice the disconnect and run its cleanup instead of
    # generating the other 98 records. The disconnect is
    # delivered to the app on another thread, so poll the log
    # briefly instead of asserting immediately.
    CLEANUP_LOG.clear()
    with client.stream("GET", "/events/slow?count=100") as response:
        assert response.status_code == 200
        lines = []
        for line in response.iter_lines():
            if line.strip():
                lines.append(json.loads(line))
            if len(lines) == 2:
                break
    assert [row["seq"] for row in lines] == [1, 2]
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if CLEANUP_LOG and CLEANUP_LOG[-1]["outcome"] == "client-gone":
            break
        time.sleep(0.05)
    assert CLEANUP_LOG, "slow generator never ran its cleanup after disconnect"
    assert CLEANUP_LOG[-1]["endpoint"] == "/events/slow"
    assert CLEANUP_LOG[-1]["outcome"] == "client-gone"
    assert CLEANUP_LOG[-1]["sent"] == 2  # only the two lines read


def test_download_sets_attachment_disposition():
    response = client.get("/download/events.jsonl?count=3")
    assert response.headers["content-disposition"] == (
        'attachment; filename="events.jsonl"'
    )
    rows = _read_ndjson(response)
    assert [row["seq"] for row in rows] == [1, 2, 3]


def test_download_bounds_count_up_front():
    assert client.get("/download/events.jsonl?count=0").status_code == 422
    assert client.get("/download/events.jsonl?count=1001").status_code == 422


def test_cleanup_log_endpoint_reports_finished_streams():
    CLEANUP_LOG.clear()
    _read_ndjson(client.get("/events/slow?count=2"))
    response = client.get("/cleanup-log")
    assert response.status_code == 200
    assert response.json() == {
        "entries": [{"endpoint": "/events/slow", "outcome": "finished", "sent": 2}]
    }


def test_limits_reports_config():
    response = client.get("/limits")
    assert response.status_code == 200
    assert response.json() == {
        "max_events": MAX_EVENTS,
        "default_events": DEFAULT_EVENTS,
        "slow_default_events": SLOW_DEFAULT_EVENTS,
        "slow_delay_seconds": SLOW_DELAY_SECONDS,
        "download_default_events": DOWNLOAD_DEFAULT_EVENTS,
        "media_type": "application/x-ndjson",
    }
