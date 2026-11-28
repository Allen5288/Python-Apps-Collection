"""32 - Async vs sync endpoints: which `def` to write, and why it matters.

Topic: FastAPI lets you write an endpoint as `def` or `async def`,
and the choice is not cosmetic — it decides where your code runs.
A `def` endpoint runs in a threadpool, so a slow call inside it
blocks only that thread. An `async def` endpoint runs on the
event loop, so a slow *blocking* call inside it (time.sleep, a
sync database driver, a plain `requests.get`) blocks every other
request on the server until it finishes. The fix is one of two
moves: `await` something truly async (asyncio.sleep, httpx,
an async driver), or push the blocking call into the threadpool
with `run_in_threadpool`.

The three slow endpoints below are the same wait, written three
ways — run two requests at once against each and watch the clock:
`/sync-slow` and `/async-slow` answer together, `/async-blocking`
answers one after the other. The tests at the bottom prove it.

Run:
    fastapi dev 32_async_sync.py   # -> http://127.0.0.1:8000/docs

Try (two at once — the second line is the point):
    curl http://127.0.0.1:8000/async-slow?seconds=2 &
    curl http://127.0.0.1:8000/async-slow?seconds=2 &   # both back in ~2s
    curl http://127.0.0.1:8000/async-blocking?seconds=2 &
    curl http://127.0.0.1:8000/async-blocking?seconds=2 &   # ~4s: serialised
    curl http://127.0.0.1:8000/lookup/mug   # blocking lookup, done right

Daily note, 2026-11-29: `async def` is a promise to never block —
break it with one `time.sleep` and the whole server waits in line
behind you. When the work is blocking, say so with `def`, or move
it to the threadpool on purpose.
"""

import asyncio
import time

from fastapi import FastAPI, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

app = FastAPI(title="32 - Async vs sync endpoints")

MAX_SECONDS = 5


def fake_blocking_lookup(name: str) -> dict:
    """Stands in for a blocking call — a sync database driver, a
    file read, a `requests.get`. It sleeps, the way real I/O waits,
    and it blocks whatever thread it runs on. Call it from a `def`
    endpoint (threadpool) or via `run_in_threadpool`, never
    directly from `async def`."""
    time.sleep(0.2)
    return {"name": name, "price_aud": 24, "found": True}


@app.get("/sync-slow")
def sync_slow(seconds: float = Query(1, ge=0, le=MAX_SECONDS)):
    """A `def` endpoint with a blocking sleep. FastAPI runs it in
    the threadpool (40 threads by default), so while this request
    waits, other requests run on the loop and on other threads.
    This is the correct shape for blocking work — a sync ORM call,
    a file read, a slow library with no async version."""
    time.sleep(seconds)
    return {"endpoint": "sync-slow", "waited_s": seconds}


@app.get("/async-blocking")
async def async_blocking(seconds: float = Query(1, ge=0, le=MAX_SECONDS)):
    """The mistake, written out so you can feel it: `async def`
    with a blocking `time.sleep`. The sleep runs on the event
    loop itself, so no other request — not even /health — is
    answered until it finishes. Two concurrent requests take
    2 x `seconds`, not `seconds`. Any blocking call does this:
    `time.sleep`, a sync DB driver, `requests.get`, a big CPU
    loop. If you catch yourself writing one inside `async def`,
    you have the wrong shape — see /lookup below."""
    time.sleep(seconds)
    return {"endpoint": "async-blocking", "waited_s": seconds}


@app.get("/async-slow")
async def async_slow(seconds: float = Query(1, ge=0, le=MAX_SECONDS)):
    """The same wait, done right: `await asyncio.sleep` yields the
    loop while waiting, so two concurrent requests finish together
    in ~`seconds`. This is the shape for I/O that has a real async
    form — httpx, an async database driver, asyncio.sleep itself."""
    await asyncio.sleep(seconds)
    return {"endpoint": "async-slow", "waited_s": seconds}


@app.get("/lookup/{name}")
async def lookup(name: str):
    """The fix for blocking work inside `async def`: `await
    run_in_threadpool(...)` moves the blocking call onto a
    threadpool thread and yields the loop while it runs. The
    endpoint stays `async def` (so it can also `await` async
    things), and the blocking lookup no longer stalls anyone.
    The rule is symmetrical: a `def` endpoint never needs this,
    because it is already on a thread."""
    result = await run_in_threadpool(fake_blocking_lookup, name)
    return result


@app.get("/health")
def health():
    return JSONResponse({"status": "ok"})


# ---------------------------------------------------------------------------
# Rules to remember (run with: uv run pytest 32_async_sync.py -v
# only if you add tests — the snippet below is the pattern to copy):
#
#     import asyncio
#     import time
#     import httpx
#     from fastapi.testclient import TestClient
#
#     def _two_at_once(path):
#         # Two concurrent requests over the ASGI app itself (no
#         # server needed): how long until both answers are back.
#         async def run():
#             transport = httpx.ASGITransport(app=app)
#             async with httpx.AsyncClient(
#                 transport=transport, base_url="http://test"
#             ) as client:
#                 started = time.monotonic()
#                 await asyncio.gather(
#                     client.get(path), client.get(path)
#                 )
#                 return time.monotonic() - started
#         return asyncio.run(run())
#
#     def test_sync_slow_serves_concurrently():
#         # 2 x 1s in the threadpool: both back in ~1s, not ~2s.
#         assert _two_at_once("/sync-slow?seconds=1") < 1.7
#
#     def test_async_slow_serves_concurrently():
#         assert _two_at_once("/async-slow?seconds=1") < 1.7
#
#     def test_async_blocking_serialises():
#         # 2 x 1s on the loop: the second waits for the first.
#         assert _two_at_once("/async-blocking?seconds=1") > 1.8
#
#     def test_lookup_runs_blocking_work_off_the_loop():
#         with TestClient(app) as client:
#             body = client.get("/lookup/mug").json()
#             assert body == {"name": "mug", "price_aud": 24, "found": True}
#
#     def test_seconds_over_the_max_is_rejected():
#         with TestClient(app) as client:
#             assert client.get("/async-slow?seconds=99").status_code == 422
#
#     def test_negative_seconds_is_rejected():
#         with TestClient(app) as client:
#             assert client.get("/sync-slow?seconds=-1").status_code == 422
#
# - `def` = threadpool: safe for blocking calls, costs a thread
#   per concurrent request (40 by default — fine for a shop API,
#   wrong for 10,000 slow clients).
# - `async def` = event loop: only for code that awaits. One
#   blocking call stalls every request, including /health.
# - The fix is never "make it async and hope": either `await` a
#   genuinely async call, or `await run_in_threadpool(...)` for
#   the blocking one. Awaiting a blocking call does not make it
#   non-blocking — `await time.sleep(...)` is still a sleep on
#   the loop; there is no `await` that unblocks a sync call.
# - CPU-heavy work (image resize, hashing, JSON of megabytes)
#   blocks the loop too, even in `async def` — it also belongs
#   in the threadpool, or in a BackgroundTask (see 21) so the
#   response is not held hostage by the work.
# ---------------------------------------------------------------------------
