"""39 — Response caching with ETag + conditional requests: stop re-sending
what the client already has.

A client that fetches the same item ten times should not have to
download it ten times. Most of the time nothing changed between
one fetch and the next, so the honest answer to "give me item 2
again" is "you already have the current version" — and that
answer costs a few bytes instead of the whole body. That is what
conditional requests do: the server stamps each response with a
version marker, the client sends the marker back on the next
request, and the server answers 304 Not Modified when nothing
changed. The bandwidth saving is the visible win; the quieter
win is that the client and the server stop disagreeing about
what "current" means, because the marker *is* the version.

(a) **What an ETag is, and why it beats Last-Modified here.**
An ETag (entity tag) is an opaque version string the server
attaches to a representation of a resource — here, a strong tag
of the form ``"<sha256 of the canonical JSON>"``. "Opaque"
means the client never interprets it; it just stores it and
sends it back in ``If-None-Match``. ``Last-Modified`` looks
simpler, but it only has one-second resolution and it says
nothing about *what* changed: a record can be edited twice in
the same second, or rewritten with identical values, and the
timestamp cannot tell those cases apart. An ETag derived from
the content itself has neither problem — if the bytes are the
same, the tag is the same, and if the bytes differ, the tag
differs. That matters for a store like the one in this file,
where an item has no timestamp at all: each item carries a
``version`` counter that is bumped on every write, and the
list carries a store-wide version bumped whenever any item is
created. The counter is the invalidation signal; the hash is
the proof. The ETag is computed from the JSON the client
actually receives, so a tag that matches really does mean "the
body you would get is byte-for-byte the one you already have".

(b) **Strong vs weak ETags.** A strong ETag (``"<hash>"``)
promises the representation is byte-for-byte identical; a weak
ETag (``W/"<hash>"``) promises only that it is semantically
equivalent — same meaning, possibly different bytes, as when a
server re-compresses or re-formats a body. Strong tags are the
right default for a JSON API, because the body is deterministic
here (``json.dumps`` with sorted keys and fixed separators)
and a client comparing hashes wants an exact answer. Weak
tags exist for the cases where the bytes legitimately vary
while the meaning does not — a good example is a response
that is re-serialised with different whitespace. The rule of
thumb: use a strong tag when the bytes are stable, a weak tag
when they are not, and never compare a strong tag against a
weak one and call it a match.

(c) **Cache-Control, and what max-age really promises.**
``Cache-Control: public, max-age=60`` on the read responses
tells any cache — the browser, a CDN, a shared proxy — that
this response may be stored and reused without asking the
server for up to 60 seconds. ``max-age`` is a promise about
*staleness*, not a guarantee of freshness: it says "this
response is at most 60 seconds old when served from cache",
and it says nothing about whether the underlying item changed
in the meantime. That is why ``max-age`` and ETags work as a
pair: the cache serves the stored copy while it is fresh, and
once it is stale it revalidates with ``If-None-Match`` instead
of downloading the body again — a 304 costs a round trip, not
a payload. The write responses (POST and PUT) carry
``Cache-Control: no-store`` instead: a created or updated
item must never be served from a cache, because the very next
read has to see the new version. Note what is *not* here: no
``Last-Modified``, no ``Expires`` — one mechanism per job,
and the ETag is the revalidation mechanism.

(d) **How the invalidation works in this file.** The ETag for
an item is the SHA-256 of its canonical JSON, so it changes
exactly when the item's content changes. A PUT bumps that
item's ``version`` (the version is part of the JSON, so the
hash changes too) and a POST bumps the store version, which
is part of the list representation, so the *list* ETag changes
whenever an item is created. A client that cached the list
before the POST revalidates, gets a 304 only if nothing
changed, and gets the new list — with its new ETag — after a
write. Nothing here needs a clock, a database, or a cache
server: the version counters are the whole invalidation
story, and they scale to a real store by replacing the
in-memory dict with a row version or an updated-at column
that changes on every write.

Run:
    fastapi dev 39_response_caching.py   # -> http://127.0.0.1:8000/docs

Try:
    GET  /items
         -> list, with ETag and Cache-Control: public, max-age=60
    GET  /items/1
         -> one item, with its own ETag
    curl -i http://127.0.0.1:8000/items/1
         -> note the ETag value, then:
    curl -i -H 'If-None-Match: "<that etag>"' http://127.0.0.1:8000/items/1
         -> 304 Not Modified, no body
    curl -i -H 'If-None-Match: "stale"' http://127.0.0.1:8000/items/1
         -> 200, the full body again
    curl -i -X POST -H 'Content-Type: application/json' \\
         -d '{"name": "Ceramic Vase", "price_cents": 4500}' \\
         http://127.0.0.1:8000/items
         -> 201, version 1, Cache-Control: no-store
    curl -i http://127.0.0.1:8000/items
         -> the list ETag has changed since the POST
    curl -i -H 'If-None-Match: *' http://127.0.0.1:8000/items/1
         -> 304 (the resource exists, whatever its version)

Try the docs page, then the tests: pytest 39_response_caching.py -v
(the tests live at the bottom of this file, FastAPI guide style).
"""

from __future__ import annotations

import hashlib
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

app = FastAPI(title="39 — Response caching with ETag + conditional requests")

# In-memory store, guide-example style. Each item carries its own
# version counter, bumped on every write to that item; the store
# carries one counter bumped whenever an item is created, so the
# list representation changes too. The counters are the
# invalidation signal — the ETag hash is the proof.
ITEMS: dict[int, dict] = {
    1: {"id": 1, "name": "Stoneware Mug", "price_cents": 2400, "version": 1},
    2: {"id": 2, "name": "Linen Tea Towel", "price_cents": 1200, "version": 1},
    3: {"id": 3, "name": "Serving Board", "price_cents": 6800, "version": 1},
}
NEXT_ID = 4
STORE_VERSION = 1

READ_CACHE_CONTROL = "public, max-age=60"
WRITE_CACHE_CONTROL = "no-store"


class ItemCreate(BaseModel):
    name: str = Field(min_length=1)
    price_cents: int = Field(ge=0)


class ItemUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    price_cents: int | None = Field(default=None, ge=0)


def _canonical_json(value: object) -> str:
    """One deterministic rendering of a value: sorted keys, no
    spaces. The ETag is a hash of this string, so the same item
    always produces the same tag — and a different item never
    does (short of a SHA-256 collision)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _etag(value: object) -> str:
    """A strong ETag: the SHA-256 of the canonical JSON, in
    double quotes, exactly as RFC 9110 wants a strong tag."""
    digest = hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()
    return f'"{digest}"'


def _etag_matches(request: Request, etag: str) -> bool:
    """Does the client's If-None-Match cover this ETag?

    ``*`` matches any current representation (the resource
    exists, whatever its version); otherwise the header is a
    comma-separated list of tags and any exact match counts.
    A strong tag only matches a strong tag — a weak tag
    (``W/"..."``) is never treated as equal here.
    """
    header = request.headers.get("if-none-match")
    if header is None:
        return False
    for candidate in (part.strip() for part in header.split(",")):
        if candidate == "*" or candidate == etag:
            return True
    return False


def _not_modified(etag: str) -> Response:
    """A 304 with the ETag header and no body. The client keeps
    its cached copy — that is the whole point of the status."""
    return Response(status_code=304, headers={"ETag": etag})


def _list_payload() -> dict:
    """The list representation, including the store version so
    a POST (which bumps it) changes the list ETag."""
    return {
        "store_version": STORE_VERSION,
        "items": [ITEMS[item_id] for item_id in sorted(ITEMS)],
    }


@app.get("/items")
async def list_items(request: Request):
    """List the items. The ETag covers the whole list payload,
    so it changes when any item is created; Cache-Control lets
    a cache serve it for 60 seconds before revalidating."""
    payload = _list_payload()
    etag = _etag(payload)
    if _etag_matches(request, etag):
        return _not_modified(etag)
    return Response(
        content=_canonical_json(payload),
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": READ_CACHE_CONTROL},
    )


@app.get("/items/{item_id}")
async def get_item(item_id: int, request: Request):
    """One item, or a 404. A matching If-None-Match (or ``*``,
    which means "it exists") answers 304 with no body; a stale
    tag answers 200 with the current body and its new ETag."""
    item = ITEMS.get(item_id)
    if item is None:
        return JSONResponse(status_code=404, content={"error": "item not found"})
    etag = _etag(item)
    if _etag_matches(request, etag):
        return _not_modified(etag)
    return Response(
        content=_canonical_json(item),
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": READ_CACHE_CONTROL},
    )


@app.post("/items", status_code=201)
async def create_item(body: ItemCreate):
    """Create an item at version 1 and bump the store version,
    so the list ETag changes. ``no-store``: a write response
    must never be served from a cache."""
    global NEXT_ID, STORE_VERSION
    item = {
        "id": NEXT_ID,
        "name": body.name,
        "price_cents": body.price_cents,
        "version": 1,
    }
    ITEMS[NEXT_ID] = item
    NEXT_ID += 1
    STORE_VERSION += 1
    return JSONResponse(
        status_code=201,
        content=item,
        headers={"Cache-Control": WRITE_CACHE_CONTROL},
    )


@app.put("/items/{item_id}")
async def update_item(item_id: int, body: ItemUpdate):
    """Update an item and bump its version, so its ETag
    changes. A 404 for an unknown id — there is nothing to
    revalidate against, so no ETag is sent with the error."""
    item = ITEMS.get(item_id)
    if item is None:
        return JSONResponse(status_code=404, content={"error": "item not found"})
    if body.name is not None:
        item["name"] = body.name
    if body.price_cents is not None:
        item["price_cents"] = body.price_cents
    item["version"] += 1
    return JSONResponse(
        content=item,
        headers={"Cache-Control": WRITE_CACHE_CONTROL},
    )


# ---------------------------------------------------------------------------
# Tests — run: pytest 39_response_caching.py -v
# ---------------------------------------------------------------------------
import pytest  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset_store():
    """Each test starts from the same three items, so a POST or
    PUT in one test cannot change another test's ETags."""
    global NEXT_ID, STORE_VERSION
    ITEMS.clear()
    ITEMS.update(
        {
            1: {"id": 1, "name": "Stoneware Mug", "price_cents": 2400, "version": 1},
            2: {"id": 2, "name": "Linen Tea Towel", "price_cents": 1200, "version": 1},
            3: {"id": 3, "name": "Serving Board", "price_cents": 6800, "version": 1},
        }
    )
    NEXT_ID = 4
    STORE_VERSION = 1
    yield


def test_get_item_returns_etag_and_cache_control():
    response = client.get("/items/1")
    assert response.status_code == 200
    assert response.json()["name"] == "Stoneware Mug"
    # A strong tag: quoted hex digest, not a weak W/"..." tag.
    etag = response.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')
    assert len(etag) == 66  # quotes + 64 hex chars of SHA-256
    assert response.headers["cache-control"] == "public, max-age=60"


def test_get_list_returns_etag_and_cache_control():
    response = client.get("/items")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 3
    assert response.headers["etag"].startswith('"')
    assert response.headers["cache-control"] == "public, max-age=60"


def test_matching_if_none_match_returns_304_with_no_body():
    etag = client.get("/items/1").headers["etag"]
    response = client.get("/items/1", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.content == b""
    # The 304 still carries the ETag, so the client can confirm
    # which version it already holds.
    assert response.headers["etag"] == etag


def test_matching_if_none_match_on_list_returns_304():
    etag = client.get("/items").headers["etag"]
    response = client.get("/items", headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.content == b""


def test_stale_if_none_match_returns_200_with_body():
    response = client.get(
        "/items/1", headers={"If-None-Match": '"definitely-not-current"'}
    )
    assert response.status_code == 200
    assert response.json()["id"] == 1
    assert response.headers["etag"] != '"definitely-not-current"'


def test_if_none_match_star_returns_304_when_resource_exists():
    response = client.get("/items/1", headers={"If-None-Match": "*"})
    assert response.status_code == 304
    assert response.content == b""


def test_if_none_match_star_on_missing_item_is_still_404():
    # "*" means "the resource exists in any version" — it does
    # not, so the conditional request cannot short-circuit the 404.
    response = client.get("/items/99", headers={"If-None-Match": "*"})
    assert response.status_code == 404


def test_get_unknown_item_returns_404():
    response = client.get("/items/99")
    assert response.status_code == 404
    assert response.json() == {"error": "item not found"}


def test_etag_changes_after_put():
    before = client.get("/items/1").headers["etag"]
    updated = client.put("/items/1", json={"price_cents": 2600})
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    after = client.get("/items/1").headers["etag"]
    assert after != before
    # And the old tag is now stale: it fetches the new body.
    assert client.get("/items/1", headers={"If-None-Match": before}).status_code == 200


def test_list_etag_changes_after_post():
    before = client.get("/items").headers["etag"]
    created = client.post(
        "/items", json={"name": "Ceramic Vase", "price_cents": 4500}
    )
    assert created.status_code == 201
    assert created.json()["version"] == 1
    assert created.json()["id"] == 4
    after = client.get("/items").headers["etag"]
    assert after != before
    assert len(client.get("/items").json()["items"]) == 4


def test_write_responses_are_no_store():
    created = client.post(
        "/items", json={"name": "Ceramic Vase", "price_cents": 4500}
    )
    assert created.headers["cache-control"] == "no-store"
    updated = client.put("/items/1", json={"name": "Stoneware Mug XL"})
    assert updated.headers["cache-control"] == "no-store"


def test_put_unknown_item_returns_404():
    response = client.put("/items/99", json={"price_cents": 100})
    assert response.status_code == 404
    assert response.json() == {"error": "item not found"}
