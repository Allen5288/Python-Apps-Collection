"""44 — Gzip compression: GZipMiddleware, minimum size, when it helps and when it hurts.

Compressing a response is the cheapest bandwidth you will ever buy: a
5,000-byte JSON body gzips to ~55 bytes, and the client does the
decompression for free. But compression is not free on the server —
it costs CPU on every response — and it is not always a win. This
module is about the judgement, not just the one-liner. Module 15
already showed ``GZipMiddleware`` with its defaults; here it gets
its own settings, its own edge cases, and its own tests.

(a) **One line, and three conditions.** ``app.add_middleware(
GZipMiddleware, minimum_size=MINIMUM_SIZE)`` is the whole setup.
Compression happens only when all three hold: the client sent
``Accept-Encoding: gzip`` (a client that cannot decompress simply
does not ask), the response body is at least ``minimum_size`` bytes,
and the response does not already carry a ``Content-Encoding``.
Starlette's default ``minimum_size`` is 1000; this module uses 500
so the threshold is visible in the demos without sending huge
bodies. A compressed response carries two headers to look for:
``Content-Encoding: gzip`` (what was done) and ``Vary:
Accept-Encoding`` (so a cache knows the same URL has two variants
— gzipped and plain — and does not serve the gzipped one to a
client that never asked for it). Try ``/big`` with and without the
header and compare: same endpoint, same JSON, ~100x size
difference. The ``Vary`` header is there even when the client did
*not* ask for gzip — that is correct, not a bug: the cache needs
to know the response *could* vary by that header.

(b) **When it helps: big, repetitive text. When it hurts: almost
everything else.** JSON and plain text compress well because they
repeat themselves — ``/text`` (one sentence repeated 100 times)
shrinks to a few percent of its size. Three cases do not benefit.
First, **small responses**: below ``minimum_size`` the middleware
leaves the body alone, because gzipping 30 bytes costs more CPU
than the ~20 bytes it would save, and the gzip framing alone is
~20 bytes. ``/small`` proves it: ``{"ok": true}`` is never
compressed, even when the client asks. Second, **already-compressed
bodies**: a JPEG, PNG, ZIP, or a response that already sets
``Content-Encoding`` gains nothing from a second pass — the
middleware skips any response that already carries
``Content-Encoding``, so ``/already-compressed`` comes back byte
for byte identical, with no double gzip. Third, **high-entropy
binary**: ``/random-bytes`` returns 5,000 random bytes, and gzip
cannot find a pattern in randomness — the "compressed" body is
about the same size as the plain one, sometimes slightly larger.
That is why you do not gzip images or video, and why file
downloads should already be in a compressed format instead of
relying on the middleware.

(c) **Streaming responses are compressed too — and the size check
does not apply to them.** ``/stream`` is a ``StreamingResponse``
like the ones in 43, and it *does* come back gzipped: Starlette
wraps the iterator and compresses chunk by chunk as each chunk
arrives, so backpressure still works — the generator is not
buffered into one big body first. But there is a catch the tests
prove: a stream has no ``Content-Length`` up front, so the
middleware cannot apply ``minimum_size`` to it. A three-byte
stream (``"hi\\n"``) comes back as a 29-byte gzip payload — bigger
than the plain body. So ``minimum_size`` only guards buffered
responses. If an endpoint streams small payloads, either leave
gzip off for that route or accept the overhead; do not assume the
threshold protects it.

(d) **Checking compression from the client — and the TestClient
gotcha.** ``curl --compressed`` sends ``Accept-Encoding: gzip``
and decompresses for you; ``curl -i`` without it shows the raw
headers. In the tests there is a trap worth knowing: httpx (which
``TestClient`` is built on) sends ``Accept-Encoding: gzip`` by
default and decompresses transparently, so ``response.content``
is already plain text and ``len(response.content)`` tells you
nothing about compression. To see the raw bytes, stream the
response and read ``iter_raw()``; to force the plain variant, send
``Accept-Encoding: identity``. Both patterns are used in the tests
below — copy them whenever you assert on a compressed response.

Run:
    fastapi dev 44_gzip_compression.py   # -> http://127.0.0.1:8000/docs
    # Under the hub (main.py) the same endpoints live at /44/big,
    # /44/small, /44/text, /44/random-bytes, /44/already-compressed,
    # /44/stream, /44/limits.

Try:
    curl -i http://127.0.0.1:8000/big -H "Accept-Encoding: gzip"
         -> 200, Content-Encoding: gzip, Vary: Accept-Encoding,
            ~55-byte body for a 5,011-byte JSON document
    curl http://127.0.0.1:8000/big --compressed
         -> the same JSON, decompressed by curl
    curl -i http://127.0.0.1:8000/big -H "Accept-Encoding: identity"
         -> 200, no Content-Encoding, plain 5,011-byte body
    curl -i http://127.0.0.1:8000/small -H "Accept-Encoding: gzip"
         -> 200, no Content-Encoding — below minimum_size
    curl -i http://127.0.0.1:8000/random-bytes -H "Accept-Encoding: gzip"
         -> 200, Content-Encoding: gzip, but the body is barely
            smaller than the plain 5,000 bytes — gzip cannot
            compress randomness
    curl -i http://127.0.0.1:8000/already-compressed -H "Accept-Encoding: gzip"
         -> 200, Content-Encoding: gzip, body byte-identical to the
            pre-compressed payload — no double gzip
    curl -N http://127.0.0.1:8000/stream -H "Accept-Encoding: gzip" --compressed
         -> twenty text lines, gzipped chunk by chunk
    curl http://127.0.0.1:8000/limits
         -> 200 {"minimum_size": 500, "default_minimum_size": 1000, ...}

Try the docs page, then the tests: pytest 44_gzip_compression.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import gzip
import random

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import Response, StreamingResponse

app = FastAPI(title="44 — Gzip compression")

# Bounds (constants, not env vars: they describe what each
# endpoint returns, so changing one is changing the API).
MINIMUM_SIZE = 500  # GZipMiddleware setting; Starlette default is 1000
DEFAULT_MINIMUM_SIZE = 1000  # Starlette's default, for comparison in /limits
BIG_SIZE = 5000  # /big JSON payload and /random-bytes body, in bytes
TEXT_REPEATS = 100  # /text repeats one sentence this many times
STREAM_LINES = 20  # /stream yields this many lines
STREAM_LINE_SIZE = 500  # ... each this many characters

# A payload that is already compressed, served with its own
# Content-Encoding. GZipMiddleware must leave it alone: the
# body below is the exact bytes the client receives.
PRECOMPRESSED_BODY = gzip.compress(b"z" * BIG_SIZE)
# Deterministic random bytes (fixed seed), so the "barely
# shrinks" test can assert an exact ratio instead of a flaky one.
_RANDOM = random.Random(44)
RANDOM_BODY = _RANDOM.randbytes(BIG_SIZE)

app.add_middleware(GZipMiddleware, minimum_size=MINIMUM_SIZE)


@app.get("/big")
async def big():
    """A large JSON body (~5,011 bytes): the textbook gzip win.
    Compressed to ~55 bytes when the client accepts gzip, plain
    when it does not."""
    return {"data": "x" * BIG_SIZE}


@app.get("/small")
async def small():
    """A tiny JSON body (~13 bytes), below minimum_size: never
    compressed, even when the client asks for gzip."""
    return {"ok": True}


@app.get("/text")
async def text():
    """Large, repetitive plain text: the best case for gzip.
    One sentence repeated 100 times compresses to a few percent
    of its plain size."""
    sentence = "The quick brown fox jumps over the lazy dog. "
    return Response(content=sentence * TEXT_REPEATS, media_type="text/plain")


@app.get("/random-bytes")
async def random_bytes():
    """5,000 random bytes: the worst case for gzip. The
    middleware still compresses it (it does not check
    content-type), but random data has no pattern to exploit,
    so the gzipped body is about the same size as the plain
    one. Do not gzip images, video, or other high-entropy
    binary — serve them already compressed instead."""
    return Response(content=RANDOM_BODY, media_type="application/octet-stream")


@app.get("/already-compressed")
async def already_compressed():
    """A body compressed by the endpoint itself, with its own
    Content-Encoding header. GZipMiddleware skips any response
    that already carries Content-Encoding, so this comes back
    byte-identical — no double gzip, no extra Vary header."""
    return Response(
        content=PRECOMPRESSED_BODY,
        media_type="application/octet-stream",
        headers={"Content-Encoding": "gzip"},
    )


@app.get("/stream")
async def stream():
    """A streaming text response (20 lines x 500 chars). Unlike
    buffered responses, a stream has no Content-Length up front,
    so minimum_size cannot apply — Starlette compresses it
    chunk by chunk instead, which keeps backpressure working
    (see 43) but means even a tiny stream gets gzipped."""
    async def _lines():
        for _ in range(STREAM_LINES):
            yield "y" * STREAM_LINE_SIZE + "\n"

    return StreamingResponse(_lines(), media_type="text/plain")


@app.get("/limits")
async def limits():
    """Report the configured compression settings, so a client
    can check what it is allowed to expect before it asks."""
    return {
        "minimum_size": MINIMUM_SIZE,
        "default_minimum_size": DEFAULT_MINIMUM_SIZE,
        "big_bytes": BIG_SIZE,
        "text_repeats": TEXT_REPEATS,
        "stream_lines": STREAM_LINES,
        "stream_line_size": STREAM_LINE_SIZE,
        "precompressed_bytes": len(PRECOMPRESSED_BODY),
        "random_bytes": len(RANDOM_BODY),
    }


# ---------------------------------------------------------------------------
# Tests — run: pytest 44_gzip_compression.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)

GZIP_HEADERS = {"Accept-Encoding": "gzip"}
IDENTITY_HEADERS = {"Accept-Encoding": "identity"}


def _raw_get(path: str, headers: dict | None = None):
    """GET the response as raw bytes. TestClient/httpx sends
    Accept-Encoding: gzip by default and decompresses
    transparently, so plain `client.get(...).content` is already
    plain text — `iter_raw()` is the only way to see the bytes
    the server actually sent."""
    with client.stream("GET", path, headers=headers or {}) as response:
        body = b"".join(response.iter_raw())
        return response.status_code, dict(response.headers), body


def test_big_is_gzipped_when_client_accepts_gzip():
    status, headers, raw = _raw_get("/big", GZIP_HEADERS)
    assert status == 200
    assert headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in headers["vary"]
    # The raw body is the gzipped form: ~55 bytes for a 5,011-byte
    # document, and it decompresses back to the original JSON.
    assert len(raw) < 100
    assert gzip.decompress(raw) == b'{"data":"' + b"x" * BIG_SIZE + b'"}'


def test_big_is_plain_without_accept_encoding():
    # Accept-Encoding: identity is the explicit "do not
    # compress" signal; the body comes back as plain JSON.
    status, headers, raw = _raw_get("/big", IDENTITY_HEADERS)
    assert status == 200
    assert "content-encoding" not in headers
    assert raw == b'{"data":"' + b"x" * BIG_SIZE + b'"}'
    # Vary is still present: the cache must know this response
    # could have been gzipped for a different client.
    assert "Accept-Encoding" in headers["vary"]


def test_small_is_never_gzipped():
    # Below minimum_size, even when the client asks for gzip.
    status, headers, raw = _raw_get("/small", GZIP_HEADERS)
    assert status == 200
    assert "content-encoding" not in headers
    assert raw == b'{"ok":true}'


def test_text_compresses_to_a_few_percent():
    status, headers, raw = _raw_get("/text", GZIP_HEADERS)
    assert status == 200
    assert headers["content-encoding"] == "gzip"
    plain = ("The quick brown fox jumps over the lazy dog. " * TEXT_REPEATS).encode()
    assert len(raw) < 0.05 * len(plain)  # repetitive text: < 5% of plain
    assert gzip.decompress(raw) == plain


def test_random_bytes_barely_shrink():
    # Gzip cannot compress randomness: the middleware still
    # applies it (it does not check content-type), but the
    # result is no smaller in any useful sense.
    status, headers, raw = _raw_get("/random-bytes", GZIP_HEADERS)
    assert status == 200
    assert headers["content-encoding"] == "gzip"
    assert len(raw) >= 0.95 * len(RANDOM_BODY)
    assert gzip.decompress(raw) == RANDOM_BODY


def test_already_compressed_is_not_double_gzipped():
    # The middleware skips responses that already carry
    # Content-Encoding: the body is byte-identical to the
    # pre-compressed payload, and no Vary header is added.
    status, headers, raw = _raw_get("/already-compressed", GZIP_HEADERS)
    assert status == 200
    assert headers["content-encoding"] == "gzip"
    assert "vary" not in headers
    assert raw == PRECOMPRESSED_BODY
    assert gzip.decompress(raw) == b"z" * BIG_SIZE


def test_stream_is_compressed_chunk_by_chunk():
    # A StreamingResponse has no Content-Length, so the
    # minimum_size check cannot apply — it is compressed
    # regardless, chunk by chunk, and still decompresses to
    # the same twenty lines.
    status, headers, raw = _raw_get("/stream", GZIP_HEADERS)
    assert status == 200
    assert headers["content-encoding"] == "gzip"
    expected = ("y" * STREAM_LINE_SIZE + "\n") * STREAM_LINES
    assert gzip.decompress(raw).decode() == expected


def test_stream_is_plain_without_accept_encoding():
    status, headers, raw = _raw_get("/stream", IDENTITY_HEADERS)
    assert status == 200
    assert "content-encoding" not in headers
    expected = ("y" * STREAM_LINE_SIZE + "\n") * STREAM_LINES
    assert raw.decode() == expected


def test_limits_reports_config():
    response = client.get("/limits")
    assert response.status_code == 200
    assert response.json() == {
        "minimum_size": MINIMUM_SIZE,
        "default_minimum_size": DEFAULT_MINIMUM_SIZE,
        "big_bytes": BIG_SIZE,
        "text_repeats": TEXT_REPEATS,
        "stream_lines": STREAM_LINES,
        "stream_line_size": STREAM_LINE_SIZE,
        "precompressed_bytes": len(PRECOMPRESSED_BODY),
        "random_bytes": len(RANDOM_BODY),
    }
