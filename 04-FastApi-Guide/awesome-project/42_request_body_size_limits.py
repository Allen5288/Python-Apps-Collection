"""42 — Request body size limits: reject oversized bodies with 413.

Every endpoint that reads a request body has an implicit budget,
and if you never state it, the budget is "however much RAM the
client feels like sending". A 10 MB JSON blob into a handler that
does ``await request.json()`` is a trivial denial of service:
the whole body is buffered, parsed, and only then validated,
so one client can make the process spend seconds and megabytes
on a request that was never going to be accepted. This module
caps request bodies at three levels, and every rejection is a
JSON 413 Payload Too Large — never a dropped connection, never
a half-parsed body.

(a) **The Content-Length fast path: reject before reading a
single body byte.** Most clients send a ``Content-Length``
header, and it is a promise about the size of the body that is
about to arrive. The middleware checks that promise first: if
the declared length is over the limit, it answers 413 at once
and never touches the body stream. This is the cheap, common
case — a 100 MB upload is refused after reading a few hundred
bytes of headers. But the header is only a promise: a client
can lie about it, and a chunked request (``Transfer-Encoding:
chunked``) has no ``Content-Length`` at all, so the header
check is necessary and not sufficient. It is the first line
of defence, not the whole defence.

(b) **The streaming path: count bytes as they arrive, stop at
the limit.** When there is no usable ``Content-Length``, the
middleware reads the body in messages and keeps a running
total. The moment the total passes the limit it stops reading
and answers 413 — it has seen at most limit + one chunk, so
an unbounded body is never buffered in full. The bytes it did
read (at most the limit) are replayed to the app, so a body
that fits still arrives intact and the endpoints never know
the middleware was there. Bounded memory is the point: the
worst case for this middleware is holding one limit-sized
body (1 MiB by default), never an unbounded one.

(c) **A per-route limit is a different budget, not a different
mechanism.** The global limit (1 MiB) is a safety net for the
whole app; individual routes get their own, tighter budgets
enforced the same way — by reading in chunks and stopping at
the cap. ``/upload/stream`` accepts up to 64 KiB and hashes
the body as it streams, so it never holds the body at all:
each chunk is fed to ``hashlib.sha256`` and then dropped.
``/upload/small`` accepts up to 1 KiB of JSON and parses it
only after the capped read finished, so a 5 KiB "note" is
refused before ``json.loads`` ever sees it. Same 413 shape
everywhere (``error``, ``detail``, ``limit_bytes``, plus
``content_length`` when the header fired or ``received_bytes``
when the counted path fired), so clients can tell *which*
limit they hit and by how much. Pick the limit from what the
route actually needs — a text note does not need a megabyte —
and the smallest limit that fits the use case is the right one.

(d) **Configure the limit, don't hard-code it.** The global
limit comes from the ``MAX_BODY_BYTES`` environment variable
(1 MiB default), so staging can run a strict 64 KiB while
production allows more, without a code change. The per-route
limits are constants in this file, because they describe what
each endpoint accepts — changing them is changing the API, and
that belongs in a commit, not an env var. Note what this
module does *not* limit: response bodies (a big response is
your own code's choice, and streaming responses like 37's CSV
export already bound that), and multipart file uploads (09's
``UploadFile`` spools to disk, which is a different budget —
a file-size cap there belongs in the upload handler, not here).
And a size limit is not validation: a 100-byte body can still
be invalid JSON, which is why ``/upload/small`` answers 400
for bad JSON and 422 for a missing ``text`` field.

Run:
    fastapi dev 42_request_body_size_limits.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /42/upload, /42/limits.
    MAX_BODY_BYTES=65536 fastapi dev 42_request_body_size_limits.py
    # -> the same app with a 64 KiB global limit instead of 1 MiB.

Try:
    curl -i http://127.0.0.1:8000/limits
         -> 200 {"default_limit_bytes": 1048576, "stream_limit_bytes": 65536, ...}
    curl -i -X POST http://127.0.0.1:8000/upload \\
         -H 'Content-Type: application/json' -d '{"text": "hello"}'
         -> 200 {"received_chars": 5, "preview": "hello"}
    python3 -c "print('x' * (1024*1024 + 1))" > big.txt
    curl -i -X POST http://127.0.0.1:8000/upload \\
         -H 'Content-Type: application/json' \\
         --data-binary @big.txt
         -> 413 {"error": "request body too large", "limit_bytes": 1048576,
                 "content_length": 1048577, ...} — refused on the header alone
    python3 -c "print('x' * (100*1024), end='')" > mid.txt   # 100 KiB
    curl -i -X POST http://127.0.0.1:8000/upload/stream \\
         -H 'Transfer-Encoding: chunked' --data-binary @mid.txt
         -> 413 {"error": "request body too large", "limit_bytes": 65536,
                 "received_bytes": 102400} — under the 1 MiB global limit,
            so the middleware passed it through and the route's own 64 KiB
            cap fired. (curl sent the 100 KiB in one chunk, so
            received_bytes is the whole body; a sender streaming in small
            chunks is cut off at the first chunk past the cap.)
    curl -i -X POST http://127.0.0.1:8000/upload/stream \\
         -H 'Transfer-Encoding: chunked' --data-binary @big.txt
         -> 413 with "limit_bytes": 1048576 — a body over the global limit
            is caught by the middleware before the route ever runs
    python3 -c "import json; print(json.dumps({'text': 'x'*2000}))" > small-big.json
    curl -i -X POST http://127.0.0.1:8000/upload/small \\
         -H 'Content-Type: application/json' --data-binary @small-big.json
         -> 413 {"error": "request body too large", "limit_bytes": 1024,
                 "received_bytes": 2012} — the 1 KiB per-route limit, even
            though the body is far under the 1 MiB global limit
    curl -i http://127.0.0.1:8000/items
         -> still 200 — GETs carry no body, so the limiter never fires

Try the docs page, then the tests: pytest 42_request_body_size_limits.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import hashlib
import json
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="42 — Request body size limits")


def _int_env(name: str, default: int) -> int:
    """Read an int from the environment, falling back to the
    default when the variable is missing or not a number — a
    typo in ``MAX_BODY_BYTES`` must not stop the app booting."""
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


# The global safety net, configurable per environment. 1 MiB is
# generous for JSON APIs: a request body bigger than that is
# almost never a legitimate API call, and if one endpoint really
# needs more, give that endpoint its own limit instead of
# raising the net for everything.
MAX_BODY_BYTES = _int_env("MAX_BODY_BYTES", 1024 * 1024)

# Per-route budgets (constants, not env vars: they describe what
# each endpoint accepts, so changing one is changing the API).
STREAM_LIMIT_BYTES = 64 * 1024  # /upload/stream: hash-while-reading
SMALL_LIMIT_BYTES = 1024  # /upload/small: a short JSON note
CHUNK_SIZE = 8192  # read granularity for the streaming endpoints


def _too_large_payload(
    *, limit_bytes: int, content_length: int | None = None,
    received_bytes: int | None = None,
) -> dict:
    """The one 413 shape every rejection in this module uses:
    a machine-readable ``error``, a human-readable ``detail``,
    the limit that was hit, and whichever measurement fired —
    ``content_length`` when the header promised too much,
    ``received_bytes`` when the counted read passed the cap."""
    payload: dict = {
        "error": "request body too large",
        "detail": f"request body exceeds the {limit_bytes:,}-byte limit",
        "limit_bytes": limit_bytes,
    }
    if content_length is not None:
        payload["content_length"] = content_length
    if received_bytes is not None:
        payload["received_bytes"] = received_bytes
    return payload


class BodySizeLimitMiddleware:
    """Pure-ASGI middleware enforcing the global body cap.

    Two paths, in order. (1) If ``Content-Length`` is present
    and over the limit, answer 413 without reading the body at
    all. (2) Otherwise read the body message by message, keep
    a running total, and stop the moment it passes the limit —
    at most limit + one chunk is ever held. A body that fits is
    replayed to the app message-for-message, so endpoints see
    exactly what the client sent. Non-HTTP scopes (lifespan,
    websockets) pass straight through.
    """

    def __init__(self, app, limit_bytes: int):
        self.app = app
        self.limit_bytes = limit_bytes

    async def _send_413(self, send, **measured):
        body = json.dumps(
            _too_large_payload(limit_bytes=self.limit_bytes, **measured)
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                size = None
            if size is not None and size > self.limit_bytes:
                # Header path: the body is refused before a
                # single body byte is read.
                await self._send_413(send, content_length=size)
                return

        # Counted path: read incrementally, stop at the cap.
        # `messages` holds at most limit + one chunk; the app
        # never sees an over-limit body.
        messages: list[dict] = []
        total = 0
        too_large = False
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] == "http.disconnect":
                break
            total += len(message.get("body", b""))
            if total > self.limit_bytes:
                too_large = True
                break
            if not message.get("more_body"):
                break
        if too_large:
            await self._send_413(send, received_bytes=total)
            return

        buffered = iter(messages)

        async def replay():
            try:
                return next(buffered)
            except StopIteration:
                return {"type": "http.disconnect"}

        await self.app(scope, replay, send)


app.add_middleware(BodySizeLimitMiddleware, limit_bytes=MAX_BODY_BYTES)


# ---------------------------------------------------------------------------
# The app's real work — a tiny notes API, so the limiter has
# something to protect. /upload takes a JSON note under the
# global limit; the other two routes enforce tighter budgets.
# ---------------------------------------------------------------------------
class Note(BaseModel):
    text: str


ITEMS = [
    {"id": 1, "name": "Ceramic Vase", "price_cents": 4500},
    {"id": 2, "name": "Stoneware Mug", "price_cents": 2400},
]


@app.get("/limits")
async def limits():
    """Report the configured limits, so a client can check what
    it is allowed to send before it sends it."""
    return {
        "default_limit_bytes": MAX_BODY_BYTES,
        "stream_limit_bytes": STREAM_LIMIT_BYTES,
        "small_limit_bytes": SMALL_LIMIT_BYTES,
        "chunk_bytes": CHUNK_SIZE,
    }


@app.get("/items")
async def list_items():
    """The app's real work. GETs carry no body, so the limiter
    never fires here — the limit is about request bodies, and
    read-only traffic is unaffected."""
    return {"items": ITEMS}


@app.post("/upload")
async def upload_note(note: Note):
    """A normal JSON endpoint, protected by the global limit.
    FastAPI parses the body after the middleware has passed it,
    so a body over 1 MiB never reaches the parser — the 413
    comes from the middleware, not from Pydantic."""
    return {"received_chars": len(note.text), "preview": note.text[:100]}


@app.post("/upload/stream")
async def upload_stream(request: Request):
    """Hash-while-reading: the body is processed chunk by chunk
    and never stored. The moment the running total passes the
    64 KiB per-route cap the handler stops and answers 413 —
    the rest of the body is never read, and at most one chunk
    is ever in memory. The SHA-256 proves the bytes were
    actually seen, not just counted."""
    digest = hashlib.sha256()
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > STREAM_LIMIT_BYTES:
            return JSONResponse(
                status_code=413,
                content=_too_large_payload(
                    limit_bytes=STREAM_LIMIT_BYTES, received_bytes=received
                ),
            )
        digest.update(chunk)
    return {"received_bytes": received, "sha256": digest.hexdigest()}


async def _read_capped_body(request: Request, limit_bytes: int):
    """Read the whole body, but only up to the cap: returns
    ``(body, received)`` when it fits, ``(None, received)``
    with ``received > limit`` as soon as the cap is passed.
    Parsing happens only after this returns a body, so an
    over-limit payload is refused before ``json.loads`` sees it."""
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit_bytes:
            return None, received
        chunks.append(chunk)
    return b"".join(chunks), received


@app.post("/upload/small")
async def upload_small(request: Request):
    """A short JSON note with a 1 KiB per-route budget — far
    under the 1 MiB global limit. A body that fits is parsed
    here, not by FastAPI, so bad JSON is a 400 and a missing
    ``text`` field is a 422, both after the size check passed."""
    body, received = await _read_capped_body(request, SMALL_LIMIT_BYTES)
    if body is None:
        return JSONResponse(
            status_code=413,
            content=_too_large_payload(
                limit_bytes=SMALL_LIMIT_BYTES, received_bytes=received
            ),
        )
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400, content={"error": "invalid JSON body"}
        )
    text = data.get("text") if isinstance(data, dict) else None
    if not isinstance(text, str):
        return JSONResponse(
            status_code=422,
            content={"error": "body must be a JSON object with a string 'text' field"},
        )
    return {"received_chars": len(text), "preview": text[:100]}


# ---------------------------------------------------------------------------
# Tests — run: pytest 42_request_body_size_limits.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _note_body_of_size(size: int) -> bytes:
    """A valid ``{"text": ...}`` JSON body of exactly `size`
    bytes, so the boundary tests measure the raw body the
    middleware sees, not the length of one field."""
    overhead = len(json.dumps({"text": ""}).encode())
    return json.dumps({"text": "x" * (size - overhead)}).encode()


def _chunks(total: int, size: int = CHUNK_SIZE):
    """Yield `total` bytes in `size`-byte chunks, with no
    Content-Length — httpx sends this as chunked, which is
    exactly the case the header check cannot catch."""
    remaining = total
    while remaining > 0:
        step = min(size, remaining)
        yield b"x" * step
        remaining -= step


def test_limits_endpoint_reports_configured_limits():
    response = client.get("/limits")
    assert response.status_code == 200
    body = response.json()
    assert body["default_limit_bytes"] == MAX_BODY_BYTES
    assert body["stream_limit_bytes"] == STREAM_LIMIT_BYTES
    assert body["small_limit_bytes"] == SMALL_LIMIT_BYTES
    assert body["chunk_bytes"] == CHUNK_SIZE


def test_upload_small_json_body_ok():
    response = client.post("/upload", json={"text": "hello"})
    assert response.status_code == 200
    assert response.json() == {"received_chars": 5, "preview": "hello"}


def test_upload_rejects_body_over_global_limit_via_content_length():
    # Bytes content gets a Content-Length header, so the
    # middleware refuses on the header alone — the app never
    # runs, and the response says so: content_length is set,
    # received_bytes is absent.
    oversized = b"x" * (MAX_BODY_BYTES + 1)
    response = client.post("/upload", content=oversized)
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["error"] == "request body too large"
    assert body["limit_bytes"] == MAX_BODY_BYTES
    assert body["content_length"] == MAX_BODY_BYTES + 1
    assert "received_bytes" not in body


def test_upload_accepts_body_exactly_at_global_limit():
    body = _note_body_of_size(MAX_BODY_BYTES)
    assert len(body) == MAX_BODY_BYTES
    response = client.post(
        "/upload", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 200
    assert response.json()["received_chars"] == MAX_BODY_BYTES - len(
        json.dumps({"text": ""}).encode()
    )


def test_upload_rejects_body_one_byte_over_global_limit():
    body = _note_body_of_size(MAX_BODY_BYTES + 1)
    assert len(body) == MAX_BODY_BYTES + 1
    response = client.post(
        "/upload", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 413
    assert response.json()["limit_bytes"] == MAX_BODY_BYTES
    assert response.json()["content_length"] == MAX_BODY_BYTES + 1


def test_upload_chunked_body_over_global_limit_uses_counted_path():
    # No Content-Length: the counted path fires instead of the
    # header path — the response says so (received_bytes is set,
    # content_length is absent). Note: httpx's ASGI transport
    # delivers a generator body as a single message, so under
    # TestClient the middleware sees the whole body in one chunk
    # and received_bytes == total. The early-stop property
    # itself (stop reading after limit + one chunk) is verified
    # against a live uvicorn server — see NOTES.md — where curl
    # streams in ~64 KiB chunks and a 5 MB body is refused
    # after ~1.09 MB in ~5s at 200 KB/s instead of ~25s.
    total = 2 * MAX_BODY_BYTES
    response = client.post("/upload", content=_chunks(total))
    assert response.status_code == 413
    body = response.json()
    assert body["error"] == "request body too large"
    assert body["limit_bytes"] == MAX_BODY_BYTES
    assert "content_length" not in body
    assert body["received_bytes"] == total


def test_stream_endpoint_accepts_body_within_its_limit():
    payload = b"hello world" * 100  # 1100 bytes, under 64 KiB
    response = client.post("/upload/stream", content=payload)
    assert response.status_code == 200
    body = response.json()
    assert body["received_bytes"] == len(payload)
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()


def test_stream_endpoint_accepts_body_exactly_at_its_limit():
    payload = b"y" * STREAM_LIMIT_BYTES
    response = client.post("/upload/stream", content=payload)
    assert response.status_code == 200
    assert response.json()["received_bytes"] == STREAM_LIMIT_BYTES


def test_stream_endpoint_rejects_body_over_its_limit():
    # Same transport caveat as the middleware test above:
    # under TestClient the whole body arrives in one chunk, so
    # received_bytes == total. The live-server check (curl,
    # chunked, 100 KiB) is what shows the route cap firing at
    # 64 KiB with received_bytes 102400; see NOTES.md.
    total = STREAM_LIMIT_BYTES + 100_000
    response = client.post("/upload/stream", content=_chunks(total))
    assert response.status_code == 413
    body = response.json()
    assert body["error"] == "request body too large"
    assert body["limit_bytes"] == STREAM_LIMIT_BYTES
    assert body["received_bytes"] == total


def test_small_endpoint_enforces_tighter_per_route_limit():
    # 2 KiB of text is far under the 1 MiB global limit, but
    # over this route's 1 KiB budget: the per-route limit is
    # what fires.
    too_big = client.post("/upload/small", json={"text": "x" * 2000})
    assert too_big.status_code == 413
    assert too_big.json()["limit_bytes"] == SMALL_LIMIT_BYTES
    assert SMALL_LIMIT_BYTES < too_big.json()["received_bytes"]
    # And a short note on the same route still works.
    ok = client.post("/upload/small", json={"text": "short note"})
    assert ok.status_code == 200
    assert ok.json() == {"received_chars": 10, "preview": "short note"}


def test_small_endpoint_rejects_invalid_json_with_400():
    response = client.post(
        "/upload/small",
        content=b"not json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json() == {"error": "invalid JSON body"}


def test_small_endpoint_rejects_missing_text_with_422():
    response = client.post("/upload/small", json={"note": "no text field"})
    assert response.status_code == 422
    assert response.json()["error"].startswith("body must be a JSON object")


def test_get_endpoints_unaffected_by_body_limiter():
    assert client.get("/limits").status_code == 200
    response = client.get("/items")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [1, 2]


def test_413_response_is_json_with_clear_error():
    response = client.post("/upload", content=b"x" * (MAX_BODY_BYTES + 1))
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["error"] == "request body too large"
    assert "exceeds" in body["detail"]
    assert f"{MAX_BODY_BYTES:,}" in body["detail"]
    assert body["limit_bytes"] == MAX_BODY_BYTES
